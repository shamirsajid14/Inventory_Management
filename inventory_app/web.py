from re import search
from base64 import b64encode
import csv
from hashlib import sha256
from dataclasses import dataclass
from datetime import date, datetime
from io import StringIO
from os import getenv
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode
from uuid import UUID, uuid4
from psycopg import sql
from psycopg.errors import ForeignKeyViolation
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from inventory_app.inventory import models
from inventory_app.payments import cash_register
from inventory_app.checkout import pos
from inventory_app.checkout import pricing
from inventory_app.staff import accounts as staff
from inventory_app.payments import service as payments
from inventory_app.payments import providers as payment_providers
from inventory_app.payments import connections as payment_connections
from inventory_app.inventory import stock_counts
from inventory_app.inventory import stock_transfers
from inventory_app.database import staff_id, staff_locations
from inventory_app.checkout.qr_labels import batch_qr_payload, make_product_qr, product_qr_payload
from inventory_app.inventory.models import add_supplier, list_suppliers
from inventory_app.inventory import reorder
from inventory_app.reports import build_report, report_dates


ROOT = Path(__file__).resolve().parents[1]
app = FastAPI(title="Inventory Admin")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")
templates.env.filters["quantity"] = models.quantity_label
templates.env.filters["money"] = lambda amount: f"Rs {amount:,.2f}"

SECTIONS = {"/admin": "Dashboard", "/admin/products": "Products", "/admin/stock": "Stock"}
SORT_LABELS = {
    "name": "Name A–Z", "id": "Product ID", "newest": "Newest first", "price-high": "Price high to low",
    "price-low": "Price low to high", "stock-low": "Lowest stock",
}
ACTION_LABELS = {
    "new": "Add product", "add-category": "Add category", "view": "Product details", "edit": "Edit product",
    "add-stock": "Add stock", "remove-stock": "Remove stock", "sale": "Record sale",
    "delete": "Delete product", "history": "Stock History", "restock": "Restock",
}


PURCHASE_ORDERS = "/admin/purchase-orders"
REORDER_URL = "/admin/reorder-suggestions"
PRICING_URL = "/admin/taxes-discounts"
PAYMENT_SETTINGS_URL = "/admin/payment-settings"
PURCHASE_STATUSES = {
    "draft": "Draft", "ordered": "Ordered", "partially_received": "Partially received",
    "received": "Received", "cancelled": "Cancelled",
}


def page_number(raw):
    return max(1, int(raw)) if raw and raw.isascii() and raw.isdecimal() and len(raw) < 10 else 1


@dataclass(frozen=True)
class ProductFilters:
    path: str
    search: str
    category: str
    unit: str
    low: bool
    sort: str
    page: int

    @classmethod
    def from_request(cls, request):
        query = request.query_params
        unit, sort = query.get("unit", ""), query.get("sort", "")
        return cls(
            request.url.path, query.get("q", "").strip()[:100],
            query.get("category", "").strip()[:100], unit if unit in models.UNIT_STEPS else "",
            query.get("low") == "1", sort if sort in models.SORTS else "name",
            page_number(query.get("page")),
        )

    def url(self, **updates):
        params = {
            "q": self.search, "category": self.category, "unit": self.unit,
            "low": "1" if self.low else "", "sort": self.sort if self.sort != "name" else "",
            "page": self.page,
        }
        params.update(updates)
        if params["page"] == 1:
            del params["page"]
        query = urlencode({key: value for key, value in params.items() if value})
        return f"{self.path}?{query}" if query else self.path


def render(request, template, context, status=200):
    return templates.TemplateResponse(
        request=request, name=template, context=context, status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def required_role(path, method):
    if path == "/admin/owner" or path.startswith(("/admin/staff", "/admin/audit", PRICING_URL, "/admin/sales/gross-profit")):
        return "owner"
    if path == LOCATIONS_URL and method == "POST":
        return "owner"
    if path.startswith(("/admin/checkout", "/api/payments/checkouts", "/admin/register")):
        return "cashier"
    if method == "GET" and path == "/admin/sales":
        return "cashier"
    return "manager"


def needs_location_assignment(request, path):
    return request.state.staff.role == "manager" and not request.state.location_ids and not (
        path in {"/admin/manager", "/sign-out"} or path == PAYMENT_SETTINGS_URL or path.startswith(PAYMENT_SETTINGS_URL + "/")
    )


def can_navigate(request, path):
    return request.state.staff and request.state.staff.can(required_role(path, "GET")) and not needs_location_assignment(request, path)


templates.env.globals["can_navigate"] = can_navigate
templates.env.globals["staff_home"] = staff.LANDINGS


@app.middleware("http")
async def authorize_staff(request, call_next):
    path = request.url.path
    request.state.staff = None
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"detail": "Submit this form from the inventory dashboard."}, status_code=403)
    if path.startswith("/api/payments/webhooks/"):
        return await call_next(request)
    if not (path == "/admin" or path.startswith(("/admin/", "/api/")) or path == "/sign-out"):
        return await call_next(request)
    account = await run_in_threadpool(staff.session_staff, request.cookies.get(staff.SESSION_COOKIE))
    if account is None:
        if request.method == "GET" and not path.startswith("/api/"):
            return RedirectResponse("/sign-in", status_code=303)
        return JSONResponse({"detail": "Sign in to continue."}, status_code=401)
    if path != "/sign-out" and not account.can(required_role(path.rstrip("/"), request.method)):
        return JSONResponse({"detail": "Your staff role cannot access this action."}, status_code=403)
    request.state.staff = account
    request.state.location_ids = await run_in_threadpool(staff.location_ids, account)
    if needs_location_assignment(request, path.rstrip("/")):
        return JSONResponse({"detail": "Ask an Owner to assign a stock location."}, status_code=403)
    context = staff_id.set(account.id)
    locations_context = staff_locations.set(request.state.location_ids)
    try:
        return await call_next(request)
    finally:
        staff_locations.reset(locations_context)
        staff_id.reset(context)


def scoped_locations(request):
    allowed = request.state.location_ids
    return [location for location in models.stock_locations() if allowed is None or location["id"] in allowed]


def check_location(request, location_id):
    allowed = request.state.location_ids
    if allowed is not None and location_id not in allowed:
        raise HTTPException(403, "This stock location is outside your assignment.")
    return location_id


def selected_location(request, location_id=None):
    if location_id is None:
        locations = scoped_locations(request)
        if not locations:
            raise HTTPException(403, "Ask an Owner to assign a stock location.")
        location_id = locations[0]["id"]
    return check_location(request, location_id)


