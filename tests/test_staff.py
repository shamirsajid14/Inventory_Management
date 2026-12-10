from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.staff import accounts as staff


def test_staff_access_and_audit_search():
    staff.save_account(None, "cashier", "cashier", "test-cashier-password")
    staff.save_account(None, "manager", "manager", "test-manager-password")
    with TestClient(app, cookies={}) as client:
        assert client.get("/admin/checkout", follow_redirects=False).status_code == 303
        assert client.post("/admin/checkout", json={}).status_code == 401
        assert client.post("/sign-in", data={"role": "cashier", "username": "cashier", "password": "wrong"}).status_code == 401
        assert client.post("/sign-in", data={"role": "cashier", "username": "cashier", "password": "test-cashier-password"}).status_code == 200
        assert client.get("/admin/checkout").status_code == 200
        for path in ("/admin/staff", "/admin/audit", "/admin/taxes-discounts", "/admin/sales/1/return", "/admin/batches/1/waste"):
            assert client.get(path).status_code == 403
        assert client.post("/admin/taxes-discounts/tax", data={"intent": "save"}).status_code == 403
        client.post("/sign-out")
        assert client.post("/sign-in", data={"role": "manager", "username": "manager", "password": "test-manager-password"}).status_code == 200
        assert client.post("/admin/staff", data={}).status_code == 403
        assert client.post("/admin/taxes-discounts/tax", data={"intent": "save"}).status_code == 403
        assert client.get("/admin/audit").status_code == 403
        assert client.get("/admin/locations").status_code == 403

    with TestClient(app) as owner:
        assert owner.post("/admin/taxes-discounts/tax", data={
            "intent": "save", "label": "Audit rate", "rate": "10", "active": "on",
        }).status_code == 200
        audit = owner.get("/admin/audit", params={"q": "tax rate insert"})
        assert audit.status_code == 200 and "test-owner" in audit.text and "tax rate insert" in audit.text
