from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from os import getenv
from uuid import NAMESPACE_URL, uuid4, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from inventory_app.inventory import models
from inventory_app.payments import connections as payment_connections
from inventory_app.payments.providers import ProviderResult
from inventory_app.checkout import pos
from inventory_app.checkout import pricing
from inventory_app.payments.cash_register import cash_amount
from inventory_app.database import staff_id


CURRENCY = "PKR"


def _hold_duration():
    try:
        seconds = int(getenv("PAYMENT_HOLD_SECONDS", "120"))
    except ValueError:
        seconds = 120
    return timedelta(seconds=max(1, min(seconds, 3600)))


def _snapshot(line):
    return {
        "name": line.product.name, "price": str(line.product.price), "gross": str(line.gross),
        "discount_kind": line.discount_kind, "discount_value": str(line.discount_value),
        "discount_amount": str(line.discount), "tax_amount": str(line.tax),
        "tax": [line.tax_rate.id, line.tax_rate.label, str(line.tax_rate.rate)] if line.tax_rate else None,
        "preset": [line.preset.id, line.preset.label] if line.preset else None,
    }


def _allocations(tenders):
    methods = {}
    for tender in tenders:
        if tender.method in methods:
            raise models.InventoryError("Use one payment attempt per method on a checkout.")
        amount = cash_amount(tender.amount, "Payment amount")
        if amount <= 0:
            raise models.InventoryError("Payment amounts must be greater than zero.")
        method = tender.method
        provider, scenario = ("cash", None) if method == "cash" else (tender.provider, tender.scenario)
        if method == "cash" and (tender.scenario != "approve" or tender.provider not in {"test", "cash"}):
            raise models.InventoryError("Cash payments do not use a provider.")
        if provider not in {"cash", "test"} and scenario != "approve":
            raise models.InventoryError("Simulated outcomes are only available for the test provider.")
        methods[method] = {"amount": format(amount, ".2f"), "provider": provider, "scenario": scenario}
    return methods


