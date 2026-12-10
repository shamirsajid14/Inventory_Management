from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from inventory_app.inventory import models


HISTORY_DAYS = 28
MIN_ELIGIBLE_DAYS = 14
MIN_SALES_DAYS = 3
PAKISTAN_TIME = ZoneInfo("Asia/Karachi")
ZERO = Decimal(0)


@dataclass(frozen=True)
class Demand:
    eligible_days: int
    sales_days: int
    total_sold: Decimal

    @property
    def usable(self):
        return self.eligible_days >= MIN_ELIGIBLE_DAYS and self.sales_days >= MIN_SALES_DAYS

    @property
    def daily_average(self):
        return self.total_sold / self.eligible_days if self.usable else None


@dataclass(frozen=True)
class Supplier:
    id: int
    name: str
    lead_time_days: int | None


@dataclass(frozen=True)
class Incoming:
    product_id: int
    order_id: int
    supplier: str
    expected_date: date | None
    unit: str
    outstanding: Decimal
    document_number: int | None = None


@dataclass(frozen=True)
class Suggestion:
    supplier: Supplier | None
    incoming: Decimal | None
    expected_demand: Decimal | None
    quantity: Decimal | None
    reason: str
    manual: bool = False

    @property
    def candidate(self):
        return self.manual or (self.quantity is not None and self.quantity > 0)


@dataclass(frozen=True)
class ReorderProduct:
    product: models.Product
    demand: Demand
    suggestions: list[Suggestion]

    @property
    def default(self):
        return next(
            (suggestion for suggestion in self.suggestions if suggestion.candidate),
            self.suggestions[0],
        )


def calculate_demand(start, opening, movements, sales):
    balance = opening
    eligible_days = sales_days = 0
    total_sold = ZERO
    for offset in range(HISTORY_DAYS):
        day = start + timedelta(days=offset)
        day_moves = movements.get(day, ())
        first_in_day = 0
        for occurred_at, _, after in day_moves:
            if occurred_at.time() != time.min:
                break
            balance = after
            first_in_day += 1

        eligible = balance is not None and balance > 0
        for _, change, after in day_moves[first_in_day:]:
            eligible = eligible and after > 0 and after - change == balance
            balance = after

        sold, last_untracked_sale = sales.get(day, (ZERO, None))
        if last_untracked_sale is not None:
            eligible = False
            if not day_moves or last_untracked_sale >= day_moves[-1][0]:
                balance = None
        if eligible:
            eligible_days += 1
            sales_days += int(sold > 0)
            total_sold += sold
    return Demand(eligible_days, sales_days, total_sold)


def calculate_suggestion(product, demand, supplier, incoming, today):
    lead = supplier.lead_time_days if supplier else None
    qualifying = None if lead is None else sum(
        (order.outstanding for order in incoming
         if order.expected_date is not None and 0 <= (order.expected_date - today).days <= lead),
        ZERO,
    )
    reasons = []
    if supplier is None:
        reasons.append("No active linked supplier")
    elif lead is None:
        reasons.append("The selected supplier has no lead time")
    if not demand.usable:
        reasons.append("Insufficient reliable sales history")
    if reasons:
        manual = product.quantity <= product.min_stock
        if manual:
            reasons.insert(0, "Stock is at or below minimum")
        return Suggestion(supplier, qualifying, None, None, ". ".join(reasons) + ".", manual)

    # Keep the average's denominator until the final step so repeating
    # decimals cannot round an exact multiple up by an extra increment.
    lead_sales = demand.total_sold * lead
    days = demand.eligible_days
    expected = lead_sales / days
    numerator = lead_sales + (product.min_stock - product.quantity - qualifying) * days
    step = models.UNIT_STEPS[product.unit]
    increments, remainder = divmod(max(ZERO, numerator), days * step)
    quantity = (increments + int(remainder > 0)) * step
    reason = (
        "Lead-time demand and safety stock exceed on-hand stock plus qualifying incoming stock."
        if quantity else "On-hand stock and qualifying incoming stock cover lead-time demand and safety stock."
    )
    return Suggestion(supplier, qualifying, expected, quantity, reason)


