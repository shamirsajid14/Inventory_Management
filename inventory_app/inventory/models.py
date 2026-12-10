from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo
from psycopg.rows import dict_row
import re
from psycopg.errors import ForeignKeyViolation, RestrictViolation, UniqueViolation

from inventory_app.inventory import costing
from inventory_app.database import connect_db, staff_id, staff_locations
from inventory_app.checkout.qr_labels import BATCH_QR_PREFIX, PRODUCT_QR_PREFIX, batch_qr_payload


UNIT_STEPS = {"kg": Decimal("0.001"), "dozen": Decimal("0.5"), "piece": Decimal("1")}
MAX_PRICE = Decimal("99999999.99")
MAX_QUANTITY = Decimal("9999999999.999")
PAISA = Decimal("0.01")
RETURN_CONDITIONS = {"resellable": "Resellable", "damaged": "Damaged"}
PAKISTAN_TIME = ZoneInfo("Asia/Karachi")
MAX_BATCH_ID = 9_223_372_036_854_775_807
DEFAULT_LOCATION = 1
PRODUCT_COLUMNS = """
    id, name, price, COALESCE(quantity, 0), COALESCE(min_stock, 0),
    category, COALESCE(unit, 'piece')
"""
SALE_COLUMNS = """
    s.id, s.product_id, COALESCE(s.receipt_product_name, p.name), s.quantity, s.unit, s.unit_price,
    s.sold_at AT TIME ZONE 'Asia/Karachi', s.receipt_id, s.charged_amount, s.discount_amount
"""
SORTS = {
    "name": "lower(name), id",
    "id": "id ASC",
    "newest": "id DESC",
    "price-high": "price DESC, id",
    "price-low": "price ASC, id",
    "stock-low": "COALESCE(quantity, 0) ASC, id",
}


class InventoryError(ValueError):
    def __init__(self, message, field=None, status=422):
        super().__init__(message)
        self.field = field
        self.status = status


@dataclass(frozen=True)
class Product:
    id: int
    name: str
    price: Decimal
    quantity: Decimal
    min_stock: Decimal
    category: str | None
    unit: str

    @property
    def low_stock(self):
        return self.quantity < self.min_stock

    @property
    def restock_amount(self):
        return max(Decimal(0), self.min_stock - self.quantity)


@dataclass(frozen=True)
class SaleResult:
    product: Product
    quantity: Decimal
    unit_price: Decimal
    replayed: bool = False

    @property
    def total(self):
        return self.quantity * self.unit_price


@dataclass(frozen=True)
class SaleEntry:
    id: int
    product_id: int
    name: str
    quantity: Decimal
    unit: str | None
    unit_price: Decimal | None
    sold_at: datetime
    receipt_id: int | None = None
    charged_amount: Decimal | None = None
    discount_amount: Decimal = Decimal(0)
    returned: Decimal = Decimal(0)
    refunded: Decimal = Decimal(0)
    batch_id: int | None = None
    batch_label: str | None = None
    tax_amount: Decimal = Decimal(0)
    tax_label: str | None = None
    discount_label: str | None = None
    refunded_tax: Decimal = Decimal(0)
    receipt_number: int | None = None
    location_id: int = DEFAULT_LOCATION

    @property
    def total(self):
        if self.charged_amount is not None:
            return self.charged_amount
        if self.unit_price is None or not self.unit_price.is_finite():
            return None
        return self.quantity * self.unit_price

    @property
    def review_details(self):
        details = []
        if self.unit is None:
            details.append("original sale unit is missing")
        elif not self.quantity.is_finite() or self.quantity % UNIT_STEPS[self.unit] != 0:
            details.append("original sale quantity does not match its recorded unit")
        if self.unit_price is None:
            details.append("original unit price is missing")
        elif not self.unit_price.is_finite():
            details.append("original unit price is invalid")
        return details

    @property
    def returnable(self):
        return self.quantity - self.returned


@dataclass(frozen=True)
class SaleReturn:
    id: int
    quantity: Decimal
    unit: str
    refund: Decimal
    condition: str
    reason: str
    returned_at: datetime
    tax_refund: Decimal
    number: int


@dataclass(frozen=True)
class ReturnQuote:
    quantity: Decimal
    condition: str
    reason: str
    refund: Decimal
    tax_refund: Decimal


@dataclass(frozen=True)
class ReturnResult:
    refund: Decimal
    replayed: bool = False
    tax_refund: Decimal = Decimal(0)
    return_id: int | None = None


@dataclass(frozen=True)
class Page:
    items: list
    total: int
    number: int
    pages: int


@dataclass(frozen=True)
class PurchaseOrderItem:
    product_id: int
    name: str
    unit: str
    ordered: Decimal
    unit_cost: Decimal
    received: Decimal

    @property
    def outstanding(self):
        return self.ordered - self.received

    @property
    def total(self):
        return self.ordered * self.unit_cost


def decimal_value(value, label, field, limit, step, unit_error, *, positive=False):
    try:
        number = Decimal(str(value).strip())
        if not number.is_finite() or number < 0 or (positive and number == 0):
            raise InvalidOperation
    except InvalidOperation:
        requirement = "greater than zero" if positive else "zero or greater"
        raise InventoryError(f"{label} must be a number {requirement}.", field) from None

    if number > limit:
        raise InventoryError(f"{label} must be {limit:,} or less.", field)
    try:
        if number % step == 0:
            return number.quantize(Decimal(1).scaleb(step.as_tuple().exponent))
    except InvalidOperation:
        pass
    raise InventoryError(unit_error, field)


def stock_amount(value, unit, field="amount", *, positive=False):
    labels = {"amount": "Amount", "quantity": "Quantity", "min_stock": "Minimum stock", "counted": "Counted quantity"}
    rules = {
        "kg": "Kilograms allow up to three decimal places.",
        "dozen": "Enter whole or half dozens.",
        "piece": "Enter a whole number of pieces.",
    }
    return decimal_value(
        value, labels[field], field, MAX_QUANTITY, UNIT_STEPS[unit],
        rules[unit], positive=positive,
    )


def clean_category_name(value, *, required=False):
    name = (value or "").strip()
    if required and not name:
        raise InventoryError("Enter a category name.", "category")
    if len(name) > 100 or "\x00" in name:
        raise InventoryError("Enter a valid category name of up to 100 characters.", "category")
    return name


def validate_product(name, price, quantity, min_stock, category, unit):
    name = name.strip()
    if not name or len(name) > 100:
        raise InventoryError("Enter a product name of 1 to 100 characters.", "name")
    category = clean_category_name(category)
    if unit not in UNIT_STEPS:
        raise InventoryError("Choose kg, dozen, or piece.", "unit")
    price = decimal_value(
        price, "Price", "price", MAX_PRICE, Decimal("0.01"), "Price allows up to two decimal places.",
    )
    if quantity is not None:
        quantity = stock_amount(quantity, unit, "quantity")
    minimum = stock_amount(min_stock, unit, "min_stock")
    return name, price, quantity, minimum, category


def _product_or_error(row):
    if row is None:
        raise InventoryError("Product not found.", status=404)
    return Product(*row)


