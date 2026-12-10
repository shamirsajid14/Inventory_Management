import os

from cryptography.fernet import Fernet
import pytest

from inventory_app.inventory import models
from inventory_app.staff import accounts as staff
from test_checkout_browser import dashboard


@pytest.mark.skipif(not os.getenv("INVENTORY_BROWSER_CHANNEL"), reason="Set INVENTORY_BROWSER_CHANNEL to an installed Chromium browser.")
def test_saved_connection_checkout_in_chrome(dashboard, test_database, monkeypatch):
    api = pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("PAYMENT_MODE", "test")
    monkeypatch.setenv("PAYMENT_SETTINGS_KEY", Fernet.generate_key().decode())
    password = "browser-staff-password"
    for role in staff.ROLES:
        staff.save_account(None, role, role, password, location_ids=[1])
    product = models.add_product("Sandbox purchase item", "100", "1", "0", "")

    with api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ["INVENTORY_BROWSER_CHANNEL"])
        page = browser.new_page()

        def sign_in(username, role):
            page.goto(dashboard + "/sign-in")
            page.get_by_role("radio", name=role.title()).check()
            page.get_by_label("Staff ID").fill(username)
            page.get_by_label("Password").fill(password)
            page.get_by_role("button", name="Sign in", exact=True).click()

        def settings(method):
            nav = page.get_by_role("navigation", name="Main navigation")
            nav.get_by_role("link", name="Payment Settings").click()
            form = page.get_by_role("form", name="Add payment connection")
            form.get_by_label("Payment method").select_option(label=method)
            form.get_by_label("Provider").select_option("test")
            form.get_by_label("Mode").select_option("sandbox")
            form.get_by_label("Webhook signing secret").fill("browser-only-shared-secret")
            form.get_by_role("button", name="Save connection").click()
            region = page.get_by_role("region", name=f"{method} · Sandbox")
            region.get_by_role("button", name="Test Connection").click()
            api.expect(region.get_by_text("Passed", exact=False)).to_be_visible()
            region.get_by_role("button", name="Enable").click()
            api.expect(region.get_by_text("Enabled", exact=True)).to_be_visible()
            api.expect(region.get_by_label("Webhook signing secret")).to_have_value("")
            page.get_by_role("button", name="Sign out", exact=False).click()

        sign_in("cashier", "owner")
        api.expect(page.get_by_role("alert")).to_contain_text("does not match")
        sign_in("manager", "manager")
        api.expect(page.get_by_role("heading", name="Manager portal")).to_be_visible()
        nav = page.get_by_role("navigation", name="Main navigation")
        api.expect(nav.get_by_role("link", name="Staff accounts")).to_have_count(0)
        api.expect(nav.get_by_role("link", name="Taxes & Discounts")).to_have_count(0)
        page.get_by_role("link", name="Sales reports", exact=True).click()
        api.expect(page.get_by_role("heading", name="Sales Reports")).to_be_visible()
        api.expect(page.get_by_text("Gross profit", exact=False)).to_have_count(0)
        settings("Card terminal")
        sign_in("owner", "owner")
        api.expect(page.get_by_role("heading", name="Owner portal")).to_be_visible()
        api.expect(nav.get_by_role("link", name="Taxes & Discounts")).to_be_visible()
        nav.get_by_role("link", name="Staff accounts").click()
        cashier_account = page.get_by_role("form", name="cashier", exact=True)
        api.expect(cashier_account.get_by_label("Main stockroom")).to_be_checked()
        cashier_account.get_by_role("button", name="Save", exact=True).click()
        settings("Wallet/QR")
        sign_in("cashier", "cashier")
        api.expect(page.get_by_role("heading", name="Checkout")).to_be_visible()
        api.expect(nav.get_by_role("link", name="Payment Settings")).to_have_count(0)
        api.expect(nav.get_by_role("link", name="Receipts")).to_be_visible()
        page.get_by_role("link", name="Open a register shift").click()
        page.get_by_label("Starting cash (PKR)").fill("0")
        page.get_by_role("button", name="Open shift").click()
        nav.get_by_role("link", name="Checkout").click()
        code = page.get_by_label("Product or batch code")
        code.fill(f"product:{product.id}")
        code.press("Enter")
        api.expect(page.locator("#checkout-total")).to_have_text("Rs 100.00")
        page.get_by_label("Test card (PKR)").fill("100")
        page.get_by_role("button", name="Confirm sale").click()
        api.expect(page.get_by_role("heading", name="Receipt #", exact=False)).to_be_visible()
        api.expect(page.get_by_text("Card applied", exact=True)).to_be_visible()
        with test_database() as connection:
            assert connection.execute(
                """
                SELECT a.status, a.amount, a.connection_revision_id = c.current_revision
                FROM payment_attempts AS a JOIN payment_connections AS c ON c.method = a.method
                WHERE a.method = 'card'
                """,
            ).fetchall() == [("confirmed", 100, True)]
        receipt_number = page.url.split("/")[-1]
        nav.get_by_role("link", name="Receipts").click()
        page.get_by_label("Receipt number").fill(receipt_number)
        page.get_by_role("button", name="Find receipt").click()
        api.expect(page.get_by_text("1 piece returnable", exact=False)).to_be_visible()
        api.expect(page.get_by_role("link", name="Return", exact=True)).to_have_count(0)
        page.get_by_role("link", name="Reprint receipt").click()
        api.expect(page.get_by_role("heading", name=f"Receipt #{receipt_number}")).to_be_visible()
        browser.close()
