from uuid import uuid4

from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.inventory import models
from inventory_app.checkout import pricing
from inventory_app.staff import accounts as staff
from inventory_app.inventory import stock_transfers


PASSWORD = "portal-permissions-password"


def sign_in(client, role, username=None):
    response = client.post("/sign-in", data={
        "role": role, "username": username or role, "password": PASSWORD,
    }, follow_redirects=False)
    assert response.headers["location"] == staff.LANDINGS[role]


def open_shift(client, location):
    response = client.post("/admin/register", data={
        "location_id": location, "starting_cash": "0", "request_id": str(uuid4()),
    }, follow_redirects=False)
    assert response.status_code == 303
    return int(response.headers["location"].rsplit("/", 1)[-1])


def sell(client, product, location, shift, *, preset=None):
    return client.post("/admin/checkout", json={
        "location_id": location, "shift_id": shift, "request_id": str(uuid4()),
        "expected_total": "90.00" if preset else "100.00", "cash_tendered": "100",
        "items": [{"product_id": product.id, "quantity": "1", "discount_preset_id": preset}],
    }).json()["receipt_url"]


def test_portal_sales_reports_refunds_and_shift_boundaries(monkeypatch):
    monkeypatch.setenv("PAYMENT_MODE", "test")
    other = stock_transfers.create_location("Remote store")
    staff.save_account(None, "cashier", "cashier", PASSWORD, location_ids=[1])
    staff.save_account(None, "second-cashier", "cashier", PASSWORD, location_ids=[1])
    staff.save_account(None, "manager", "manager", PASSWORD)
    main_product = models.add_product("Local tea", "100", "10", "0", "")
    remote_product = models.add_product("Remote tea", "100", "1", "0", "", location_id=other)
    models.add_stock(main_product.id, "713", location_id=other)
    pricing.save_discount(None, "Approved preset", "fixed", "10", active=True)
    preset = pricing.available_presets()[0].id

    with TestClient(app) as owner, TestClient(app, cookies={}) as manager, TestClient(app, cookies={}) as cashier:
        remote_shift = open_shift(owner, other)
        remote_receipt = sell(owner, remote_product, other, remote_shift)
        remote_sale = models.get_sales_page(1)[1].items[0].id
        sign_in(manager, "manager")
        assert manager.get("/admin/locations").status_code == 403
        assert manager.get("/admin/payment-settings").status_code == 200
        account = next(a for a in staff.accounts() if a["username"] == "manager")
        assert owner.post("/admin/staff", data={
            "id": account["id"], "username": "manager", "role": "manager", "active": "on", "location_1": "on",
        }, follow_redirects=False).status_code == 303

        sign_in(cashier, "cashier")
        shift = open_shift(cashier, 1)
        local_receipt = sell(cashier, main_product, 1, shift, preset=preset)
        local_sale = models.get_sales_page(1)[1].items[0].id
        search = cashier.get("/admin/sales", params={"receipt": local_receipt.rsplit("/", 1)[-1]})
        assert "1 piece returnable" in search.text and "Approved preset" in search.text
        assert cashier.get(local_receipt).status_code == 200
        assert cashier.get(remote_receipt).status_code == 403
        assert cashier.get("/admin/payment-settings").status_code == 403
        assert cashier.post(f"/admin/sales/{local_sale}/return", data={"intent": "confirm"}).status_code == 403
        assert cashier.post("/api/payments/refunds", json={"sale_id": local_sale}).status_code == 403
        assert cashier.post("/admin/checkout/quote", json={
            "items": [{"product_id": main_product.id, "quantity": "1", "discount_kind": "fixed", "discount_value": "10"}],
        }).status_code == 403
        assert cashier.post("/api/payments/checkouts", json={
            "location_id": 1, "shift_id": shift, "request_id": str(uuid4()), "expected_total": "100.00",
            "items": [{"product_id": main_product.id, "quantity": "1"}],
            "payments": [{"method": "card", "amount": "100"}],
        }).status_code == 409

        cashier.post("/sign-out")
        sign_in(cashier, "cashier", "second-cashier")
        assert cashier.get(f"/admin/register/{shift}").status_code == 403
        assert cashier.post("/admin/checkout", json={
            "location_id": 1, "shift_id": shift, "request_id": str(uuid4()), "expected_total": "100.00",
            "items": [{"product_id": main_product.id, "quantity": "1"}], "cash_tendered": "100",
        }).status_code == 403
        assert cashier.get(local_receipt).status_code == 200

        assert manager.get("/admin/locations?location_id=1").status_code == 200
        for url in (f"/admin/locations?location_id={other}", f"/admin/register/{remote_shift}", remote_receipt,
                    f"/admin/sales/{remote_sale}/return", f"/admin/sales/reports.csv?location_id={other}",
                    "/admin/sales/gross-profit.csv", "/admin/audit"):
            assert manager.get(url).status_code == 403
        assert manager.post("/admin/staff", data={"id": account["id"], "role": "owner"}).status_code == 403
        assert manager.post("/admin/taxes-discounts/tax", data={"intent": "save"}).status_code == 403
        assert manager.post("/admin/transfers", data={"source_id": 1, "destination_id": other}).status_code == 403
        assert manager.post("/admin/stock-counts", data={"location_id": other, "scope": "location"}).status_code == 403
        assert manager.post(f"/admin/sales/{remote_sale}/return", data={"intent": "confirm"}).status_code == 403
        assert manager.get("/api/products").json()["Products"][0]["quantity"] == 9
        report = manager.get("/admin/sales/reports").text
        export = manager.get("/admin/sales/reports.csv").text
        for result in (report, export):
            assert "Local tea" in result
            assert all(value not in result for value in ("Remote tea", "Gross profit", "Known COGS", "unknown cost"))
        assert "Gross profit" in owner.get("/admin/sales/gross-profit.csv").text
        assert "Remote tea" in owner.get("/admin/sales/gross-profit.csv").text

        manager_shift = open_shift(manager, 1)
        quote = manager.post("/admin/checkout/quote", json={
            "items": [{"product_id": main_product.id, "quantity": "1", "discount_kind": "fixed", "discount_value": "10"}],
        })
        assert quote.json()["total"] == "90.00"
        refund = manager.post(f"/admin/sales/{local_sale}/return", data={
            "intent": "confirm", "request_id": str(uuid4()), "quantity": "1", "condition": "resellable",
            "reason": "Manager approved", "expected_refund": "90.00", "expected_tax_refund": "0.00",
        }, follow_redirects=False)
        assert refund.status_code == 303
        assert "Rs 90.00" in manager.get(f"/admin/register/{manager_shift}").text
