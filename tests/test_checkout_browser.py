import os
import re
import socket
from contextlib import contextmanager
from datetime import timedelta
from threading import Thread
from time import monotonic, sleep

import pytest
import uvicorn

from inventory_app.web import app
from inventory_app.inventory import models
from conftest import TEST_SESSION
from test_gross_profit import receive
from test_stock_batches import batch_order


def browser_page(browser, dashboard):
    page = browser.new_page()
    page.context.add_cookies([{"name": "inventory_session", "value": TEST_SESSION, "url": dashboard}])
    return page


@contextmanager
def serve_dashboard():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 10
            while not server.started:
                if monotonic() >= deadline or not worker.is_alive():
                    pytest.fail("The isolated browser test dashboard did not start.")
                sleep(0.05)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            worker.join(timeout=10)


@pytest.fixture
def dashboard():
    with serve_dashboard() as url:
        yield url


def print_pdf(page, width, height):
    page.evaluate("window.print = () => { window.printInvoked = true; }")
    page.get_by_role("button", name="Print", exact=False).click()
    page.wait_for_function("window.printInvoked === true")
    pdf = page.pdf(prefer_css_page_size=True)
    boxes = re.findall(rb"/MediaBox\s*\[0 0 ([\d.]+) ([\d.]+)\]", pdf)
    assert len(re.findall(rb"/Type /Page\b", pdf)) == len(boxes) == 1
    assert float(boxes[0][0]) == pytest.approx(width, abs=2)
    assert float(boxes[0][1]) == pytest.approx(height, abs=2)
    return pdf


