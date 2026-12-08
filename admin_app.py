from re import search
import csv
from dataclasses import dataclass
from datetime import date, datetime
from io import StringIO
from os import getenv
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode
from uuid import UUID, uuid4
from psycopg.errors import ForeignKeyViolation
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

import models
import cash_register
import pos
from qr_labels import make_product_qr, product_qr_payload
from models import add_supplier, list_suppliers
import reorder
from reports import build_report, report_dates


ROOT = Path(__file__).resolve().parent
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
def list_products():
    products = [
        {
            "id": product_id, "name": name, "price": f"{price:.2f}", "quantity": quantity,
            "min_stock": minimum, "category": category, "unit": unit,
        }
        for product_id, name, price, quantity, minimum, category, unit in models.get_products()
    ]
    return {"Total": len(products), "Products": products}

@app.get("/admin/checkout", response_class=HTMLResponse)
def checkout_page(request: Request, code: str = "", mode: str = "code"):
    code = code.strip()
    product = models.find_product_by_code(code, mode) if code else None

    return render(request, "checkout.html", {
        "section": "Checkout",
        "code": code,
        "product": product, "mode": mode, "request_id": uuid4(), "receipts": pos.receipts(),
        "shift_id": cash_register.active_shift_id(),
    })

class CartItem(BaseModel):
    product_id: int = Field(gt=0, le=2_147_483_647)
    quantity: str = Field(max_length=32)
    discount_kind: Literal["", "fixed", "percent"] = ""
    discount_value: str = Field(default="", max_length=32)


class Cart(BaseModel):
    items: list[CartItem] = Field(min_length=1, max_length=100)


class Checkout(Cart):
    request_id: UUID
    expected_total: str = Field(max_length=24)
    shift_id: int = Field(gt=0, le=9_223_372_036_854_775_807)
    cash_tendered: str = Field(max_length=32)


@app.get("/admin/checkout/lookup")
def checkout_lookup(code: str, mode: str = "code"):
    product = models.find_product_by_code(code, mode)
    if product is None:
        raise HTTPException(404, "No product matches that code. Check the label and try again.")
    return {
        **product, "price": str(product["price"]), "quantity": str(product["quantity"]),
        "step": str(models.UNIT_STEPS[product["unit"]]),
    }


@app.post("/admin/checkout/quote")
def checkout_quote(cart: Cart):
    try:
        lines, total = pos.quote(cart.items)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return {
        "lines": {line.product.id: format(line.total, ".2f") for line in lines},
        "discounts": {line.product.id: format(line.discount, ".2f") for line in lines},
        "total": format(total, ".2f"),
    }


@app.post("/admin/checkout")
def confirm_checkout(checkout: Checkout):
    try:
        receipt_id = pos.checkout(
            checkout.items, checkout.request_id, checkout.expected_total, checkout.shift_id, checkout.cash_tendered,
        )
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return {"receipt_url": f"/admin/checkout/receipts/{receipt_id}"}


