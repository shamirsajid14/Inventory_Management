import csv
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from uuid import uuid4

from fastapi.testclient import TestClient

from inventory_app.payments import cash_register
from inventory_app.inventory import models
from inventory_app.checkout import pricing
from inventory_app.web import PRICING_URL, app
from test_checkout import checkout_payload
from test_gross_profit import receive
from test_stock_batches import receive_batch


def test_checkout_saves_tax_and_discount_for_reprints_refunds_and_reports(test_database):
    product = models.add_product("Example tea", "500", "0", "0", "")
    receive(product, "2", "200")
    payload = checkout_payload([(product, "2")], "990.00", tender="1000.00")
    with TestClient(app) as client:
        assert client.get(PRICING_URL).status_code == 200
        assert client.post("/admin/checkout/quote", json=payload).json()["total"] == "1000.00"
        assert client.post(f"{PRICING_URL}/tax", data={
            "intent": "save", "label": "Government Tax", "rate": "10", "active": "on", "is_default": "on",
        }).status_code == 200
        assert client.post(f"{PRICING_URL}/discount", data={
            "intent": "save", "label": "Tea offer", "kind": "fixed", "value": "100", "active": "on",
        }).status_code == 200
        taxes, presets, _ = pricing.settings()
        rate_id, preset_id = taxes[0]["id"], presets[0]["id"]
        item = payload["items"][0]
        item["discount_preset_id"] = preset_id
        item.update(discount_kind="fixed", discount_value="5")
        assert client.post("/admin/checkout/quote", json=payload).status_code == 422
        item.pop("discount_kind")
        item.pop("discount_value")
        quote = client.post("/admin/checkout/quote", json=payload).json()
        assert (quote["subtotal"], quote["discount"], quote["tax"], quote["total"]) == (
            "1000.00", "100.00", "90.00", "990.00",
        )
        assert quote["taxes"][str(product.id)] == {"label": "Government Tax", "rate": "10.00", "amount": "90.00"}
        saved = client.post("/admin/checkout", json=payload)
        assert saved.status_code == 200
        receipt = saved.json()["receipt_url"]
        sale = models.get_sales_page(1)[1].items[0]
        with test_database() as connection:
            assert connection.execute(
                """
                SELECT tax_rate_id, tax_label, tax_rate, tax_amount,
                       discount_preset_id, discount_label, discount_amount, charged_amount
                FROM sales WHERE id = %s
                """,
                (sale.id,),
            ).fetchone() == (rate_id, "Government Tax", 10, 90, preset_id, "Tea offer", 100, 990)

        models.update_product(product.name, "800", None, "0", "", product.id)
        pricing.save_tax(rate_id, "Updated tax", "25", active=True, default=True)
        pricing.save_discount(preset_id, "Updated offer", "percent", "5", active=False)
        for path, setting_id in (("tax", rate_id), ("discount", preset_id)):
            answer = client.post(f"{PRICING_URL}/{path}", data={"intent": "remove", "id": setting_id})
            assert answer.status_code == 409 and "Deactivate it" in answer.text
        assert client.post("/admin/checkout", json=payload).json()["receipt_url"] == receipt
        for layout in ("standard", "narrow"):
            page = client.get(receipt, params={"layout": layout})
            for text in ("Rs 500.00", "Rs 1,000.00", "Rs 100.00", "Rs 90.00", "Rs 990.00",
                         "Rs 10.00", "Government Tax (10.00%)", "Tea offer", "Receipt number for returns"):
                assert text in page.text
            assert all(text not in page.text for text in ("Updated offer", "Updated tax", "Rs 800.00"))

        token = uuid4()
        result = models.record_sale_return(sale.id, "1", "resellable", "Unopened", token)
        assert (result.refund, result.tax_refund) == (495, 45)
        replay = models.record_sale_return(sale.id, "1", "resellable", "Unopened", token)
        assert replay.replayed and replay.tax_refund == 45
        assert cash_register.get_shift(payload["shift_id"])["expected"] == 495
        filters = dict.fromkeys(("start", "end"), models.pakistan_today().isoformat())
        report = client.get("/admin/sales/reports", params=filters)
        assert report.status_code == 200 and "Tax refunded (PKR)" in report.text
        export = client.get("/admin/sales/reports.csv", params=filters)
        for row in csv.DictReader(StringIO(export.content.decode("utf-8-sig"))):
            assert row["Refunds (PKR)"] == "495.00"
            assert row["Tax collected (PKR)"] == "90.00"
            assert row["Tax refunded (PKR)"] == "45.00"
            assert row["Net tax (PKR)"] == "45.00"
            assert row["Net sales (PKR)"] == "450.00"
            assert row["Gross profit (PKR)"] == "250.00"