def _read_product(cursor, product_id, *, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(f"SELECT {PRODUCT_COLUMNS} FROM products WHERE id = %s{lock_clause}", (product_id,))
    return _product_or_error(cursor.fetchone())


def get_product(product_id, location_ids=None):
    with connect_db() as connection, connection.cursor() as cursor:
        product = _read_product(cursor, product_id)
        if location_ids is None:
            return product
        quantity = sum((location_quantity(cursor, product.id, product.unit, location) for location in location_ids), Decimal(0))
        return replace(product, quantity=quantity)


def lock_register(cursor):
    cursor.execute("SELECT pg_advisory_xact_lock(99194011)")


def current_shift(cursor, location_id=DEFAULT_LOCATION, *, actor=None):
    row = cursor.execute(
        """
        SELECT id FROM register_shifts
        WHERE closed_at IS NULL AND location_id = %s
          AND (opened_by IS NOT DISTINCT FROM %s::integer OR opened_by IS NULL)
        ORDER BY opened_by NULLS LAST LIMIT 1
        """, (location_id, actor),
    ).fetchone()
    return row[0] if row else None


def shift_is_open(cursor, shift_id, location_id):
    lock_register(cursor)
    return cursor.execute(
        "SELECT 1 FROM register_shifts WHERE id = %s AND location_id = %s AND closed_at IS NULL",
        (shift_id, location_id),
    ).fetchone() is not None


def require_open_shift(cursor, location_id=DEFAULT_LOCATION):
    lock_register(cursor)
    shift_id = current_shift(cursor, location_id, actor=staff_id.get())
    if shift_id is None:
        raise InventoryError("Open a register shift before accepting cash or recording a POS refund.", status=409)
    return shift_id


def add_product(name, price, quantity, min_stock, category, unit="piece", *, location_id=DEFAULT_LOCATION):
    values = validate_product(name, price, quantity, min_stock, category, unit)
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute(
            f"""
            INSERT INTO products (name, price, quantity, min_stock, category, unit)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING {PRODUCT_COLUMNS}
            """,
            (*values, unit),
        )
        product = _product_or_error(cursor.fetchone())
        if product.quantity:
            costing.add_layer(cursor, product.id, product.unit, product.quantity, location_id=location_id)
        return product


def update_product(name, price, quantity, min_stock, category, product_id):
    with connect_db() as connection, connection.cursor() as cursor:
        product = _read_product(cursor, product_id, lock=True)
        values = validate_product(name, price, quantity, min_stock, category, product.unit)
        cursor.execute(
            f"""
            UPDATE products
            SET name = %s, price = %s, quantity = COALESCE(%s, quantity),
                min_stock = %s, category = %s
            WHERE id = %s
            RETURNING {PRODUCT_COLUMNS}
            """,
            (*values, product_id),
        )
        updated = _product_or_error(cursor.fetchone())
        change = updated.quantity - product.quantity
        if change:
            _adjust_cost_layers(cursor, product, change)
            _record_movement(
                cursor, updated, "correction", change,
                note="Quantity changed during product edit."
            )
        return updated


def delete_product(product_id):
    try:
        with connect_db() as connection, connection.cursor() as cursor:
            cursor.execute(
                f"DELETE FROM products WHERE id = %s RETURNING {PRODUCT_COLUMNS}", (product_id,)
            )
            return _product_or_error(cursor.fetchone())
    except (ForeignKeyViolation, RestrictViolation) as error:
        history = {
            "stock_movements_product_id_fkey": "stock history",
            "purchase_order_items_product_id_fkey": "purchase orders",
        }.get(error.diag.constraint_name, "recorded sales")
        raise InventoryError(f"This product has {history} and cannot be deleted.", status=409) from None


def stock_locations():
    with connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("SELECT id, name FROM stock_locations ORDER BY id").fetchall()


def require_location(cursor, location_id):
    if cursor.execute("SELECT id FROM stock_locations WHERE id = %s", (location_id,)).fetchone() is None:
        raise InventoryError("Choose an existing stock location.", status=404)


def location_quantity(cursor, product_id, unit, location_id, *, unbatched_only=False):
    with cursor.connection.cursor() as layers:
        return layers.execute(
            """
            SELECT COALESCE(sum(remaining), 0) FROM inventory_cost_layers
            WHERE product_id = %s AND unit = %s AND location_id = %s AND remaining > 0
              AND (NOT %s OR batch_id IS NULL)
            """,
            (product_id, unit, location_id, unbatched_only),
        ).fetchone()[0]


def _record_movement(cursor, product, kind, change, *, note=None, sale_id=None, return_id=None, batch_id=None,
                     location_id=DEFAULT_LOCATION, transfer_id=None):
    balance = location_quantity(cursor, product.id, product.unit, location_id)
    cursor.execute(
        """
        INSERT INTO stock_movements (
            product_id, kind, quantity_change, unit, note, balance, sale_id, return_id, batch_id,
            location_id, location_balance, transfer_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (product.id, kind, change, product.unit, note, product.quantity, sale_id, return_id, batch_id,
         location_id, balance, transfer_id),
    )


def get_stock_history(product_id, *, include_location=False, location_ids=None):
    balance = 'm.balance' if location_ids is None else 'm.location_balance'
    location_fields = ", l.name, m.location_balance" if include_location else ""
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT m.occurred_at AT TIME ZONE 'Asia/Karachi', m.kind, m.quantity_change, m.unit,
                   CASE WHEN b.id IS NOT NULL THEN concat_ws(' · ',
                       CASE WHEN b.batch_number IS NULL THEN 'batch:' || b.id
                           ELSE 'Batch ' || b.batch_number || ' (batch:' || b.id || ')' END,
                       m.note) ELSE m.note END,
                   {balance} {location_fields}
            FROM stock_movements AS m
            LEFT JOIN stock_batches AS b ON b.id = m.batch_id
            JOIN stock_locations AS l ON l.id = m.location_id
            WHERE m.product_id = %s AND (%s::int[] IS NULL OR m.location_id = ANY(%s))
            ORDER BY m.occurred_at DESC, m.id DESC
            """,
            (product_id, location_ids, location_ids),
        )
        return cursor.fetchall()


def _update_quantity(cursor, product, amount, *, subtract):
    if subtract and amount > product.quantity:
        raise InventoryError(
            f"Only {quantity_label(product.quantity, product.unit)} are available.",
            "amount", 409,
        )
    quantity = product.quantity - amount if subtract else product.quantity + amount
    if quantity > MAX_QUANTITY:
        raise InventoryError("This amount exceeds the maximum stock quantity.", "amount")
    cursor.execute(
        f"UPDATE products SET quantity = %s WHERE id = %s RETURNING {PRODUCT_COLUMNS}",
        (quantity, product.id),
    )
    return _product_or_error(cursor.fetchone())


def _adjust_cost_layers(cursor, product, change, *, sale_id=None, batch_id=None, checkout_id=None,
                        location_id=DEFAULT_LOCATION):
    if change > 0:
        costing.add_layer(cursor, product.id, product.unit, change, batch_id=batch_id, location_id=location_id)
    elif not costing.consume_layers(
        cursor, product.id, product.unit, -change, sale_id=sale_id, batch_id=batch_id,
        checkout_id=checkout_id, location_id=location_id,
    ):
        if costing.reserved_stock(cursor, product.id, product.unit, batch_id, checkout_id, location_id=location_id):
            raise InventoryError("Stock is reserved for a pending checkout.", status=409)
        if batch_id is None and stock_batches(cursor, product_id=product.id, in_stock=True, location_id=location_id):
            raise InventoryError("Insufficient stock without a batch label. Select the batch for this stock.", status=409)
        raise InventoryError("Stock does not match its cost layers. Review this product before removing stock.", status=409)


def require_location_stock(cursor, product, amount, location_id):
    available = location_quantity(cursor, product.id, product.unit, location_id)
    if amount > available:
        raise InventoryError(f"Only {quantity_label(available, product.unit)} are available.", "amount", 409)


def _change_stock(product_id, amount, *, subtract, note, location_id):
    note = (note or "").strip()
    if len(note) > 250 or "\x00" in note:
        raise InventoryError("Enter a valid note of up to 250 characters.", "note")
    with connect_db() as connection, connection.cursor() as cursor:
        product = _read_product(cursor, product_id, lock=True)
        amount = stock_amount(amount, product.unit, positive=True)
        if subtract:
            require_location_stock(cursor, product, amount, location_id)
        kind, change = ("removal", -amount) if subtract else ("restock", amount)
        _adjust_cost_layers(cursor, product, change, location_id=location_id)
        updated = _update_quantity(cursor, product, amount, subtract=subtract)
        _record_movement(cursor, updated, kind, change, note=note or None, location_id=location_id)
        return updated


def add_stock(product_id, amount, *, note=None, location_id=DEFAULT_LOCATION):
    return _change_stock(product_id, amount, subtract=False, note=note, location_id=location_id)


def remove_stock(product_id, amount, *, note=None, location_id=DEFAULT_LOCATION):
    return _change_stock(product_id, amount, subtract=True, note=note, location_id=location_id)


def record_sale(product_id, amount, request_id: UUID | None = None, *, location_id=DEFAULT_LOCATION):
    try:
        with connect_db() as connection, connection.cursor() as cursor:
            product = _read_product(cursor, product_id, lock=True)
            amount = stock_amount(amount, product.unit, positive=True)
            if request_id is not None:
                cursor.execute(
                    "SELECT product_id, quantity, unit_price, location_id FROM sales WHERE request_id = %s",
                    (request_id,),
                )
                previous = cursor.fetchone()
                if previous:
                    if previous[:2] != (product_id, amount) or previous[3] != location_id:
                        raise InventoryError("Open a new sale form to record a different sale.", status=409)
                    return SaleResult(product, amount, previous[2], replayed=True)

            require_location_stock(cursor, product, amount, location_id)
            return _save_sale(cursor, product, amount, request_id=request_id, location_id=location_id)
    except UniqueViolation as error:
        if error.diag.constraint_name != "sales_request_id_key":
            raise
        raise InventoryError("Open a new sale form to record a different sale.", status=409) from None


def _save_sale(cursor, product, amount, *, request_id=None, receipt_id=None, charged_amount=None,
               discount_kind=None, discount_value=None, discount_amount=Decimal(0), batch_id=None,
               tax_rate_id=None, tax_label=None, tax_rate=None, tax_amount=Decimal(0),
               discount_preset_id=None, discount_label=None, checkout_id=None, location_id=DEFAULT_LOCATION):
    sold_price, sold_name = product.price, product.name
    product = _update_quantity(cursor, product, amount, subtract=True)
    cursor.execute(
        """
        INSERT INTO sales (product_id, quantity, unit_price, unit, request_id, receipt_id, receipt_product_name,
                           charged_amount, discount_kind, discount_value, discount_amount, batch_id,
                           tax_rate_id, tax_label, tax_rate, tax_amount, discount_preset_id, discount_label, location_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (product.id, amount, sold_price, product.unit, request_id, receipt_id,
         sold_name if receipt_id is not None else None, charged_amount, discount_kind, discount_value, discount_amount,
         batch_id, tax_rate_id, tax_label, tax_rate, tax_amount, discount_preset_id, discount_label, location_id),
    )
    sale_id = cursor.fetchone()[0]
    _adjust_cost_layers(cursor, product, -amount, sale_id=sale_id, batch_id=batch_id,
                        checkout_id=checkout_id, location_id=location_id)
    _record_movement(cursor, product, "sale", -amount, sale_id=sale_id, batch_id=batch_id, location_id=location_id)
    return SaleResult(product, amount, sold_price)


def quantity_label(quantity, unit):
    number = f"{quantity:,.3f}".rstrip("0").rstrip(".")
    label = "pieces" if unit == "piece" and quantity != 1 else unit
    return f"{number} {label}"


def get_product_categories():
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT name FROM categories ORDER BY name_key")
        return [category for (category,) in cursor.fetchall()]


def add_category(name):
    name = clean_category_name(name, required=True)
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO categories (name) VALUES (%s)
            ON CONFLICT (name_key) DO NOTHING
            RETURNING name
            """,
            (name,),
        )
        inserted = cursor.fetchone()
        if inserted:
            return inserted[0], True
        cursor.execute("SELECT name FROM categories WHERE name_key = lower(%s)", (name,))
        return cursor.fetchone()[0], False


def get_products(location_ids=None):
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT p.id, p.name, p.price, CASE WHEN %s::int[] IS NULL THEN p.quantity ELSE stock.quantity END,
                   p.min_stock, p.category, p.unit
            FROM products AS p LEFT JOIN LATERAL (
                SELECT COALESCE(sum(remaining), 0) AS quantity FROM inventory_cost_layers
                WHERE product_id = p.id AND unit = p.unit AND location_id = ANY(%s)
            ) AS stock ON true ORDER BY p.id
            """, (location_ids, location_ids))
        return cursor.fetchall()


def _page_window(total, page, page_size):
    pages = max(1, (total + page_size - 1) // page_size)
    number = min(max(1, page), pages)
    return number, pages, (number - 1) * page_size


def get_product_page(*, search, category, unit, low, sort, page, page_size=15, location_ids=None):
    source = 'products'
    base_params = []
    if location_ids is not None:
        source = '''(SELECT p.id, p.name, p.price, stock.quantity, p.min_stock, p.category, p.unit
                   FROM products AS p CROSS JOIN LATERAL (
                       SELECT COALESCE(sum(remaining), 0) AS quantity FROM inventory_cost_layers
                       WHERE product_id = p.id AND unit = p.unit AND location_id = ANY(%s)
                   ) AS stock) AS scoped_products'''
        base_params = [location_ids]
    conditions, params = [], []
    if search:
        if search.isascii() and search.isdecimal():
            conditions.append("id::text = %s")
            params.append(search.lstrip("0") or "0")
        else:
            conditions.append("strpos(lower(name), lower(%s)) > 0")
            params.append(search)
    if category:
        conditions.append("lower(trim(category)) = lower(%s)")
        params.append(category)
    if unit:
        conditions.append("COALESCE(unit, 'piece') = %s")
        params.append(unit)
    if low:
        conditions.append("COALESCE(quantity, 0) < COALESCE(min_stock, 0)")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    order = SORTS[sort]

    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute(f"SELECT count(*) FROM {source}{where}", [*base_params, *params])
        total = cursor.fetchone()[0]
        number, pages, offset = _page_window(total, page, page_size)
        cursor.execute(
            f"SELECT {PRODUCT_COLUMNS} FROM {source}{where} ORDER BY {order} LIMIT %s OFFSET %s",
            [*base_params, *params, page_size, offset],
        )
        return Page([Product(*row) for row in cursor.fetchall()], total, number, pages)


def inventory_summary():
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*),
                   count(*) FILTER (WHERE COALESCE(quantity, 0) < COALESCE(min_stock, 0)),
                   COALESCE(sum(price * quantity), 0)
            FROM products
            """
        )
        return cursor.fetchone()