@pytest.mark.skipif(not os.getenv("INVENTORY_BROWSER_CHANNEL"), reason="Set INVENTORY_BROWSER_CHANNEL to an installed Chromium browser.")
def test_checkout_browser_workflow(dashboard, test_database, monkeypatch):
    browser_api = pytest.importorskip("playwright.sync_api")
    expect = browser_api.expect
    monkeypatch.setenv("STORE_NAME", "Browser Demo Grocery")
    monkeypatch.setenv("STORE_CONTACT", "bakery@example.invalid")
    eggs = models.add_product("Browser eggs", "120", "0", "0", "", "dozen")
    rice = models.add_product("Browser rice", "100", "0", "0", "", "kg")
    receive(eggs, "4", "80")
    receive(rice, "3", "40")

    with browser_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ["INVENTORY_BROWSER_CHANNEL"])
        page = browser_page(browser, dashboard)
        egg_label = None
        for layout, dimensions in (("a4", (595.28, 841.89)), ("single", (184.25, 127.56))):
            page.goto(dashboard + "/admin/products/labels")
            page.get_by_label("Print layout").select_option(layout)
            page.get_by_label(f"Select {eggs.name}").check()
            page.get_by_role("button", name="Preview labels").click()
            image = page.get_by_role("img", name=f"QR for product {eggs.id}")
            page.wait_for_function("Array.from(document.images).every(img => img.complete && img.naturalWidth)")
            egg_label = image.get_attribute("src")
            print_pdf(page, *dimensions)

        page.goto(dashboard + "/admin/register")
        page.get_by_label("Starting cash (PKR)").fill("500")
        page.get_by_role("button", name="Open shift").click()
        expect(page.get_by_role("heading", name="Shift #", exact=False)).to_be_visible()
        shift_url = page.url
        page.goto(dashboard + "/admin/checkout")
        page.evaluate(
            """(imageUrl) => {
                const realInterval = window.setInterval;
                const realTimeout = window.setTimeout;
                window.setTimeout = (fn, delay, ...args) =>
                    realTimeout(fn, delay === 15000 && window.testTimeout ? 700 : delay, ...args);
                // Deliver repeated callbacks for the same frame, including after the first callback stops the camera.
                window.setInterval = (fn, delay) => realInterval(() => {
                    fn();
                    if (delay === 140) { fn(); fn(); }
                }, delay);
                window.scannedTracks = [];
                Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: {
                    getUserMedia: async () => {
                        if (window.denyCamera) throw new DOMException("Denied", "NotAllowedError");
                        const canvas = document.createElement("canvas");
                        canvas.width = 640;
                        canvas.height = 480;
                        const ctx = canvas.getContext("2d");
                        const img = new Image();
                        img.src = imageUrl;
                        await img.decode();
                        const stream = canvas.captureStream(15);
                        window.scannedTracks.push(stream.getVideoTracks()[0]);
                        const timer = setInterval(() => {
                            if (!stream.active) return clearInterval(timer);
                            ctx.fillStyle = "white";
                            ctx.fillRect(0, 0, 640, 480);
                            if (!window.blankCamera) ctx.drawImage(img, 160, 80, 320, 320);
                        }, 70);
                        return stream;
                    },
                }});
            }""",
            egg_label,
        )
        page.evaluate("window.denyCamera = true")
        page.get_by_role("button", name="Scan with camera").click()
        expect(page.locator("#camera-status")).to_contain_text("Camera permission denied")
        page.evaluate("window.denyCamera = false; window.blankCamera = true;")
        page.get_by_role("button", name="Scan with camera").click()
        expect(page.locator("#camera-status")).to_contain_text("Camera ready")
        page.get_by_role("button", name="Enter code manually").click()
        code = page.locator("#checkout-code")
        expect(code).to_be_focused()
        assert page.evaluate("window.scannedTracks.at(-1).readyState") == "ended"
        page.evaluate("window.testTimeout = true")
        page.get_by_role("button", name="Scan with camera").click()
        expect(page.locator("#camera-status")).to_contain_text("Scan timed out")
        assert page.evaluate("window.scannedTracks.at(-1).readyState") == "ended"
        page.evaluate("window.testTimeout = false; window.blankCamera = false;")
        egg_quantity = page.get_by_label(f"Quantity of {eggs.name} (dozen)")
        for quantity in ("1", "2"):
            page.get_by_role("button", name="Scan with camera").click()
            expect(page.locator("#camera-status")).to_contain_text("Code read.")
            expect(egg_quantity).to_have_value(quantity)
            expect(page.locator("#checkout-last-added")).to_contain_text(f"{quantity} dozen in cart")
            expect(code).to_be_focused()
            assert page.evaluate("window.scannedTracks.at(-1).readyState") == "ended"
        page.get_by_label("Look up by").select_option("id")
        code.fill(str(rice.id))
        code.press("Enter")
        rice_quantity = page.get_by_label(f"Quantity of {rice.name} (kg)")
        rice_quantity.fill("0.5")
        expect(rice_quantity).to_be_focused()
        page.get_by_label("Look up by").select_option("code")
        code.fill("000-unknown")
        code.press("Enter")
        expect(page.locator("#checkout-lookup-error")).to_contain_text("No product matches")
        expect(egg_quantity).to_have_value("2")
        expect(rice_quantity).to_have_value("0.5")
        page.get_by_label(f"Discount type for {eggs.name}").select_option("percent")
        page.get_by_label(f"Discount value for {eggs.name}").fill("10")
        expect(page.locator("#checkout-total")).to_have_text("Rs 266.00")
        page.get_by_label("Cash tendered (PKR)").fill("300")
        page.get_by_role("button", name="Confirm sale").click()
        expect(page.get_by_role("heading", name="Receipt #", exact=False)).to_be_visible()
        receipt_number = page.url.rsplit("/", 1)[-1]
        for label in ("Browser Demo Grocery", "bakery@example.invalid", "Rs 34.00", "Rs 266.00"):
            expect(page.get_by_text(label, exact=True)).to_be_visible()
        print_pdf(page, 595.28, 841.89)
        page.get_by_role("link", name="Back to checkout").click()
        page.get_by_role("link", name=f"Reprint receipt #{receipt_number}").click()
        assert page.url.endswith(f"/receipts/{receipt_number}?layout=narrow")
        print_pdf(page, 226.77, 510.24)
        with test_database() as connection:
            assert connection.execute("SELECT count(*) FROM pos_receipts").fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM sales").fetchone()[0] == 2
        page.goto(dashboard + "/admin/sales")
        page.get_by_label("Receipt number").fill(receipt_number)
        page.get_by_role("button", name="Find receipt").click()
        expect(page.get_by_role("row").filter(has_text=rice.name)).to_contain_text("0.5 kg returnable")
        egg_sale = page.get_by_role("row").filter(has_text=eggs.name)
        egg_sale.get_by_role("link", name="Return", exact=True).click()
        page.get_by_label("Return quantity (dozen)").fill("0.5")
        page.get_by_label("Condition").select_option("resellable")
        page.get_by_label("Reason").fill("Partial return")
        page.get_by_role("button", name="Preview refund").click()
        expect(page.get_by_text("Rs 54.00 refund")).to_be_visible()
        page.get_by_role("button", name="Confirm return").click()
        expect(page.get_by_text("Return recorded.", exact=False)).to_be_visible()
        page.get_by_role("link", name=f"Back to receipt #{receipt_number}").click()
        expect(egg_sale).to_contain_text("0.5 dozen returned")
        expect(egg_sale).to_contain_text("1.5 dozen returnable")
        page.goto(shift_url)
        expect(page.get_by_text("Rs 712.00", exact=True)).to_be_visible()
        page.get_by_label("Counted cash (PKR)").fill("710")
        page.get_by_role("button", name="Close shift").click()
        expect(page.get_by_text("Rs -2.00", exact=True)).to_be_visible()
        browser.close()