def check_record_locations(request, table, key, value, *columns):
    allowed = request.state.location_ids
    if allowed is None:
        return
    with models.connect_db() as connection:
        row = connection.execute(
            sql.SQL("SELECT {} FROM {} WHERE {} = %s").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table), sql.Identifier(key),
            ), (value,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Record not found.")
    for location_id in row:
        check_location(request, location_id)


def check_cart(request, cart):
    check_location(request, cart.location_id)
    if not request.state.staff.can("manager") and any(item.discount_kind or item.discount_value.strip() for item in cart.items):
        raise HTTPException(403, "A Manager or Owner must apply manual discounts.")
    if hasattr(cart, "shift_id"):
        shift = checked_shift(request, cart.shift_id)
        if shift["opened_by"] not in (None, request.state.staff.id):
            raise HTTPException(403, "Use your own register shift for checkout.")
        if shift["location_id"] != cart.location_id:
            raise HTTPException(403, "The register shift belongs to a different location.")


def checked_shift(request, shift_id):
    if not 0 < shift_id <= models.MAX_BATCH_ID:
        raise HTTPException(404, "Shift not found.")
    shift = cash_register.get_shift(shift_id)
    if not shift:
        raise HTTPException(404, "Shift not found.")
    check_location(request, shift["location_id"])
    if request.state.staff.role == "cashier" and shift["opened_by"] != request.state.staff.id:
        raise HTTPException(403, "This register shift belongs to another staff member.")
    return shift


def check_refund_request(request, request_id):
    if request.state.location_ids is None:
        return
    with models.connect_db() as connection:
        row = connection.execute(
            """SELECT s.location_id FROM payment_return_requests AS r
               JOIN sales AS s ON s.id = r.sale_id WHERE r.id = %s""", (request_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Refund request not found.")
    check_location(request, row[0])


@app.get("/")
def home():
    return RedirectResponse(url="/admin")


@app.get("/admin/suppliers", response_class=HTMLResponse)
def suppliers_page(request: Request,q:str =""):
    search =q.strip()[:150]
    return render(request,"suppliers.html",{
        "section":"suppliers",
        "suppliers":list_suppliers(search),
        "search":search,
    })
@app.get("/admin/suppliers/{supplier_id}/edit", response_class=HTMLResponse)
def edit_supplier_page(request: Request, supplier_id: int):
    supplier = models.get_supplier(supplier_id)
    if supplier is None:
        raise HTTPException(status_code=404, detail="Supplier not found.")

    return render(request, "supplier_edit.html", {
        "section": "Suppliers",
        "supplier": supplier,
        "linked_products": models.list_supplier_products(supplier_id),
        "product_options": models.get_products(),
    })

@app.get("/api/products")
def list_products(request: Request):
    products = [
        {
            "id": product_id, "name": name, "price": f"{price:.2f}", "quantity": quantity,
            "min_stock": minimum, "category": category, "unit": unit,
        }
        for product_id, name, price, quantity, minimum, category, unit in models.get_products(request.state.location_ids)
    ]
    return {"Total": len(products), "Products": products}

@app.get("/admin/checkout", response_class=HTMLResponse)
def checkout_page(request: Request, code: str = "", mode: str = "code", location_id: int | None = None):
    code = code.strip()
    locations = scoped_locations(request)
    if not locations and location_id is None:
        return render(request, "checkout.html", {"section": "Checkout", "unassigned": True})
    location_id = selected_location(request, location_id)
    account = request.state.staff
    shifts = cash_register.list_shifts([location_id])
    shift_id = next((s["id"] for s in shifts if s["closed_at"] is None and s["opened_by"] == account.id), None)
    if shift_id is None and account.can("manager"):
        shift_id = next((s["id"] for s in shifts if s["closed_at"] is None and s["opened_by"] is None), None)
    if location_id not in {location["id"] for location in locations}:
        raise HTTPException(404, "Choose an existing stock location.")
    product = models.checkout_lookup(code, mode, location_id) if code else None

    return render(request, "checkout.html", {
        "section": "Checkout",
        "code": code,
        "product": product, "mode": mode, "request_id": uuid4(), "receipts": pos.receipts([location_id]),
        "shift_id": shift_id,
        "presets": pricing.available_presets(),
        "locations": locations, "location_id": location_id,
        "payment_options": payment_connections.checkout_options(allow_fallback=account.role != "cashier"),
    })

class CartItem(BaseModel):
    product_id: int = Field(gt=0, le=2_147_483_647)
    batch_id: int | None = Field(default=None, gt=0, le=models.MAX_BATCH_ID)
    quantity: str = Field(max_length=32)
    discount_kind: Literal["", "fixed", "percent"] = ""
    discount_value: str = Field(default="", max_length=32)
    discount_preset_id: int | None = Field(default=None, gt=0, le=2_147_483_647)


class Cart(BaseModel):
    items: list[CartItem] = Field(min_length=1, max_length=100)
    location_id: int = Field(default=models.DEFAULT_LOCATION, gt=0, le=2_147_483_647)


class Checkout(Cart):
    request_id: UUID
    expected_total: str = Field(max_length=24)
    shift_id: int = Field(gt=0, le=9_223_372_036_854_775_807)
    cash_tendered: str = Field(max_length=32)


class PaymentTender(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["cash", "card", "wallet"]
    amount: str = Field(max_length=32)
    provider: str = Field(default="test", pattern=r"^[a-z][a-z0-9_-]{0,30}$")
    scenario: Literal["approve", "decline", "timeout", "late"] = "approve"


class PaymentCheckout(Cart):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    expected_total: str = Field(max_length=24)
    shift_id: int = Field(gt=0, le=models.MAX_BATCH_ID)
    cash_tendered: str | None = Field(default=None, max_length=32)
    payments: list[PaymentTender] = Field(min_length=1, max_length=3)


class PaymentEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    attempt_id: UUID
    checkout_id: UUID
    amount: str = Field(max_length=32)
    currency: Literal["PKR"]
    status: Literal["confirmed", "declined", "pending", "timed_out"]
    provider_reference: str | None = Field(default=None, min_length=1, max_length=120)


class PaymentReturn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    sale_id: int = Field(gt=0, le=2_147_483_647)
    quantity: str = Field(max_length=32)
    condition: Literal["resellable", "damaged"]
    reason: str = Field(min_length=1, max_length=250)
    amounts: dict[Literal["cash", "card", "wallet"], str] | None = None
    expected_refund: str | None = Field(default=None, max_length=32)
    expected_tax_refund: str | None = Field(default=None, max_length=32)


@app.exception_handler(RequestValidationError)
async def inventory_validation_error(request: Request, error: RequestValidationError):
    if request.url.path.startswith("/api/payments/"):
        return JSONResponse({"detail": "Invalid payment request."}, status_code=422)
    return await request_validation_exception_handler(request, error)


def payment_action(action, *args):
    try:
        return action(*args)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None


def check_payment_checkout_scope(request, checkout_id):
    check_record_locations(request, "payment_checkouts", "id", checkout_id, "location_id")
    if request.state.staff.role == "cashier":
        with models.connect_db() as connection:
            row = connection.execute("SELECT staff_id FROM payment_checkouts WHERE id = %s", (checkout_id,)).fetchone()
        if row is None or row[0] != request.state.staff.id:
            raise HTTPException(403, "This checkout belongs to another staff member.")


@app.post("/api/payments/checkouts")
def start_payment_checkout(request: Request, checkout: PaymentCheckout):
    check_cart(request, checkout)
    return payment_action(payments.create_checkout, checkout, request.state.staff.role != "cashier")


@app.get("/api/payments/checkouts/{checkout_id}")
def payment_checkout_status(request: Request, checkout_id: UUID):
    check_payment_checkout_scope(request, checkout_id)
    return payment_action(payments.checkout_status, checkout_id)


@app.post("/api/payments/checkouts/{checkout_id}/check")
def check_payment_checkout(request: Request, checkout_id: UUID):
    check_payment_checkout_scope(request, checkout_id)
    return payment_action(payments.refresh_checkout, checkout_id)


@app.post("/api/payments/webhooks/{provider}")
async def payment_webhook(request: Request, provider: str):
    return await handle_payment_webhook(request, provider)


@app.post("/api/payments/webhooks/{provider}/{revision_id}")
async def payment_connection_webhook(request: Request, provider: str, revision_id: int):
    if not 0 < revision_id <= models.MAX_BATCH_ID:
        raise HTTPException(404, "Payment connection revision not found.")
    return await handle_payment_webhook(request, provider, revision_id)


async def handle_payment_webhook(request, provider, revision_id=None):
    adapter = await run_in_threadpool(payment_action, payment_connections.attempt_adapter, provider, revision_id)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16 * 1024:
            raise HTTPException(413, "Payment notification is too large.")
        body.extend(chunk)
    normalized = payment_action(adapter.notification, bytes(body), request.headers)
    try:
        event = PaymentEvent.model_validate(normalized)
    except ValidationError:
        raise HTTPException(422, "Invalid payment notification.") from None
    return await run_in_threadpool(
        payment_action, payments.provider_event, provider, event, sha256(body).hexdigest(), revision_id,
    )


@app.post("/api/payments/refunds")
def start_payment_refund(request: Request, refund: PaymentReturn):
    check_record_locations(request, "sales", "id", refund.sale_id, "location_id")
    return payment_action(payments.start_refund, refund)


@app.get("/api/payments/refunds/{request_id}")
def payment_refund_status(request: Request, request_id: UUID):
    check_refund_request(request, request_id)
    return payment_action(payments.refund_status, request_id)


@app.post("/api/payments/refunds/{request_id}/check")
def check_payment_refund(request: Request, request_id: UUID):
    check_refund_request(request, request_id)
    return payment_action(payments.refresh_refund, request_id)


@app.get("/admin/checkout/lookup")
def checkout_lookup(request: Request, code: str, mode: str = "code", location_id: int | None = None):
    location_id = selected_location(request, location_id)
    try:
        product = models.checkout_lookup(code, mode, location_id)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    if product is None:
        raise HTTPException(404, "No product matches that code. Check the label and try again.")
    return {
        **product, "price": str(product["price"]), "quantity": str(product["quantity"]),
        "step": str(models.UNIT_STEPS[product["unit"]]),
    }


@app.post("/admin/checkout/quote")
def checkout_quote(request: Request, cart: Cart):
    check_cart(request, cart)
    try:
        lines, total = pos.quote(cart.items, cart.location_id)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return {
        "lines": {line.key: format(line.total, ".2f") for line in lines},
        "discounts": {line.key: format(line.discount, ".2f") for line in lines},
        "taxes": {
            line.key: {"amount": format(line.tax, ".2f"), "label": line.tax_rate.label if line.tax_rate else None,
                       "rate": format(line.tax_rate.rate, ".2f") if line.tax_rate else None}
            for line in lines
        },
        "subtotal": format(sum(line.gross for line in lines), ".2f"),
        "discount": format(sum(line.discount for line in lines), ".2f"),
        "tax": format(sum(line.tax for line in lines), ".2f"),
        "total": format(total, ".2f"),
    }


@app.post("/admin/checkout")
def confirm_checkout(request: Request, checkout: Checkout):
    check_cart(request, checkout)
    try:
        receipt_id = pos.checkout(
            checkout.items, checkout.request_id, checkout.expected_total, checkout.shift_id, checkout.cash_tendered,
            checkout.location_id,
        )
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return {"receipt_url": f"/admin/checkout/receipts/{receipt_id}"}


@app.get("/admin/checkout/receipts/{receipt_id}", response_class=HTMLResponse)
def receipt_page(request: Request, receipt_id: int, layout: Literal["standard", "narrow"] = "standard"):
    if not 0 < receipt_id <= 9_223_372_036_854_775_807:
        raise HTTPException(404, "Receipt not found.")
    try:
        check_record_locations(request, "pos_receipts", "document_number", receipt_id, "location_id")
        receipt, lines = pos.receipt(receipt_id)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return render(request, "receipt.html", {
        "section": "Checkout", "receipt": receipt, "lines": lines, "layout": layout,
        "store_name": getenv("STORE_NAME", "").strip() or "Inventory Store",
        "store_contact": getenv("STORE_CONTACT", "").strip(),
        "receipt_qr": b64encode(make_product_qr(str(receipt_id))).decode("ascii"),
    })


def action_from_request(request):
    action = request.query_params.get("action")
    if action not in ACTION_LABELS:
        raise HTTPException(404, "Inventory action not found.")
    if action in {"new", "add-category"}:
        return action, None
    raw = request.query_params.get("id", "")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10 or not 1 <= int(raw) <= 2_147_483_647:
        raise HTTPException(404, "Product not found.")
    return action, int(raw)


def product_context(request, filters):
    return {
        "section": SECTIONS[filters.path], "filters": filters,
        "categories": models.get_product_categories(), "unit_steps": models.UNIT_STEPS,
        "sort_labels": SORT_LABELS, "notice": request.query_params.get("notice", "")[:250],
    }


def render_products(request, filters, context, status=200):
    context["results"] = models.get_product_page(
        search=filters.search, category=filters.category, unit=filters.unit,
        low=filters.low, sort=filters.sort, page=filters.page, location_ids=request.state.location_ids,
    )
    if filters.path == "/admin" and request.state.staff.role == "owner":
        context["summary"] = models.inventory_summary()
    return render(request, "products.html", context, status)


def check_product_action(request, action):
    if action == "delete" and request.state.staff.role != "owner":
        raise HTTPException(403, "An Owner must delete a shared catalog product.")


def render_action(request, filters, action, product_id, entries=None, error=None, *, category_notice=None):
    check_product_action(request, action)
    product = None
    if product_id is not None:
        try:
            product = models.get_product(product_id, request.state.location_ids)
        except models.InventoryError as missing:
            error = missing
    if entries is None:
        entries = {
            "name": product.name, "price": format(product.price, ".2f"),
            "min_stock": format(product.min_stock, "f"), "category": product.category or "",
            "unit": product.unit,
        } if product else {"quantity": "0", "min_stock": "0", "unit": "piece"}
    if action == "sale":
        entries.setdefault("request_id", str(uuid4()))
    if action == "restock" and product and product.restock_amount:
        entries.setdefault("amount", format(product.restock_amount, "f"))
    context = product_context(request, filters)
    if action == "history" and product:
        context["movements"] = models.get_stock_history(product.id, include_location=True, location_ids=request.state.location_ids)
    context.update(
        action=action, action_label=ACTION_LABELS[action], product=product, entries=entries, error=error,
        action_url=filters.url(action=action, id=product_id), return_url=filters.url(),
        locations=scoped_locations(request),
        category_notice=category_notice,
    )
    status = error.status if error else 200
    if request.headers.get("X-Inventory-Panel") == "1":
        return render(request, "product_panel.html", context, status)
    return render_products(request, filters, context, status)


@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/products", response_class=HTMLResponse)
@app.get("/admin/stock", response_class=HTMLResponse)
def products_page(request: Request):
    filters = ProductFilters.from_request(request)
    if "action" in request.query_params:
        return render_action(request, filters, *action_from_request(request))
    return render_products(request, filters, product_context(request, filters))


async def _read_form(request: Request, *, max_bytes, max_fields):
    origin = request.headers.get("origin")
    expected_origin = f"{request.url.scheme}://{request.url.netloc}"
    if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != expected_origin):
        raise HTTPException(403, "Open the action from the inventory dashboard.")
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Submit the inventory form from the dashboard.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise HTTPException(413, "The submitted form is too large.")
    try:
        return dict(parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=max_fields))
    except (UnicodeError, ValueError):
        raise HTTPException(400, "The submitted form could not be read.") from None


async def read_form(request: Request):
    return await _read_form(request, max_bytes=8192, max_fields=12)


def render_payment_settings(request, *, error=None):
    providers = payment_providers.provider_specs()
    return render(request, "payment_settings.html", {
        "section": "Payment Settings", "settings_url": PAYMENT_SETTINGS_URL,
        "connections": payment_connections.list_connections(),
        "providers": {spec.name: spec for spec in providers}, "methods": payment_connections.METHODS,
        "notice": request.query_params.get("notice", "")[:150], "error": error,
    }, error.status if error else 200)


@app.get(PAYMENT_SETTINGS_URL, response_class=HTMLResponse)
def payment_settings_page(request: Request):
    return render_payment_settings(request)


@app.post(PAYMENT_SETTINGS_URL + "/save", response_class=HTMLResponse)
def save_payment_settings(request: Request, entries: dict = Depends(read_form)):
    try:
        raw_id = entries.get("id", "")
        connection_id = purchase_id(raw_id, "payment connection") if raw_id else None
        payment_connections.save_connection(connection_id, entries)
    except models.InventoryError as error:
        return render_payment_settings(request, error=error)
    return RedirectResponse(PAYMENT_SETTINGS_URL + "?notice=Payment+connection+saved.", status_code=303)


@app.post(PAYMENT_SETTINGS_URL + "/{connection_id}/{action}", response_class=HTMLResponse)
def change_payment_settings(request: Request, connection_id: int, action: Literal["test", "enable", "disable"],
                            entries: dict = Depends(read_form)):
    if not 0 < connection_id <= 2_147_483_647:
        raise HTTPException(404, "Payment connection not found.")
    try:
        if action == "test":
            if not payment_connections.test_connection(connection_id):
                raise models.InventoryError("The connection test failed. Check the deployment key and saved settings.", status=409)
            notice = "Connection test passed."
        else:
            payment_connections.set_enabled(connection_id, action == "enable")
            notice = "Connection enabled." if action == "enable" else "Connection disabled."
    except models.InventoryError as error:
        return render_payment_settings(request, error=error)
    return RedirectResponse(f"{PAYMENT_SETTINGS_URL}?{urlencode({'notice': notice})}", status_code=303)


@app.get("/sign-in", response_class=HTMLResponse)
def sign_in_page(request: Request):
    return render(request, "sign_in.html", {})


@app.post("/sign-in", response_class=HTMLResponse)
def sign_in_action(request: Request, entries: dict = Depends(read_form)):
    role = entries.get("role", "")
    username = entries.get("username", "")
    session = staff.sign_in(username, entries.get("password", ""), role)
    if session is None:
        return render(request, "sign_in.html", {
            "error": "The staff ID, password, or role does not match an active account.",
            "selected_role": role, "username": username[:40],
        }, 401)
    token, stored_role = session
    response = RedirectResponse(staff.LANDINGS[stored_role], status_code=303)
    response.set_cookie(staff.SESSION_COOKIE, token, max_age=staff.SESSION_SECONDS, httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")
    return response


@app.get("/admin/manager", response_class=HTMLResponse)
def manager_portal(request: Request):
    return render(request, "staff_portal.html", {"section": "Manager portal", "unassigned": not request.state.location_ids})


@app.get("/admin/owner", response_class=HTMLResponse)
def owner_portal(request: Request):
    return render(request, "staff_portal.html", {"section": "Owner portal", "summary": models.inventory_summary()})


@app.post("/sign-out")
def sign_out(request: Request):
    staff.sign_out(request.cookies.get(staff.SESSION_COOKIE))
    response = RedirectResponse("/sign-in", status_code=303)
    response.delete_cookie(staff.SESSION_COOKIE)
    return response


@app.get("/admin/staff", response_class=HTMLResponse)
def staff_page(request: Request):
    return render(request, "staff.html", {"section": "Staff accounts", "accounts": staff.accounts(), "roles": staff.ROLES, "locations": models.stock_locations()})


@app.post("/admin/staff", response_class=HTMLResponse)
def save_staff(request: Request, entries: dict = Depends(read_form)):
    try:
        raw_id = entries.get("id", "")
        staff.save_account(
            purchase_id(raw_id, "staff account") if raw_id else None,
            entries.get("username", ""), entries.get("role", ""), entries.get("password", ""),
            active=entries.get("active") == "on",
            location_ids=[purchase_id(key.removeprefix("location_"), "location") for key in entries if key.startswith("location_")],
        )
    except models.InventoryError as error:
        return render(request, "staff.html", {
            "section": "Staff accounts", "accounts": staff.accounts(), "roles": staff.ROLES, "locations": models.stock_locations(), "error": error,
        }, error.status)
    return RedirectResponse("/admin/staff", status_code=303)


@app.get("/admin/audit", response_class=HTMLResponse)
def audit_page(request: Request, q: str = ""):
    query = q.strip()[:100]
    return render(request, "audit.html", {"section": "Audit history", "q": query, "events": staff.audit_history(query)})


def render_register(request, shift_id=None, error=None):
    account = request.state.staff
    locations = scoped_locations(request)
    shifts = cash_register.list_shifts(request.state.location_ids, account.id if account.role == "cashier" else None)
    location_id = request.query_params.get("location_id")
    if location_id is not None:
        location_id = payment_action(purchase_id, location_id, "location")
    location_id = selected_location(request, location_id) if locations or location_id is not None else None
    active_id = next((s["id"] for s in shifts if s["closed_at"] is None and s["location_id"] == location_id
                      and s["opened_by"] in (account.id, None)), None)
    selected = shift_id if shift_id is not None else active_id
    shift = checked_shift(request, selected) if selected is not None else None
    return render(request, "register.html", {
        "section": "Register", "shift": shift, "active_id": active_id,
        "shifts": shifts, "request_id": uuid4(), "error": error, "locations": locations, "location_id": location_id,
    }, error.status if error else 200)


@app.get("/admin/register", response_class=HTMLResponse)
def register_page(request: Request):
    return render_register(request)


@app.post("/admin/register", response_class=HTMLResponse)
def register_open(request: Request, entries: dict = Depends(read_form)):
    try:
        token = UUID(entries.get("request_id", ""))
    except ValueError:
        return render_register(request, error=models.InventoryError("The opening form expired. Try again."))
    try:
        raw_location = entries.get("location_id")
        location_id = selected_location(request, purchase_id(raw_location, "location") if raw_location else None)
        shift_id = cash_register.open_shift(entries.get("starting_cash", ""), token, location_id, request.state.staff.id)
    except models.InventoryError as error:
        return render_register(request, error=error)
    return RedirectResponse(f"/admin/register/{shift_id}", status_code=303)


@app.get("/admin/register/{shift_id}", response_class=HTMLResponse)
def register_shift_page(request: Request, shift_id: int):
    if not 0 < shift_id <= 9_223_372_036_854_775_807:
        raise HTTPException(404, "Shift not found.")
    return render_register(request, shift_id)


@app.post("/admin/register/{shift_id}", response_class=HTMLResponse)
def register_close(request: Request, shift_id: int, entries: dict = Depends(read_form)):
    if not 0 < shift_id <= 9_223_372_036_854_775_807:
        raise HTTPException(404, "Shift not found.")
    try:
        token = UUID(entries.get("request_id", ""))
    except ValueError:
        return render_register(request, shift_id, models.InventoryError("The closing form expired. Try again."))
    try:
        checked_shift(request, shift_id)
        cash_register.close_shift(shift_id, entries.get("counted_cash", ""), token)
    except models.InventoryError as error:
        return render_register(request, shift_id, error)
    return RedirectResponse(f"/admin/register/{shift_id}", status_code=303)


def label_products():
    return sorted((models.Product(*row) for row in models.get_products()), key=lambda p: (p.name.casefold(), p.id))


def render_label_picker(request, products, *, entries=None, error=None):
    return render(request, "labels.html", {
        "section": "Products", "products": products, "categories": models.get_product_categories(),
        "entries": entries or {}, "error": error,
    }, error.status if error else 200)


@app.get("/admin/products/labels", response_class=HTMLResponse)
def labels_page(request: Request):
    return render_label_picker(request, label_products())


async def read_label_form(request: Request):
    return await _read_form(request, max_bytes=256 * 1024, max_fields=10_000)


@app.post("/admin/products/labels", response_class=HTMLResponse)
def labels_preview(request: Request, entries: dict = Depends(read_label_form)):
    products = label_products()
    try:
        selected = {purchase_id(key.removeprefix("selected_"), "product") for key in entries if key.startswith("selected_")}
        if not selected:
            raise models.InventoryError("Select at least one product to print.")
        if not selected <= {product.id for product in products}:
            raise models.InventoryError("A selected product is no longer available.")
        layout = entries.get("layout")
        if layout not in {"a4", "single"}:
            raise models.InventoryError("Choose the A4 sheet or single-label layout.")
        labels = []
        for product in products:
            if product.id in selected:
                raw = entries.get(f"copies_{product.id}", "")
                if not raw.isascii() or not raw.isdecimal() or len(raw) > 3 or not 1 <= int(raw) <= 100:
                    raise models.InventoryError(f"Enter 1 to 100 copies for {product.name}.")
                labels.extend([product] * int(raw))
                if len(labels) > 600:
                    raise models.InventoryError("Print up to 600 labels per batch.")
    except models.InventoryError as error:
        return render_label_picker(request, products, entries=entries, error=error)
    per_page = 24 if layout == "a4" else 1
    return render(request, "label_preview.html", {
        "section": "Products", "layout": layout,
        "sheets": [labels[start:start + per_page] for start in range(0, len(labels), per_page)],
    })


@app.get("/admin/products/{product_id}/qr.png")
def product_qr_image(product_id: int):
    if not 0 < product_id <= 2_147_483_647:
        raise HTTPException(404, "Product not found.")
    try:
        models.get_product(product_id)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return Response(make_product_qr(product_qr_payload(product_id)), media_type="image/png")


async def read_delivery_form(request: Request):
    return await _read_form(request, max_bytes=256 * 1024, max_fields=10_000)


EXPIRY_WINDOWS = {"expired": "Expired", "7": "Due within 7 days", "14": "Due within 14 days",
                  "30": "Due within 30 days", "all": "All in-stock batches"}


@app.get("/admin/expiring-stock", response_class=HTMLResponse)
def expiring_stock_page(request: Request, window: str = "7", product_id: int | None = None):
    window = window if window in EXPIRY_WINDOWS else "7"
    product = None
    if product_id is not None:
        if not 0 < product_id <= 2_147_483_647:
            raise HTTPException(404, "Product not found.")
        try:
            product = models.get_product(product_id, request.state.location_ids)
        except models.InventoryError as error:
            raise HTTPException(error.status, str(error)) from None
    return render(request, "expiring_stock.html", {
        "section": "Expiring Stock", "batches": models.expiring_stock(window, product_id, request.state.location_ids),
        "windows": EXPIRY_WINDOWS, "window": window, "product": product,
    })


def batch_or_404(request, batch_id):
    try:
        return models.get_stock_batch(batch_id, location_ids=request.state.location_ids)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None


@app.get("/admin/batches/{batch_id}/qr.png")
def batch_qr_image(request: Request, batch_id: int):
    batch_or_404(request, batch_id)
    return Response(make_product_qr(batch_qr_payload(batch_id)), media_type="image/png")


@app.get("/admin/batches/{batch_id}/label", response_class=HTMLResponse)
def batch_label(request: Request, batch_id: int):
    return render(request, "label_preview.html", {
        "section": "Expiring Stock", "layout": "single", "batch": batch_or_404(request, batch_id),
    })


def render_batch_waste(request, batch_id, *, entries=None, error=None):
    return render(request, "batch_waste.html", {
        "section": "Expiring Stock", "batch": batch_or_404(request, batch_id), "entries": entries or {},
        "unit_steps": models.UNIT_STEPS, "locations": scoped_locations(request), "error": error,
    }, error.status if error else 200)


@app.get("/admin/batches/{batch_id}/waste", response_class=HTMLResponse)
def batch_waste_page(request: Request, batch_id: int):
    return render_batch_waste(request, batch_id)


@app.post("/admin/batches/{batch_id}/waste", response_class=HTMLResponse)
def batch_waste_action(request: Request, batch_id: int, entries: dict = Depends(read_form)):
    try:
        raw_location = entries.get("location_id")
        location = selected_location(request, purchase_id(raw_location, "location") if raw_location else None)
        batch_or_404(request, batch_id)
        models.write_off_batch(batch_id, entries.get("quantity", ""), entries.get("reason", ""), location_id=location)
    except models.InventoryError as error:
        return render_batch_waste(request, batch_id, entries=entries, error=error)
    batch = batch_or_404(request, batch_id)
    return RedirectResponse(f"/admin/stock?action=history&id={batch['product_id']}", status_code=303)


def read_supplier_fields(entries):
    field_limits = {"name": 150, "contact_name": 150, "phone": 40, "email": 254}
    values = {field: entries.get(field, "").strip() for field in field_limits}
    values["lead_time_days"] = entries.get("lead_time_days", "").strip()

    if not values["name"]:
        return values, {}, "Supplier name is required."

    for field, limit in field_limits.items():
        if len(values[field]) > limit:
            label = "Supplier name" if field == "name" else field.replace("_", " ").capitalize()
            return values, {}, f"{label} must be {limit} characters or fewer."

    lead_time = None
    if values["lead_time_days"]:
        try:
            lead_time = int(values["lead_time_days"])
            if not 0 <= lead_time <= 2_147_483_647:
                raise ValueError
        except ValueError:
            return values, {}, "Enter a valid whole number of days, 0 or higher."

    details = {
        "name": values["name"],
        "contact_name": values["contact_name"] or None,
        "phone": values["phone"] or None,
        "email": values["email"] or None,
        "lead_time_days": lead_time,
    }
    return values, details, None


@app.post("/admin/suppliers", response_class=HTMLResponse)
def create_supplier(request: Request, entries: dict = Depends(read_form)):
    values, details, error = read_supplier_fields(entries)

    if error:
        return render(request, "suppliers.html", {
            "section": "Suppliers",
            "suppliers": list_suppliers(),
            "form_values": values,
            "form_error": error,
        }, status=422)

    add_supplier(**details)
    return RedirectResponse(url="/admin/suppliers", status_code=303)


@app.post("/admin/suppliers/{supplier_id}/edit", response_class=HTMLResponse)
def save_supplier(request: Request, supplier_id: int, entries: dict = Depends(read_form)):
    values, details, error = read_supplier_fields(entries)
    is_active = entries.get("is_active") == "1"

    if error:
        supplier = models.get_supplier(supplier_id)
        if supplier is None:
            raise HTTPException(status_code=404, detail="Supplier not found.")

        values["is_active"] = is_active
        return render(request, "supplier_edit.html", {
            "section": "Suppliers",
            "supplier": supplier,
            "linked_products": models.list_supplier_products(supplier_id),
            "product_options": models.get_products(),
            "form_values": values,
            "form_error": error,
        }, status=422)

    if not models.update_supplier(supplier_id, **details, is_active=is_active):
        raise HTTPException(status_code=404, detail="Supplier not found.")

    return RedirectResponse(url="/admin/suppliers", status_code=303)

@app.post("/admin/suppliers/{supplier_id}/products")
def link_supplier_product(
    supplier_id: int,
    entries: dict = Depends(read_form),
):
    raw_product_id = entries.get("product_id", "").strip()
    if (
        not raw_product_id.isascii()
        or not raw_product_id.isdecimal()
        or len(raw_product_id) > 10
        or not 1 <= int(raw_product_id) <= 2_147_483_647
    ):
        raise HTTPException(status_code=422, detail="Choose a valid product.")

    if not 1 <= supplier_id <= 2_147_483_647:
        raise HTTPException(status_code=404, detail="Supplier not found.")

    try:
        models.link_product_to_supplier(int(raw_product_id), supplier_id)
    except ForeignKeyViolation:
        raise HTTPException(
            status_code=404,
            detail="The supplier or product no longer exists.",
        ) from None

    return RedirectResponse(
        url=f"/admin/suppliers/{supplier_id}/edit",
        status_code=303,
    )

def purchase_id(raw, label):
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10 or not 1 <= int(raw) <= 2_147_483_647:
        raise models.InventoryError(f"Choose a valid {label}.")
    return int(raw)


COUNTS_URL = "/admin/stock-counts"
LOCATIONS_URL = "/admin/locations"
TRANSFERS_URL = "/admin/transfers"


def render_stock_counts(request, error=None):
    return render(request, "stock_counts.html", {
        "section": "Stock counts", "counts": stock_counts.list_counts(request.state.location_ids), "locations": scoped_locations(request),
        "products": models.get_products(), "categories": models.get_product_categories(), "error": error,
    }, error.status if error else 200)


@app.get(COUNTS_URL, response_class=HTMLResponse)
def stock_counts_page(request: Request):
    return render_stock_counts(request)


@app.post(COUNTS_URL, response_class=HTMLResponse)
def start_stock_count(request: Request, entries: dict = Depends(read_form)):
    try:
        scope = entries.get("scope", "")
        location = purchase_id(entries.get("location_id", ""), "location")
        reference = entries.get("category", "")[:100]
        if scope == "product":
            reference = purchase_id(entries.get("product_id", ""), "product")
        check_location(request, location)
        count_id = stock_counts.start_count(scope, reference, location)
    except models.InventoryError as error:
        return render_stock_counts(request, error)
    return RedirectResponse(f"{COUNTS_URL}/{count_id}", status_code=303)


def render_stock_count(request, count_id, *, entries=None, error=None):
    check_record_locations(request, "stock_counts", "id", count_id, "location_id")
    header, lines = payment_action(stock_counts.count_details, count_id)
    return render(request, "stock_count.html", {
        "section": "Stock counts", "count": header, "lines": lines, "entries": entries or {},
        "unit_steps": models.UNIT_STEPS, "error": error,
    }, error.status if error else 200)


@app.get(COUNTS_URL + "/{count_id}", response_class=HTMLResponse)
def stock_count_page(request: Request, count_id: int):
    return render_stock_count(request, count_id)


@app.post(COUNTS_URL + "/{count_id}", response_class=HTMLResponse)
async def edit_stock_count(request: Request, count_id: int):
    entries = await _read_form(request, max_bytes=512 * 1024, max_fields=20000)
    intent = entries.get("intent")
    await run_in_threadpool(check_record_locations, request, "stock_counts", "id", count_id, "location_id")
    try:
        if intent == "submit":
            await run_in_threadpool(stock_counts.submit_count, count_id, entries)
        elif intent in {"approve", "refresh"}:
            if not request.state.staff.can("manager"):
                raise HTTPException(403, "A manager or owner must review the count.")
            action = stock_counts.approve_count if intent == "approve" else stock_counts.refresh_count
            await run_in_threadpool(action, count_id)
        else:
            raise HTTPException(400, "Choose a count action.")
    except models.InventoryError as error:
        return await run_in_threadpool(render_stock_count, request, count_id, entries=entries, error=error)
    return RedirectResponse(f"{COUNTS_URL}/{count_id}", status_code=303)


def render_locations(request, location_id, error=None):
    locations = scoped_locations(request)
    location_id = selected_location(request, location_id)
    selected = next((location for location in locations if location["id"] == location_id), None)
    if selected is None:
        raise HTTPException(404, "Stock location not found.")
    return render(request, "locations.html", {
        "section": "Locations", "locations": locations, "location": selected,
        "stock": stock_transfers.location_stock(location_id), "error": error,
    }, error.status if error else 200)


@app.get(LOCATIONS_URL, response_class=HTMLResponse)
def locations_page(request: Request, location_id: int | None = None):
    return render_locations(request, location_id)


@app.post(LOCATIONS_URL, response_class=HTMLResponse)
def add_location(request: Request, entries: dict = Depends(read_form)):
    try:
        location_id = stock_transfers.create_location(entries.get("name", ""))
    except models.InventoryError as error:
        return render_locations(request, models.DEFAULT_LOCATION, error)
    return RedirectResponse(f"{LOCATIONS_URL}?location_id={location_id}", status_code=303)


def render_transfers(request, error=None):
    return render(request, "transfers.html", {
        "section": "Transfers", "transfers": stock_transfers.list_transfers(request.state.location_ids), "locations": scoped_locations(request),
        "error": error,
    }, error.status if error else 200)


@app.get(TRANSFERS_URL, response_class=HTMLResponse)
def transfers_page(request: Request):
    return render_transfers(request)


@app.post(TRANSFERS_URL, response_class=HTMLResponse)
def create_transfer(request: Request, entries: dict = Depends(read_form)):
    try:
        transfer_id = stock_transfers.create_transfer(
            check_location(request, purchase_id(entries.get("source_id", ""), "source location")),
            check_location(request, purchase_id(entries.get("destination_id", ""), "destination location")),
        )
    except models.InventoryError as error:
        return render_transfers(request, error)
    return RedirectResponse(f"{TRANSFERS_URL}/{transfer_id}", status_code=303)


def render_transfer(request, transfer_id, error=None):
    check_record_locations(request, "stock_transfers", "id", transfer_id, "source_id", "destination_id")
    transfer, lines = payment_action(stock_transfers.transfer_details, transfer_id)
    return render(request, "transfer.html", {
        "section": "Transfers", "transfer": transfer, "lines": lines,
        "source_stock": stock_transfers.location_stock(transfer["source_id"]) if transfer["status"] == "draft" else [],
        "error": error,
    }, error.status if error else 200)


@app.get(TRANSFERS_URL + "/{transfer_id}", response_class=HTMLResponse)
def transfer_page(request: Request, transfer_id: int):
    return render_transfer(request, transfer_id)


@app.post(TRANSFERS_URL + "/{transfer_id}", response_class=HTMLResponse)
def transfer_action(request: Request, transfer_id: int, entries: dict = Depends(read_form)):
    check_record_locations(request, "stock_transfers", "id", transfer_id, "source_id", "destination_id")
    try:
        action = entries.get("intent", "")
        if action == "save":
            product_id, _, batch = entries.get("stock_item", "").partition("/")
            if batch != "0" and not re.fullmatch(r"[1-9][0-9]{0,18}", batch):
                raise models.InventoryError("Choose a stock line.")
            batch_id = int(batch) if batch != "0" else None
            if batch_id and batch_id > models.MAX_BATCH_ID:
                raise models.InventoryError("Choose an existing batch.")
            stock_transfers.save_item(
                transfer_id, purchase_id(product_id, "product"), batch_id, entries.get("quantity", ""),
            )
        elif action == "remove":
            stock_transfers.remove_item(transfer_id, purchase_id(entries.get("item_id", ""), "transfer item"))
        else:
            stock_transfers.change_status(transfer_id, action)
    except models.InventoryError as error:
        return render_transfer(request, transfer_id, error)
    return RedirectResponse(f"{TRANSFERS_URL}/{transfer_id}", status_code=303)


def render_pricing(request, *, error=None, entries=None, form_kind=None):
    taxes, discounts, products = pricing.settings()
    return render(request, "taxes_discounts.html", {
        "section": "Taxes & Discounts", "pricing_url": PRICING_URL,
        "taxes": taxes, "discounts": discounts, "products": products,
        "entries": entries or {}, "form_kind": form_kind, "error": error,
        "notice": request.query_params.get("notice", "")[:250],
    }, error.status if error else 200)


@app.get(PRICING_URL, response_class=HTMLResponse)
def pricing_page(request: Request):
    return render_pricing(request)


@app.post(PRICING_URL + "/product-tax", response_class=HTMLResponse)
def product_tax_action(request: Request, entries: dict = Depends(read_form)):
    try:
        product_id = purchase_id(entries.get("product_id", ""), "product")
        choice = entries.get("tax_choice", "")
        rate_id = None if choice in {"default", "exempt"} else purchase_id(choice, "tax rate")
        pricing.set_product_tax(product_id, rate_id, exempt=choice == "exempt")
    except models.InventoryError as error:
        return render_pricing(request, error=error, entries=entries, form_kind="product")
    return RedirectResponse(PRICING_URL + "?notice=Product+tax+saved.#product-tax", status_code=303)


@app.post(PRICING_URL + "/{kind}", response_class=HTMLResponse)
def pricing_action(request: Request, kind: Literal["tax", "discount"], entries: dict = Depends(read_form)):
    intent = entries.get("intent", "")
    try:
        raw_id = entries.get("id", "")
        setting_id = purchase_id(raw_id, "setting") if raw_id else None
        if intent == "remove" and setting_id is not None:
            pricing.remove_setting(kind, setting_id)
        elif intent == "save":
            label = entries.get("label", "")
            active = entries.get("active") == "on"
            if kind == "tax":
                pricing.save_tax(setting_id, label, entries.get("rate", ""),
                                 active=active, default=entries.get("is_default") == "on")
            else:
                pricing.save_discount(setting_id, label, entries.get("kind", ""), entries.get("value", ""), active=active)
        else:
            raise HTTPException(400, "Choose a settings action.")
    except models.InventoryError as error:
        return render_pricing(request, error=error, entries=entries, form_kind=kind if intent == "save" else None)
    section = "taxes" if kind == "tax" else "discounts"
    notice = urlencode({"notice": "Setting removed." if intent == "remove" else "Setting saved."})
    return RedirectResponse(f"{PRICING_URL}?{notice}#{section}", status_code=303)


def save_order_details(request, entries, order_id=None):
    supplier_id = purchase_id(entries.get("supplier_id", ""), "supplier")
    raw_date = entries.get("expected_delivery_date", "").strip()
    try:
        expected_date = date.fromisoformat(raw_date) if raw_date else None
    except ValueError:
        raise models.InventoryError("Enter a valid expected delivery date.") from None
    raw_location = entries.get("location_id", "")
    location_id = check_location(request, purchase_id(raw_location, "location")) if raw_location else None
    if order_id is None and location_id is None:
        location_id = selected_location(request)
    return models.save_purchase_order(supplier_id, expected_date, order_id=order_id, location_id=location_id)


def render_purchase_order(request, order_id=None, *, entries=None, error=None):
    entries = entries or {}
    order, items = None, []
    if order_id is not None:
        try:
            check_record_locations(request, "purchase_orders", "id", order_id, "location_id")
            order, items = models.get_purchase_order(order_id)
        except models.InventoryError as missing:
            raise HTTPException(missing.status, str(missing)) from None

    draft = bool(order and order["status"] == "draft")
    receiving = bool(order and order["status"] in {"ordered", "partially_received"})
    return render(request, "purchase_order.html", {
        "section": "Purchase Orders", "purchase_url": PURCHASE_ORDERS, "order": order, "items": items,
        "statuses": PURCHASE_STATUSES, "draft": draft, "receiving": receiving,
        "delivery_inputs": receiving or bool(order and error and "request_id" in entries),
        "suppliers": [supplier for supplier in list_suppliers() if supplier["is_active"]] if draft or order is None else [],
        "products": models.list_supplier_products(order["supplier_id"]) if draft else [],
        "unit_steps": models.UNIT_STEPS, "total": sum(item.total for item in items),
        "locations": scoped_locations(request),
        "entries": entries, "error": error,
        "request_id": (entries.get("request_id") or str(uuid4())) if receiving else None,
        "notice": request.query_params.get("notice", "")[:250],
    }, error.status if error else 200)


def purchase_redirect(order_id, notice):
    query = urlencode({"notice": notice})
    return RedirectResponse(f"{PURCHASE_ORDERS}/{order_id}?{query}", status_code=303)


@app.get(PURCHASE_ORDERS, response_class=HTMLResponse)
def purchase_orders_page(request: Request):
    return render(request, "purchase_orders.html", {
        "section": "Purchase Orders", "purchase_url": PURCHASE_ORDERS,
        "orders": models.list_purchase_orders(request.state.location_ids), "statuses": PURCHASE_STATUSES,
    })


@app.get(PURCHASE_ORDERS + "/new", response_class=HTMLResponse)
def new_purchase_order(request: Request):
    return render_purchase_order(request)


@app.post(PURCHASE_ORDERS + "/new", response_class=HTMLResponse)
def create_purchase_order(request: Request, entries: dict = Depends(read_form)):
    try:
        order_id = save_order_details(request, entries)
    except models.InventoryError as error:
        return render_purchase_order(request, entries=entries, error=error)
    return purchase_redirect(order_id, "Purchase order draft created.")


@app.get(PURCHASE_ORDERS + "/{order_id}", response_class=HTMLResponse)
def purchase_order_page(request: Request, order_id: int):
    return render_purchase_order(request, order_id)


@app.post(PURCHASE_ORDERS + "/{order_id}", response_class=HTMLResponse)
def update_purchase_order(request: Request, order_id: int, entries: dict = Depends(read_form)):
    check_record_locations(request, "purchase_orders", "id", order_id, "location_id")
    try:
        intent = entries.get("intent")
        if intent == "save":
            save_order_details(request, entries, order_id)
            notice = "Purchase order details saved."
        elif intent == "save-item":
            product_id = purchase_id(entries.get("product_id", ""), "product")
            models.save_purchase_order_item(order_id, product_id, entries.get("quantity", ""), entries.get("unit_cost", ""))
            notice = "Order item saved."
        elif intent == "remove-item":
            models.remove_purchase_order_item(order_id, purchase_id(entries.get("product_id", ""), "product"))
            notice = "Order item removed."
        elif intent == "confirm":
            models.confirm_purchase_order(order_id)
            notice = "Purchase order confirmed."
        elif intent == "cancel":
            models.cancel_purchase_order(order_id)
            notice = "Purchase order cancelled."
        else:
            raise HTTPException(400, "Choose a purchase order action.")
    except models.InventoryError as error:
        return render_purchase_order(request, order_id, entries=entries, error=error)
    return purchase_redirect(order_id, notice)


@app.post(PURCHASE_ORDERS + "/{order_id}/receive", response_class=HTMLResponse)
def receive_order(request: Request, order_id: int, entries: dict = Depends(read_delivery_form)):
    check_record_locations(request, "purchase_orders", "id", order_id, "location_id")
    try:
        token = UUID(entries.get("request_id", ""))
    except ValueError:
        entries.pop("request_id", None)
        error = models.InventoryError("Delivery form refreshed. Review the quantities and submit again.")
        return render_purchase_order(request, order_id, entries=entries, error=error)

    try:
        quantities = {
            purchase_id(key.removeprefix("received_"), "order item"): value
            for key, value in entries.items() if key.startswith("received_")
        }
        batch_ids = {
            purchase_id(key.removeprefix(prefix), "order item")
            for key in entries for prefix in ("batch_number_", "expiry_") if key.startswith(prefix)
        }
        batch_details = {
            product_id: (entries.get(f"batch_number_{product_id}", ""), entries.get(f"expiry_{product_id}", ""))
            for product_id in batch_ids
        }
        raw_location = entries.get("location_id", "")
        location_id = check_location(request, purchase_id(raw_location, "location")) if raw_location else None
        replayed = models.receive_purchase_order(
            order_id, quantities, token, batch_details=batch_details, location_id=location_id,
        )
    except models.InventoryError as error:
        return render_purchase_order(request, order_id, entries=entries, error=error)
    return purchase_redirect(order_id, "Delivery already recorded." if replayed else "Delivery recorded.")


def reorder_location(request):
    raw = request.query_params.get("location_id")
    location_id = selected_location(request, payment_action(purchase_id, raw, "location") if raw is not None else None)
    if location_id not in {location["id"] for location in scoped_locations(request)}:
        raise HTTPException(404, "Stock location not found.")
    return location_id


def render_reorder(request, product_id=None, supplier_id=None, *, entries=None, error=None):
    today = datetime.now(reorder.PAKISTAN_TIME).date()
    location_id = reorder_location(request)
    results, incoming = reorder.load_reorder_suggestions(today, product_id, location_id)
    context = {
        "section": "Reorder Suggestions", "reorder_url": REORDER_URL, "purchase_url": PURCHASE_ORDERS,
        "location": next(location["name"] for location in scoped_locations(request) if location["id"] == location_id),
        "locations": scoped_locations(request), "location_id": location_id,
        "history_days": reorder.HISTORY_DAYS, "min_eligible_days": reorder.MIN_ELIGIBLE_DAYS,
        "min_sales_days": reorder.MIN_SALES_DAYS, "unit_steps": models.UNIT_STEPS,
        "max_quantity": models.MAX_QUANTITY, "max_cost": models.MAX_PRICE,
        "overdue": [line for line in incoming if line.expected_date is not None and line.expected_date < today],
        "undated": [line for line in incoming if line.expected_date is None],
        "products": {row.product.id: row.product for row in results}, "error": error,
    }
    if product_id is None:
        context["candidates"] = [row for row in results if row.default.candidate]
    else:
        if not results:
            raise HTTPException(404, "Product not found.")
        row = results[0]
        selected = next(
            (option for option in row.suggestions if option.supplier and option.supplier.id == supplier_id),
            None,
        )
        if supplier_id is not None and selected is None and error is None:
            error = models.InventoryError("Choose an active supplier linked to this product.", "supplier_id")
        context.update(row=row, suggestion=selected or row.default, entries=entries or {}, error=error)
    return render(request, "reorder_suggestions.html", context, error.status if error else 200)


@app.get(REORDER_URL, response_class=HTMLResponse)
def reorder_suggestions_page(request: Request):
    return render_reorder(request)


@app.get(REORDER_URL + "/{product_id}", response_class=HTMLResponse)
def review_reorder(request: Request, product_id: int, supplier_id: int | None = None):
    return render_reorder(request, product_id, supplier_id)


@app.post(REORDER_URL + "/{product_id}", response_class=HTMLResponse)
def create_reorder_draft(request: Request, product_id: int, entries: dict = Depends(read_form)):
    supplier_id = None
    try:
        supplier_id = purchase_id(entries.get("supplier_id", ""), "supplier")
        order_id = models.create_purchase_order_with_item(
            supplier_id, product_id, entries.get("quantity", ""), entries.get("unit_cost", ""), reorder_location(request),
        )
    except models.InventoryError as error:
        return render_reorder(request, product_id, supplier_id, entries=entries, error=error)
    return purchase_redirect(order_id, "Purchase order draft created from reorder review.")


def apply_action(action, product_id, entries, location_id=models.DEFAULT_LOCATION):
    if action == "add-category":
        name, created = models.add_category(entries.get("category", ""))
        entries["category"] = name
        return f'Category "{name}" added.' if created else f'Category "{name}" already exists.'

    if action in {"new", "edit"}:
        details = (
            entries.get("name", ""), entries.get("price", ""),
            entries.get("quantity", "") if action == "new" else None,
            entries.get("min_stock", ""), entries.get("category", ""),
        )
        if action == "new":
            product = models.add_product(*details, unit=entries.get("unit", ""), location_id=location_id)
            return f"{product.name} added."
        product = models.update_product(*details, product_id=product_id)
        return f"{product.name} updated."

    if action == "delete":
        product = models.delete_product(product_id)
        return f"{product.name} deleted."

    amount = entries.get("amount", "")
    if action == "sale":
        try:
            token = UUID(entries.get("request_id", ""))
        except ValueError:
            entries["request_id"] = str(uuid4())
            raise models.InventoryError("Sale form refreshed. Review the amount and submit again.") from None
        sale = models.record_sale(product_id, amount, token, location_id=location_id)
        verb = "Sale already recorded" if sale.replayed else "Sale recorded"
        return f"{verb} for {sale.product.name}. Rs {sale.total:,.2f}."

    handler, verb = (
        (models.add_stock, "Added stock") if action in {"add-stock", "restock"}
        else (models.remove_stock, "Removed stock")
    )
    product = handler(product_id, amount, note=entries.get("note"), location_id=location_id)
    return f"{verb} for {product.name}."


@app.post("/admin", response_class=HTMLResponse)
@app.post("/admin/products", response_class=HTMLResponse)
@app.post("/admin/stock", response_class=HTMLResponse)
def product_action(request: Request, entries: dict = Depends(read_form)):
    filters = ProductFilters.from_request(request)
    action, product_id = action_from_request(request)
    check_product_action(request, action)
    if action in {"view", "history"}:
        raise HTTPException(405)
    inline_category = action == "new" and entries.get("intent") == "add-category"
    try:
        location_id = models.DEFAULT_LOCATION
        if action in {"add-stock", "remove-stock", "restock", "sale", "new"} and not inline_category:
            raw_location = entries.get("location_id")
            location_id = selected_location(request, purchase_id(raw_location, "location") if raw_location else None)
        notice = apply_action("add-category" if inline_category else action, product_id, entries, location_id)
    except models.InventoryError as error:
        return render_action(request, filters, action, product_id, entries, error)
    if inline_category:
        return render_action(request, filters, action, product_id, entries, category_notice=notice)
    return RedirectResponse(filters.url(notice=notice), status_code=303)


@app.get("/admin/sales", response_class=HTMLResponse)
def sales_page(request: Request, receipt: str = ""):
    number = receipt.strip().removeprefix("#")
    valid = len(number) <= 19 and number.isascii() and number.isdecimal() and 0 < int(number) <= 9_223_372_036_854_775_807
    if receipt.strip() and not valid:
        return render(request, "sales.html", {
            "section": "Sales", "receipt_query": receipt[:20], "search_error": "Enter a valid receipt number.",
        }, 422)
    receipt_number = int(number) if valid else None
    receipt_id = (pos.receipt_internal_id(receipt_number) or -1) if receipt_number else None
    if request.state.staff.role == "cashier" and receipt_id is None:
        return render(request, "sales.html", {"section": "Sales"})
    summary, results = models.get_sales_page(
        page_number(request.query_params.get("page")), page_size=100 if receipt_id else 15, receipt_id=receipt_id, location_ids=request.state.location_ids,
    )
    return render(request, "sales.html", {
        "section": "Sales", "summary": summary, "results": results,
        "receipt_query": str(receipt_number) if receipt_number else "", "receipt_id": receipt_number,
    })


def render_sale_return(request, sale_id, *, entries=None, error=None, preview=False):
    try:
        check_record_locations(request, "sales", "id", sale_id, "location_id")
        sale, returns = models.get_sale_return_details(sale_id)
    except models.InventoryError as missing:
        raise HTTPException(missing.status, str(missing)) from None

    entries = entries or {}
    entries.setdefault("request_id", str(uuid4()))
    quote = None
    if preview:
        try:
            quote = models.quote_sale_return(
                sale, entries.get("quantity", ""), entries.get("condition", ""), entries.get("reason", ""),
            )
        except models.InventoryError as invalid:
            error = invalid
    return render(request, "sale_return.html", {
        "section": "Sales", "sale": sale, "returns": returns, "entries": entries, "quote": quote,
        "conditions": models.RETURN_CONDITIONS, "unit_steps": models.UNIT_STEPS, "error": error,
        "integrated": payments.integrated_receipt(sale.receipt_id),
        "notice": request.query_params.get("notice", "")[:250],
    }, error.status if error else 200)


@app.get("/admin/sales/{sale_id}/return", response_class=HTMLResponse)
def sale_return_page(request: Request, sale_id: int):
    return render_sale_return(request, sale_id)


@app.post("/admin/sales/{sale_id}/return", response_class=HTMLResponse)
def sale_return_action(request: Request, sale_id: int, entries: dict = Depends(read_form)):
    check_record_locations(request, "sales", "id", sale_id, "location_id")
    intent = entries.get("intent")
    if intent in {"preview", "edit"}:
        return render_sale_return(request, sale_id, entries=entries, preview=intent == "preview")
    if intent != "confirm":
        raise HTTPException(400, "Choose a return action.")

    try:
        token = UUID(entries.get("request_id", ""))
    except ValueError:
        entries.pop("request_id", None)
        error = models.InventoryError("Return form refreshed. Review the refund and submit again.")
        return render_sale_return(request, sale_id, entries=entries, error=error)

    try:
        sale, _ = models.get_sale_return_details(sale_id)
        if payments.integrated_receipt(sale.receipt_id):
            data = PaymentReturn(
                sale_id=sale_id, request_id=token, quantity=entries.get("quantity", ""),
                condition=entries.get("condition", ""), reason=entries.get("reason", ""),
                expected_refund=entries.get("expected_refund", ""), expected_tax_refund=entries.get("expected_tax_refund"),
            )
            payment_refund = payments.start_refund(data)
            if payment_refund["status"] != "completed":
                error = models.InventoryError("Payment refund pending. Confirm again to check the same request.", status=409)
                return render_sale_return(request, sale_id, entries=entries, error=error, preview=True)
            query = urlencode({"notice": f"Return recorded. Refund Rs {payment_refund['amount']}."})
            return RedirectResponse(f"/admin/sales/{sale_id}/return?{query}", status_code=303)
        result = models.record_sale_return(
            sale_id, entries.get("quantity", ""), entries.get("condition", ""), entries.get("reason", ""),
            token, expected_refund=entries.get("expected_refund", ""), expected_tax_refund=entries.get("expected_tax_refund"),
        )
    except ValidationError:
        return render_sale_return(request, sale_id, entries=entries, error=models.InventoryError("Enter valid return details."))
    except models.InventoryError as error:
        return render_sale_return(request, sale_id, entries=entries, error=error)

    message = "Return already recorded." if result.replayed else "Return recorded."
    query = urlencode({"notice": f"{message} Refund Rs {result.refund:,.2f}."})
    return RedirectResponse(f"/admin/sales/{sale_id}/return?{query}", status_code=303)


@app.get("/admin/sales/reports", response_class=HTMLResponse)
def sales_report(request: Request, start: str = "", end: str = ""):
    try:
        first, last = report_dates(start, end)
    except ValueError as error:
        return render(request, "sales_report.html", {
            "section": "Sales", "start": start, "end": end, "report_error": str(error),
        }, 422)
    show_profit = request.state.staff.role == "owner"
    daily, products, top, total = build_report(first, last, report_locations(request))
    export_path = "/admin/sales/gross-profit.csv" if show_profit else "/admin/sales/reports.csv"
    return render(request, "sales_report.html", {
        "section": "Sales", "start": first, "end": last, "daily": daily,
        "products": products, "top": top, "total": total,
        "show_profit": show_profit, "locations": scoped_locations(request),
        "location_id": request.query_params.get("location_id", ""),
        "export_url": export_path + "?" + urlencode({"start": first, "end": last, "location_id": request.query_params.get("location_id", "")}),
    })


def report_locations(request):
    raw = request.query_params.get("location_id")
    if raw:
        location = check_location(request, payment_action(purchase_id, raw, "location"))
        return [location]
    return request.state.location_ids


@app.get("/admin/sales/gross-profit.csv")
@app.get("/admin/sales/reports.csv")
def export_sales_report(request: Request, start: str = "", end: str = ""):
    try:
        first, last = report_dates(start, end)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    daily, products, _, total = build_report(first, last, report_locations(request))
    show_profit = request.state.staff.role == "owner"
    output = StringIO(newline="")
    writer = csv.writer(output)
    headings = [
        "Date (Pakistan time)", "Sales", "Known revenue (PKR)", "Kg sold",
        "Dozen sold", "Pieces sold", "Sales without price",
        "Group", "Start date", "End date", "Product ID", "Product",
        "Gross sales (PKR)", "Discounts (PKR)", "Refunds (PKR)", "Net sales (PKR)", "Known COGS (PKR)",
        "Gross profit (PKR)", "Profit status", "Sales with unknown cost",
        "Resellable returns with unknown cost", "Unknown cost kg sold",
        "Unknown cost dozen sold", "Unknown cost pieces sold", "Unknown cost kg restocked",
        "Unknown cost dozen restocked", "Unknown cost pieces restocked",
        "Tax collected (PKR)", "Tax refunded (PKR)", "Net tax (PKR)",
    ]
    writer.writerow(headings if show_profit else headings[:16] + headings[-3:])
    rows = [(day, "Daily", day, day, "", "", summary) for day, summary in daily.items()]
    rows.append(("Total", "Total", first, last, "", "", total))
    rows.extend(
        ("", "Product", first, last, product_id, name, summary)
        for (product_id, name), summary in products
    )
    for label, group, row_start, row_end, product_id, name, summary in rows:
        profit = summary.gross_profit
        values = [
            label, summary.sales, f"{summary.revenue:.2f}", *summary.quantities.values(), summary.missing,
            group, row_start, row_end, product_id, name,
            f"{summary.revenue:.2f}", f"{summary.discounts:.2f}", f"{summary.refunds:.2f}", f"{summary.net_sales:.2f}",
            f"{summary.known_cogs:.2f}", "" if profit is None else f"{profit:.2f}",
            summary.profit_status, summary.unknown_sales, summary.unknown_returns,
            *summary.unknown_sold.values(), *summary.unknown_restocked.values(),
            f"{summary.tax_collected:.2f}", f"{summary.tax_refunded:.2f}", f"{summary.net_tax:.2f}",
        ]
        writer.writerow(values if show_profit else values[:16] + values[-3:])
    return Response(
        output.getvalue().encode("utf-8-sig"), media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="sales-{first}-to-{last}.csv"',
            "Cache-Control": "no-store",
        },
    )