def _read_sale(cursor, sale_id, *, lock=False):
    lock_clause = " FOR UPDATE OF s" if lock else ""
    cursor.execute(
        f"""
        SELECT {SALE_COLUMNS}, 0 AS returned, 0 AS refunded, s.batch_id, COALESCE(b.batch_number, 'batch:' || b.id),
               s.tax_amount, s.tax_label, s.discount_label, 0, receipt.document_number, s.location_id
        FROM sales AS s
        JOIN products AS p ON p.id = s.product_id
        LEFT JOIN stock_batches AS b ON b.id = s.batch_id
        LEFT JOIN pos_receipts AS receipt ON receipt.id = s.receipt_id
        WHERE s.id = %s{lock_clause}
        """,
        (sale_id,),
    )
    row = cursor.fetchone()
    if row is None:
        raise InventoryError("Sale not found.", status=404)
    return SaleEntry(*row)


def get_sale_return_details(sale_id):
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        sale = _read_sale(cursor, sale_id)
        cursor.execute(
            """
            SELECT id, quantity, unit, refund_amount, condition, reason,
                   returned_at AT TIME ZONE 'Asia/Karachi', tax_refund, document_number
            FROM sale_returns WHERE sale_id = %s ORDER BY id DESC
            """,
            (sale_id,),
        )
        returns = [SaleReturn(*row) for row in cursor.fetchall()]
        return replace(
            sale, returned=sum((entry.quantity for entry in returns), Decimal(0)),
            refunded=sum((entry.refund for entry in returns), Decimal(0)),
            refunded_tax=sum((entry.tax_refund for entry in returns), Decimal(0)),
        ), returns


