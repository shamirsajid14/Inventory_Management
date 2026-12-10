import csv
import os
from pathlib import Path

import pytest

from inventory_app.inventory import models
from test_checkout_browser import browser_page, dashboard, print_pdf
from test_gross_profit import receive


def receipt_number_in_qr(page, dashboard, number):
    page.add_script_tag(url=dashboard + "/static/vendor/jsQR-1.4.0.js")
    qr = page.get_by_role("img", name=f"QR for receipt {number}")
    return qr.evaluate(
        """async (image) => {
            await image.decode();
            const canvas = document.createElement("canvas");
            canvas.width = image.naturalWidth;
            canvas.height = image.naturalHeight;
            const ctx = canvas.getContext("2d");
            ctx.drawImage(image, 0, 0);
            const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height);
            return window.jsQR(pixels.data, pixels.width, pixels.height).data;
        }"""
    )


@pytest.mark.skipif(not os.getenv("INVENTORY_BROWSER_CHANNEL"), reason="Set INVENTORY_BROWSER_CHANNEL to an installed Chromium browser.")
def test_branded_receipt_and_pricing_browser(dashboard, monkeypatch):
    browser_api = pytest.importorskip("playwright.sync_api")
    expect = browser_api.expect
    monkeypatch.setenv("STORE_NAME", "Corner Store")
    monkeypatch.setenv("STORE_CONTACT", "shop@example.invalid")
    product = models.add_product("Browser tea", "500", "0", "0", "")
    receive(product, "2", "200")

    with browser_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ["INVENTORY_BROWSER_CHANNEL"])
        page = browser_page(browser, dashboard)
        page.goto(dashboard + "/admin/register")
        page.get_by_label("Starting cash (PKR)").fill("0")
        page.get_by_role("button", name="Open shift").click()
        expect(page.get_by_role("heading", name="Shift #", exact=False)).to_be_visible()
        shift = page.url
        nav = page.get_by_role("navigation", name="Main navigation")
        nav.get_by_role("link", name="Taxes & Discounts").click()
        nav_labels = nav.get_by_role("link").all_text_contents()
        nav_labels = [label.strip() for label in nav_labels]
        assert nav_labels.index("Taxes & Discounts") == nav_labels.index("Reorder Suggestions") + 1
        tax = page.get_by_role("form", name="Add tax rate")
        tax.get_by_label("Name").fill("Government Tax")
        tax.get_by_label("Rate (%)").fill("10")
        tax.get_by_label("Default rate").check()
        tax.get_by_role("button", name="Add tax rate").click()
        discount = page.get_by_role("form", name="Add discount preset")
        discount.get_by_label("Name").fill("Tea offer")
        discount.get_by_label("Value").fill("100")
        discount.get_by_role("button", name="Add discount preset").click()

        nav.get_by_role("link", name="Checkout", exact=True).click()
        code = page.get_by_label("Product or batch code")
        code.fill(f"product:{product.id}")
        code.press("Enter")
        page.get_by_label("Quantity of Browser tea (piece)").fill("2")
        page.get_by_label("Discount type for Browser tea").select_option("fixed")
        manual = page.get_by_label("Discount value for Browser tea")
        manual.fill("50")
        expect(page.locator("#checkout-discount")).to_have_text("Rs 50.00")
        page.get_by_label("Discount preset for Browser tea").select_option(label="Tea offer · Rs 100.00")
        expect(manual).to_be_disabled()
        for key, amount in (("subtotal", "1,000.00"), ("discount", "100.00"), ("tax", "90.00"), ("total", "990.00")):
            expect(page.locator(f"#checkout-{key}")).to_have_text(f"Rs {amount}")
        page.get_by_label("Cash tendered (PKR)").fill("1000")
        page.get_by_role("button", name="Confirm sale").click()
        expect(page.get_by_role("heading", name="Receipt #", exact=False)).to_be_visible()
        number = page.url.rsplit("/", 1)[-1]

        def check_receipt(width, height):
            expect(page.get_by_text("Corner Store", exact=True)).to_be_visible()
            expect(page.get_by_text("shop@example.invalid", exact=True)).to_be_visible()
            expect(page.get_by_text("Government Tax (10.00%)", exact=True)).to_be_visible()
            expect(page.get_by_text("Tea offer", exact=True)).to_be_visible()
            expect(page.locator(".receipt-reference strong")).to_have_text(number)
            expect(page.locator(".receipt-final dd")).to_have_text("Rs 990.00")
            expect(page.locator(".receipt-totals div").filter(has_text="Cash received").locator("dd")).to_have_text("Rs 1,000.00")
            expect(page.locator(".receipt-totals div").filter(has_text="Change").locator("dd")).to_have_text("Rs 10.00")
            assert receipt_number_in_qr(page, dashboard, number) == number
            print_pdf(page, width, height)

        check_receipt(595.28, 841.89)
        nav.get_by_role("link", name="Taxes & Discounts").click()
        tax = page.get_by_role("form", name="Edit Government Tax")
        tax.get_by_label("Name").fill("Later tax")
        tax.get_by_label("Rate (%)").fill("25")
        tax.get_by_role("button", name="Save").click()
        discount = page.get_by_role("form", name="Edit Tea offer")
        discount.get_by_label("Name").fill("Later offer")
        discount.get_by_label("Value").fill("50")
        discount.get_by_role("button", name="Save").click()
        nav.get_by_role("link", name="Checkout", exact=True).click()
        page.get_by_role("link", name=f"Reprint receipt #{number}").click()
        check_receipt(226.77, 510.24)

        nav.get_by_role("link", name="Sales", exact=True).click()
        page.get_by_label("Receipt number").fill(number)
        page.get_by_role("button", name="Find receipt").click()
        page.get_by_role("row").filter(has_text="Browser tea").get_by_role("link", name="Return", exact=True).click()
        page.get_by_label("Return quantity (piece)").fill("1")
        page.get_by_label("Condition").select_option("resellable")
        page.get_by_label("Reason").fill("Unopened")
        page.get_by_role("button", name="Preview refund").click()
        expect(page.get_by_text("Rs 495.00 refund")).to_be_visible()
        expect(page.get_by_text("Includes Rs 45.00 tax", exact=True)).to_be_visible()
        page.get_by_role("button", name="Confirm return").click()
        expect(page.get_by_text("Return recorded.", exact=False)).to_be_visible()

        page.goto(dashboard + "/admin/sales/reports")
        expect(page.get_by_role("columnheader", name="Tax collected (PKR)").first).to_be_visible()
        with page.expect_download() as exported:
            page.get_by_role("link", name="Export CSV").click()
        csv_path = Path(exported.value.path())
        rows = list(csv.DictReader(csv_path.read_text(encoding="utf-8-sig").splitlines()))
        total = next(row for row in rows if row["Group"] == "Total")
        assert (total["Tax collected (PKR)"], total["Tax refunded (PKR)"], total["Gross profit (PKR)"]) == (
            "90.00", "45.00", "250.00",
        )
        page.goto(shift)
        expect(page.get_by_text("Rs 990.00", exact=True)).to_be_visible()
        assert page.get_by_text("Rs 495.00", exact=True).count() == 2
        browser.close()
