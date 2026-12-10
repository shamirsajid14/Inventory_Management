from uuid import uuid4

from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.payments import cash_register
from inventory_app.inventory import models


def checkout_payload(products, total, *, tender="1000.00"):
    shift_id = cash_register.active_shift_id() or cash_register.open_shift("0", uuid4())
    return {
        "items": [{"product_id": product.id, "quantity": quantity} for product, quantity in products],
        "expected_total": total, "request_id": str(uuid4()), "shift_id": shift_id, "cash_tendered": tender,
    }


def test_lookup_keeps_legacy_and_numeric_barcodes(test_database):
    item = models.add_product("ID item", "30", "2", "0", "")
    coded = models.add_product("Barcode item", "25", "2", "0", "")
    legacy = models.get_or_create_product_qr(coded.id)
    with test_database() as connection:
        connection.execute("INSERT INTO product_barcodes VALUES (%s, %s), (%s, %s)",
                           (str(item.id), coded.id, "00042", coded.id))
    with TestClient(app) as client:
        for value, mode, expected in (
            (str(item.id), "code", coded), (str(item.id), "id", item),
            (f"product:{item.id}", "code", item), ("00042", "code", coded),
            (legacy, "code", coded),
        ):
            result = client.get("/admin/checkout/lookup", params={"code": value, "mode": mode})
            assert result.json()["id"] == expected.id
        assert client.get("/admin/checkout/lookup", params={"code": "00001"}).status_code == 404
        page = client.get("/admin/checkout")
        assert page.status_code == 200 and "Stop camera" in page.text and "keyboard scanner" in client.get("/static/checkout.js").text


def test_receipt_fractional_checkout_replay_and_reprint(test_database, monkeypatch):
    monkeypatch.setenv("STORE_NAME", "Example Corner Shop")
    monkeypatch.setenv("STORE_CONTACT", "example@example.invalid")
    eggs = models.add_product("Eggs", "120", "2", "0", "", "dozen")
    rice = models.add_product("Rice", "100", "5", "0", "", "kg")
    payload = checkout_payload([(eggs, "0.5"), (rice, "1.125")], "172.50")
    with TestClient(app) as client:
        assert client.post("/admin/checkout/quote", json=payload).json()["total"] == "172.50"
        saved = client.post("/admin/checkout", json=payload)
        assert saved.status_code == 200
        receipt = saved.json()["receipt_url"]
        payload["items"].reverse()
        assert client.post("/admin/checkout", json=payload).json()["receipt_url"] == receipt
        changed = {**payload, "items": [{"product_id": eggs.id, "quantity": "1"}]}
        assert client.post("/admin/checkout", json=changed).status_code == 409
        models.update_product("Renamed eggs", "999", None, "0", "", eggs.id)
        for layout in ("standard", "narrow"):
            page = client.get(receipt, params={"layout": layout})
            assert "Eggs" in page.text and "Renamed eggs" not in page.text
            assert "Example Corner Shop" in page.text and "example@example.invalid" in page.text
            assert f"receipt-{layout}" in page.text
            assert "Rs 172.50" in page.text and "Print receipt" in page.text
        recent = client.get("/admin/checkout")
        assert f'{receipt}?layout=narrow' in recent.text and "Reprint" in recent.text
    with test_database() as connection:
        assert connection.execute("SELECT count(*) FROM pos_receipts").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM sales").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM sale_cost_allocations").fetchone()[0] == 2
    assert models.get_product(eggs.id).quantity == 1.5


def test_checkout_cannot_oversell_or_accept_a_stale_total(test_database):
    eggs = models.add_product("Eggs", "120", "2", "0", "", "dozen")
    jars = models.add_product("Jars", "50", "1", "0", "")
    with TestClient(app) as client:
        for items, total, status in (
            ([(eggs, "1"), (jars, "2")], "220.00", 409),
            ([(eggs, "1"), (jars, "0.5")], "145.00", 422),
            ([(eggs, "1"), (jars, "1")], "1.00", 409),
        ):
            assert client.post("/admin/checkout", json=checkout_payload(items, total)).status_code == status
    with test_database() as connection:
        assert connection.execute("SELECT count(*) FROM pos_receipts").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM sales").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM sale_cost_allocations").fetchone()[0] == 0
    assert models.get_product(eggs.id).quantity == 2 and models.get_product(jars.id).quantity == 1


def test_receipt_search_shows_all_items_and_return_quantities():
    products = [models.add_product(f"Receipt item {n:02}", "100", "2", "0", "") for n in range(16)]
    legacy = models.add_product("Sale without receipt", "100", "2", "0", "")
    models.record_sale(legacy.id, "1")
    payload = checkout_payload([(product, "2") for product in products], "3160.00", tender="3200.00")
    payload["items"][0].update(discount_kind="fixed", discount_value="40")
    with TestClient(app) as client:
        receipt_url = client.post("/admin/checkout", json=payload).json()["receipt_url"]
        receipt_id = int(receipt_url.rsplit("/", 1)[1])
        from inventory_app.checkout import pos
        _, result = models.get_sales_page(1, page_size=100, receipt_id=pos.receipt_internal_id(receipt_id))
        sale = next(item for item in result.items if item.product_id == products[0].id)
        assert models.record_sale_return(sale.id, "1", "resellable", "Test refund", uuid4()).refund == 80
        found = client.get("/admin/sales", params={"receipt": f"#{receipt_id}"})
        assert found.status_code == 200 and all(product.name in found.text for product in products)
        assert "1 piece returned" in found.text and "1 piece returnable" in found.text
        assert "2 pieces returnable" in found.text and "Sale without receipt" not in found.text
        assert f"/admin/sales/{sale.id}/return" in found.text
        assert "Sale without receipt" in client.get("/admin/sales", params={"page": "2"}).text
        assert "No sales found for receipt" in client.get("/admin/sales", params={"receipt": "9999"}).text
        assert client.get("/admin/sales", params={"receipt": "9223372036854775808"}).status_code == 422
