import csv
from datetime import datetime
from decimal import Decimal
from io import StringIO
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.payments import cash_register
from inventory_app.inventory import models
from test_checkout import checkout_payload
from test_gross_profit import receive


def test_discount_validation_and_percentage_receipt():
    eggs = models.add_product("Discount eggs", "120", "3", "0", "", "dozen")
    payload = checkout_payload([(eggs, "1")], "105.00")
    item = payload["items"][0]
    with TestClient(app) as client:
        for kind, value in (("fixed", "120.01"), ("fixed", "-1"), ("fixed", "0.001"),
                            ("percent", "101"), ("percent", ""), ("", "20")):
            item.update(discount_kind=kind, discount_value=value)
            assert client.post("/admin/checkout/quote", json=payload).status_code == 422
            assert client.post("/admin/checkout", json=payload).status_code == 422
        item.update(discount_kind="percent", discount_value="12.50")
        quoted = client.post("/admin/checkout/quote", json=payload).json()
        assert quoted["total"] == "105.00" and quoted["discounts"][str(eggs.id)] == "15.00"
        receipt = client.get(client.post("/admin/checkout", json=payload).json()["receipt_url"])
        assert "Rs 120.00" in receipt.text and "Rs 15.00 (12.50%)" in receipt.text and "Rs 105.00" in receipt.text
        item.update(discount_kind="fixed", discount_value="15.00")
        assert client.post("/admin/checkout", json=payload).status_code == 409


def test_discounted_partial_returns_reconcile_and_match_csv(test_database):
    eggs = models.add_product("Discounted receipts", "120", "0", "0", "", "dozen")
    receive(eggs, "3", "80")
    payload = checkout_payload([(eggs, "3")], "259.99", tender="300.00")
    payload["items"][0].update(discount_kind="fixed", discount_value="100.01")
    today = datetime.now(ZoneInfo("Asia/Karachi")).date().isoformat()
    params = {"start": today, "end": today}
    with TestClient(app) as client:
        saved = client.post("/admin/checkout", json=payload)
        assert saved.status_code == 200
        sale_id = models.get_sales_page(1)[1].items[0].id
        refunded = []
        for condition in ("resellable", "damaged", "resellable"):
            refunded.append(models.record_sale_return(sale_id, "1", condition, "Partial refund", uuid4()).refund)
        assert refunded == [Decimal("86.66"), Decimal("86.67"), Decimal("86.66")]
        assert models.get_product(eggs.id).quantity == 2
        assert cash_register.get_shift(payload["shift_id"])["expected"] == 0
        report = client.get("/admin/sales/reports", params=params)
        assert report.status_code == 200 and "Rs 100.01" in report.text and "Rs -80.00" in report.text
        export = client.get("/admin/sales/reports.csv", params=params)
        rows = csv.DictReader(StringIO(export.content.decode("utf-8-sig")))
        for row in rows:
            assert row["Gross sales (PKR)"] == "360.00"
            assert row["Discounts (PKR)"] == "100.01"
            assert row["Refunds (PKR)"] == "259.99"
            assert row["Net sales (PKR)"] == "0.00"
            assert row["Known COGS (PKR)"] == "80.00"
            assert row["Gross profit (PKR)"] == "-80.00"
    with test_database() as connection:
        assert connection.execute(
            "SELECT unit_price, discount_amount, charged_amount FROM sales WHERE id = %s", (sale_id,),
        ).fetchone() == (120, Decimal("100.01"), Decimal("259.99"))