@app.get("/admin/checkout/receipts/{receipt_id}", response_class=HTMLResponse)
def receipt_page(request: Request, receipt_id: int, layout: Literal["standard", "narrow"] = "standard"):
    if not 0 < receipt_id <= 9_223_372_036_854_775_807:
        raise HTTPException(404, "Receipt not found.")
    try:
        receipt, lines = pos.receipt(receipt_id)
    except models.InventoryError as error:
        raise HTTPException(error.status, str(error)) from None
    return render(request, "receipt.html", {
        "section": "Checkout", "receipt": receipt, "lines": lines, "layout": layout,
        "store_name": getenv("STORE_NAME", "").strip() or "Inventory Store",
        "store_contact": getenv("STORE_CONTACT", "").strip(),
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
        low=filters.low, sort=filters.sort, page=filters.page,
    )
    if filters.path == "/admin":
        context["summary"] = models.inventory_summary()
    return render(request, "products.html", context, status)


def render_action(request, filters, action, product_id, entries=None, error=None, *, category_notice=None):
    product = None
    if product_id is not None:
        try:
            product = models.get_product(product_id)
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
        context["movements"] = models.get_stock_history(product.id)
    context.update(
        action=action, action_label=ACTION_LABELS[action], product=product, entries=entries, error=error,
        action_url=filters.url(action=action, id=product_id), return_url=filters.url(),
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


def render_register(request, shift_id=None, error=None):
    shifts = cash_register.list_shifts()
    active_id = next((shift["id"] for shift in shifts if shift["closed_at"] is None), None)
    selected = shift_id if shift_id is not None else active_id
    shift = cash_register.get_shift(selected) if selected is not None else None
    if selected is not None and shift is None:
        raise HTTPException(404, "Shift not found.")
    return render(request, "register.html", {
        "section": "Register", "shift": shift, "active_id": active_id,
        "shifts": shifts, "request_id": uuid4(), "error": error,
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
        shift_id = cash_register.open_shift(entries.get("starting_cash", ""), token)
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


def save_order_details(entries, order_id=None):
    supplier_id = purchase_id(entries.get("supplier_id", ""), "supplier")
    raw_date = entries.get("expected_delivery_date", "").strip()
    try:
        expected_date = date.fromisoformat(raw_date) if raw_date else None
    except ValueError:
        raise models.InventoryError("Enter a valid expected delivery date.") from None
    return models.save_purchase_order(supplier_id, expected_date, order_id=order_id)


def render_purchase_order(request, order_id=None, *, entries=None, error=None):
    entries = entries or {}
    order, items = None, []
    if order_id is not None:
        try:
            order, items = models.get_purchase_order(order_id)
        except models.InventoryError as missing:
            raise HTTPException(missing.status, str(missing)) from None

    draft = bool(order and order["status"] == "draft")
    receiving = bool(order and order["status"] in {"ordered", "partially_received"})
    return render(request, "purchase_order.html", {
        "section": "Purchase Orders", "purchase_url": PURCHASE_ORDERS, "order": order, "items": items,
        "statuses": PURCHASE_STATUSES, "draft": draft, "receiving": receiving,
        "suppliers": [supplier for supplier in list_suppliers() if supplier["is_active"]] if draft or order is None else [],
        "products": models.list_supplier_products(order["supplier_id"]) if draft else [],
        "unit_steps": models.UNIT_STEPS, "total": sum(item.total for item in items),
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
        "orders": models.list_purchase_orders(), "statuses": PURCHASE_STATUSES,
    })


@app.get(PURCHASE_ORDERS + "/new", response_class=HTMLResponse)
def new_purchase_order(request: Request):
    return render_purchase_order(request)


@app.post(PURCHASE_ORDERS + "/new", response_class=HTMLResponse)
def create_purchase_order(request: Request, entries: dict = Depends(read_form)):
    try:
        order_id = save_order_details(entries)
    except models.InventoryError as error:
        return render_purchase_order(request, entries=entries, error=error)
    return purchase_redirect(order_id, "Purchase order draft created.")


@app.get(PURCHASE_ORDERS + "/{order_id}", response_class=HTMLResponse)
def purchase_order_page(request: Request, order_id: int):
    return render_purchase_order(request, order_id)


@app.post(PURCHASE_ORDERS + "/{order_id}", response_class=HTMLResponse)
def update_purchase_order(request: Request, order_id: int, entries: dict = Depends(read_form)):
    try:
        intent = entries.get("intent")
        if intent == "save":
            save_order_details(entries, order_id)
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
        replayed = models.receive_purchase_order(order_id, quantities, token)
    except models.InventoryError as error:
        return render_purchase_order(request, order_id, entries=entries, error=error)
    return purchase_redirect(order_id, "Delivery already recorded." if replayed else "Delivery recorded.")


def render_reorder(request, product_id=None, supplier_id=None, *, entries=None, error=None):
    today = datetime.now(reorder.PAKISTAN_TIME).date()
    results, incoming = reorder.load_reorder_suggestions(today, product_id)
    context = {
        "section": "Reorder Suggestions", "reorder_url": REORDER_URL, "purchase_url": PURCHASE_ORDERS,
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
            supplier_id, product_id, entries.get("quantity", ""), entries.get("unit_cost", ""),
        )
    except models.InventoryError as error:
        return render_reorder(request, product_id, supplier_id, entries=entries, error=error)
    return purchase_redirect(order_id, "Purchase order draft created from reorder review.")


def apply_action(action, product_id, entries):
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
            product = models.add_product(*details, unit=entries.get("unit", ""))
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
        sale = models.record_sale(product_id, amount, token)
        verb = "Sale already recorded" if sale.replayed else "Sale recorded"
        return f"{verb} for {sale.product.name}. Rs {sale.total:,.2f}."

    handler, verb = (
        (models.add_stock, "Added stock") if action in {"add-stock", "restock"}
        else (models.remove_stock, "Removed stock")
    )
    product = handler(product_id, amount, note=entries.get("note"))
    return f"{verb} for {product.name}. {models.quantity_label(product.quantity, product.unit)} on hand."


@app.post("/admin", response_class=HTMLResponse)
@app.post("/admin/products", response_class=HTMLResponse)
@app.post("/admin/stock", response_class=HTMLResponse)
def product_action(request: Request, entries: dict = Depends(read_form)):
    filters = ProductFilters.from_request(request)
    action, product_id = action_from_request(request)
    if action in {"view", "history"}:
        raise HTTPException(405)
    inline_category = action == "new" and entries.get("intent") == "add-category"
    try:
        notice = apply_action("add-category" if inline_category else action, product_id, entries)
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
    receipt_id = int(number) if valid else None
    summary, results = models.get_sales_page(
        page_number(request.query_params.get("page")), page_size=100 if receipt_id else 15, receipt_id=receipt_id,
    )
    return render(request, "sales.html", {
        "section": "Sales", "summary": summary, "results": results,
        "receipt_query": str(receipt_id) if receipt_id else "", "receipt_id": receipt_id,
    })


def render_sale_return(request, sale_id, *, entries=None, error=None, preview=False):
    try:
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
        "notice": request.query_params.get("notice", "")[:250],
    }, error.status if error else 200)


@app.get("/admin/sales/{sale_id}/return", response_class=HTMLResponse)
def sale_return_page(request: Request, sale_id: int):
    return render_sale_return(request, sale_id)


@app.post("/admin/sales/{sale_id}/return", response_class=HTMLResponse)
def sale_return_action(request: Request, sale_id: int, entries: dict = Depends(read_form)):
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
        result = models.record_sale_return(
            sale_id, entries.get("quantity", ""), entries.get("condition", ""), entries.get("reason", ""),
            token, expected_refund=entries.get("expected_refund", ""),
        )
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
    daily, products, top, total = build_report(first, last)
    return render(request, "sales_report.html", {
        "section": "Sales", "start": first, "end": last, "daily": daily,
        "products": products, "top": top, "total": total,
        "export_url": "/admin/sales/reports.csv?" + urlencode({"start": first, "end": last}),
    })


@app.get("/admin/sales/reports.csv")
def export_sales_report(start: str = "", end: str = ""):
    try:
        first, last = report_dates(start, end)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    daily, products, _, total = build_report(first, last)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "Date (Pakistan time)", "Sales", "Known revenue (PKR)", "Kg sold",
        "Dozen sold", "Pieces sold", "Sales without price",
        "Group", "Start date", "End date", "Product ID", "Product",
        "Gross sales (PKR)", "Discounts (PKR)", "Refunds (PKR)", "Net sales (PKR)", "Known COGS (PKR)",
        "Gross profit (PKR)", "Profit status", "Sales with unknown cost",
        "Resellable returns with unknown cost", "Unknown cost kg sold",
        "Unknown cost dozen sold", "Unknown cost pieces sold", "Unknown cost kg restocked",
        "Unknown cost dozen restocked", "Unknown cost pieces restocked",
    ])
    rows = [(day, "Daily", day, day, "", "", summary) for day, summary in daily.items()]
    rows.append(("Total", "Total", first, last, "", "", total))
    rows.extend(
        ("", "Product", first, last, product_id, name, summary)
        for (product_id, name), summary in products
    )
    for label, group, row_start, row_end, product_id, name, summary in rows:
        profit = summary.gross_profit
        writer.writerow([
            label, summary.sales, f"{summary.revenue:.2f}", *summary.quantities.values(), summary.missing,
            group, row_start, row_end, product_id, name,
            f"{summary.revenue:.2f}", f"{summary.discounts:.2f}", f"{summary.refunds:.2f}", f"{summary.net_sales:.2f}",
            f"{summary.known_cogs:.2f}", "" if profit is None else f"{profit:.2f}",
            summary.profit_status, summary.unknown_sales, summary.unknown_returns,
            *summary.unknown_sold.values(), *summary.unknown_restocked.values(),
        ])
    return Response(
        output.getvalue().encode("utf-8-sig"), media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="sales-{first}-to-{last}.csv"',
            "Cache-Control": "no-store",
        },
    )
