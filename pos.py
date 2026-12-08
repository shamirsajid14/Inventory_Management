from dataclasses import dataclass
from decimal import Decimal

from psycopg.types.json import Jsonb
from psycopg.rows import dict_row

import models
from cash_register import cash_amount


@dataclass(frozen=True)
class CartLine:
    product: models.Product
    quantity: Decimal
    discount_kind: str
    discount_value: Decimal
    discount: Decimal
    total: Decimal


def cart_items(lines):
    items = {}
    for line in lines:
        product_id, raw_quantity = line.product_id, line.quantity
        if product_id in items:
            raise models.InventoryError("Combine quantities for the same product into one line.")
        quantity = models.decimal_value(
            raw_quantity, "Quantity", "quantity", models.MAX_QUANTITY, Decimal("0.001"),
            "Quantity allows up to three decimal places.", positive=True,
        )
        kind = line.discount_kind
        discount = cash_amount(line.discount_value if kind else line.discount_value or "0", "Discount")
        if not kind and discount:
            raise models.InventoryError("Choose a discount type.")
        if kind == "percent" and discount > 100:
            raise models.InventoryError("A percentage discount must be from 0 to 100.")
        items[product_id] = (quantity, kind, discount)
    return items


def price_cart(cursor, items, *, lock=False):
    lines = []
    for product_id, (raw_quantity, kind, value) in sorted(items.items()):
        product = models._read_product(cursor, product_id, lock=lock)
        quantity = models.stock_amount(raw_quantity, product.unit, "quantity", positive=True)
        if quantity > product.quantity:
            available = models.quantity_label(product.quantity, product.unit)
            raise models.InventoryError(f"{product.name} has only {available} available.", status=409)
        gross = (quantity * product.price).quantize(models.PAISA)
        discount = (gross * value / 100).quantize(models.PAISA) if kind == "percent" else value
        if discount > gross:
            raise models.InventoryError(f"The discount for {product.name} exceeds the line total.")
        lines.append(CartLine(product, quantity, kind, value, discount, gross - discount))
    return lines, sum((line.total for line in lines), Decimal("0.00"))


def quote(lines):
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return price_cart(cursor, cart_items(lines))


def checkout(lines, request_id, expected_total, shift_id, cash_tendered):
    items = cart_items(lines)
    tender = cash_amount(cash_tendered, "Cash tendered")
    identity = {
        str(product_id): [format(quantity, ".3f"), kind, format(discount, ".2f")]
        for product_id, (quantity, kind, discount) in items.items()
    }
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cursor.execute(
            """
            INSERT INTO pos_receipts (request_id, request_lines, total) VALUES (%s, %s, 0)
            ON CONFLICT (request_id) DO NOTHING RETURNING id
            """,
            (request_id, Jsonb(identity)),
        )
        inserted = cursor.fetchone()
        if inserted is None:
            cursor.execute(
                "SELECT id, request_lines, shift_id, cash_tendered FROM pos_receipts WHERE request_id = %s",
                (request_id,),
            )
            receipt_id, previous, saved_shift, saved_tender = cursor.fetchone()
            # Receipts created before discounts stored just the quantity for each product.
            compatible = {
                key: value if isinstance(value, list) else [value, "", "0.00"]
                for key, value in previous.items()
            }
            if (compatible, saved_shift, saved_tender) != (identity, shift_id, tender):
                raise models.InventoryError("Start a new checkout for a different cart.", status=409)
            return receipt_id

        receipt_id = inserted[0]
        if models.require_open_shift(cursor) != shift_id:
            raise models.InventoryError("The register shift changed. Reopen Checkout in the current shift.", status=409)
        priced, total = price_cart(cursor, items, lock=True)
        if expected_total != format(total, ".2f"):
            raise models.InventoryError("The cart total changed. Review the latest total before confirming.", status=409)
        if tender < total:
            raise models.InventoryError("Cash tendered must cover the cart total.")
        for line in priced:
            models._save_sale(
                cursor, line.product, line.quantity, receipt_id=receipt_id, charged_amount=line.total,
                discount_kind=line.discount_kind or None, discount_value=line.discount_value if line.discount_kind else None,
                discount_amount=line.discount,
            )
        cursor.execute(
            "UPDATE pos_receipts SET total = %s, shift_id = %s, cash_tendered = %s, change_due = %s WHERE id = %s",
            (total, shift_id, tender, tender - total, receipt_id),
        )
        return receipt_id


def receipts():
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT id, issued_at AT TIME ZONE 'Asia/Karachi' AS issued_at, total
            FROM pos_receipts ORDER BY id DESC LIMIT 30
            """
        ).fetchall()


def receipt(receipt_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        header = cursor.execute(
            """
            SELECT id, issued_at AT TIME ZONE 'Asia/Karachi' AS issued_at, total, cash_tendered, change_due, shift_id
            FROM pos_receipts WHERE id = %s
            """,
            (receipt_id,),
        ).fetchone()
        if header is None:
            raise models.InventoryError("Receipt not found.", status=404)
        lines = cursor.execute(
            """
            SELECT receipt_product_name AS name, quantity, unit, unit_price, discount_kind, discount_value,
                   discount_amount, charged_amount
            FROM sales WHERE receipt_id = %s ORDER BY id
            """,
            (receipt_id,),
        ).fetchall()
        for line in lines:
            line["gross"] = (line["quantity"] * line["unit_price"]).quantize(models.PAISA)
            line["total"] = line["charged_amount"] if line["charged_amount"] is not None else line["gross"]
        header["gross"] = sum((line["gross"] for line in lines), Decimal("0.00"))
        header["discounts"] = sum((line["discount_amount"] for line in lines), Decimal("0.00"))
        return header, lines
