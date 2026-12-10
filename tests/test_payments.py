from hashlib import sha256
import hmac
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.payments import cash_register
from inventory_app.inventory import models


def checkout_data(product, shift, payments, *, quantity="1", total="100.00"):
    return {
        "request_id": str(uuid4()), "items": [{"product_id": product.id, "quantity": quantity}],
        "shift_id": shift, "expected_total": total, "payments": payments,
    }


def notify(client, event):
    body = json.dumps(event, separators=(",", ":")).encode()
    signature = hmac.new(b"isolated-test-secret", body, sha256).hexdigest()
    return client.post("/api/payments/webhooks/test", content=body, headers={"X-Test-Signature": signature})


def test_split_payment_timeout_webhook_retry_and_partial_refund(monkeypatch, test_database):
    monkeypatch.setenv("PAYMENT_MODE", "test")
    monkeypatch.setenv("PAYMENT_TEST_WEBHOOK_SECRET", "isolated-test-secret")
    product = models.add_product("Split payment tea", "100", "2", "0", "")
    shift = cash_register.open_shift("0", uuid4())
    data = checkout_data(product, shift, [
        {"method": "cash", "amount": "40"}, {"method": "card", "amount": "160", "scenario": "timeout"},
    ], quantity="2", total="200.00")
    data["cash_tendered"] = "50"
    with TestClient(app) as client:
        start = client.post("/api/payments/checkouts", json=data)
        assert start.status_code == 200
        pending = start.json()
        assert pending["status"] == "pending" and pending["receipt_url"] is None
        attempt = next(row for row in pending["payments"] if row["method"] == "card")
        assert attempt["status"] == "timed_out"
        assert client.post("/api/payments/checkouts", json=data).json()["payments"] == pending["payments"]
        assert client.post("/admin/checkout/quote", json={"items": [{"product_id": product.id, "quantity": "1"}]}).status_code == 409
        event = {
            "event_id": str(uuid4()), "attempt_id": attempt["id"], "checkout_id": pending["checkout_id"],
            "provider_reference": attempt["provider_reference"], "currency": "PKR", "status": "confirmed",
            "amount": "159.99",
        }
        assert notify(client, event).status_code == 409
        event["amount"] = "160"
        confirmed = notify(client, event)
        assert confirmed.status_code == 200 and confirmed.json()["status"] == "completed"
        assert notify(client, event).json()["receipt_url"] == confirmed.json()["receipt_url"]
        assert client.post("/api/payments/checkouts", json=data).json()["receipt_url"] == confirmed.json()["receipt_url"]
        assert models.get_product(product.id).quantity == 0
        assert cash_register.get_shift(shift)["expected"] == 40
        sale = models.get_sales_page(1)[1].items[0]
        request = {
            "request_id": str(uuid4()), "sale_id": sale.id, "quantity": "1", "condition": "resellable",
            "reason": "Partial refund",
        }
        invalid = client.post("/api/payments/refunds", json={**request, "amounts": {"cash": "100"}})
        assert invalid.status_code == 409
        result = client.post("/api/payments/refunds", json=request)
        assert result.status_code == 200
        assert {row["method"]: row["amount"] for row in result.json()["payments"]} == {"cash": "40.00", "card": "60.00"}
        assert client.post("/api/payments/refunds", json=request).json() == result.json()
        assert cash_register.get_shift(shift)["expected"] == 0
    with test_database() as conn:
        assert conn.execute("SELECT count(*) FROM pos_receipts").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM sale_returns").fetchone()[0] == 1


def test_wallet_decline_and_approval_after_hold_expiry(monkeypatch, test_database):
    monkeypatch.setenv("PAYMENT_MODE", "test")
    monkeypatch.setenv("PAYMENT_TEST_WEBHOOK_SECRET", "isolated-test-secret")
    product = models.add_product("Wallet item", "100", "1", "0", "")
    shift = cash_register.open_shift("0", uuid4())
    with TestClient(app) as client:
        data = checkout_data(product, shift, [{"method": "wallet", "amount": "100", "scenario": "decline"}])
        assert client.post("/api/payments/checkouts", json=data).json()["status"] == "declined"
        data = checkout_data(product, shift, [{"method": "wallet", "amount": "100", "scenario": "timeout"}])
        pending = client.post("/api/payments/checkouts", json=data).json()
        attempt = pending["payments"][0]
        with test_database() as conn:
            conn.execute("UPDATE payment_checkouts SET expires_at = now() - interval '1 second' WHERE id = %s",
                         (pending["checkout_id"],))
        event = {
            "event_id": str(uuid4()), "attempt_id": attempt["id"], "checkout_id": pending["checkout_id"],
            "provider_reference": attempt["provider_reference"], "currency": "PKR", "status": "confirmed", "amount": "100",
        }
        late = notify(client, event).json()
        assert late["status"] == "expired" and late["receipt_url"] is None
        assert late["payments"][0]["status"] == "refunded"
        assert notify(client, event).json() == late
        data = checkout_data(product, shift, [{"method": "wallet", "amount": "100"}])
        wallet = client.post("/api/payments/checkouts", json=data).json()
        assert wallet["status"] == "completed" and wallet["receipt_url"]
        assert cash_register.get_shift(shift)["expected"] == 0


def test_cash_only_payment_api_records_cash_and_change():
    product = models.add_product("Cash item", "100", "1", "0", "")
    shift = cash_register.open_shift("0", uuid4())
    data = checkout_data(product, shift, [{"method": "cash", "amount": "100"}])
    data["cash_tendered"] = "120"
    with TestClient(app) as client:
        result = client.post("/api/payments/checkouts", json=data).json()
        assert result["status"] == "completed"
        assert "Rs 20.00" in client.get(result["receipt_url"]).text
        assert cash_register.get_shift(shift)["expected"] == 100
