from decimal import Decimal

from psycopg.rows import dict_row

import models


def cash_amount(value, label):
    return models.decimal_value(
        value, label, "cash", Decimal("99999999999999999999.99"), models.PAISA,
        f"{label} allows up to two decimal places.",
    )


def open_shift(starting_cash, request_id):
    cash = cash_amount(starting_cash, "Starting cash")
    with models.connect_db() as connection, connection.cursor() as cursor:
        models.lock_register(cursor)
        cursor.execute("SELECT id, starting_cash FROM register_shifts WHERE open_request_id = %s", (request_id,))
        previous = cursor.fetchone()
        if previous:
            if previous[1] != cash:
                raise models.InventoryError("This opening request already has a different starting amount.", status=409)
            return previous[0]
        if models.current_shift(cursor) is not None:
            raise models.InventoryError("A shift is already open.", status=409)
        return cursor.execute(
            "INSERT INTO register_shifts (open_request_id, starting_cash) VALUES (%s, %s) RETURNING id",
            (request_id, cash),
        ).fetchone()[0]


SHIFT_SUMMARY = """
    SELECT s.id, opened_at AT TIME ZONE 'Asia/Karachi' AS opened_at,
           closed_at AT TIME ZONE 'Asia/Karachi' AS closed_at, starting_cash, counted_cash,
           sales.total AS sales, refunds.total AS refunds,
           COALESCE(expected_cash, starting_cash + sales.total - refunds.total) AS expected
    FROM register_shifts AS s
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(cash_tendered - change_due), 0) AS total FROM pos_receipts WHERE shift_id = s.id
    ) AS sales
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(refund_amount), 0) AS total FROM sale_returns WHERE shift_id = s.id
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
        if models.current_shift(cursor) != shift_id:
            raise models.InventoryError("This shift is already closed or no longer active.", status=409)
        cursor.execute(
            f"""
            UPDATE register_shifts SET closed_at = clock_timestamp(), close_request_id = %s,
                counted_cash = %s, expected_cash = (SELECT expected FROM ({SHIFT_SUMMARY}) AS totals WHERE id = %s)
            WHERE id = %s
            """,
            (request_id, cash, shift_id, shift_id),
        )


def list_shifts():
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT id, opened_at AT TIME ZONE 'Asia/Karachi' AS opened_at,
                   closed_at AT TIME ZONE 'Asia/Karachi' AS closed_at
            FROM register_shifts ORDER BY id DESC
            """
        ).fetchall()


def get_shift(shift_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(SHIFT_SUMMARY + " WHERE s.id = %s", (shift_id,)).fetchone()


def active_shift_id():
    with models.connect_db() as connection, connection.cursor() as cursor:
        return models.current_shift(cursor)
