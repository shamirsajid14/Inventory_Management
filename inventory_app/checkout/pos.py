from dataclasses import dataclass, replace
from decimal import Decimal
from uuid import uuid4

from psycopg.types.json import Jsonb
from psycopg.rows import dict_row

from inventory_app.inventory import models
from inventory_app.inventory import costing
from inventory_app.checkout import pricing
from inventory_app.payments.cash_register import cash_amount
from inventory_app.checkout.qr_labels import batch_qr_payload


@dataclass(frozen=True)
class CartLine:
    product: models.Product
    quantity: Decimal
    discount_kind: str
    discount_value: Decimal
    discount: Decimal
    batch_id: int | None
    gross: Decimal
    tax_rate: pricing.TaxRate | None
    tax: Decimal
    preset: pricing.DiscountPreset | None

    @property
    def total(self):
        return self.gross - self.discount + self.tax

    @property
    def key(self):
        return cart_line_key(self.product.id, self.batch_id)


def cart_line_key(product_id, batch_id):
    return str(product_id) if batch_id is None else batch_qr_payload(batch_id)


def cart_items(lines):
    items = {}
    for line in lines:
        product_id, raw_quantity = line.product_id, line.quantity
        key = (product_id, line.batch_id)
        if key in items:
            raise models.InventoryError("Combine quantities for the same product and batch into one line.")
        quantity = models.decimal_value(
            raw_quantity, "Quantity", "quantity", models.MAX_QUANTITY, Decimal("0.001"),
            "Quantity allows up to three decimal places.", positive=True,
        )
        kind = line.discount_kind
        preset_id = line.discount_preset_id
        if preset_id is not None and (kind or line.discount_value.strip()):
            raise models.InventoryError("Choose one discount per line.")
        discount = cash_amount(line.discount_value if kind else line.discount_value or "0", "Discount")
        if not kind and discount:
            raise models.InventoryError("Choose a discount type.")
        if kind == "percent" and discount > 100:
            raise models.InventoryError("A percentage discount must be from 0 to 100.")
        items[key] = (quantity, kind, discount, preset_id)
    return items


def price_cart(cursor, items, *, lock=False, location_id=models.DEFAULT_LOCATION):
    # Use the same product lock order for all carts, including carts with multiple batches.
    models.require_location(cursor, location_id)
    products = {product_id: models._read_product(cursor, product_id, lock=lock)
                for product_id in sorted({product_id for product_id, _ in items})}
    taxes = pricing.checkout_taxes(cursor, products)
    preset_ids = {preset_id for _, _, _, preset_id in items.values() if preset_id is not None}
    presets = pricing.checkout_presets(cursor, preset_ids) if preset_ids else {}
    today = models.pakistan_today()
    lines = []
    for product_id, batch_id in sorted(items, key=lambda key: (key[0], key[1] or 0)):
        raw_quantity, kind, value, preset_id = items[product_id, batch_id]
        product = products[product_id]
        quantity = models.stock_amount(raw_quantity, product.unit, "quantity", positive=True)
        reserved = costing.reserved_stock(cursor, product_id, product.unit, batch_id, location_id=location_id)
        if batch_id is not None:
            batches = models.stock_batches(cursor, product_id=product_id, batch_id=batch_id, location_id=location_id)
            if not batches:
                raise models.InventoryError(f"Choose a valid batch for {product.name}.", status=409)
            batch = models.batch_details(batches[0], today)
            if batch["alert"]:
                raise models.InventoryError(batch["alert"], status=409)
            if quantity > batch["remaining"] - reserved:
                available = models.quantity_label(batch["remaining"] - reserved, product.unit)
                raise models.InventoryError(
                    f"Batch {batch['label']} has only {available} available.", status=409,
                )
        else:
            available = models.location_quantity(cursor, product_id, product.unit, location_id)
            if quantity > available:
                label = models.quantity_label(available, product.unit)
                raise models.InventoryError(f"{product.name} has only {label} available.", status=409)
            if quantity > models.unbatched_quantity(cursor, product_id, product.unit, location_id) - reserved:
                if reserved:
                    raise models.InventoryError(f"Some stock of {product.name} is reserved for another checkout.", status=409)
                raise models.InventoryError(f"Select or scan the batch printed on {product.name}.", status=409)
        preset = presets.get(preset_id)
        if preset_id is not None:
            if preset is None:
                raise models.InventoryError("That discount preset is unavailable. Choose another discount.", status=409)
            kind, value = preset.kind, preset.value
        gross = (quantity * product.price).quantize(models.PAISA)
        discount = (gross * value / 100).quantize(models.PAISA) if kind == "percent" else value
        if discount > gross:
            raise models.InventoryError(f"The discount for {product.name} exceeds the line total.")
        tax_rate = taxes.get(product_id)
        tax = ((gross - discount) * tax_rate.rate / 100).quantize(models.PAISA) if tax_rate else Decimal(0)
        lines.append(CartLine(product, quantity, kind, value, discount, batch_id, gross, tax_rate, tax, preset))
    return lines, sum((line.total for line in lines), Decimal("0.00"))


