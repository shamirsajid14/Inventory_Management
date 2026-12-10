import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from io import StringIO
from threading import Barrier
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation
import pytest

from inventory_app.web import app
from inventory_app.inventory import models
from inventory_app.reports import build_report


def product(name="Eggs", unit="dozen", stock="0"):
    return models.add_product(name, "120", stock, "0", "", unit)


def receive(product, quantity, cost):
    supplier = models.add_supplier("Wholesaler")
    models.link_product_to_supplier(product.id, supplier)
    order = models.save_purchase_order(supplier, None)
    models.save_purchase_order_item(order, product.id, quantity, cost)
    models.confirm_purchase_order(order)
    token = uuid4()
    assert not models.receive_purchase_order(order, {product.id: quantity}, token)
    assert models.receive_purchase_order(order, {product.id: quantity}, token)


def sale_allocations(connect, sale_id):
    with connect() as connection:
        return connection.execute(
            """
            SELECT a.quantity, l.unit_cost FROM sale_cost_allocations AS a
            JOIN inventory_cost_layers AS l ON l.id = a.layer_id
            WHERE a.sale_id = %s ORDER BY a.id
            """,
            (sale_id,),
        ).fetchall()


def sell(product, quantity):
    models.record_sale(product.id, quantity)
    return models.get_sales_page(1)[1].items[0].id


def return_sale(sale_id, quantity, condition):
    return models.record_sale_return(sale_id, quantity, condition, "Test return", uuid4())


def today_totals():
    today = datetime.now(ZoneInfo("Asia/Karachi")).date()
    return build_report(today, today)[-1]


def test_fifo_across_receipt_prices_and_partial_returns(test_database):
    rice = product("Rice", "kg")
    receive(rice, "1.125", "80")
    receive(rice, "2.500", "100")
    sale_id = sell(rice, "1.625")
    assert sale_allocations(test_database, sale_id) == [(Decimal("1.125"), 80), (Decimal("0.500"), 100)]

    return_sale(sale_id, "0.625", "damaged")
    summary = today_totals()
    assert summary.refunds == 75 and summary.known_cogs == 140 and summary.gross_profit == -20
    return_sale(sale_id, "0.750", "resellable")
    assert today_totals().known_cogs == Decimal("75")
    with pytest.raises(models.InventoryError, match="can still be returned"):
        return_sale(sale_id, "0.251", "resellable")
    return_sale(sale_id, "0.250", "resellable")
    assert today_totals().known_cogs == Decimal("50")
    assert models.get_product(rice.id).quantity == Decimal("3")

    # Restored stock rejoins FIFO after layers that were already available.
    resale = sell(rice, "2.625")
    assert sale_allocations(test_database, resale) == [
        (Decimal("2"), 100), (Decimal("0.500"), 80), (Decimal("0.125"), 100),
    ]
    assert today_totals().known_cogs == Decimal("302.50")


def test_opening_stock_and_manual_adjustments_follow_fifo(test_database):
    jars = product("Jars", "piece", "2")
    receive(jars, "3", "80")
    models.remove_stock(jars.id, "1")
    models.add_stock(jars.id, "1")
    models.update_product(jars.name, "120", "4", "0", "", jars.id)
    models.update_product(jars.name, "120", "5", "0", "", jars.id)
    sale_id = sell(jars, "5")
    assert sale_allocations(test_database, sale_id) == [(3, 80), (1, None), (1, None)]
    summary = today_totals()
    assert summary.unknown_sales == 1 and summary.unknown_sold["piece"] == 2
    assert (summary.revenue, summary.known_cogs, summary.gross_profit) == (600, 240, 120)
    assert summary.profit_status == "Partial"
    return_sale(sale_id, "4", "resellable")
    summary = today_totals()
    assert summary.unknown_returns == 1 and summary.unknown_restocked["piece"] == 1


def test_legacy_sale_return_is_restocked_at_unknown_cost(test_database):
    eggs = product()
    with test_database() as connection:
        sale_id = connection.execute(
            """
            INSERT INTO sales (product_id, quantity, unit, unit_price)
            VALUES (%s, 2, 'dozen', 120) RETURNING id
            """,
            (eggs.id,),
        ).fetchone()[0]
    return_sale(sale_id, "0.5", "resellable")
    summary = today_totals()
    assert summary.unknown_sales == summary.unknown_returns == 1
    assert summary.unknown_sold["dozen"] == 2 and summary.unknown_restocked["dozen"] == Decimal("0.5")
    assert summary.profit_status == "Unavailable" and summary.gross_profit is None
    assert sale_allocations(test_database, sell(eggs, "0.5")) == [(Decimal("0.5"), None)]


def test_migration_preserves_opening_stock_and_does_not_infer_historical_cost(fifo_upgrade_database):
    connect, migration = fifo_upgrade_database
    with connect() as connection:
        product_id = connection.execute(
            """
            INSERT INTO products (name, price, quantity, unit) VALUES ('Existing eggs', 120, 3.5, 'dozen')
            RETURNING id
            """
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO sales (product_id, quantity, unit_price, unit) VALUES (%s, 1, 120, 'dozen')",
            (product_id,),
        )
    with connect() as connection:
        connection.autocommit = True
        connection.execute(migration)
        assert connection.execute(
            "SELECT unit, quantity, remaining, unit_cost FROM inventory_cost_layers"
        ).fetchone() == ("dozen", Decimal("3.5"), Decimal("3.5"), None)
        assert connection.execute("SELECT count(*) FROM sale_cost_allocations").fetchone()[0] == 0
    eggs = models.get_product(product_id)
    assert sale_allocations(connect, sell(eggs, "0.5")) == [(Decimal("0.5"), None)]
    assert models.get_product(product_id).quantity == 3
    assert today_totals().unknown_sold["dozen"] == Decimal("1.5")


