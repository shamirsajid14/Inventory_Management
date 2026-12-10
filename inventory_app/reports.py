from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from inventory_app.inventory.models import PAISA, UNIT_STEPS, get_sales_report_rows


def report_dates(start, end):
    today = datetime.now(ZoneInfo("Asia/Karachi")).date()
    try:
        first = date.fromisoformat(start) if start else today.replace(day=1)
        last = date.fromisoformat(end) if end else today
    except ValueError:
        raise ValueError("Enter valid start and end dates.") from None
    if first > last:
        raise ValueError("The end date must be on or after the start date.")
    return first, last


@dataclass
class Totals:
    sales: int = 0
    revenue: Decimal = Decimal(0)
    discounts: Decimal = Decimal(0)
    refunds: Decimal = Decimal(0)
    tax_collected: Decimal = Decimal(0)
    tax_refunded: Decimal = Decimal(0)
    known_cogs: Decimal = Decimal(0)
    missing: int = 0
    unknown_sales: int = 0
    unknown_returns: int = 0
    quantities: dict = field(default_factory=lambda: dict.fromkeys(UNIT_STEPS, Decimal(0)))
    unknown_sold: dict = field(default_factory=lambda: dict.fromkeys(UNIT_STEPS, Decimal(0)))
    unknown_restocked: dict = field(default_factory=lambda: dict.fromkeys(UNIT_STEPS, Decimal(0)))
    covered_events: int = 0
    covered_revenue: Decimal = Decimal(0)
    covered_cogs: Decimal = Decimal(0)

    @property
    def net_sales(self):
        return self.revenue - self.discounts - (self.refunds - self.tax_refunded)

    @property
    def net_tax(self):
        return self.tax_collected - self.tax_refunded

    @property
    def profit_status(self):
        if self.missing or self.unknown_sales or self.unknown_returns:
            return "Partial" if self.covered_events else "Unavailable"
        return "Complete"

    @property
    def gross_profit(self):
        if self.profit_status == "Unavailable":
            return None
        return self.covered_revenue.quantize(PAISA) - self.covered_cogs.quantize(PAISA)

    def add(self, unit, quantity, price, refund, condition, costed, cost, discount, tax):
        if refund is None:
            self.sales += 1
            self.quantities[unit] += quantity
            self.known_cogs += cost
            self.tax_collected += tax
            if costed < quantity:
                self.unknown_sales += 1
                self.unknown_sold[unit] += quantity - costed
            if price is None or not price.is_finite():
                self.missing += 1
                return
            revenue = (quantity * price).quantize(PAISA)
            self.revenue += revenue
            self.discounts += discount
            if costed:
                self.covered_events += 1
                self.covered_revenue += (revenue - discount) * costed / quantity
                self.covered_cogs += cost
            return

        self.refunds += refund
        self.tax_refunded += tax
        refund_before_tax = refund - tax
        if condition == "damaged":
            self.covered_events += 1
            self.covered_revenue -= refund_before_tax
            return
        self.known_cogs -= cost
        if costed < quantity:
            self.unknown_returns += 1
            self.unknown_restocked[unit] += quantity - costed
        if costed:
            self.covered_events += 1
            self.covered_revenue -= refund_before_tax * costed / quantity
            self.covered_cogs -= cost


def build_report(start, end, location_ids=None):
    daily, products, total = {}, {}, Totals()
    for day, product_id, name, *event in get_sales_report_rows(start, end, location_ids):
        if day not in daily:
            daily[day] = Totals()
        key = (product_id, name)
        if key not in products:
            products[key] = Totals()
        daily[day].add(*event)
        products[key].add(*event)
        total.add(*event)
    by_product = sorted(products.items(), key=lambda item: (item[0][1].casefold(), item[0][0]))
    top = sorted(
        ((key, sums.revenue) for key, sums in by_product if sums.sales > sums.missing),
        key=lambda item: (-item[1], item[0][1], item[0][0]),
    )[:10]
    return daily, by_product, top, total