def quote(lines, location_id=models.DEFAULT_LOCATION):
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return price_cart(cursor, cart_items(lines), location_id=location_id)


def checkout_identity(items):
    return {
        (str(product_id) if batch_id is None else f"{product_id}:{batch_qr_payload(batch_id)}"):
        [format(quantity, ".3f"), *(("preset", str(preset_id)) if preset_id is not None else (kind, format(discount, ".2f")))]
        for (product_id, batch_id), (quantity, kind, discount, preset_id) in items.items()
    }


def lock_checkout_request(cursor, request_id):
    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 13))", (str(request_id),))


def checkout(lines, request_id, expected_total, shift_id, cash_tendered, location_id=models.DEFAULT_LOCATION):
    items = cart_items(lines)
    tender = cash_amount(cash_tendered, "Cash tendered")
    identity = checkout_identity(items)
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        lock_checkout_request(cursor, request_id)
        if cursor.execute("SELECT 1 FROM payment_checkouts WHERE id = %s", (request_id,)).fetchone():
            raise models.InventoryError("This request belongs to a payment checkout.", status=409)
        cursor.execute(
            "SELECT document_number, request_lines, shift_id, cash_tendered, location_id FROM pos_receipts WHERE request_id = %s",
            (request_id,),
        )
        previous_receipt = cursor.fetchone()
        if previous_receipt is not None:
            number, previous, saved_shift, saved_tender, saved_location = previous_receipt
            # Receipts created before discounts stored just the quantity for each product.
            compatible = {
                key: value if isinstance(value, list) else [value, "", "0.00"]
                for key, value in previous.items()
            }
            if (compatible, saved_shift, saved_tender, saved_location) != (identity, shift_id, tender, location_id):
                raise models.InventoryError("Start a new checkout for a different cart.", status=409)
            return number

        if not models.shift_is_open(cursor, shift_id, location_id):
            raise models.InventoryError("The register shift changed. Reopen Checkout in the current shift.", status=409)
        cursor.execute("LOCK TABLE tax_rates, discount_presets IN SHARE MODE")
        priced, total = price_cart(cursor, items, lock=True, location_id=location_id)
        if expected_total != format(total, ".2f"):
            raise models.InventoryError("The cart total changed. Review the latest total before confirming.", status=409)
        if tender < total:
            raise models.InventoryError("Cash tendered must cover the cart total.")
        receipt_id, number = save_priced_checkout(
            cursor, request_id, identity, priced, total, shift_id, tender, total, location_id=location_id,
        )
        cursor.execute(
            """
            INSERT INTO payment_attempts (id, receipt_id, method, provider, amount, currency, status)
            VALUES (%s, %s, 'cash', 'cash', %s, 'PKR', 'confirmed')
            """,
            (uuid4(), receipt_id, total),
        )
        return number


