"""FIFO inventory layers. Stock callers hold the product row lock."""


def add_layer(cursor, product_id, unit, quantity, *, unit_cost=None,
              order_id=None, delivery_id=None, return_id=None, batch_id=None, location_id=1, transfer_id=None):
    cursor.execute(
        """
        INSERT INTO inventory_cost_layers (
            product_id, unit, quantity, remaining, unit_cost,
            order_id, delivery_id, return_id, batch_id, location_id, transfer_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            product_id, unit, quantity, quantity, unit_cost,
            order_id, delivery_id, return_id, batch_id, location_id, transfer_id,
        ),
    )


def reserved_stock(cursor, product_id, unit, batch_id, checkout_id=None, *, location_id=1):
    return cursor.execute(
        "SELECT reserved_stock(%s, %s, %s, %s, %s)", (product_id, unit, batch_id, checkout_id, location_id),
    ).fetchone()[0]


def take_layers(cursor, product_id, unit, quantity, *, batch_id=None, checkout_id=None, location_id=1):
    cursor.execute(
        """
        SELECT id, remaining, unit_cost FROM inventory_cost_layers
        WHERE product_id = %s AND unit = %s AND remaining > 0
          AND batch_id IS NOT DISTINCT FROM %s AND location_id = %s
        ORDER BY id
        """,
        (product_id, unit, batch_id, location_id),
    )
    layers = cursor.fetchall()
    held = reserved_stock(cursor, product_id, unit, batch_id, checkout_id, location_id=location_id)
    if quantity > sum(available for _, available, _ in layers) - held:
        return None
    allocated = []
    for layer_id, available, unit_cost in layers:
        used = min(quantity, available)
        cursor.execute(
            "UPDATE inventory_cost_layers SET remaining = remaining - %s WHERE id = %s",
            (used, layer_id),
        )
        allocated.append((layer_id, used, unit_cost))
        quantity -= used
        if quantity == 0:
            return allocated
    return allocated


def consume_layers(cursor, product_id, unit, quantity, *, sale_id=None, batch_id=None, checkout_id=None, location_id=1):
    slices = take_layers(cursor, product_id, unit, quantity, batch_id=batch_id, checkout_id=checkout_id, location_id=location_id)
    if slices is None:
        return False
    if sale_id is not None:
        for layer_id, amount, _ in slices:
            cursor.execute(
                "INSERT INTO sale_cost_allocations (sale_id, layer_id, quantity) VALUES (%s, %s, %s)",
                (sale_id, layer_id, amount),
            )
    return True


def allocate_return(cursor, sale, return_id, quantity, *, resellable):
    # The sale row lock serializes all returns, including damaged returns.
    # Consume original allocations in sale order, regardless of return condition.
    cursor.execute(
        """
        SELECT a.id, a.quantity - COALESCE(prior.quantity, 0), l.unit_cost, l.batch_id
        FROM sale_cost_allocations AS a
        JOIN inventory_cost_layers AS l ON l.id = a.layer_id
        LEFT JOIN LATERAL (
            SELECT sum(quantity) AS quantity FROM return_cost_allocations
            WHERE sale_allocation_id = a.id
        ) AS prior ON true
        WHERE a.sale_id = %s AND a.quantity > COALESCE(prior.quantity, 0)
        ORDER BY a.id
        """,
        (sale.id,),
    )
    for allocation_id, available, unit_cost, batch_id in cursor.fetchall():
        restored = min(quantity, available)
        cursor.execute(
            "INSERT INTO return_cost_allocations VALUES (%s, %s, %s)",
            (return_id, allocation_id, restored),
        )
        if resellable:
            add_layer(
                cursor, sale.product_id, sale.unit, restored,
                unit_cost=unit_cost, return_id=return_id, batch_id=batch_id, location_id=sale.location_id,
            )
        quantity -= restored
        if quantity == 0:
            return
    # Sales predating FIFO have no allocations. Restock their returns at unknown cost.
    if resellable:
        add_layer(cursor, sale.product_id, sale.unit, quantity, return_id=return_id, location_id=sale.location_id, batch_id=sale.batch_id)