def create_checkout(request, allow_fallback=True):
    items = pos.cart_items(request.items)
    methods = _allocations(request.payments)
    cash = Decimal(methods.get("cash", {}).get("amount", "0"))
    tender = cash_amount(request.cash_tendered, "Cash tendered") if request.cash_tendered is not None else cash
    if tender < cash or (not cash and tender):
        raise models.InventoryError("Cash tendered must cover the cash portion.")
    identity = pos.checkout_identity(items)
    request_data = {
        "items": identity, "payments": methods, "cash_tendered": format(tender, ".2f"),
        "shift_id": request.shift_id, "expected_total": request.expected_total, "location_id": request.location_id,
    }
    created = False
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        pos.lock_checkout_request(cursor, request.request_id)
        previous = cursor.execute("SELECT request_data FROM payment_checkouts WHERE id = %s", (request.request_id,)).fetchone()
        if previous:
            if previous[0] != request_data:
                raise models.InventoryError("Start a new checkout for different payment details.", status=409)
        else:
            if cursor.execute("SELECT 1 FROM pos_receipts WHERE request_id = %s", (request.request_id,)).fetchone():
                raise models.InventoryError("This request already has a cash receipt.", status=409)
            if not models.shift_is_open(cursor, request.shift_id, request.location_id):
                raise models.InventoryError("The register shift changed.", status=409)
            cursor.execute("LOCK TABLE tax_rates, discount_presets IN SHARE MODE")
            lines, total = pos.price_cart(cursor, items, lock=True, location_id=request.location_id)
            if format(total, ".2f") != request.expected_total:
                raise models.InventoryError("The cart total changed. Review the latest total before confirming.", status=409)
            if sum(Decimal(payment["amount"]) for payment in methods.values()) != total:
                raise models.InventoryError("Payment amounts must add up to the exact checkout total.")
            revisions = {
                method: payment_connections.checkout_revision(cursor, method, payment["provider"], allow_fallback=allow_fallback)
                for method, payment in sorted(methods.items()) if method != "cash"
            }
            now = datetime.now(models.PAKISTAN_TIME)
            expires = now + _hold_duration()
            if any(line.batch_id is not None for line in lines):
                expires = min(expires, datetime.combine(now.date() + timedelta(days=1), time.min, models.PAKISTAN_TIME))
            cursor.execute(
                """
                INSERT INTO payment_checkouts (id, staff_id, shift_id, request_data, total, cash_tendered, expires_at, location_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (request.request_id, staff_id.get(), request.shift_id, Jsonb(request_data), total, tender, expires, request.location_id),
            )
            for index, line in enumerate(lines):
                cursor.execute(
                    """
                    INSERT INTO payment_checkout_lines (checkout_id, line_no, product_id, batch_id, unit, quantity, snapshot)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (request.request_id, index, line.product.id, line.batch_id, line.product.unit, line.quantity, Jsonb(_snapshot(line))),
                )
            for method, payment in methods.items():
                cursor.execute(
                    """
                    INSERT INTO payment_attempts
                        (id, checkout_id, method, provider, amount, currency, status, scenario, connection_revision_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        uuid4(), request.request_id, method, payment["provider"], payment["amount"], CURRENCY,
                        "confirmed" if method == "cash" else "pending", payment["scenario"], revisions.get(method),
                    ),
                )
            created = True
    return refresh_checkout(request.request_id, start=created)


def _checkout_row(cursor, checkout_id, *, lock=False):
    row = cursor.execute(
        """
        SELECT c.*, clock_timestamp() >= c.expires_at AS expired, r.document_number
        FROM payment_checkouts AS c LEFT JOIN pos_receipts AS r ON r.id = c.receipt_id
        WHERE c.id = %s
        """ + (" FOR UPDATE OF c" if lock else ""),
        (checkout_id,),
    ).fetchone()
    if row is None:
        raise models.InventoryError("Payment checkout not found.", status=404)
    return row


def _attempts(cursor, checkout_id):
    return cursor.execute(
        """
        SELECT *, EXTRACT(EPOCH FROM clock_timestamp() - created_at) AS elapsed
        FROM payment_attempts WHERE checkout_id = %s ORDER BY method
        """,
        (checkout_id,),
    ).fetchall()


def checkout_status(checkout_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        checkout = _checkout_row(cursor, checkout_id)
        rows = _attempts(cursor, checkout_id)
    number = checkout["document_number"]
    status = checkout["status"]
    if status == "pending" and checkout["expired"]:
        status = "expired"
    return {
        "checkout_id": checkout_id, "status": status, "expires_at": checkout["expires_at"],
        "total": format(checkout["total"], ".2f"), "currency": CURRENCY,
        "receipt_number": number, "receipt_url": f"/admin/checkout/receipts/{number}" if number else None,
        "payments": [{
            "id": row["id"], "method": row["method"], "provider": row["provider"], "status": row["status"],
            "amount": format(row["amount"], ".2f"), "provider_reference": row["provider_reference"],
            "reversal_reference": row["reversal_reference"],
            "connection_revision_id": row["connection_revision_id"],
        } for row in rows],
    }


def _record_result(cursor, attempt, result):
    if result.status not in {"confirmed", "declined", "timed_out", "pending"}:
        raise models.InventoryError("Unknown payment status from provider.", status=502)
    if attempt["provider_reference"] and result.reference and result.reference != attempt["provider_reference"]:
        raise models.InventoryError("Provider reference does not match the attempt.", status=409)
    if attempt["status"] in {"confirmed", "refund_pending", "refunded"}:
        return
    if attempt["status"] == "declined" and result.status != "confirmed":
        return
    cursor.execute(
        "UPDATE payment_attempts SET status = %s, provider_reference = COALESCE(%s, provider_reference) WHERE id = %s",
        (result.status, result.reference, attempt["id"]),
    )


def _saved_lines(cursor, checkout_id, location_id):
    rows = cursor.execute(
        """
        SELECT l.*, t.id AS current_tax_id, d.id AS current_preset_id
        FROM payment_checkout_lines AS l
        LEFT JOIN tax_rates AS t ON t.id = (l.snapshot->'tax'->>0)::integer
        LEFT JOIN discount_presets AS d ON d.id = (l.snapshot->'preset'->>0)::integer
        WHERE checkout_id = %s ORDER BY product_id, line_no
        """,
        (checkout_id,),
    ).fetchall()
    lines = []
    today = models.pakistan_today()
    with cursor.connection.cursor() as stock:
        for row in rows:
            current = models._read_product(stock, row["product_id"], lock=True)
            if current.unit != row["unit"]:
                raise models.InventoryError("The product unit changed.", status=409)
            if row["batch_id"] is not None:
                batches = models.stock_batches(stock, product_id=current.id, batch_id=row["batch_id"], location_id=location_id)
                if not batches or models.batch_details(batches[0], today)["alert"]:
                    raise models.InventoryError("The reserved batch has expired or is missing.", status=409)
            saved = row["snapshot"]
            product = replace(current, price=Decimal(saved["price"]), name=saved["name"])
            tax = saved["tax"]
            preset = saved["preset"]
            lines.append(pos.CartLine(
                product, row["quantity"], saved["discount_kind"], Decimal(saved["discount_value"]),
                Decimal(saved["discount_amount"]), row["batch_id"], Decimal(saved["gross"]),
                pricing.TaxRate(row["current_tax_id"], tax[1], Decimal(tax[2])) if tax else None,
                Decimal(saved["tax_amount"]),
                pricing.DiscountPreset(row["current_preset_id"], preset[1], saved["discount_kind"],
                                       Decimal(saved["discount_value"])) if preset else None,
            ))
    return lines


def _settle(cursor, checkout):
    checkout_id = checkout["id"]
    if checkout["status"] == "completed":
        return []
    attempts = _attempts(cursor, checkout_id)
    status = checkout["status"]
    if status == "pending":
        if checkout["expired"]:
            status = "expired"
        elif any(attempt["status"] == "declined" for attempt in attempts):
            status = "declined"
        elif all(attempt["status"] == "confirmed" for attempt in attempts):
            with cursor.connection.cursor() as stock:
                # A failed sale rolls back to the savepoint while keeping the verified payment result.
                try:
                    with cursor.connection.transaction():
                        if not models.shift_is_open(stock, checkout["shift_id"], checkout["location_id"]):
                            raise models.InventoryError("The checkout shift is no longer open.", status=409)
                        stock.execute("LOCK TABLE tax_rates, discount_presets IN SHARE MODE")
                        stock.execute("SELECT set_config('inventory.staff_id', %s, true)", (str(checkout["staff_id"] or ""),))
                        lines = _saved_lines(cursor, checkout_id, checkout["location_id"])
                        if stock.execute("SELECT clock_timestamp() >= %s", (checkout["expires_at"],)).fetchone()[0]:
                            status = "expired"
                            raise models.InventoryError("The stock reservation expired.", status=409)
                        if sum(line.total for line in lines) != checkout["total"]:
                            raise models.InventoryError("The stored checkout amounts do not balance.", status=409)
                        cash = sum(a["amount"] for a in attempts if a["method"] == "cash")
                        receipt_id, _ = pos.save_priced_checkout(
                            stock, checkout_id, checkout["request_data"]["items"], lines, checkout["total"],
                            checkout["shift_id"], checkout["cash_tendered"], cash,
                            checkout_id=checkout_id, location_id=checkout["location_id"],
                        )
                        stock.execute("UPDATE payment_checkouts SET status = 'completed', receipt_id = %s WHERE id = %s",
                                      (receipt_id, checkout_id))
                except models.InventoryError:
                    if status != "expired":
                        status = "failed"
                else:
                    return []
    if status == "pending":
        return []
    cursor.execute("UPDATE payment_checkouts SET status = %s WHERE id = %s", (status, checkout_id))
    cursor.execute(
        """
        UPDATE payment_attempts SET status = 'refund_pending'
        WHERE checkout_id = %s AND provider <> 'cash' AND status = 'confirmed'
        """,
        (checkout_id,),
    )
    return [attempt for attempt in _attempts(cursor, checkout_id) if attempt["status"] == "refund_pending"]


def _reverse_attempts(attempts):
    for attempt in attempts:
        reference = uuid5(NAMESPACE_URL, f"inventory-payment-reversal:{attempt['id']}")
        adapter = payment_connections.attempt_adapter(attempt["provider"], attempt["connection_revision_id"])
        result = adapter.refund(attempt, attempt["amount"], reference)
        if result.status == "confirmed":
            with models.connect_db() as connection:
                connection.execute(
                    """
                    UPDATE payment_attempts SET status = 'refunded', reversal_reference = %s
                    WHERE id = %s AND status = 'refund_pending'
                    """,
                    (result.reference, attempt["id"]),
                )


def refresh_checkout(checkout_id, *, start=False):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        _checkout_row(cursor, checkout_id)
        attempts = _attempts(cursor, checkout_id)
    results = {}
    for attempt in attempts:
        if attempt["provider"] == "cash" or attempt["status"] not in {"pending", "timed_out"}:
            continue
        adapter = payment_connections.attempt_adapter(attempt["provider"], attempt["connection_revision_id"])
        result = adapter.start(attempt) if start else adapter.check(attempt)
        if result.status == "not_found":
            result = adapter.start(attempt)
        results[attempt["id"]] = result
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        pos.lock_checkout_request(cursor, checkout_id)
        checkout = _checkout_row(cursor, checkout_id, lock=True)
        for attempt in _attempts(cursor, checkout_id):
            if attempt["id"] in results:
                _record_result(cursor, attempt, results[attempt["id"]])
        reversals = _settle(cursor, checkout)
    _reverse_attempts(reversals)
    return checkout_status(checkout_id)


def provider_event(provider, event, payload_hash, revision_id=None):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        pos.lock_checkout_request(cursor, event.checkout_id)
        checkout = _checkout_row(cursor, event.checkout_id, lock=True)
        attempt = cursor.execute(
            """
            SELECT * FROM payment_attempts WHERE id = %s AND checkout_id = %s AND provider = %s
              AND connection_revision_id IS NOT DISTINCT FROM %s
            """,
            (event.attempt_id, event.checkout_id, provider, revision_id),
        ).fetchone()
        if (not attempt or attempt["currency"] != event.currency
                or attempt["amount"] != cash_amount(event.amount, "Notification amount")):
            raise models.InventoryError("Provider notification does not match the expected payment.", status=409)
        if attempt["provider_reference"] and attempt["provider_reference"] != event.provider_reference:
            raise models.InventoryError("Provider reference does not match the attempt.", status=409)
        inserted = cursor.execute(
            """
            INSERT INTO payment_events VALUES (%s, %s, %s, %s)
            ON CONFLICT DO NOTHING RETURNING event_id
            """,
            (provider, event.event_id, event.attempt_id, payload_hash),
        ).fetchone()
        if inserted is not None:
            _record_result(cursor, attempt, ProviderResult(event.status, event.provider_reference))
        else:
            previous = cursor.execute(
                "SELECT payload_hash FROM payment_events WHERE provider = %s AND event_id = %s",
                (provider, event.event_id),
            ).fetchone()
            if previous["payload_hash"] != payload_hash:
                raise models.InventoryError("This event ID already has a different payload.", status=409)
        reversals = _settle(cursor, checkout)
    _reverse_attempts(reversals)
    return checkout_status(event.checkout_id)


def _return_request(cursor, request_id):
    return cursor.execute("SELECT * FROM payment_return_requests WHERE id = %s", (request_id,)).fetchone()


def _refund_rows(cursor, request_id):
    return cursor.execute(
        """
        SELECT r.*, a.checkout_id, a.method, a.provider, a.connection_revision_id, a.provider_reference AS payment_reference
        FROM payment_refunds AS r JOIN payment_attempts AS a ON a.id = r.attempt_id
        WHERE r.request_id = %s ORDER BY a.method
        """,
        (request_id,),
    ).fetchall()


def refund_status(request_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        refund = _return_request(cursor, request_id)
        if refund is None:
            raise models.InventoryError("Refund request not found.", status=404)
        rows = _refund_rows(cursor, request_id)
        number = cursor.execute("SELECT document_number FROM sale_returns WHERE id = %s",
                                (refund["sale_return_id"],)).fetchone() if refund["sale_return_id"] else None
    return {
        "request_id": request_id, "status": "completed" if number else "pending",
        "return_number": number["document_number"] if number else None,
        "amount": format(refund["amount"], ".2f"), "tax_refund": format(refund["tax_refund"], ".2f"),
        "currency": CURRENCY,
        "payments": [{"method": row["method"], "amount": format(row["amount"], ".2f"),
                      "status": row["status"], "provider_reference": row["provider_reference"]} for row in rows],
    }


def integrated_receipt(receipt_id):
    if receipt_id is None:
        return False
    with models.connect_db() as connection:
        return connection.execute("SELECT 1 FROM payment_checkouts WHERE receipt_id = %s", (receipt_id,)).fetchone() is not None


def _refund_credits(cursor, receipt_id):
    return cursor.execute(
        """
        SELECT a.id, a.method, a.amount - COALESCE(sum(r.amount), 0) AS available
        FROM payment_attempts AS a JOIN payment_checkouts AS c ON c.id = a.checkout_id
        LEFT JOIN payment_refunds AS r ON r.attempt_id = a.id
        WHERE c.receipt_id = %s AND a.status = 'confirmed'
        GROUP BY a.id ORDER BY CASE a.method WHEN 'cash' THEN 0 WHEN 'card' THEN 1 ELSE 2 END
        """,
        (receipt_id,),
    ).fetchall()


def _refund_allocations(credits, amount, requested):
    if requested is not None and sum(requested.values()) != amount:
        raise models.InventoryError("Refund amounts must add up to the sale's refundable amount.")
    remaining = amount
    allocations = []
    for credit in credits:
        part = min(remaining, credit["available"]) if requested is None else requested.get(credit["method"], Decimal(0))
        if part > credit["available"]:
            raise models.InventoryError(f"The {credit['method']} refund exceeds the amount available.", status=409)
        if part > 0:
            allocations.append((credit, part))
            remaining -= part
    if remaining:
        raise models.InventoryError("The original payment methods cannot cover this refund.", status=409)
    return allocations


def start_refund(request):
    requested = ({method: cash_amount(amount, "Refund amount") for method, amount in request.amounts.items()}
                 if request.amounts is not None else None)
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor, connection.cursor() as sales:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 15))", (str(request.request_id),))
        sale = models._read_sale(sales, request.sale_id, lock=True)
        quantity, reason = models._validate_sale_return(sale, request.quantity, request.condition, request.reason)
        previous = _return_request(cursor, request.request_id)
        if previous:
            if (previous["sale_id"], previous["quantity"], previous["condition"], previous["reason"]) != (
                request.sale_id, quantity, request.condition, reason,
            ):
                raise models.InventoryError("Start a new refund request for different return details.", status=409)
            if requested is not None:
                saved = {row["method"]: row["amount"] for row in _refund_rows(cursor, request.request_id)}
                if saved != {method: amount for method, amount in requested.items() if amount}:
                    raise models.InventoryError("Start a new refund request for different payment amounts.", status=409)
        else:
            if not cursor.execute("SELECT id FROM payment_checkouts WHERE receipt_id = %s", (sale.receipt_id,)).fetchone():
                raise models.InventoryError("Use the standard return flow for this sale.", status=409)
            shift_id = models.require_open_shift(sales, sale.location_id)
            if cursor.execute(
                "SELECT 1 FROM payment_return_requests WHERE sale_id = %s AND sale_return_id IS NULL", (sale.id,),
            ).fetchone():
                raise models.InventoryError("Finish the previous refund for this sale first.", status=409)
            returned, refunded, tax = sales.execute(
                "SELECT COALESCE(sum(quantity),0), COALESCE(sum(refund_amount),0), COALESCE(sum(tax_refund),0) "
                "FROM sale_returns WHERE sale_id = %s",
                (sale.id,),
            ).fetchone()
            amount, tax_refund = models._calculate_refund(
                replace(sale, returned=returned, refunded=refunded, refunded_tax=tax), quantity,
            )
            if ((request.expected_refund is not None and request.expected_refund != format(amount, ".2f"))
                    or (request.expected_tax_refund is not None and request.expected_tax_refund != format(tax_refund, ".2f"))):
                raise models.InventoryError("The refund amount has changed. Preview it again before confirming.", status=409)
            allocations = _refund_allocations(_refund_credits(cursor, sale.receipt_id), amount, requested)
            cursor.execute(
                """
                INSERT INTO payment_return_requests
                    (id, sale_id, staff_id, shift_id, quantity, condition, reason, amount, tax_refund)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (request.request_id, sale.id, staff_id.get(), shift_id, quantity, request.condition, reason, amount, tax_refund),
            )
            for credit, part in allocations:
                cursor.execute(
                    "INSERT INTO payment_refunds (id, request_id, attempt_id, amount, status) VALUES (%s, %s, %s, %s, %s)",
                    (uuid4(), request.request_id, credit["id"], part, "confirmed" if credit["method"] == "cash" else "pending"),
                )
    return refresh_refund(request.request_id)