def _validate_sale_return(sale, quantity, condition, reason):
    if sale.review_details:
        raise InventoryError("This sale requires review before a refund can be issued.", status=409)
    quantity = stock_amount(quantity, sale.unit, "quantity", positive=True)
    if condition not in RETURN_CONDITIONS:
        raise InventoryError("Choose Resellable or Damaged.", "condition")
    reason = (reason or "").strip()
    if not reason or len(reason) > 250 or "\x00" in reason:
        raise InventoryError("Enter a return reason of 1 to 250 characters.", "reason")
    return quantity, reason


def _calculate_refund(sale, quantity):
    if quantity > sale.returnable:
        remaining = quantity_label(sale.returnable, sale.unit)
        raise InventoryError(f"Only {remaining} can still be returned.", "quantity", 409)
    returned = sale.returned + quantity
    with localcontext() as precision:
        precision.prec = 50
        # Round each cumulative component so its last refund absorbs any remainder.
        value = (returned * (sale.charged_amount - sale.tax_amount) / sale.quantity if sale.charged_amount is not None
                 else returned * sale.unit_price)
        cumulative_net = value.quantize(PAISA, rounding=ROUND_HALF_EVEN)
        cumulative_tax = (returned * sale.tax_amount / sale.quantity).quantize(PAISA, rounding=ROUND_HALF_EVEN)
    return cumulative_net + cumulative_tax - sale.refunded, cumulative_tax - sale.refunded_tax


def quote_sale_return(sale, quantity, condition, reason):
    quantity, reason = _validate_sale_return(sale, quantity, condition, reason)
    refund, tax_refund = _calculate_refund(sale, quantity)
    return ReturnQuote(quantity, condition, reason, refund, tax_refund)


def record_sale_return(sale_id, quantity, condition, reason, request_id: UUID, *,
                       expected_refund=None, expected_tax_refund=None):
    with connect_db() as connection, connection.cursor() as cursor:
        # The totals query below must see earlier returns committed while waiting for the sale lock.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        return _record_sale_return(cursor, sale_id, quantity, condition, reason, request_id,
                                   expected_refund=expected_refund, expected_tax_refund=expected_tax_refund)


def _record_sale_return(cursor, sale_id, quantity, condition, reason, request_id, *,
                        expected_refund=None, expected_tax_refund=None, integrated=False, refund_shift_id=None):
    sale = _read_sale(cursor, sale_id, lock=True)
    if not integrated and sale.receipt_id and cursor.execute(
        "SELECT 1 FROM payment_checkouts WHERE receipt_id = %s", (sale.receipt_id,),
    ).fetchone():
        raise InventoryError("Use the payment refund flow for this receipt.", status=409)
    quantity, reason = _validate_sale_return(sale, quantity, condition, reason)
    cursor.execute(
        "SELECT sale_id, quantity, condition, reason, refund_amount, tax_refund FROM sale_returns WHERE request_id = %s",
        (request_id,),
    )
    previous = cursor.fetchone()
    conflict = "Open a new return form to record a different return."
    if previous:
        if previous[:4] != (sale_id, quantity, condition, reason):
            raise InventoryError(conflict, status=409)
        return ReturnResult(previous[4], replayed=True, tax_refund=previous[5])

    cursor.execute(
        """
        SELECT COALESCE(sum(quantity), 0), COALESCE(sum(refund_amount), 0), COALESCE(sum(tax_refund), 0)
        FROM sale_returns WHERE sale_id = %s
        """,
        (sale_id,),
    )
    returned, refunded, refunded_tax = cursor.fetchone()
    cumulative_sale = replace(sale, returned=returned, refunded=refunded, refunded_tax=refunded_tax)
    refund, tax_refund = _calculate_refund(cumulative_sale, quantity)
    if ((expected_refund is not None and expected_refund != format(refund, ".2f"))
            or (expected_tax_refund is not None and expected_tax_refund != format(tax_refund, ".2f"))):
        raise InventoryError("The refund amount has changed. Preview it again before confirming.", status=409)

    shift_id = refund_shift_id
    if sale.receipt_id is not None and not integrated:
        shift_id = require_open_shift(cursor, sale.location_id)
    cursor.execute(
        """
        INSERT INTO sale_returns (sale_id, quantity, unit, refund_amount, condition, reason, request_id, shift_id, tax_refund)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (request_id) DO NOTHING RETURNING id, document_number
        """,
        (sale_id, quantity, sale.unit, refund, condition, reason, request_id, shift_id, tax_refund),
    )
    entry = cursor.fetchone()
    if entry is None:
        raise InventoryError(conflict, status=409)
    updated = None
    if condition == "resellable":
        product = _read_product(cursor, sale.product_id, lock=True)
        if product.unit != sale.unit:
            raise InventoryError("The stock unit differs from the original sale unit. Review before restocking.", status=409)
        updated = _update_quantity(cursor, product, quantity, subtract=False)
    costing.allocate_return(cursor, sale, entry[0], quantity, resellable=condition == "resellable")
    if updated is not None:
        _record_movement(
            cursor, updated, "return", quantity, note=f"Return #{entry[1]} for sale #{sale_id}.",
            return_id=entry[0], batch_id=sale.batch_id, location_id=sale.location_id,
        )
    return ReturnResult(refund, tax_refund=tax_refund, return_id=entry[0])


