"""FIFO inventory layers. Stock callers hold the product row lock."""


def add_layer(cursor, product_id, unit, quantity, *, unit_cost=None,
              order_id=None, delivery_id=None, return_id=None):
    cursor.execute(
        """
        INSERT INTO inventory_cost_layers
            (product_id, unit, quantity, remaining, unit_cost, order_id, delivery_id, return_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (product_id, unit, quantity, quantity, unit_cost, order_id, delivery_id, return_id),
    )


def consume_layers(cursor, product_id, unit, quantity, *, sale_id=None):
    cursor.execute(
        """
        SELECT id, remaining FROM inventory_cost_layers
        WHERE product_id = %s AND unit = %s AND remaining > 0 ORDER BY id
        """,
        (product_id, unit),
    )
    for layer_id, available in cursor.fetchall():
        used = min(quantity, available)
        cursor.execute(
            "UPDATE inventory_cost_layers SET remaining = remaining - %s WHERE id = %s",
            (used, layer_id),
        )
        if sale_id is not None:
            cursor.execute(
                "INSERT INTO sale_cost_allocations (sale_id, layer_id, quantity) VALUES (%s, %s, %s)",
                (sale_id, layer_id, used),
            )
        quantity -= used
        if quantity == 0:
            return True
    return False


def allocate_return(cursor, sale, return_id, quantity, *, resellable):
    # The sale row lock serializes all returns, including damaged returns.
    # Consume original allocations in sale order, regardless of return condition.
    cursor.execute(
        """
        SELECT a.id, a.quantity - COALESCE(prior.quantity, 0), l.unit_cost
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
    for allocation_id, available, unit_cost in cursor.fetchall():
        restored = min(quantity, available)
        cursor.execute(
            "INSERT INTO return_cost_allocations VALUES (%s, %s, %s)",
            (return_id, allocation_id, restored),
        )
        if resellable:
            add_layer(cursor, sale.product_id, sale.unit, restored, unit_cost=unit_cost, return_id=return_id)
        quantity -= restored
        if quantity == 0:
            return
    # Sales predating FIFO have no allocations. Restock their returns at unknown cost.
    if resellable:
        add_layer(cursor, sale.product_id, sale.unit, quantity, return_id=return_id)