def _demand_inputs(cursor, product_ids, start, today, location_id):
    first = datetime.combine(start, time.min, PAKISTAN_TIME)
    end = datetime.combine(today, time.min, PAKISTAN_TIME)
    cursor.execute(
        """
        SELECT p.id, opening.balance
        FROM products AS p
        CROSS JOIN LATERAL (
            SELECT location_balance AS balance, occurred_at FROM stock_movements
            WHERE product_id = p.id AND location_id = %s AND occurred_at < %s
            ORDER BY occurred_at DESC, id DESC LIMIT 1
        ) AS opening
        WHERE p.id = ANY(%s) AND NOT EXISTS (
            SELECT 1 FROM sales AS s
            LEFT JOIN stock_movements AS m ON m.sale_id = s.id
            WHERE s.product_id = p.id AND s.location_id = %s AND s.sold_at >= opening.occurred_at
              AND s.sold_at < %s AND m.id IS NULL
        )
        """,
        (location_id, first, product_ids, location_id, first),
    )
    openings = dict(cursor.fetchall())
    cursor.execute(
        """
        SELECT product_id, occurred_at AT TIME ZONE 'Asia/Karachi', quantity_change, location_balance
        FROM stock_movements
        WHERE product_id = ANY(%s) AND location_id = %s AND occurred_at >= %s AND occurred_at < %s
        ORDER BY product_id, occurred_at, id
        """,
        (product_ids, location_id, first, end),
    )
    movements = defaultdict(lambda: defaultdict(list))
    for product_id, occurred_at, change, balance in cursor:
        movements[product_id][occurred_at.date()].append((occurred_at, change, balance))

    cursor.execute(
        """
        SELECT (s.sold_at AT TIME ZONE 'Asia/Karachi')::date AS day, s.product_id, sum(s.quantity),
               max(s.sold_at AT TIME ZONE 'Asia/Karachi') FILTER (WHERE m.id IS NULL)
        FROM sales AS s
        LEFT JOIN stock_movements AS m ON m.sale_id = s.id
        WHERE s.product_id = ANY(%s) AND s.location_id = %s AND s.sold_at >= %s AND s.sold_at < %s
        GROUP BY day, s.product_id
        """,
        (product_ids, location_id, first, end),
    )
    sales = defaultdict(dict)
    for day, product_id, quantity, last_untracked in cursor:
        sales[product_id][day] = quantity, last_untracked
    return openings, movements, sales


def load_reorder_suggestions(today, product_id=None, location_id=models.DEFAULT_LOCATION):
    start = today - timedelta(days=HISTORY_DAYS)
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute(
            """
            SELECT p.id, p.name, p.price, COALESCE(stock.quantity, 0), p.min_stock, p.category, p.unit
            FROM products AS p LEFT JOIN LATERAL (
                SELECT sum(remaining) AS quantity FROM inventory_cost_layers
                WHERE product_id = p.id AND unit = p.unit AND location_id = %s
            ) AS stock ON true
            WHERE p.id = COALESCE(%s, p.id) ORDER BY lower(p.name), p.id
            """,
            (location_id, product_id),
        )
        products = [models.Product(*row) for row in cursor.fetchall()]
        if not products:
            return [], []
        product_ids = [product.id for product in products]
        openings, movements, sales = _demand_inputs(cursor, product_ids, start, today, location_id)
        cursor.execute(
            """
            SELECT ps.product_id, s.id, s.name, s.lead_time_days FROM product_suppliers AS ps
            JOIN suppliers AS s ON s.id = ps.supplier_id
            WHERE ps.product_id = ANY(%s) AND s.is_active
            ORDER BY lower(s.name), s.id
            """,
            (product_ids,),
        )
        suppliers = defaultdict(list)
        for product, supplier_id, name, lead in cursor:
            suppliers[product].append(Supplier(supplier_id, name, lead))
        cursor.execute(
            """
            SELECT i.product_id, o.id, s.name, o.expected_delivery_date, i.unit,
                   i.quantity_ordered - COALESCE(r.received, 0) AS outstanding, o.document_number
            FROM purchase_order_items AS i
            JOIN purchase_orders AS o ON o.id = i.order_id
            JOIN suppliers AS s ON s.id = o.supplier_id
            LEFT JOIN LATERAL (
                SELECT sum(quantity_received) AS received FROM purchase_delivery_items
                WHERE order_id = i.order_id AND product_id = i.product_id
            ) AS r ON true
            WHERE o.status IN ('ordered', 'partially_received') AND i.product_id = ANY(%s) AND o.location_id = %s
              AND i.quantity_ordered > COALESCE(r.received, 0)
            ORDER BY o.expected_delivery_date, o.id, i.product_id
            """,
            (product_ids, location_id),
        )
        incoming = [Incoming(*row) for row in cursor.fetchall()]

    by_product = defaultdict(list)
    for order in incoming:
        by_product[order.product_id].append(order)

    results = []
    for product in products:
        demand = calculate_demand(start, openings.get(product.id), movements[product.id], sales[product.id])
        matching_unit = [order for order in by_product[product.id] if order.unit == product.unit]
        suggestions = [
            calculate_suggestion(product, demand, supplier, matching_unit, today)
            for supplier in suppliers[product.id] or [None]
        ]
        results.append(ReorderProduct(product, demand, suggestions))
    return results, incoming