def test_sale_and_allocations_roll_back_together(test_database):
    eggs = product()
    receive(eggs, "2", "80")
    token = uuid4()
    with test_database() as connection:
        connection.execute("ALTER TABLE stock_movements ADD CONSTRAINT reject_fifo_sale CHECK (kind <> 'sale')")
    try:
        with pytest.raises(CheckViolation, match="reject_fifo_sale"):
            models.record_sale(eggs.id, "1", token)
        assert models.get_product(eggs.id).quantity == 2
        with test_database() as connection:
            assert connection.execute("SELECT remaining FROM inventory_cost_layers").fetchone()[0] == 2
            assert connection.execute("SELECT count(*) FROM sale_cost_allocations").fetchone()[0] == 0
            assert connection.execute("SELECT count(*) FROM sales").fetchone()[0] == 0
    finally:
        with test_database() as connection:
            connection.execute("ALTER TABLE stock_movements DROP CONSTRAINT reject_fifo_sale")
    assert not models.record_sale(eggs.id, "1", token).replayed
    assert models.record_sale(eggs.id, "1", token).replayed
    assert today_totals().known_cogs == 80


def test_concurrent_sales_use_disjoint_fifo_quantities(test_database):
    eggs = product()
    receive(eggs, "2", "80")
    receive(eggs, "2", "100")
    start = Barrier(2, timeout=10)

    def sell_concurrently(_):
        start.wait()
        return models.record_sale(eggs.id, "1.5", uuid4())

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(sell_concurrently, range(2)))
    assert all(not result.replayed for result in results)
    sales = models.get_sales_page(1)[1].items
    allocations = [sale_allocations(test_database, sale.id) for sale in sales]
    assert [(Decimal("1.5"), 80)] in allocations
    assert [(Decimal("0.5"), 80), (Decimal("1"), 100)] in allocations
    assert models.get_product(eggs.id).quantity == 1
    assert today_totals().known_cogs == 260


def test_return_layers_and_cost_reversal_roll_back_together(test_database):
    eggs = product()
    receive(eggs, "2", "80")
    sale_id = sell(eggs, "2")
    with test_database() as connection:
        connection.execute("ALTER TABLE inventory_cost_layers ADD CONSTRAINT reject_fifo_return CHECK (return_id IS NULL)")
    try:
        with pytest.raises(CheckViolation, match="reject_fifo_return"):
            return_sale(sale_id, "1", "resellable")
        assert models.get_product(eggs.id).quantity == 0
        assert models.get_sale_return_details(sale_id)[1] == []
        assert today_totals().known_cogs == 160
        with test_database() as connection:
            assert connection.execute("SELECT count(*) FROM return_cost_allocations").fetchone()[0] == 0
    finally:
        with test_database() as connection:
            connection.execute("ALTER TABLE inventory_cost_layers DROP CONSTRAINT reject_fifo_return")
    return_sale(sale_id, "1", "resellable")
    assert today_totals().known_cogs == 80


def test_report_and_csv_return_example_with_pakistan_date_boundary(test_database):
    eggs = product()
    receive(eggs, "4", "80")
    sale_id = sell(eggs, "4")
    return_sale(sale_id, "1", "resellable")
    with test_database() as connection:
        connection.execute("UPDATE sales SET sold_at = '2025-01-09 18:59:59+00' WHERE id = %s", (sale_id,))
        connection.execute("UPDATE sale_returns SET returned_at = '2025-01-09 19:00:00+00' WHERE sale_id = %s", (sale_id,))
    assert models.get_product(eggs.id).quantity == 1
    filters = {"start": "2025-01-09", "end": "2025-01-10"}
    with TestClient(app) as client:
        page = client.get("/admin/sales/reports", params=filters)
        assert page.status_code == 200
        for amount in ("Rs 480.00", "Rs 360.00", "Rs 240.00", "Rs 120.00"):
            assert amount in page.text
        assert "refunds count on the return date" in page.text
        export = client.get("/admin/sales/reports.csv", params=filters)
        assert export.status_code == 200
        sale_day, return_day, total, by_product = csv.DictReader(StringIO(export.content.decode("utf-8-sig")))
    assert sale_day["Date (Pakistan time)"] == "2025-01-09" and sale_day["Refunds (PKR)"] == "0.00"
    assert return_day["Date (Pakistan time)"] == "2025-01-10"
    assert return_day["Sales"] == "0" and return_day["Refunds (PKR)"] == "120.00"
    assert return_day["Known COGS (PKR)"] == "-80.00" and return_day["Gross profit (PKR)"] == "-40.00"
    assert by_product["Product"] == eggs.name and by_product["Group"] == "Product"
    for row in (total, by_product):
        assert row["Gross sales (PKR)"] == "480.00"
        assert row["Refunds (PKR)"] == "120.00"
        assert row["Net sales (PKR)"] == "360.00"
        assert row["Known COGS (PKR)"] == "240.00"
        assert row["Gross profit (PKR)"] == "120.00" and row["Profit status"] == "Complete"