def get_sales_page(page, page_size=15, *, receipt_id=None, location_ids=None):
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute(
            """
            SELECT count(*), COALESCE(sum(quantity * unit_price), 0), count(DISTINCT product_id)
            FROM sales WHERE (%s::bigint IS NULL OR receipt_id = %s)
              AND (%s::int[] IS NULL OR location_id = ANY(%s))
            """,
            (receipt_id, receipt_id, location_ids, location_ids),
        )
        summary = cursor.fetchone()
        total = summary[0]
        number, pages, offset = _page_window(total, page, page_size)
        cursor.execute(
            f"""
            SELECT {SALE_COLUMNS}, COALESCE(r.returned, 0), COALESCE(r.refunded, 0),
                   s.batch_id, COALESCE(b.batch_number, 'batch:' || b.id),
                   s.tax_amount, s.tax_label, s.discount_label, 0, receipt.document_number, s.location_id
            FROM sales AS s
            JOIN products AS p ON p.id = s.product_id
            LEFT JOIN stock_batches AS b ON b.id = s.batch_id
            LEFT JOIN pos_receipts AS receipt ON receipt.id = s.receipt_id
            LEFT JOIN LATERAL (
                SELECT sum(quantity) AS returned, sum(refund_amount) AS refunded
                FROM sale_returns WHERE sale_id = s.id
            ) AS r ON true
            WHERE (%s::bigint IS NULL OR s.receipt_id = %s)
              AND (%s::int[] IS NULL OR s.location_id = ANY(%s))
            ORDER BY s.sold_at DESC, s.id DESC
            LIMIT %s OFFSET %s
            """,
            (receipt_id, receipt_id, location_ids, location_ids, page_size, offset),
        )
        return summary, Page([SaleEntry(*row) for row in cursor.fetchall()], total, number, pages)


def get_sales_report_rows(start, end, location_ids=None):
    with connect_db() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            WITH bounds AS (
                SELECT %s::timestamp AT TIME ZONE 'Asia/Karachi' AS first,
                       (%s::date + 1)::timestamp AT TIME ZONE 'Asia/Karachi' AS after_last
            )
            SELECT (s.sold_at AT TIME ZONE 'Asia/Karachi')::date AS day, p.id, p.name,
                   COALESCE(s.unit, p.unit, 'piece') AS unit, s.quantity, s.unit_price,
                   NULL::numeric AS refund, NULL::text AS condition,
                   COALESCE(cost.quantity, 0), COALESCE(cost.amount, 0), s.discount_amount, s.tax_amount
            FROM sales AS s
            JOIN products AS p ON p.id = s.product_id
            CROSS JOIN bounds
            LEFT JOIN LATERAL (
                SELECT sum(a.quantity) AS quantity, sum(a.quantity * l.unit_cost) AS amount
                FROM sale_cost_allocations AS a
                JOIN inventory_cost_layers AS l ON l.id = a.layer_id
                WHERE a.sale_id = s.id AND l.unit_cost IS NOT NULL
            ) AS cost ON true
            WHERE s.sold_at >= bounds.first AND s.sold_at < bounds.after_last
              AND (%s::int[] IS NULL OR s.location_id = ANY(%s))
            UNION ALL
            SELECT (r.returned_at AT TIME ZONE 'Asia/Karachi')::date, p.id, p.name,
                   r.unit, r.quantity, NULL, r.refund_amount, r.condition,
                   COALESCE(cost.quantity, 0), COALESCE(cost.amount, 0), 0, r.tax_refund
            FROM sale_returns AS r
            JOIN sales AS s ON s.id = r.sale_id
            JOIN products AS p ON p.id = s.product_id
            CROSS JOIN bounds
            LEFT JOIN LATERAL (
                SELECT sum(ra.quantity) AS quantity, sum(ra.quantity * l.unit_cost) AS amount
                FROM return_cost_allocations AS ra
                JOIN sale_cost_allocations AS a ON a.id = ra.sale_allocation_id
                JOIN inventory_cost_layers AS l ON l.id = a.layer_id
                WHERE ra.return_id = r.id AND l.unit_cost IS NOT NULL
            ) AS cost ON r.condition = 'resellable'
            WHERE r.returned_at >= bounds.first AND r.returned_at < bounds.after_last
              AND (%s::int[] IS NULL OR s.location_id = ANY(%s))
            ORDER BY 1, 2
            """,
            (start, end, location_ids, location_ids, location_ids, location_ids),
        )
        return cursor.fetchall()


def add_supplier(
    name: str,
    contact_name: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    lead_time_days: int | None = None,
) -> int:
    name = name.strip()
    if not name:
        raise ValueError("Supplier name is required.")

    with connect_db() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO public.suppliers
                    (name, contact_name, phone, email, lead_time_days)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (name, contact_name, phone, email, lead_time_days),
            )
            supplier_id = cursor.fetchone()[0]

    return supplier_id


def list_suppliers(search : str=""):
    with connect_db() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT id, name, contact_name, phone, email,
                       lead_time_days, is_active
                FROM public.suppliers
                WHERE strpos(LOWER(name),LOWER(%s))>0
                ORDER BY LOWER(name), id
                """,
                (search.strip(),),
            )
            return cursor.fetchall()


def get_supplier(supplier_id: int):
    with connect_db() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT id, name, contact_name, phone, email,
                       lead_time_days, is_active
                FROM public.suppliers
                WHERE id = %s
                """,
                (supplier_id,),
            )
            return cursor.fetchone()

def update_supplier(
    supplier_id: int,
    *,
    name: str,
    contact_name: str | None,
    phone: str | None,
    email: str | None,
    lead_time_days: int | None,
    is_active: bool,
) -> bool:
    name = name.strip()
    if not name:
        raise ValueError("Supplier name is required.")

    with connect_db() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE public.suppliers
                SET name = %s,
                    contact_name = %s,
                    phone = %s,
                    email = %s,
                    lead_time_days = %s,
                    is_active = %s
                WHERE id = %s
                """,
                (
                    name,
                    contact_name,
                    phone,
                    email,
                    lead_time_days,
                    is_active,
                    supplier_id,
                ),
            )
            return cursor.rowcount == 1



def link_product_to_supplier(product_id: int, supplier_id: int) -> bool:
    with connect_db() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO public.product_suppliers (product_id, supplier_id)
                VALUES (%s, %s)
                ON CONFLICT (product_id, supplier_id) DO NOTHING
                """,
                (product_id, supplier_id),
            )
            return cursor.rowcount == 1

def list_supplier_products(supplier_id: int):
    with connect_db() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT p.id, p.name, p.category, p.unit
                FROM public.product_suppliers AS ps
                JOIN public.products AS p ON p.id = ps.product_id
                WHERE ps.supplier_id = %s
                ORDER BY LOWER(p.name), p.id
                """,
                (supplier_id,),
            )
            return cursor.fetchall()


