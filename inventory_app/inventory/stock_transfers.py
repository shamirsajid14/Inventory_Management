from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from inventory_app.inventory import costing
from inventory_app.inventory import models
from inventory_app.database import staff_id


def create_location(name):
    name = name.strip()
    if not name or len(name) > 100 or "\x00" in name:
        raise models.InventoryError("Enter a location name of 1 to 100 characters.")
    try:
        with models.connect_db() as connection:
            return connection.execute("INSERT INTO stock_locations (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0]
    except UniqueViolation:
        raise models.InventoryError("A location with that name already exists.", status=409) from None


def location_stock(location_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        models.require_location(cursor, location_id)
        return cursor.execute(
            """
            SELECT p.name, p.unit, p.id AS product_id, l.batch_id, b.batch_number, b.expires_on,
                   sum(l.remaining) AS quantity
            FROM inventory_cost_layers AS l JOIN products AS p ON p.id = l.product_id AND p.unit = l.unit
            LEFT JOIN stock_batches AS b ON b.id = l.batch_id
            WHERE l.location_id = %s AND l.remaining > 0
            GROUP BY p.id, l.batch_id, b.id
            ORDER BY lower(p.name), p.id, b.expires_on NULLS LAST, l.batch_id
            """,
            (location_id,),
        ).fetchall()


TRANSFER_SUMMARY = """
    SELECT t.*, src.name AS source, dst.name AS destination
    FROM stock_transfers AS t JOIN stock_locations AS src ON src.id = t.source_id
    JOIN stock_locations AS dst ON dst.id = t.destination_id
"""


def list_transfers(location_ids=None):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            TRANSFER_SUMMARY + " WHERE (%s::int[] IS NULL OR (t.source_id = ANY(%s) AND t.destination_id = ANY(%s)))"
            " ORDER BY t.id DESC LIMIT 100", (location_ids, location_ids, location_ids),
        ).fetchall()


def _header(cursor, transfer_id, *, lock=False):
    row = cursor.execute(
        TRANSFER_SUMMARY + " WHERE t.id = %s" + (" FOR UPDATE OF t" if lock else ""),
        (transfer_id,),
    ).fetchone()
    if row is None:
        raise models.InventoryError("Transfer not found.", status=404)
    return row


def _items(cursor, transfer_id):
    return cursor.execute(
        """
        SELECT t.*, p.name, b.batch_number, b.expires_on FROM stock_transfer_items AS t
        JOIN products AS p ON p.id = t.product_id
        LEFT JOIN stock_batches AS b ON b.id = t.batch_id
        WHERE t.transfer_id = %s ORDER BY t.product_id, t.id
        """,
        (transfer_id,),
    ).fetchall()


def transfer_details(transfer_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return _header(cursor, transfer_id), _items(cursor, transfer_id)


def create_transfer(source, destination):
    if source == destination:
        raise models.InventoryError("Choose different source and destination locations.")
    with models.connect_db() as connection, connection.cursor() as cursor:
        models.require_location(cursor, source)
        models.require_location(cursor, destination)
        return cursor.execute(
            "INSERT INTO stock_transfers (source_id, destination_id, created_by) VALUES (%s, %s, %s) RETURNING id",
            (source, destination, staff_id.get()),
        ).fetchone()[0]


def _require_draft(header):
    if header["status"] != "draft":
        raise models.InventoryError("Only a draft transfer can be edited.", status=409)


def save_item(transfer_id, product_id, batch_id, raw_quantity):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor, connection.cursor() as stock:
        header = _header(cursor, transfer_id, lock=True)
        _require_draft(header)
        product = models._read_product(stock, product_id)
        quantity = models.stock_amount(raw_quantity, product.unit, "quantity", positive=True)
        if batch_id is not None and not models.stock_batches(stock, product_id=product_id, batch_id=batch_id):
            raise models.InventoryError("Choose a batch belonging to this product.")
        cursor.execute(
            """
            INSERT INTO stock_transfer_items (transfer_id, product_id, batch_id, unit, quantity)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (transfer_id, product_id, batch_id)
            DO UPDATE SET quantity = excluded.quantity, unit = excluded.unit
            """,
            (transfer_id, product_id, batch_id, product.unit, quantity),
        )


def remove_item(transfer_id, item_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        _require_draft(_header(cursor, transfer_id, lock=True))
        cursor.execute("DELETE FROM stock_transfer_items WHERE transfer_id = %s AND id = %s", (transfer_id, item_id))


def _dispatch(cursor, stock, header, items):
    location_id = header["source_id"]
    for item in items:
        product = models._read_product(stock, item["product_id"], lock=True)
        if product.unit != item["unit"]:
            raise models.InventoryError(f"The unit for {product.name} changed.", status=409)
        quantity = item["quantity"]
        slices = costing.take_layers(stock, product.id, product.unit, quantity,
                                     batch_id=item["batch_id"], location_id=location_id)
        if slices is None:
            raise models.InventoryError(f"Insufficient unreserved stock for {product.name} at {header['source']}.", status=409)
        for layer_id, amount, unit_cost in slices:
            cursor.execute(
                "INSERT INTO stock_transfer_allocations (item_id, layer_id, quantity, unit_cost) VALUES (%s, %s, %s, %s)",
                (item["id"], layer_id, amount, unit_cost),
            )
        updated = models._update_quantity(stock, product, quantity, subtract=True)
        models._record_movement(
            stock, updated, "transfer_dispatch", -quantity, batch_id=item["batch_id"],
            location_id=location_id, transfer_id=header["id"],
            note=f"Transfer #{header['document_number']} dispatched to {header['destination']}.",
        )
    cursor.execute(
        "UPDATE stock_transfers SET status = 'in_transit', dispatched_at = clock_timestamp(), dispatched_by = %s WHERE id = %s",
        (staff_id.get(), header["id"]),
    )


def _receive(cursor, stock, header, items):
    location_id = header["destination_id"]
    for item in items:
        product = models._read_product(stock, item["product_id"], lock=True)
        if product.unit != item["unit"]:
            raise models.InventoryError(f"The unit for {product.name} changed.", status=409)
        slices = stock.execute(
            "SELECT quantity, unit_cost FROM stock_transfer_allocations WHERE item_id = %s ORDER BY id",
            (item["id"],),
        ).fetchall()
        if sum(amount for amount, _ in slices) != item["quantity"]:
            raise models.InventoryError("Transfer allocations do not match the dispatched quantity.", status=409)
        for amount, unit_cost in slices:
            costing.add_layer(
                stock, product.id, product.unit, amount, unit_cost=unit_cost,
                batch_id=item["batch_id"], location_id=location_id, transfer_id=header["id"],
            )
        updated = models._update_quantity(stock, product, item["quantity"], subtract=False)
        models._record_movement(
            stock, updated, "transfer_receipt", item["quantity"], batch_id=item["batch_id"],
            location_id=location_id, transfer_id=header["id"],
            note=f"Transfer #{header['document_number']} received from {header['source']}.",
        )
    cursor.execute(
        "UPDATE stock_transfers SET status = 'received', received_at = clock_timestamp(), received_by = %s WHERE id = %s",
        (staff_id.get(), header["id"]),
    )


def change_status(transfer_id, action):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor, connection.cursor() as stock:
        header = _header(cursor, transfer_id, lock=True)
        status = header["status"]
        if action == "cancel":
            if status != "cancelled":
                _require_draft(header)
                cursor.execute("UPDATE stock_transfers SET status = 'cancelled' WHERE id = %s", (transfer_id,))
        elif action == "dispatch":
            if status in {"in_transit", "received"}:
                return
            _require_draft(header)
            items = _items(cursor, transfer_id)
            if not items:
                raise models.InventoryError("Add stock to the transfer before dispatching.")
            _dispatch(cursor, stock, header, items)
        elif action == "receive":
            if status == "received":
                return
            if status != "in_transit":
                raise models.InventoryError("Only an in-transit transfer can be received.", status=409)
            _receive(cursor, stock, header, _items(cursor, transfer_id))
        else:
            raise models.InventoryError("Choose a transfer action.")
