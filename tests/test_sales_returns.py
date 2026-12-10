from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import re
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation
import pytest

from inventory_app.web import app
from inventory_app.inventory import models


def sale_of(quantity, *, unit="piece", price="120", stock="5"):
    product = models.add_product("Test groceries", price, stock, "0", "", unit)
    models.record_sale(product.id, quantity)
    _, page = models.get_sales_page(1)
    return product.id, page.items[0].id


def hidden_input(response, name):
    return re.search(rf'name="{name}" value="([^"]+)"', response.text)[1]


def test_partial_and_full_returns_in_sales_history(test_database):
    product_id, sale_id = sale_of("1.5", unit="dozen", price="125.50")
    models.update_product("Test groceries", "999", None, "0", "", product_id)
    path = f"/admin/sales/{sale_id}/return"
    with TestClient(app) as client:
        history = client.get("/admin/sales")
        assert history.status_code == 200 and f'href="{path}">Return</a>' in history.text
        form = client.get(path)
        assert "1.5 dozen" in form.text and "Still returnable" in form.text
        assert "Rs 125.50" in form.text and "Rs 999.00" not in form.text
        first = {
            "request_id": hidden_input(form, "request_id"), "quantity": "0.5",
            "condition": "resellable", "reason": "Wrong size",
        }
        preview = client.post(path, data={**first, "intent": "preview"})
        assert preview.status_code == 200 and "Rs 62.75 refund" in preview.text
        assert models.get_product(product_id).quantity == Decimal("3.5")
        assert models.get_sale_return_details(sale_id)[1] == []
        confirm = {**first, "intent": "confirm", "expected_refund": hidden_input(preview, "expected_refund")}
        partial = client.post(path, data=confirm)
        assert "Return recorded." in partial.text and "Total refunded Rs 62.75" in partial.text
        assert "Wrong size" in partial.text and "Resellable" in partial.text
        assert models.get_product(product_id).quantity == Decimal(4)
        assert "Return already recorded." in client.post(path, data=confirm).text

        last = {
            "request_id": hidden_input(partial, "request_id"), "quantity": "1",
            "condition": "damaged", "reason": "Broken shells",
        }
        preview = client.post(path, data={**last, "intent": "preview"})
        assert "Rs 125.50 refund" in preview.text and "Stock added 0 dozen" in preview.text
        confirm_last = {**last, "intent": "confirm", "expected_refund": hidden_input(preview, "expected_refund")}
        full = client.post(path, data=confirm_last)
        assert "Total refunded Rs 188.25" in full.text and "Broken shells" in full.text
        assert "Preview refund" not in full.text
        assert "Return already recorded." in client.post(path, data=confirm_last).text
        assert "View returns" in client.get("/admin/sales").text
        stock_history = client.get(f"/admin/products?action=history&id={product_id}")
        assert "+0.5 dozen" in stock_history.text and f"for sale #{sale_id}" in stock_history.text

    sale, entries = models.get_sale_return_details(sale_id)
    assert (sale.quantity, sale.unit, sale.unit_price, sale.returned, sale.refunded) == (
        Decimal("1.5"), "dozen", Decimal("125.50"), Decimal("1.5"), Decimal("188.25"),
    )
    assert entries[0].condition == "damaged" and entries[1].condition == "resellable"
    assert models.get_product(product_id).quantity == Decimal(4)
    with test_database() as connection:
        assert connection.execute(
            """
            SELECT m.return_id, m.quantity_change FROM stock_movements AS m
            JOIN sale_returns AS r ON r.id = m.return_id WHERE r.sale_id = %s
            """,
            (sale_id,),
        ).fetchall() == [(entries[1].id, Decimal("0.5"))]


def test_cumulative_rounding_and_changed_quote():
    product_id, sale_id = sale_of("1.5", unit="dozen", price="0.01")
    token = uuid4()
    sale, _ = models.get_sale_return_details(sale_id)
    first_quote = models.quote_sale_return(sale, "0.5", "damaged", "First")
    assert first_quote.refund == Decimal("0.00")
    models.record_sale_return(sale_id, "0.5", "damaged", "First", uuid4())
    with pytest.raises(models.InventoryError, match="refund amount has changed"):
        models.record_sale_return(sale_id, "0.5", "damaged", "Second", token, expected_refund="0.00")
    second = models.record_sale_return(sale_id, "0.5", "damaged", "Second", token, expected_refund="0.01")
    third = models.record_sale_return(sale_id, "0.5", "damaged", "Third", uuid4())
    assert second.refund == third.refund == Decimal("0.01")
    sale, entries = models.get_sale_return_details(sale_id)
    assert sale.returnable == 0 and sum(entry.refund for entry in entries) == Decimal("0.02")
    assert format(sale.total, ".2f") == "0.02"
    assert models.get_product(product_id).quantity == Decimal("3.5")