def list_purchase_orders(location_ids=None):
    with connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT o.id, o.document_number, s.name AS supplier_name, o.status, o.expected_delivery_date, l.name AS location
            FROM purchase_orders AS o
            JOIN suppliers AS s ON s.id = o.supplier_id
            JOIN stock_locations AS l ON l.id = o.location_id
            WHERE (%s::int[] IS NULL OR o.location_id = ANY(%s))
            ORDER BY o.id DESC
            """, (location_ids, location_ids),
        )
        return cursor.fetchall()


def _purchase_order_items(cursor, order_id):
    cursor.execute(
        """
        SELECT i.product_id, p.name, i.unit, i.quantity_ordered, i.unit_cost,
               COALESCE(r.received, 0)
        FROM purchase_order_items AS i
        JOIN products AS p ON p.id = i.product_id
        LEFT JOIN (
            SELECT product_id, sum(quantity_received) AS received
            FROM purchase_delivery_items WHERE order_id = %s GROUP BY product_id
        ) AS r USING (product_id)
        WHERE i.order_id = %s
        ORDER BY i.product_id
        """,
        (order_id, order_id),
    )
    return [PurchaseOrderItem(*row) for row in cursor.fetchall()]


def get_purchase_order(order_id):
    with connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute(
            """
            SELECT o.id, o.document_number, o.supplier_id, s.name AS supplier_name, o.status, o.expected_delivery_date,
                   o.location_id
            FROM purchase_orders AS o
            JOIN suppliers AS s ON s.id = o.supplier_id
            WHERE o.id = %s
            """,
            (order_id,),
        )
        order = cursor.fetchone()
        if order is None:
            raise InventoryError("Purchase order not found.", status=404)
        require_assigned_location(order["location_id"])
        with connection.cursor() as item_cursor:
            return order, _purchase_order_items(item_cursor, order_id)


def require_assigned_location(location_id):
    allowed = staff_locations.get()
    if allowed is not None and location_id not in allowed:
        raise InventoryError("This stock location is outside your assignment.", status=403)


def _lock_purchase_order(cursor, order_id):
    cursor.execute("SELECT supplier_id, status, location_id FROM purchase_orders WHERE id = %s FOR UPDATE", (order_id,))
    order = cursor.fetchone()
    if order is None:
        raise InventoryError("Purchase order not found.", status=404)
    require_assigned_location(order[2])
    return order[:2]


def _require_draft(status):
    if status != "draft":
        raise InventoryError("Only draft purchase orders can be edited or confirmed.", status=409)


def _require_active_supplier(cursor, supplier_id):
    cursor.execute("SELECT is_active FROM suppliers WHERE id = %s FOR SHARE", (supplier_id,))
    supplier = cursor.fetchone()
    if not supplier or not supplier[0]:
        raise InventoryError("Choose an active supplier.", "supplier_id")


def _validate_order_products(cursor, order_id, supplier_id):
    cursor.execute("SELECT count(*) FROM purchase_order_items WHERE order_id = %s", (order_id,))
    count = cursor.fetchone()[0]
    cursor.execute(
        """
        SELECT i.product_id FROM purchase_order_items AS i
        JOIN product_suppliers AS ps USING (product_id)
        JOIN products AS p ON p.id = i.product_id AND COALESCE(p.unit, 'piece') = i.unit
        WHERE i.order_id = %s AND ps.supplier_id = %s
        ORDER BY i.product_id
        FOR SHARE OF ps, p
        """,
        (order_id, supplier_id),
    )
    if len(cursor.fetchall()) != count:
        raise InventoryError("Every item must use the product's stock unit and be linked to the selected supplier.")
    return count


def _create_purchase_order(cursor, supplier_id, expected_date, location_id=DEFAULT_LOCATION):
    require_location(cursor, location_id)
    cursor.execute(
        """
        INSERT INTO purchase_orders (supplier_id, expected_delivery_date, location_id)
        VALUES (%s, %s, %s) RETURNING id
        """,
        (supplier_id, expected_date, location_id),
    )
    return cursor.fetchone()[0]


def save_purchase_order(supplier_id: int, expected_date: date | None, *, order_id=None, location_id=None):
    with connect_db() as connection, connection.cursor() as cursor:
        if order_id is not None:
            _, status = _lock_purchase_order(cursor, order_id)
            _require_draft(status)
        _require_active_supplier(cursor, supplier_id)
        if order_id is None:
            return _create_purchase_order(cursor, supplier_id, expected_date, location_id or DEFAULT_LOCATION)
        if location_id is not None:
            require_location(cursor, location_id)
        _validate_order_products(cursor, order_id, supplier_id)
        cursor.execute(
            "UPDATE purchase_orders SET supplier_id = %s, expected_delivery_date = %s, location_id = COALESCE(%s, location_id) WHERE id = %s",
            (supplier_id, expected_date, location_id, order_id),
        )
        return order_id


def _save_purchase_order_item(cursor, order_id, supplier_id, product_id, quantity, unit_cost):
    cursor.execute(
        """
        SELECT COALESCE(p.unit, 'piece') FROM product_suppliers AS ps
        JOIN products AS p ON p.id = ps.product_id
        WHERE ps.supplier_id = %s AND ps.product_id = %s
        FOR SHARE OF ps, p
        """,
        (supplier_id, product_id),
    )
    row = cursor.fetchone()
    if row is None:
        raise InventoryError("Choose a product linked to this supplier.", "product_id")
    unit = row[0]
    quantity = stock_amount(quantity, unit, "quantity", positive=True)
    unit_cost = decimal_value(
        unit_cost, "Purchase cost", "unit_cost", MAX_PRICE, Decimal("0.01"),
        "Purchase cost allows up to two decimal places.",
    )
    cursor.execute(
        """
        INSERT INTO purchase_order_items (order_id, product_id, unit, quantity_ordered, unit_cost)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (order_id, product_id) DO UPDATE SET
            unit = EXCLUDED.unit, quantity_ordered = EXCLUDED.quantity_ordered, unit_cost = EXCLUDED.unit_cost
        """,
        (order_id, product_id, unit, quantity, unit_cost),
    )


def save_purchase_order_item(order_id, product_id, quantity, unit_cost):
    with connect_db() as connection, connection.cursor() as cursor:
        supplier_id, status = _lock_purchase_order(cursor, order_id)
        _require_draft(status)
        _require_active_supplier(cursor, supplier_id)
        _save_purchase_order_item(cursor, order_id, supplier_id, product_id, quantity, unit_cost)


def create_purchase_order_with_item(supplier_id, product_id, quantity, unit_cost, location_id=DEFAULT_LOCATION):
    with connect_db() as connection, connection.cursor() as cursor:
        _require_active_supplier(cursor, supplier_id)
        order_id = _create_purchase_order(cursor, supplier_id, None, location_id)
        _save_purchase_order_item(cursor, order_id, supplier_id, product_id, quantity, unit_cost)
        return order_id


def remove_purchase_order_item(order_id, product_id):
    with connect_db() as connection, connection.cursor() as cursor:
        _, status = _lock_purchase_order(cursor, order_id)
        _require_draft(status)
        cursor.execute(
            "DELETE FROM purchase_order_items WHERE order_id = %s AND product_id = %s",
            (order_id, product_id),
        )


def confirm_purchase_order(order_id):
    with connect_db() as connection, connection.cursor() as cursor:
        supplier_id, status = _lock_purchase_order(cursor, order_id)
        _require_draft(status)
        _require_active_supplier(cursor, supplier_id)
        if not _validate_order_products(cursor, order_id, supplier_id):
            raise InventoryError("Add at least one item before confirming the order.")
        cursor.execute("UPDATE purchase_orders SET status = 'ordered' WHERE id = %s", (order_id,))


def cancel_purchase_order(order_id):
    with connect_db() as connection, connection.cursor() as cursor:
        _, status = _lock_purchase_order(cursor, order_id)
        cursor.execute("SELECT 1 FROM purchase_deliveries WHERE order_id = %s LIMIT 1", (order_id,))
        if status not in {"draft", "ordered"} or cursor.fetchone() is not None:
            raise InventoryError("Only drafts and orders without deliveries can be cancelled.", status=409)
        cursor.execute("UPDATE purchase_orders SET status = 'cancelled' WHERE id = %s", (order_id,))


def _read_delivery_items(items, quantities, details):
    delivery_items = {}
    for product_id in quantities.keys() | details.keys():
        item = items.get(product_id)
        if item is None:
            raise InventoryError("Enter quantities for items on this purchase order.")
        raw_quantity = quantities.get(product_id, "")
        amount = stock_amount(raw_quantity, item.unit, "quantity") if str(raw_quantity).strip() else 0
        number, raw_expiry = (value.strip() for value in details.get(product_id, ("", "")))
        if len(number) > 80 or "\x00" in number:
            raise InventoryError(f"Enter a valid batch number of up to 80 characters for {item.name}.")
        try:
            expiry = date.fromisoformat(raw_expiry) if raw_expiry else None
            if expiry and expiry.isoformat() != raw_expiry:
                raise ValueError
        except ValueError:
            raise InventoryError(f"Enter a valid expiry date (YYYY-MM-DD) for {item.name}.", "expiry") from None
        if amount:
            delivery_items[product_id] = (amount, number or None, expiry)
        elif number or expiry:
            raise InventoryError(f"Enter a received quantity for the batch of {item.name}.")
    if not delivery_items:
        raise InventoryError("Enter a quantity greater than zero for at least one item.")
    return delivery_items


def receive_purchase_order(order_id, quantities, request_id: UUID, *, batch_details=None, location_id=None):
    conflict = "Open a new delivery form to record a different delivery."
    with connect_db() as connection, connection.cursor() as cursor:
        # Read the receipt totals in a new snapshot after acquiring the order lock.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        _, status = _lock_purchase_order(cursor, order_id)
        number, planned_location = cursor.execute(
            "SELECT document_number, location_id FROM purchase_orders WHERE id = %s", (order_id,),
        ).fetchone()
        location_id = location_id if location_id is not None else planned_location
        require_location(cursor, location_id)
        items = {item.product_id: item for item in _purchase_order_items(cursor, order_id)}
        cursor.execute("SELECT id, order_id, location_id FROM purchase_deliveries WHERE request_id = %s", (request_id,))
        previous = cursor.fetchone()
        try:
            delivery_items = _read_delivery_items(items, quantities, batch_details or {})
        except InventoryError as error:
            if previous:
                raise InventoryError(conflict, error.field, status=409) from None
            raise
        if previous:
            delivery_id, previous_order, previous_location = previous
            if previous_order == order_id and previous_location == location_id:
                cursor.execute(
                    """
                    SELECT item.product_id, item.quantity_received, b.batch_number, b.expires_on
                    FROM purchase_delivery_items AS item
                    LEFT JOIN stock_batches AS b ON b.id = item.batch_id
                    WHERE item.order_id = %s AND item.delivery_id = %s
                    """,
                    (order_id, delivery_id),
                )
                if {product_id: tuple(details) for product_id, *details in cursor.fetchall()} == delivery_items:
                    return True
            raise InventoryError(conflict, status=409)

        if status not in {"ordered", "partially_received"}:
            raise InventoryError("This purchase order cannot receive deliveries.", status=409)

        for product_id, (amount, _, _) in delivery_items.items():
            item = items[product_id]
            if amount > item.outstanding:
                outstanding = quantity_label(item.outstanding, item.unit)
                raise InventoryError(f"Only {outstanding} are outstanding for {item.name}.", status=409)

        cursor.execute(
            """
            INSERT INTO purchase_deliveries (order_id, request_id, location_id)
            VALUES (%s, %s, %s) ON CONFLICT (request_id) DO NOTHING RETURNING id
            """,
            (order_id, request_id, location_id),
        )
        delivery = cursor.fetchone()
        if delivery is None:
            raise InventoryError(conflict, status=409)
        delivery_id = delivery[0]
        for product_id, (amount, batch_number, expiry) in sorted(delivery_items.items()):
            item = items[product_id]
            product = _read_product(cursor, product_id, lock=True)
            if product.unit != item.unit:
                raise InventoryError(f"The stock unit for {item.name} has changed.", status=409)
            updated = _update_quantity(cursor, product, amount, subtract=False)
            batch_id = None
            if batch_number is not None or expiry is not None:
                cursor.execute(
                    "INSERT INTO stock_batches (product_id, batch_number, expires_on) VALUES (%s, %s, %s) RETURNING id",
                    (product_id, batch_number, expiry),
                )
                batch_id = cursor.fetchone()[0]
            cursor.execute(
                """
                INSERT INTO purchase_delivery_items (order_id, delivery_id, product_id, unit, quantity_received, batch_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (order_id, delivery_id, product_id, item.unit, amount, batch_id),
            )
            costing.add_layer(
                cursor, product_id, item.unit, amount, unit_cost=item.unit_cost,
                order_id=order_id, delivery_id=delivery_id, batch_id=batch_id, location_id=location_id,
            )
            _record_movement(
                cursor, updated, "restock", amount, note=f"Purchase order #{number}, delivery #{delivery_id}.",
                batch_id=batch_id, location_id=location_id,
            )

        complete = all(delivery_items.get(item.product_id, (0,))[0] == item.outstanding for item in items.values())
        cursor.execute(
            "UPDATE purchase_orders SET status = %s WHERE id = %s",
            ("received" if complete else "partially_received", order_id),
        )
        return False

