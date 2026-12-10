from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from inventory_app import web as admin_app
from inventory_app.inventory import models
from inventory_app.inventory import reorder


TODAY = date(2026, 12, 4)
FIRST_DAY = TODAY - timedelta(days=reorder.HISTORY_DAYS)
REORDER_URL = "/admin/reorder-suggestions"


def local_time(day, hour=12, minute=0):
    return datetime.combine(day, time(hour, minute), reorder.PAKISTAN_TIME)


@pytest.fixture
def freeze_today(monkeypatch):
    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return local_time(TODAY)

    monkeypatch.setattr(admin_app, "datetime", TestClock)


def backdate_movement(connect, product_id, occurred_at):
    with connect() as connection:
        connection.execute(
            """
            UPDATE stock_movements SET occurred_at = %s
            WHERE id = (SELECT max(id) FROM stock_movements WHERE product_id = %s)
            """,
            (occurred_at, product_id),
        )
        connection.execute(
            """
            UPDATE sales SET sold_at = %s WHERE id = (
                SELECT sale_id FROM stock_movements WHERE product_id = %s ORDER BY id DESC LIMIT 1
            )
            """,
            (occurred_at, product_id),
        )


def purchase_order(supplier, product_id, quantity, due, *, confirm=True):
    order = models.save_purchase_order(supplier, due)
    models.save_purchase_order_item(order, product_id, quantity, "100")
    if confirm:
        models.confirm_purchase_order(order)
    return order


def test_eligible_days_include_known_zero_sales_and_exclude_stockouts_and_today(test_database):
    rice = models.add_product("Rice", "100", "0", "2", "", "kg")
    models.add_stock(rice.id, "5")
    backdate_movement(test_database, rice.id, local_time(FIRST_DAY - timedelta(days=1), 23, 59))
    for day, hour, minute in ((0, 0, 1), (1, 12, 0), (2, 12, 0)):
        models.record_sale(rice.id, "1")
        backdate_movement(test_database, rice.id, local_time(FIRST_DAY + timedelta(days=day), hour, minute))

    models.record_sale(rice.id, "2")
    backdate_movement(test_database, rice.id, local_time(FIRST_DAY + timedelta(days=7), 8))
    models.add_stock(rice.id, "5")
    backdate_movement(test_database, rice.id, local_time(FIRST_DAY + timedelta(days=7), 10))
    models.record_sale(rice.id, "1")
    backdate_movement(test_database, rice.id, local_time(TODAY - timedelta(days=1), 23, 59))
    models.record_sale(rice.id, "2")
    backdate_movement(test_database, rice.id, local_time(TODAY, 0, 0))

    (row,), _ = reorder.load_reorder_suggestions(TODAY, rice.id)
    assert row.demand == reorder.Demand(27, 4, Decimal(4))
    assert row.demand.daily_average == Decimal(4) / 27


def test_unknown_opening_and_untracked_sales_require_manual_review(test_database):
    supplier = models.add_supplier("Wholesaler", lead_time_days=5)
    jars = models.add_product("Jars", "100", "6", "20", "", "piece")
    models.link_product_to_supplier(jars.id, supplier)
    (row,), _ = reorder.load_reorder_suggestions(TODAY, jars.id)
    assert row.demand.eligible_days == 0

    models.add_stock(jars.id, "2")
    backdate_movement(test_database, jars.id, local_time(FIRST_DAY))
    models.record_sale(jars.id, "1")
    backdate_movement(test_database, jars.id, local_time(FIRST_DAY + timedelta(days=1)))
    models.record_sale(jars.id, "1")
    backdate_movement(test_database, jars.id, local_time(FIRST_DAY + timedelta(days=2)))
    (row,), _ = reorder.load_reorder_suggestions(TODAY, jars.id)
    assert row.demand == reorder.Demand(27, 2, Decimal(2))
    assert row.demand.daily_average is None
    assert row.default.manual and "Insufficient reliable sales history" in row.default.reason

    with test_database() as connection:
        connection.execute(
            "INSERT INTO sales (product_id, quantity, unit_price, sold_at) VALUES (%s, 1, 100, %s)",
            (jars.id, local_time(FIRST_DAY + timedelta(days=16))),
        )
    (row,), _ = reorder.load_reorder_suggestions(TODAY, jars.id)
    assert row.demand == reorder.Demand(15, 2, Decimal(2))


