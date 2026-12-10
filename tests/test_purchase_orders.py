from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import re
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from inventory_app.web import app
from inventory_app.inventory import models


PURCHASE_URL = "/admin/purchase-orders"


def linked_product(supplier, name, unit="piece", stock="0"):
    product = models.add_product(name, "100", stock, "0", "", unit)
    models.link_product_to_supplier(product.id, supplier)
    return product.id


def delivery_counts(test_database):
    with test_database() as connection:
        return connection.execute(
            """
            SELECT (SELECT count(*) FROM purchase_deliveries),
                   (SELECT count(*) FROM purchase_delivery_items),
                   (SELECT count(*) FROM stock_movements WHERE kind = 'restock')
            """
        ).fetchone()


def token_from(page):
    return re.search(r'name="request_id" value="([^"]+)"', page.text)[1]


def test_purchase_order_admin_workflow_and_existing_pages(test_database):
    with TestClient(app) as client:
        assert client.get(PURCHASE_URL).status_code == 200
        client.post("/admin/suppliers", data={"name": "Test wholesaler"})
        supplier = models.list_suppliers()[0]["id"]
        rice = linked_product(supplier, "Rice", "kg", stock="1.125")
        eggs = models.add_product("Eggs", "100", "1", "0", "", "dozen").id
        assert client.post(f"/admin/suppliers/{supplier}/products", data={"product_id": eggs}).status_code == 200
        assert "Eggs" in client.get(f"/admin/suppliers/{supplier}/edit").text

        created = client.post(
            f"{PURCHASE_URL}/new", data={"supplier_id": supplier, "expected_delivery_date": "2026-12-15"},
            follow_redirects=False,
        )
        assert created.status_code == 303
        path = created.headers["location"].split("?")[0]
        assert client.post(path, data={"intent": "confirm"}).status_code == 422
        for product, quantity, cost in ((rice, "2.125", "80"), (eggs, "1.5", "100")):
            saved = client.post(path, data={
                "intent": "save-item", "product_id": product, "quantity": quantity, "unit_cost": cost,
            })
            assert saved.status_code == 200
        assert "Rs 170.00" in saved.text and "Rs 320.00" in saved.text
        changed = client.post(path, data={
            "intent": "save", "supplier_id": supplier, "expected_delivery_date": "2026-12-16",
        })
        assert changed.status_code == 200
        confirmed = client.post(path, data={"intent": "confirm"})
        assert "· Ordered" in confirmed.text and "Outstanding" in confirmed.text
        assert [models.get_product(product).quantity for product in (rice, eggs)] == [Decimal("1.125"), Decimal(1)]
        assert delivery_counts(test_database) == (0, 0, 0)
        orders = client.get(PURCHASE_URL).text
        assert "Test wholesaler" in orders and "2026-12-16" in orders and "Ordered" in orders

        first_delivery = {"request_id": token_from(confirmed), f"received_{rice}": "0.125", f"received_{eggs}": "0.5"}
        partial = client.post(f"{path}/receive", data=first_delivery)
        assert "Partially received" in partial.text and "2 kg" in partial.text and "1 dozen" in partial.text
        assert "Delivery already recorded." in client.post(f"{path}/receive", data=first_delivery).text
        mismatched_retry = {**first_delivery, f"received_{rice}": "0.250"}
        assert client.post(f"{path}/receive", data=mismatched_retry).status_code == 409
        assert [models.get_product(product).quantity for product in (rice, eggs)] == [Decimal("1.250"), Decimal("1.5")]
        assert client.post(path, data={"intent": "cancel"}).status_code == 409
        assert delivery_counts(test_database) == (1, 2, 2)

        final_delivery = {"request_id": token_from(partial), f"received_{rice}": "2", f"received_{eggs}": "1"}
        received = client.post(f"{path}/receive", data=final_delivery)
        assert "· Received" in received.text and "Record delivery" not in received.text
        assert "Delivery already recorded." in client.post(f"{path}/receive", data=final_delivery).text
        assert [models.get_product(product).quantity for product in (rice, eggs)] == [Decimal("3.250"), Decimal("2.5")]
        assert delivery_counts(test_database) == (2, 4, 4)
        history = models.get_stock_history(rice)
        assert [entry[1:4] for entry in history] == [
            ("restock", Decimal("2"), "kg"), ("restock", Decimal("0.125"), "kg"),
        ]
        assert "Purchase order #" in history[0][4] and "delivery #" in history[0][4]

        for page in ("suppliers", "products", "stock", "sales"):
            response = client.get(f"/admin/{page}")
            assert response.status_code == 200 and f'href="{PURCHASE_URL}"' in response.text
        added = client.post("/admin/products?action=new", data={
            "name": "Spare jars", "price": "100", "quantity": "2", "min_stock": "0", "unit": "piece",
        })
        assert added.status_code == 200 and "Spare jars added." in added.text
        jars = next(product["id"] for product in client.get("/api/products").json()["Products"]
                    if product["name"] == "Spare jars")
        assert client.post(f"/admin/products?action=delete&id={jars}", data={"intent": "delete"}).status_code == 200
        assert all(product["id"] != jars for product in client.get("/api/products").json()["Products"])
        stock = client.post(f"/admin/stock?action=add-stock&id={rice}", data={"amount": "0.750"})
        assert stock.status_code == 200 and models.get_product(rice).quantity == Decimal("4")
        sale = client.post(
            f"/admin/products?action=sale&id={rice}", data={"amount": "0.250", "request_id": str(uuid4())},
        )
        assert sale.status_code == 200 and models.get_product(rice).quantity == Decimal("3.750")
        assert "0.25 kg" in client.get("/admin/sales").text