def get_or_create_product_qr(product_id: int) -> str:
    with connect_db() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM public.products WHERE id = %s FOR UPDATE",
                (product_id,),
            )
            if cursor.fetchone() is None:
                raise InventoryError("Product not found.")

            cursor.execute(
                """
                SELECT barcode
                FROM public.product_barcodes
                WHERE product_id = %s AND LEFT(barcode, 3) = 'QR-'
                """,
                (product_id,),
            )
            existing = cursor.fetchone()
            if existing is not None:
                return existing[0]

            code = f"QR-{uuid4().hex}"
            cursor.execute(
                """
                INSERT INTO public.product_barcodes (barcode, product_id)
                VALUES (%s, %s)
                """,
                (code, product_id),
            )
            return code

def find_product_by_code(code: str, mode="code"):
    with connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return _find_product_by_code(cursor, code, mode)


def _find_product_by_code(cursor, code, mode):
    code = code.strip()
    explicit_id = mode == "id" or code.startswith(PRODUCT_QR_PREFIX)
    code = code.removeprefix(PRODUCT_QR_PREFIX)
    product_id = int(code) if re.fullmatch(r"[1-9][0-9]{0,9}", code) else None
    if product_id is not None and product_id > 2_147_483_647:
        product_id = None
    if (explicit_id and product_id is None) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]{0,63}", code):
        return None

    cursor.execute(
        """
        SELECT p.id, p.name, p.price, COALESCE(p.quantity, 0) AS quantity, p.unit
        FROM public.products AS p
        WHERE p.id = COALESCE(
            (SELECT product_id FROM public.product_barcodes WHERE barcode = %s), %s
        )
        """,
        (None if explicit_id else code, product_id),
    )
    return cursor.fetchone()


