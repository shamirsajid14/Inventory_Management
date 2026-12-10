from decimal import Decimal

from psycopg.rows import dict_row

from inventory_app.inventory import models


def cash_amount(value, label):
    return models.decimal_value(
        value, label, "cash", Decimal("99999999999999999999.99"), models.PAISA,
        f"{label} allows up to two decimal places.",
    )


def open_shift(starting_cash, request_id, location_id=models.DEFAULT_LOCATION, actor=None):
    cash = cash_amount(starting_cash, "Starting cash")
    with models.connect_db() as connection, connection.cursor() as cursor:
        models.lock_register(cursor)
        cursor.execute("SELECT id, starting_cash, location_id, opened_by FROM register_shifts WHERE open_request_id = %s", (request_id,))
        previous = cursor.fetchone()
        if previous:
            if previous[1:] != (cash, location_id, actor):
                raise models.InventoryError("This opening request already has a different starting amount.", status=409)
            return previous[0]
        if cursor.execute(
            "SELECT 1 FROM register_shifts WHERE location_id = %s AND opened_by IS NOT DISTINCT FROM %s AND closed_at IS NULL",
            (location_id, actor),
        ).fetchone():
            raise models.InventoryError("A shift is already open.", status=409)
        return cursor.execute(
            "INSERT INTO register_shifts (open_request_id, starting_cash, location_id, opened_by) VALUES (%s, %s, %s, %s) RETURNING id",
            (request_id, cash, location_id, actor),
        ).fetchone()[0]


SHIFT_SUMMARY = """
    SELECT s.id, s.location_id, s.opened_by, opened_at AT TIME ZONE 'Asia/Karachi' AS opened_at,
           closed_at AT TIME ZONE 'Asia/Karachi' AS closed_at, starting_cash, counted_cash,
           sales.total AS sales, refunds.total AS refunds,
           COALESCE(expected_cash, starting_cash + sales.total - refunds.total) AS expected
    FROM register_shifts AS s
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(cash_tendered - change_due), 0) AS total FROM pos_receipts WHERE shift_id = s.id
    ) AS sales
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(COALESCE(paid.cash_amount, r.refund_amount)), 0) AS total
        FROM sale_returns AS r
        LEFT JOIN LATERAL (
            SELECT COALESCE(sum(pr.amount) FILTER (WHERE a.method = 'cash'), 0) AS cash_amount
            FROM payment_return_requests AS prr
            LEFT JOIN payment_refunds AS pr ON pr.request_id = prr.id
            LEFT JOIN payment_attempts AS a ON a.id = pr.attempt_id
            WHERE prr.sale_return_id = r.id GROUP BY prr.id
        ) AS paid ON true
        WHERE r.shift_id = s.id
    ) AS refunds
"""


def close_shift(shift_id, counted_cash, request_id):
    cash = cash_amount(counted_cash, "Counted cash")
    with models.connect_db() as connection, connection.cursor() as cursor:
        models.lock_register(cursor)
        cursor.execute("SELECT id, counted_cash FROM register_shifts WHERE close_request_id = %s", (request_id,))
        previous = cursor.fetchone()
        if previous:
            if previous != (shift_id, cash):
                raise models.InventoryError("This closing request already has different details.", status=409)
            return
        if not cursor.execute("SELECT 1 FROM register_shifts WHERE id = %s AND closed_at IS NULL", (shift_id,)).fetchone():
            raise models.InventoryError("This shift is already closed or no longer active.", status=409)
        if cursor.execute(
            "SELECT 1 FROM payment_return_requests WHERE shift_id = %s AND sale_return_id IS NULL", (shift_id,),
        ).fetchone():
            raise models.InventoryError("Finish pending payment refunds before closing this shift.", status=409)
        cursor.execute(
            f"""
            UPDATE register_shifts SET closed_at = clock_timestamp(), close_request_id = %s,
                counted_cash = %s, expected_cash = (SELECT expected FROM ({SHIFT_SUMMARY}) AS totals WHERE id = %s)
            WHERE id = %s
            """,
            (request_id, cash, shift_id, shift_id),
        )


def list_shifts(location_ids=None, actor=None):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT id, location_id, opened_by, opened_at AT TIME ZONE 'Asia/Karachi' AS opened_at,
                   closed_at AT TIME ZONE 'Asia/Karachi' AS closed_at
            FROM register_shifts
            WHERE (%s::int[] IS NULL OR location_id = ANY(%s)) AND (%s::int IS NULL OR opened_by = %s)
            ORDER BY id DESC
            """, (location_ids, location_ids, actor, actor),
        ).fetchall()


def get_shift(shift_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(SHIFT_SUMMARY + " WHERE s.id = %s", (shift_id,)).fetchone()


def active_shift_id():
    with models.connect_db() as connection, connection.cursor() as cursor:
        row = cursor.execute("SELECT id FROM register_shifts WHERE closed_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None