def save_priced_checkout(cursor, request_id, identity, lines, total, shift_id, tender, cash_applied, *,
                         checkout_id=None, location_id=models.DEFAULT_LOCATION):
    receipt_id, number = cursor.execute(
        """
        INSERT INTO pos_receipts (request_id, request_lines, total, shift_id, cash_tendered, change_due, location_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id, document_number
        """,
        (request_id, Jsonb(identity), total, shift_id, tender, tender - cash_applied, location_id),
    ).fetchone()
    updated_products = {}
    for line in lines:
        current = updated_products.get(line.product.id, line.product)
        product = replace(line.product, quantity=current.quantity)
        sale = models._save_sale(
            cursor, product, line.quantity, receipt_id=receipt_id, charged_amount=line.total, batch_id=line.batch_id,
            discount_kind=line.discount_kind or None, discount_value=line.discount_value if line.discount_kind else None,
            discount_amount=line.discount, tax_rate_id=line.tax_rate.id if line.tax_rate else None,
            tax_label=line.tax_rate.label if line.tax_rate else None,
            tax_rate=line.tax_rate.rate if line.tax_rate else None, tax_amount=line.tax,
            discount_preset_id=line.preset.id if line.preset else None,
            discount_label=line.preset.label if line.preset else None, checkout_id=checkout_id, location_id=location_id,
        )
        updated_products[product.id] = sale.product
    return receipt_id, number


def receipts(location_ids=None):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT document_number AS number, issued_at AT TIME ZONE 'Asia/Karachi' AS issued_at, total
            FROM pos_receipts WHERE (%s::int[] IS NULL OR location_id = ANY(%s)) ORDER BY id DESC LIMIT 30
            """, (location_ids, location_ids),
        ).fetchall()


def receipt_internal_id(number):
    with models.connect_db() as connection:
        row = connection.execute("SELECT id FROM pos_receipts WHERE document_number = %s", (number,)).fetchone()
        return row[0] if row else None


def receipt(number):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        header = cursor.execute(
            """
            SELECT r.id, document_number AS number, issued_at AT TIME ZONE 'Asia/Karachi' AS issued_at,
                   total, cash_tendered, change_due, shift_id, l.name AS location
            FROM pos_receipts AS r JOIN stock_locations AS l ON l.id = r.location_id WHERE document_number = %s
            """,
            (number,),
        ).fetchone()
        if header is None:
            raise models.InventoryError("Receipt not found.", status=404)
        lines = cursor.execute(
            """
            SELECT s.receipt_product_name AS name, s.quantity, s.unit, s.unit_price, s.discount_kind, s.discount_value,
                   s.discount_amount, s.discount_label, s.charged_amount, s.tax_amount, s.tax_label, s.tax_rate,
                   COALESCE(b.batch_number, 'batch:' || b.id) AS batch_label
            FROM sales AS s LEFT JOIN stock_batches AS b ON b.id = s.batch_id
            WHERE s.receipt_id = %s ORDER BY s.id
            """,
            (header["id"],),
        ).fetchall()
        for line in lines:
            line["gross"] = (line["quantity"] * line["unit_price"]).quantize(models.PAISA)
            line["total"] = line["charged_amount"] if line["charged_amount"] is not None else line["gross"]
        header["gross"] = sum((line["gross"] for line in lines), Decimal("0.00"))
        header["discounts"] = sum((line["discount_amount"] for line in lines), Decimal("0.00"))
        header["tax"] = sum((line["tax_amount"] for line in lines), Decimal("0.00"))
        header["payments"] = cursor.execute(
            """
            SELECT method, amount FROM payment_attempts
            WHERE receipt_id = %s OR checkout_id = (SELECT id FROM payment_checkouts WHERE receipt_id = %s)
            ORDER BY method
            """,
            (header["id"], header["id"]),
        ).fetchall()
        return header, lines