def test_one_default_overrides_no_tax_activation_and_unused_removal():
    a, b, c = [models.add_product(name, "100", "2", "0", "") for name in ("Default", "Override", "Exempt")]
    payload = {"items": [{"product_id": product.id, "quantity": "1"} for product in (a, b, c)]}
    pricing.save_tax(None, "Old default", "10", active=True, default=True)
    pricing.save_tax(None, "New default", "20", active=True, default=True)
    pricing.save_tax(None, "Reduced rate", "5", active=True, default=False)
    pricing.save_discount(None, "Reusable percentage", "percent", "7.50", active=True)
    taxes, discounts, _ = pricing.settings()
    ids = {tax["label"]: tax["id"] for tax in taxes}
    assert [tax["label"] for tax in taxes if tax["is_default"]] == ["New default"]
    preset_id = discounts[0]["id"]
    with TestClient(app) as client:
        for product, choice in ((b, ids["Reduced rate"]), (c, "exempt")):
            assert client.post(f"{PRICING_URL}/product-tax", data={
                "product_id": product.id, "tax_choice": choice,
            }).status_code == 200
        quote = client.post("/admin/checkout/quote", json=payload).json()
        assert [quote["taxes"][str(product.id)]["amount"] for product in (a, b, c)] == ["20.00", "5.00", "0.00"]
        payload["items"][0]["discount_preset_id"] = preset_id
        quote = client.post("/admin/checkout/quote", json=payload).json()
        assert (quote["discount"], quote["tax"], quote["total"]) == ("7.50", "23.50", "316.00")
        assert client.post(f"{PRICING_URL}/tax", data={
            "intent": "save", "id": ids["Reduced rate"], "label": "Reduced rate", "rate": "5",
        }).status_code == 200
        assert client.post("/admin/checkout/quote", json=payload).json()["taxes"][str(b.id)]["amount"] == "0.00"
        assert client.post(f"{PRICING_URL}/tax", data={"intent": "remove", "id": ids["Reduced rate"]}).status_code == 200
        assert client.post("/admin/checkout/quote", json=payload).json()["taxes"][str(b.id)]["amount"] == "20.00"
        assert client.post(f"{PRICING_URL}/discount", data={"intent": "remove", "id": preset_id}).status_code == 200
        assert client.post("/admin/checkout/quote", json=payload).status_code == 409


def test_partial_return_rounding_caps_net_and_tax():
    product = models.add_product("Small rounded item", "0.05", "3", "0", "")
    pricing.save_tax(None, "Rounding tax", "10", active=True, default=True)
    payload = checkout_payload([(product, "3")], "0.11")
    payload["items"][0].update(discount_kind="fixed", discount_value="0.05")
    with TestClient(app) as client:
        assert client.post("/admin/checkout", json=payload).status_code == 200
    sale = models.get_sales_page(1)[1].items[0]
    amounts = []
    for _ in range(3):
        result = models.record_sale_return(sale.id, "1", "damaged", "Test return", uuid4())
        amounts.append((result.refund, result.tax_refund))
    assert amounts == [(Decimal(".03"), 0), (Decimal(".05"), Decimal(".01")), (Decimal(".03"), 0)]
    assert cash_register.get_shift(payload["shift_id"])["expected"] == 0


def test_taxes_apply_to_valid_batches_and_expired_batches_are_still_blocked():
    product = models.add_product("Dated milk", "500", "0", "0", "")
    today = models.pakistan_today()
    expired = receive_batch(product, "2", "PAST", today - timedelta(days=1))
    valid = receive_batch(product, "2", "READY", today + timedelta(days=1))
    pricing.save_tax(None, "Milk tax", "10", active=True, default=True)
    payload = checkout_payload([(product, "1")], "550.00")
    with TestClient(app) as client:
        payload["items"][0]["batch_id"] = expired["id"]
        rejected = client.post("/admin/checkout", json=payload)
        assert rejected.status_code == 409
        assert rejected.json()["detail"] == f"Batch PAST expired on {expired['expires_on']}."
        payload["items"][0]["batch_id"] = valid["id"]
        assert client.post("/admin/checkout/quote", json=payload).json()["tax"] == "50.00"
        assert client.post("/admin/checkout", json=payload).status_code == 200
    assert models.get_stock_batch(expired["id"])["remaining"] == 2
    assert models.get_stock_batch(valid["id"])["remaining"] == 1