def test_reorder_example_partial_receipts_and_lead_time_windows(test_database, freeze_today):
    supplier = models.add_supplier("Five-day wholesaler", lead_time_days=5)
    same_day = models.add_supplier("Same-day wholesaler", lead_time_days=0)
    eggs = models.add_product("Eggs", "100", "0", "3", "", "dozen")
    for linked in (supplier, same_day):
        models.link_product_to_supplier(eggs.id, linked)
    models.add_stock(eggs.id, "58")
    backdate_movement(test_database, eggs.id, local_time(FIRST_DAY - timedelta(days=1)))
    for offset in range(reorder.HISTORY_DAYS):
        models.record_sale(eggs.id, "2")
        backdate_movement(test_database, eggs.id, local_time(FIRST_DAY + timedelta(days=offset)))

    partial = purchase_order(same_day, eggs.id, "4", TODAY + timedelta(days=5))
    models.receive_purchase_order(partial, {eggs.id: "2"}, uuid4())
    later = purchase_order(supplier, eggs.id, "4", TODAY + timedelta(days=6))
    overdue = purchase_order(supplier, eggs.id, "3", TODAY - timedelta(days=1))
    undated = purchase_order(supplier, eggs.id, "4", None)
    purchase_order(supplier, eggs.id, "5", TODAY, confirm=False)
    cancelled = purchase_order(supplier, eggs.id, "5", TODAY)
    models.cancel_purchase_order(cancelled)

    (row,), incoming = reorder.load_reorder_suggestions(TODAY, eggs.id)
    assert row.demand.daily_average == Decimal(2)
    assert row.product.quantity == Decimal(4)
    by_supplier = {option.supplier.id: option for option in row.suggestions}
    five_day = by_supplier[supplier]
    assert (five_day.expected_demand, five_day.incoming, five_day.quantity) == (10, 2, 7)
    assert by_supplier[same_day].expected_demand == 0 and by_supplier[same_day].quantity == 0
    assert {line.order_id for line in incoming} == {partial, later, overdue, undated}

    with TestClient(admin_app.app) as client:
        default_review = client.get(f"{REORDER_URL}/{eggs.id}")
        assert default_review.status_code == 200 and "7 dozen" in default_review.text
        quicker_review = client.get(f"{REORDER_URL}/{eggs.id}", params={"supplier_id": same_day})
        assert quicker_review.status_code == 200 and "7 dozen" not in quicker_review.text

    purchase_order(supplier, eggs.id, "1.5", TODAY)
    (row,), _ = reorder.load_reorder_suggestions(TODAY, eggs.id)
    same_day_option = next(option for option in row.suggestions if option.supplier.id == same_day)
    assert same_day_option.incoming == Decimal("1.5")


@pytest.mark.parametrize(("unit", "total", "expected"), [
    ("piece", "15", "2"),
    ("dozen", "15.5", "1.5"),
    ("kg", "14.001", "1.001"),
    ("kg", "0.003", "0.003"),
])
def test_rounds_up_to_valid_unit_increment(unit, total, expected):
    product = models.Product(1, "Product", Decimal(1), Decimal(0), Decimal(0), None, unit)
    lead = 14 if total == "0.003" else 1
    demand = reorder.Demand(14, 3, Decimal(total))
    supplier = reorder.Supplier(1, "Supplier", lead)
    result = reorder.calculate_suggestion(product, demand, supplier, [], TODAY)
    assert result.quantity == Decimal(expected)


def test_reorder_page_manual_draft_and_supplier_selection(freeze_today):
    unknown = models.add_supplier("Alpha")
    quick = models.add_supplier("Beta", lead_time_days=0)
    unrelated = models.add_supplier("Gamma", lead_time_days=3)
    jars = models.add_product("Jars", "100", "2", "2", "", "piece")
    for supplier in (unknown, quick):
        models.link_product_to_supplier(jars.id, supplier)
    overdue = purchase_order(quick, jars.id, "1", TODAY - timedelta(days=1))
    undated = purchase_order(quick, jars.id, "2", None)
    overdue_number = models.get_purchase_order(overdue)[0]["document_number"]
    undated_number = models.get_purchase_order(undated)[0]["document_number"]
    purchase_order(quick, jars.id, "1", TODAY)
    path = f"{REORDER_URL}/{jars.id}"

    with TestClient(admin_app.app) as client:
        page = client.get(REORDER_URL)
        assert page.status_code == 200
        assert "Manual review" in page.text and "0 / 28" in page.text
        assert "Overdue incoming orders" in page.text and f"Order #{overdue_number}" in page.text
        assert "Undated incoming orders" in page.text and f"Order #{undated_number}" in page.text
        review = client.get(path)
        assert "has no lead time" in review.text and "Insufficient reliable sales history" in review.text
        changed = client.get(path, params={"supplier_id": quick})
        assert changed.status_code == 200 and "has no lead time" not in changed.text
        assert '<td class="number">1 piece</td>' in changed.text
        assert "Gamma" not in changed.text

        assert client.post(path, data={"supplier_id": unrelated, "quantity": "3", "unit_cost": "90"}).status_code == 422
        invalid = client.post(path, data={"supplier_id": quick, "quantity": "0.5", "unit_cost": "90"})
        assert invalid.status_code == 422 and "whole number" in invalid.text
        assert len(models.list_purchase_orders()) == 3
        saved = client.post(path, data={"supplier_id": quick, "quantity": "3", "unit_cost": "90.25"})
        assert saved.status_code == 200 and "Purchase order draft created from reorder review." in saved.text
        order, items = models.get_purchase_order(models.list_purchase_orders()[0]["id"])
        assert order["status"] == "draft" and order["supplier_id"] == quick
        assert len(items) == 1 and (items[0].ordered, items[0].unit_cost) == (3, Decimal("90.25"))
        assert models.get_product(jars.id).quantity == 2
        assert models.get_stock_history(jars.id) == []