@pytest.mark.parametrize(("unit", "sold", "valid", "invalid", "error"), [
    ("piece", "2", "1", "0.5", "whole number"),
    ("dozen", "1.5", "0.5", "0.25", "half dozens"),
    ("kg", "0.005", "0.001", "0.0001", "three decimal places"),
])
def test_return_validates_unit_and_remaining_quantity(unit, sold, valid, invalid, error):
    product_id, sale_id = sale_of(sold, unit=unit)
    with pytest.raises(models.InventoryError, match=error):
        models.record_sale_return(sale_id, invalid, "resellable", "Invalid quantity", uuid4())
    with pytest.raises(models.InventoryError, match="Choose Resellable or Damaged"):
        models.record_sale_return(sale_id, valid, "", "Condition missing", uuid4())
    with pytest.raises(models.InventoryError, match="return reason"):
        models.record_sale_return(sale_id, valid, "damaged", " ", uuid4())
    token = uuid4()
    models.record_sale_return(sale_id, valid, "resellable", "Test return", token)
    with pytest.raises(models.InventoryError, match="different return"):
        models.record_sale_return(sale_id, valid, "damaged", "Test return", token)
    with pytest.raises(models.InventoryError, match="can still be returned"):
        models.record_sale_return(sale_id, sold, "resellable", "Too many", uuid4())
    sale, returns = models.get_sale_return_details(sale_id)
    assert len(returns) == 1 and sale.returned == Decimal(valid)
    assert models.get_product(product_id).quantity == Decimal(5) - Decimal(sold) + Decimal(valid)


def test_legacy_sales_show_missing_original_unit_and_price(test_database):
    product = models.add_product("Legacy groceries", "120", "5", "0", "", "kg")
    with test_database() as connection:
        connection.execute("ALTER TABLE sales ALTER COLUMN unit_price DROP NOT NULL")
    try:
        with test_database() as connection:
            cursor = connection.execute(
                """
                INSERT INTO sales (product_id, quantity, unit_price, unit) VALUES
                    (%s, 1, NULL, NULL), (%s, 1, 120, NULL), (%s, 1, NULL, 'kg') RETURNING id
                """,
                (product.id, product.id, product.id),
            )
            both, missing_unit, missing_price = [row[0] for row in cursor.fetchall()]
        with TestClient(app) as client:
            sales = client.get("/admin/sales")
            assert sales.status_code == 200 and "Review sale" in sales.text
            for sale_id, unit_unknown, price_unknown in (
                (both, True, True), (missing_unit, True, False), (missing_price, False, True),
            ):
                path = f"/admin/sales/{sale_id}/return"
                details = client.get(path)
                assert "Review required before refund" in details.text
                assert ("Original sale unit is missing" in details.text) == unit_unknown
                assert ("Original unit price is missing" in details.text) == price_unknown
                assert "Preview refund" not in details.text
                rejected = client.post(path, data={
                    "intent": "confirm", "request_id": str(uuid4()), "expected_refund": "120.00",
                    "quantity": "1", "condition": "damaged", "reason": "Test legacy return",
                })
                assert rejected.status_code == 409
                assert models.get_sale_return_details(sale_id)[1] == []
        assert models.get_product(product.id).quantity == 5
    finally:
        with test_database() as connection:
            connection.execute("DELETE FROM sales WHERE product_id = %s", (product.id,))
            connection.execute("ALTER TABLE sales ALTER COLUMN unit_price SET NOT NULL")


@pytest.mark.parametrize("same_token", [False, True])
def test_concurrent_returns_are_serialized(same_token):
    product_id, sale_id = sale_of("3")
    token = uuid4()
    start = Barrier(2, timeout=10)

    def submit(request_id):
        start.wait()
        try:
            result = models.record_sale_return(sale_id, "2", "resellable", "Test return", request_id)
            return "replayed" if result.replayed else "recorded"
        except models.InventoryError as error:
            assert error.status == 409 and "can still be returned" in str(error)
            return "over-return"

    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(submit, (token, token if same_token else uuid4())))
    assert set(results) == {"recorded", "replayed" if same_token else "over-return"}
    sale, returns = models.get_sale_return_details(sale_id)
    assert len(returns) == 1 and sale.returnable == 1 and sale.refunded == Decimal(240)
    assert models.get_product(product_id).quantity == 4


@pytest.mark.parametrize(("table", "check"), [
    ("products", "quantity <= 1"),
    ("stock_movements", "kind <> 'return'"),
])
def test_failed_stock_transaction_rolls_back_return(test_database, table, check):
    product_id, sale_id = sale_of("4")
    token = uuid4()
    with test_database() as connection:
        connection.execute(f"ALTER TABLE {table} ADD CONSTRAINT test_reject_return CHECK ({check})")
    try:
        with pytest.raises(CheckViolation, match="test_reject_return"):
            models.record_sale_return(sale_id, "1", "resellable", "Test rollback", token)
        sale, returns = models.get_sale_return_details(sale_id)
        assert not returns and sale.refunded == 0 and sale.returnable == 4
        assert models.get_product(product_id).quantity == 1
        assert [entry[1] for entry in models.get_stock_history(product_id)] == ["sale"]
    finally:
        with test_database() as connection:
            connection.execute(f"ALTER TABLE {table} DROP CONSTRAINT test_reject_return")
    assert not models.record_sale_return(sale_id, "1", "resellable", "Test rollback", token).replayed
    assert models.get_product(product_id).quantity == 2