def test_draft_validates_supplier_items_and_cancellation():
    supplier = models.add_supplier("Local wholesaler")
    other = models.add_supplier("Other wholesaler")
    inactive = models.add_supplier("Inactive wholesaler")
    models.update_supplier(
        inactive, name="Inactive wholesaler", contact_name=None, phone=None,
        email=None, lead_time_days=None, is_active=False,
    )
    jars = linked_product(supplier, "Jars")
    fruit = linked_product(other, "Fruit", "kg")
    expected = date(2026, 12, 17)
    with pytest.raises(models.InventoryError, match="active supplier"):
        models.save_purchase_order(inactive, expected)
    order = models.save_purchase_order(supplier, None)
    with pytest.raises(models.InventoryError, match="at least one"):
        models.confirm_purchase_order(order)
    with pytest.raises(models.InventoryError, match="linked to this supplier"):
        models.save_purchase_order_item(order, fruit, "0.125", "1")
    with pytest.raises(models.InventoryError, match="whole number"):
        models.save_purchase_order_item(order, jars, "0.5", "1")
    with pytest.raises(models.InventoryError, match="two decimal places"):
        models.save_purchase_order_item(order, jars, "1", "1.001")
    models.save_purchase_order_item(order, jars, "2", "20")
    models.save_purchase_order_item(order, jars, "3", "9.25")
    header, items = models.get_purchase_order(order)
    assert header["expected_delivery_date"] is None
    assert len(items) == 1 and items[0].total == Decimal("27.75")
    with pytest.raises(models.InventoryError, match="linked to the selected supplier"):
        models.save_purchase_order(other, expected, order_id=order)
    models.remove_purchase_order_item(order, jars)
    models.save_purchase_order(other, expected, order_id=order)
    models.save_purchase_order_item(order, fruit, "0.125", "1")
    models.confirm_purchase_order(order)
    with pytest.raises(models.InventoryError, match="Only draft"):
        models.remove_purchase_order_item(order, fruit)
    models.cancel_purchase_order(order)
    header, items = models.get_purchase_order(order)
    assert header["status"] == "cancelled" and header["expected_delivery_date"] == expected
    assert items[0].received == 0 and models.get_product(fruit).quantity == 0
    with pytest.raises(models.InventoryError, match="cannot receive"):
        models.receive_purchase_order(order, {fruit: "0.125"}, uuid4())
    draft = models.save_purchase_order(supplier, None)
    models.cancel_purchase_order(draft)
    assert models.get_purchase_order(draft)[0]["status"] == "cancelled"


def test_invalid_receipts_and_mid_delivery_stock_error_roll_back(test_database):
    supplier = models.add_supplier("Wholesaler")
    jars = linked_product(supplier, "Jars", stock="2")
    eggs = linked_product(supplier, "Eggs", "dozen", stock="9999999999.5")
    rice = linked_product(supplier, "Rice", "kg")
    order = models.save_purchase_order(supplier, None)
    models.save_purchase_order_item(order, jars, "3", "5")
    models.save_purchase_order_item(order, eggs, "1", "10")
    models.save_purchase_order_item(order, rice, "1", "10")
    token = uuid4()
    with pytest.raises(models.InventoryError, match="cannot receive"):
        models.receive_purchase_order(order, {jars: "1"}, token)
    models.confirm_purchase_order(order)
    for quantities, message in (
        ({jars: "4"}, "outstanding"), ({jars: "1.25"}, "whole number"),
        ({eggs: "0.25"}, "half dozens"), ({rice: "0.0001"}, "three decimal places"),
        ({jars: ""}, "greater than zero"), ({999: "1"}, "on this purchase order"),
        ({jars: "1", eggs: "0.5"}, "maximum stock quantity"),
    ):
        with pytest.raises(models.InventoryError, match=message):
            models.receive_purchase_order(order, quantities, token)
        assert delivery_counts(test_database) == (0, 0, 0)
        assert models.get_purchase_order(order)[0]["status"] == "ordered"
        assert models.get_product(jars).quantity == Decimal(2)
        assert models.get_product(eggs).quantity == Decimal("9999999999.5")
    assert not models.receive_purchase_order(order, {jars: "1"}, token)
    assert delivery_counts(test_database) == (1, 1, 1)


@pytest.mark.parametrize("same_token", [False, True])
def test_simultaneous_receipts_are_serialized(test_database, same_token):
    supplier = models.add_supplier("Wholesaler")
    product = linked_product(supplier, "Jars")
    order = models.save_purchase_order(supplier, None)
    models.save_purchase_order_item(order, product, "3", "5")
    models.confirm_purchase_order(order)
    start = Barrier(2, timeout=10)
    token = uuid4()

    def receive(request_id):
        start.wait()
        try:
            return "replayed" if models.receive_purchase_order(order, {product: "2"}, request_id) else "recorded"
        except models.InventoryError as error:
            assert error.status == 409 and "outstanding" in str(error)
            return "over-receipt"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(receive, (token, token if same_token else uuid4())))
    assert set(results) == {"recorded", "replayed" if same_token else "over-receipt"}
    assert models.get_product(product).quantity == Decimal(2)
    assert models.get_purchase_order(order)[1][0].outstanding == Decimal(1)
    assert delivery_counts(test_database) == (1, 1, 1)