def refresh_refund(request_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        refund = _return_request(cursor, request_id)
        if refund is None:
            raise models.InventoryError("Refund request not found.", status=404)
        rows = _refund_rows(cursor, request_id)
    for row in rows:
        if row["status"] != "pending":
            continue
        adapter = payment_connections.attempt_adapter(row["provider"], row["connection_revision_id"])
        result = adapter.refund(
            {"id": row["attempt_id"], "provider_reference": row["payment_reference"]}, row["amount"], row["id"],
        )
        if result.status == "confirmed":
            with models.connect_db() as connection:
                connection.execute(
                    "UPDATE payment_refunds SET status = 'confirmed', provider_reference = %s WHERE id = %s AND status = 'pending'",
                    (result.reference, row["id"]),
                )
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor, connection.cursor() as sales:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 15))", (str(request_id),))
        refund = _return_request(cursor, request_id)
        pending = any(row["status"] == "pending" for row in _refund_rows(cursor, request_id))
        if refund["sale_return_id"] is None and not pending:
            sales.execute("SELECT set_config('inventory.staff_id', %s, true)", (str(refund["staff_id"] or ""),))
            result = models._record_sale_return(
                sales, refund["sale_id"], refund["quantity"], refund["condition"], refund["reason"], request_id,
                expected_refund=format(refund["amount"], ".2f"), expected_tax_refund=format(refund["tax_refund"], ".2f"),
                integrated=True, refund_shift_id=refund["shift_id"],
            )
            cursor.execute("UPDATE payment_return_requests SET sale_return_id = %s WHERE id = %s",
                           (result.return_id, request_id))
    return refund_status(request_id)