def verify_batch_checkout(page, dashboard, *, name="Browser batch milk"):
    from playwright.sync_api import expect

    product = models.add_product(name, "100", "0", "0", "")
    order_id = batch_order(product, "7")
    order_url = f"{dashboard}/admin/purchase-orders/{order_id}"
    today = models.pakistan_today()
    expired_on, valid_on = today - timedelta(days=1), today + timedelta(days=5)
    page.goto(order_url)
    for quantity, number, expiry in (("3", "CAM-PAST", expired_on), ("4", "CAM-FRESH", valid_on)):
        page.get_by_label(f"Quantity received for {name} in piece").fill(quantity)
        page.get_by_label(f"Batch number for {name}").fill(number)
        page.get_by_label(f"Expiry date for {name}").fill(expiry.isoformat())
        page.get_by_role("button", name="Record delivery").click()
        expect(page.get_by_text("Delivery recorded.", exact=True)).to_be_visible()

    expired, valid = models.checkout_lookup(f"product:{product.id}", "code")["batches"]
    sources = []
    for batch in (expired, valid):
        page.goto(f"{dashboard}/admin/batches/{batch['id']}/label")
        expect(page.get_by_text(batch["code"], exact=True)).to_be_visible()
        expect(page.get_by_text(batch["expires_on"].isoformat(), exact=True)).to_be_visible()
        image = page.get_by_role("img", name=f"QR for {batch['code']}")
        page.wait_for_function("Array.from(document.images).every(img => img.complete && img.naturalWidth)")
        sources.append(image.get_attribute("src"))
    print_pdf(page, 184.25, 127.56)

    page.goto(dashboard + "/admin/register")
    if page.get_by_role("button", name="Open shift").count():
        page.get_by_label("Starting cash (PKR)").fill("0")
        page.get_by_role("button", name="Open shift").click()
    expect(page.get_by_role("heading", name="Shift #", exact=False)).to_be_visible()
    shift_url = page.url
    page.add_init_script(
        """Object.defineProperty(navigator, "mediaDevices", {configurable: true, value: {
            getUserMedia: async () => {
                const canvas = document.createElement("canvas");
                canvas.width = 640;
                canvas.height = 480;
                const context = canvas.getContext("2d");
                const image = new Image();
                image.src = window.testQrSource;
                await image.decode();
                const stream = canvas.captureStream(15);
                const timer = setInterval(() => {
                    if (!stream.active) return clearInterval(timer);
                    context.fillStyle = "white";
                    context.fillRect(0, 0, 640, 480);
                    context.drawImage(image, 160, 80, 320, 320);
                }, 70);
                return stream;
            },
        }});"""
    )
    page.goto(dashboard + "/admin/checkout")

    def scan(source):
        page.evaluate("(source) => { window.testQrSource = source; }", source)
        page.get_by_role("button", name="Scan with camera").click()
        expect(page.locator("#camera-status")).to_contain_text("Code read.")

    alert = page.locator("#checkout-batches").get_by_role("alert")
    cart = page.locator("#cart-lines")
    scan(f"/admin/products/{product.id}/qr.png")
    expect(alert).to_have_text(f"Batch CAM-PAST expired on {expired_on.isoformat()}.")
    assert alert.evaluate("(element) => getComputedStyle(element).color") == "rgb(130, 37, 48)"
    expect(page.get_by_text("Select or scan the batch printed on the item.")).to_be_visible()
    expect(page.get_by_text(f"CAM-FRESH · 4 pieces remaining · {valid_on.isoformat()}")).to_be_visible()
    expect(cart.get_by_role("row")).to_have_count(0)
    page.get_by_role("button", name="Select batch CAM-FRESH").click()
    expect(cart.get_by_role("row")).to_have_count(1)
    cart.get_by_role("button", name="Remove").click()

    scan(sources[0])
    expect(alert).to_have_text(f"Batch CAM-PAST expired on {expired_on.isoformat()}.")
    expect(cart.get_by_role("row")).to_have_count(0)
    scan(sources[1])
    expect(cart.get_by_role("row")).to_have_count(1)
    expect(cart.get_by_text(f"CAM-FRESH · {valid_on.isoformat()}")).to_be_visible()
    expect(page.get_by_label(f"Quantity of {name}, batch CAM-FRESH (piece)")).to_have_value("1")
    page.get_by_label("Cash tendered (PKR)").fill("100")
    page.get_by_role("button", name="Confirm sale").click()
    expect(page.get_by_role("heading", name="Receipt #", exact=False)).to_be_visible()
    expect(page.get_by_text(f"{name} · CAM-FRESH", exact=True)).to_be_visible()
    assert models.get_stock_batch(expired["id"])["remaining"] == 3
    assert models.get_stock_batch(valid["id"])["remaining"] == 3
    assert models.get_product(product.id).quantity == 6

    page.get_by_role("link", name="Back to checkout").click()
    field = page.get_by_label("Product or batch code")
    field.fill(valid["code"])
    field.press("Enter")
    expect(cart.get_by_text(f"CAM-FRESH · {valid_on.isoformat()}")).to_be_visible()
    expect(page.get_by_text(f"CAM-FRESH · 3 pieces remaining · {valid_on.isoformat()}")).to_be_visible()

    return product.id, expired, valid, shift_url


@pytest.mark.skipif(not os.getenv("INVENTORY_BROWSER_CHANNEL"), reason="Set INVENTORY_BROWSER_CHANNEL to an installed Chromium browser.")
def test_batch_checkout_browser(dashboard):
    browser_api = pytest.importorskip("playwright.sync_api")
    with browser_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ["INVENTORY_BROWSER_CHANNEL"])
        verify_batch_checkout(browser_page(browser, dashboard), dashboard)
        browser.close()