def pakistan_today():
    return datetime.now(PAKISTAN_TIME).date()


def stock_batches(cursor, *, product_id=None, batch_id=None, in_stock=False, expiry_range=None, location_id=None, location_ids=None):
    conditions, params = [], [location_id, location_id, location_ids, location_ids]
    for column, value in (("b.product_id", product_id), ("b.id", batch_id)):
        if value is not None:
            conditions.append(f"{column} = %s")
            params.append(value)
    if in_stock:
        conditions.append("stock.remaining > 0")
    if expiry_range is not None:
        conditions.append("b.expires_on BETWEEN %s AND %s")
        params.extend(expiry_range)
    where = " AND ".join(conditions) or "true"
    with cursor.connection.cursor(row_factory=dict_row) as batches:
        return batches.execute(
            f"""
            SELECT b.id, b.product_id, b.batch_number, b.expires_on, p.name, p.unit, stock.remaining
            FROM stock_batches AS b
            JOIN products AS p ON p.id = b.product_id
            CROSS JOIN LATERAL (
                SELECT COALESCE(sum(l.remaining), 0) AS remaining
                FROM inventory_cost_layers AS l
                WHERE l.batch_id = b.id AND l.unit = p.unit AND l.remaining > 0
                  AND (%s::integer IS NULL OR l.location_id = %s)
                  AND (%s::int[] IS NULL OR l.location_id = ANY(%s))
            ) AS stock
            WHERE {where}
            ORDER BY b.expires_on NULLS LAST, b.id
            """,
            params,
        ).fetchall()


def batch_details(batch, today):
    expiry = batch["expires_on"]
    code = batch_qr_payload(batch["id"])
    label = batch["batch_number"] or code
    alert = ""
    if expiry is None:
        expiry_text = "Unknown expiry"
    elif expiry < today:
        expiry_text = f"{expiry.isoformat()} (Expired)"
        alert = f"Batch {label} expired on {expiry.isoformat()}."
    elif expiry == today:
        expiry_text = f"{expiry.isoformat()} (Expires today)"
    else:
        expiry_text = expiry.isoformat()
    return {**batch, "code": code, "label": label, "alert": alert, "expiry_text": expiry_text,
            "remaining_label": quantity_label(batch["remaining"], batch["unit"])}


def get_stock_batch(batch_id, *, location_id=None, location_ids=None):
    if 0 < batch_id <= MAX_BATCH_ID:
        with connect_db() as connection, connection.cursor() as cursor:
            batches = stock_batches(cursor, batch_id=batch_id, location_id=location_id, location_ids=location_ids)
            if location_ids is not None and not cursor.execute(
                'SELECT 1 FROM inventory_cost_layers WHERE batch_id = %s AND location_id = ANY(%s)',
                (batch_id, location_ids),
            ).fetchone():
                batches = []
            if batches:
                return batch_details(batches[0], pakistan_today())
    raise InventoryError("Batch not found.", status=404)


def expiring_stock(window, product_id=None, location_ids=None):
    today = pakistan_today()
    expiry_range = None
    if window == "expired":
        expiry_range = date.min, today - timedelta(days=1)
    elif window != "all":
        expiry_range = today, today + timedelta(days=int(window))
    with connect_db() as connection, connection.cursor() as cursor:
        return [batch_details(batch, today) for batch in stock_batches(
            cursor, product_id=product_id, in_stock=True, expiry_range=expiry_range, location_ids=location_ids,
        )]


def unbatched_quantity(cursor, product_id, unit, location_id=DEFAULT_LOCATION):
    return location_quantity(cursor, product_id, unit, location_id, unbatched_only=True)


def checkout_lookup(code, mode, location_id=DEFAULT_LOCATION):
    code = code.strip()
    batch_id = None
    if code.startswith(BATCH_QR_PREFIX):
        raw_id = code.removeprefix(BATCH_QR_PREFIX)
        if not re.fullmatch(r"[1-9][0-9]{0,18}", raw_id) or int(raw_id) > MAX_BATCH_ID:
            return None
        batch_id = int(raw_id)

    with connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        require_location(cursor, location_id)
        today = pakistan_today()
        if batch_id is not None:
            if not cursor.execute(
                "SELECT 1 FROM inventory_cost_layers WHERE batch_id = %s AND location_id = %s",
                (batch_id, location_id),
            ).fetchone():
                return None
            batches = stock_batches(cursor, batch_id=batch_id, location_id=location_id)
            if not batches:
                return None
            product = _find_product_by_code(cursor, str(batches[0]["product_id"]), "id")
            product["quantity"] = location_quantity(cursor, product["id"], product["unit"], location_id)
            batch = batch_details(batches[0], today)
            return {**product, "batch": batch, "batches": [], "unbatched_remaining": "0"}

        product = _find_product_by_code(cursor, code, mode)
        if product is None:
            return None
        batches = stock_batches(cursor, product_id=product["id"], in_stock=True, location_id=location_id)
        unbatched = unbatched_quantity(cursor, product["id"], product["unit"], location_id)
        product["quantity"] = unbatched + sum(batch["remaining"] for batch in batches)
        return {**product, "batch": None, "batches": [batch_details(batch, today) for batch in batches],
                "unbatched_remaining": str(unbatched),
                "unbatched_label": quantity_label(unbatched, product["unit"])}


def write_off_batch(batch_id, quantity, reason, *, location_id=DEFAULT_LOCATION):
    if not 0 < batch_id <= MAX_BATCH_ID:
        raise InventoryError("Batch not found.", status=404)
    reason = (reason or "").strip()
    if not reason or len(reason) > 250 or "\x00" in reason:
        raise InventoryError("Enter a reason of up to 250 characters.")
    with connect_db() as connection, connection.cursor() as cursor:
        require_location(cursor, location_id)
        cursor.execute("SELECT product_id FROM stock_batches WHERE id = %s", (batch_id,))
        row = cursor.fetchone()
        if row is None:
            raise InventoryError("Batch not found.", status=404)
        product = _read_product(cursor, row[0], lock=True)
        amount = stock_amount(quantity, product.unit, positive=True)
        batch = stock_batches(cursor, batch_id=batch_id, location_id=location_id)[0]
        if amount > batch["remaining"]:
            available = quantity_label(batch["remaining"], product.unit)
            raise InventoryError(f"Only {available} remain in this batch.", status=409)
        updated = _update_quantity(cursor, product, amount, subtract=True)
        _adjust_cost_layers(cursor, product, -amount, batch_id=batch_id, location_id=location_id)
        _record_movement(cursor, updated, "waste", -amount, note=reason, batch_id=batch_id, location_id=location_id)
