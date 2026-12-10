from psycopg.rows import dict_row

from inventory_app.inventory import models
from inventory_app.database import staff_id


def list_counts(location_ids=None):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT c.*, l.name AS location FROM stock_counts AS c JOIN stock_locations AS l ON l.id = c.location_id
            WHERE (%s::int[] IS NULL OR c.location_id = ANY(%s))
            ORDER BY c.id DESC LIMIT 100
            """, (location_ids, location_ids),
        ).fetchall()


def _header(cursor, count_id, *, lock=False):
    result = cursor.execute(
        """
        SELECT c.*, l.name AS location, counted.username AS counter, approved.username AS approver
        FROM stock_counts AS c JOIN stock_locations AS l ON l.id = c.location_id
        LEFT JOIN staff_accounts AS counted ON counted.id = c.counted_by
        LEFT JOIN staff_accounts AS approved ON approved.id = c.approved_by
        WHERE c.id = %s
        """ + (" FOR UPDATE OF c" if lock else ""),
        (count_id,),
    ).fetchone()
    if result is None:
        raise models.InventoryError("Stock count not found.", status=404)
    return result


def _lines(cursor, header):
    return cursor.execute(
        """
        SELECT l.*, p.name, b.batch_number, b.expires_on,
               inventory_version(l.product_id, %s) <> l.stock_version AS stale
        FROM stock_count_lines AS l JOIN products AS p ON p.id = l.product_id
        LEFT JOIN stock_batches AS b ON b.id = l.batch_id
        WHERE l.count_id = %s ORDER BY lower(p.name), p.id, b.expires_on NULLS LAST, l.id
        """,
        (header["location_id"], header["id"]),
    ).fetchall()


def count_details(count_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        header = _header(cursor, count_id)
        return header, _lines(cursor, header)


def _lock_products(cursor, ids):
    cursor.execute("SELECT id FROM products WHERE id = ANY(%s) ORDER BY id FOR UPDATE", (list(ids),))
    cursor.fetchall()


def _snapshot(cursor, count_id, location_id, products):
    cursor.execute(
        """
        INSERT INTO stock_count_lines (count_id, product_id, batch_id, unit, expected, stock_version)
        SELECT %s, p.id, balances.batch_id, p.unit, sum(balances.quantity), inventory_version(p.id, %s)
        FROM products AS p
        CROSS JOIN LATERAL (
            SELECT l.batch_id, sum(l.remaining) AS quantity
            FROM inventory_cost_layers AS l
            WHERE l.product_id = p.id AND l.unit = p.unit AND l.location_id = %s
            GROUP BY l.batch_id
            UNION ALL SELECT NULL, 0
        ) AS balances
        WHERE p.id = ANY(%s)
        GROUP BY p.id, balances.batch_id
        """,
        (count_id, location_id, location_id, list(products)),
    )


def start_count(scope, reference, location_id):
    if scope not in {"all", "product", "category"}:
        raise models.InventoryError("Choose a count scope.")
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        models.require_location(cursor, location_id)
        if scope == "product":
            products = cursor.execute("SELECT id FROM products WHERE id = %s", (reference,)).fetchall()
        elif scope == "category":
            products = cursor.execute("SELECT id FROM products WHERE category = %s", (reference,)).fetchall()
        else:
            products = cursor.execute("SELECT id FROM products").fetchall()
            reference = ""
        ids = [product["id"] for product in products]
        if not ids:
            raise models.InventoryError("No products match this count scope.")
        _lock_products(cursor, ids)
        header = cursor.execute(
            "INSERT INTO stock_counts (scope, reference, started_by, location_id) VALUES (%s, %s, %s, %s) RETURNING id",
            (scope, str(reference), staff_id.get(), location_id),
        ).fetchone()
        _snapshot(cursor, header["id"], location_id, ids)
        return header["id"]


def submit_count(count_id, entries):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        header = _header(cursor, count_id, lock=True)
        if header["status"] != "draft":
            raise models.InventoryError("This count is already in review or posted.", status=409)
        for line in _lines(cursor, header):
            raw = entries.get(f"counted_{line['id']}", "")
            if not raw.strip() and line["counted"] is not None:
                continue
            amount = models.stock_amount(raw, line["unit"], "counted")
            cursor.execute("UPDATE stock_count_lines SET counted = %s WHERE id = %s", (amount, line["id"]))
        cursor.execute("UPDATE stock_counts SET status = 'review', counted_by = %s WHERE id = %s", (staff_id.get(), count_id))


def refresh_count(count_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        header = _header(cursor, count_id, lock=True)
        if header["status"] != "review":
            raise models.InventoryError("Only a count in review can be reopened.", status=409)
        _lock_products(cursor, {line["product_id"] for line in _lines(cursor, header)})
        changed = {line["product_id"] for line in _lines(cursor, header) if line["stale"]}
        if changed:
            cursor.execute(
                "DELETE FROM stock_count_lines WHERE count_id = %s AND product_id = ANY(%s)", (count_id, list(changed)),
            )
            _snapshot(cursor, count_id, header["location_id"], changed)
        cursor.execute("UPDATE stock_counts SET status = 'draft', counted_by = NULL WHERE id = %s", (count_id,))


def approve_count(count_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor, connection.cursor() as stock:
        header = _header(cursor, count_id, lock=True)
        if header["status"] == "posted":
            return
        if header["status"] != "review":
            raise models.InventoryError("Submit the count for review before approving it.", status=409)
        _lock_products(cursor, {line["product_id"] for line in _lines(cursor, header)})
        lines = _lines(cursor, header)
        if any(line["stale"] for line in lines):
            raise models.InventoryError("Stock changed while this count was open. Reopen the count and recount the flagged products.", status=409)
        location_id = header["location_id"]
        for line in lines:
            difference = line["difference"]
            if not difference:
                continue
            product = models._read_product(stock, line["product_id"], lock=True)
            if product.unit != line["unit"]:
                raise models.InventoryError("A product's stock unit changed. Recount it before posting.", status=409)
            updated = models._update_quantity(stock, product, abs(difference), subtract=difference < 0)
            models._adjust_cost_layers(stock, product, difference, batch_id=line["batch_id"], location_id=location_id)
            models._record_movement(
                stock, updated, "correction", difference, batch_id=line["batch_id"], location_id=location_id,
                note=f"Approved stock count #{count_id}.",
            )
        cursor.execute(
            "UPDATE stock_counts SET status = 'posted', approved_by = %s, posted_at = clock_timestamp() WHERE id = %s",
            (staff_id.get(), count_id),
        )
