from hashlib import sha256
import hmac
import json
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.payments import cash_register
from inventory_app.inventory import models
from inventory_app.staff import accounts as staff


SETTINGS = "/admin/payment-settings"
PASSWORD = "isolated-staff-password"


def sign_in(client, role, *, selected_role=None):
    return client.post("/sign-in", data={
        "username": role, "password": PASSWORD, "role": selected_role or role,
    }, follow_redirects=False)


def event(client, attempt, checkout_id, secret, revision):
    body = json.dumps({
        "event_id": str(uuid4()), "attempt_id": attempt["id"], "checkout_id": checkout_id,
        "currency": "PKR", "amount": "100", "status": "confirmed", "provider_reference": attempt["provider_reference"],
    }).encode()
    signature = hmac.new(secret.encode(), body, sha256).hexdigest()
    return client.post(f"/api/payments/webhooks/test/{revision}", content=body,
                       headers={"X-Test-Signature": signature})


def test_role_landings_and_protected_payment_routes():
    for role in staff.ROLES:
        staff.save_account(None, role, role, PASSWORD, location_ids=[1])

    with TestClient(app, cookies={}) as client:
        wrong_role = sign_in(client, "cashier", selected_role="owner")
        assert wrong_role.status_code == 401 and staff.SESSION_COOKIE not in client.cookies
        assert client.get("/admin/owner", follow_redirects=False).headers["location"] == "/sign-in"
        for role, path, heading in (
            ("cashier", "/admin/checkout", "Checkout"),
            ("manager", "/admin/manager", "Manager portal"),
            ("owner", "/admin/owner", "Owner portal"),
        ):
            assert sign_in(client, role).headers["location"] == path
            assert f"<h1>{heading}</h1>" in client.get(path).text
            if role == "cashier":
                assert client.get(SETTINGS).status_code == 403
                assert client.get("/admin/owner").status_code == 403
                for suffix in ("/save", "/1/test", "/1/enable", "/1/disable"):
                    assert client.post(SETTINGS + suffix, data={"intent": "submit"}).status_code == 403
            else:
                assert client.get(SETTINGS).status_code == 200
                if role == "manager":
                    assert client.get("/admin/owner").status_code == 403
            client.post("/sign-out")


def test_saved_connections_encrypt_secrets_and_pin_existing_payments(test_database, monkeypatch):
    monkeypatch.setenv("PAYMENT_MODE", "test")
    monkeypatch.setenv("PAYMENT_SETTINGS_KEY", Fernet.generate_key().decode())
    manager_secret, owner_secret = "manager-sandbox-secret", "owner-rotated-secret"
    for role in ("manager", "owner"):
        staff.save_account(None, role, role, PASSWORD, location_ids=[1])
    product = models.add_product("Settings tea", "100", "2", "0", "")
    shift = cash_register.open_shift("0", uuid4())
    form = {"method": "card", "provider": "test", "mode": "sandbox"}
    with TestClient(app, cookies={}) as client:
        assert sign_in(client, "manager").status_code == 303
        assert client.post(SETTINGS + "/save", data={**form, "mode": "live"}).status_code == 422
        saved = client.post(SETTINGS + "/save", data={**form, "webhook_secret": manager_secret})
        assert saved.status_code == 200 and manager_secret not in saved.text and "Untested" in saved.text
        with test_database() as connection:
            connection_id, revision, encrypted = connection.execute(
                """
                SELECT c.id,c.current_revision,r.encrypted_credentials FROM payment_connections AS c
                JOIN payment_connection_revisions AS r ON r.id = c.current_revision
                """,
            ).fetchone()
            assert manager_secret.encode() not in encrypted
        path = f"{SETTINGS}/{connection_id}"
        assert client.post(path + "/enable", data={"intent": "enable"}).status_code == 409
        assert client.post(path + "/test", data={"intent": "test"}).status_code == 200
        assert client.post(path + "/enable", data={"intent": "enable"}).status_code == 200
        payload = {
            "request_id": str(uuid4()), "shift_id": shift, "expected_total": "100.00",
            "items": [{"product_id": product.id, "quantity": "1"}],
            "payments": [{"method": "card", "amount": "100", "scenario": "timeout"}],
        }
        pending = client.post("/api/payments/checkouts", json=payload).json()
        attempt = pending["payments"][0]
        assert attempt["connection_revision_id"] == revision and pending["status"] == "pending"
        client.post("/sign-out")
        assert sign_in(client, "owner").status_code == 303
        owner_wallet = client.post(SETTINGS + "/save", data={**form, "method": "wallet"})
        assert owner_wallet.status_code == 200
        with test_database() as connection:
            wallet_id = connection.execute("SELECT id FROM payment_connections WHERE method = 'wallet'").fetchone()[0]
        assert client.post(f"{SETTINGS}/{wallet_id}/test", data={"intent": "test"}).status_code == 200
        assert client.post(SETTINGS + "/save", data={"id": connection_id, "webhook_secret": ""}).status_code == 200
        with test_database() as connection:
            assert connection.execute("SELECT current_revision FROM payment_connections WHERE id = %s",
                                      (connection_id,)).fetchone()[0] == revision
        updated = client.post(SETTINGS + "/save", data={"id": connection_id, "webhook_secret": owner_secret})
        assert updated.status_code == 200 and owner_secret not in updated.text
        assert client.post(path + "/enable", data={"intent": "enable"}).status_code == 409
        assert client.post(path + "/test", data={"intent": "test"}).status_code == 200
        assert client.post(path + "/enable", data={"intent": "enable"}).status_code == 200
        assert event(client, attempt, pending["checkout_id"], owner_secret, revision).status_code == 401
        completed = event(client, attempt, pending["checkout_id"], manager_secret, revision)
        assert completed.status_code == 200 and completed.json()["status"] == "completed"
        assert manager_secret not in completed.text and owner_secret not in completed.text

        assert client.post(path + "/disable", data={"intent": "disable"}).status_code == 200
        changed = client.post("/api/payments/checkouts", json={**payload, "request_id": str(uuid4())})
        assert changed.status_code == 409
        sale = models.get_sales_page(1)[1].items[0]
        refund = client.post("/api/payments/refunds", json={
            "request_id": str(uuid4()), "sale_id": sale.id, "quantity": "1", "condition": "resellable", "reason": "Test return",
        })
        assert refund.status_code == 200 and refund.json()["status"] == "completed"
        audit = client.get("/admin/audit", params={"q": "payment connection"}).text
        assert "manager" in audit and "owner" in audit and "payment connection enabled" in audit
        assert manager_secret not in audit and owner_secret not in audit
