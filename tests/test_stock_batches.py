from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient

from inventory_app.inventory import models
from inventory_app.web import app
from test_checkout import checkout_payload
from test_purchase_orders import token_from


def batch_order(product, quantity, cost="35"):
    supplier = models.add_supplier("Batch test supplier")
    models.link_product_to_supplier(product.id, supplier)
    order = models.create_purchase_order_with_item(supplier, product.id, quantity, cost)
    models.confirm_purchase_order(order)
    return order


def receive_batch(product, quantity, number, expires_on):
    order = batch_order(product, quantity)
    models.receive_purchase_order(
        order, {product.id: quantity}, uuid4(),
        batch_details={product.id: (number, expires_on.isoformat() if expires_on else "")},
    )
    batches = models.checkout_lookup(f"product:{product.id}", "code")["batches"]
    return next(batch for batch in batches if batch["batch_number"] == number)


def test_dated_deliveries_preserve_form_and_protect_retries(test_database):
    product = models.add_product("Milk", "100", "0", "0", "")
    order = batch_order(product, "5")
    order_path = f"/admin/purchase-orders/{order}"
    with TestClient(app) as client:
        first = {
            "request_id": token_from(client.get(order_path)), f"received_{product.id}": "2",
            f"batch_number_{product.id}": "MILK-A", f"expiry_{product.id}": "2026-02-30",
        }
        invalid = client.post(f"{order_path}/receive", data=first)
        assert invalid.status_code == 422
        assert 'value="MILK-A"' in invalid.text and 'value="2026-02-30"' in invalid.text
        assert models.get_product(product.id).quantity == 0
        first[f"expiry_{product.id}"] = "2026-03-01"
        partial = client.post(f"{order_path}/receive", data=first)
        assert "Partially received" in partial.text
        assert "Delivery already recorded." in client.post(f"{order_path}/receive", data=first).text
        second = {
            "request_id": token_from(partial), f"received_{product.id}": "3",
            f"batch_number_{product.id}": "MILK-B", f"expiry_{product.id}": "2026-03-08",
        }
        assert "Delivery recorded." in client.post(f"{order_path}/receive", data=second).text
        assert "Delivery already recorded." in client.post(f"{order_path}/receive", data=second).text
        for field, value in (
            (f"batch_number_{product.id}", "MILK-X"),
            (f"expiry_{product.id}", "2026-03-09"),
            (f"expiry_{product.id}", "2026-02-30"),
        ):
            conflict = client.post(f"{order_path}/receive", data={**second, field: value})
            assert conflict.status_code == 409 and f'value="{value}"' in conflict.text
    assert models.get_product(product.id).quantity == 5
    with test_database() as connection:
        deliveries = connection.execute(
            """
            SELECT b.batch_number, b.expires_on, item.quantity_received, l.remaining, l.unit_cost
            FROM purchase_delivery_items AS item
            JOIN stock_batches AS b ON b.id = item.batch_id
            JOIN inventory_cost_layers AS l ON l.delivery_id = item.delivery_id AND l.batch_id = b.id
            WHERE item.order_id = %s ORDER BY item.delivery_id
            """,
            (order,),
        ).fetchall()
    assert deliveries == [
        ("MILK-A", date(2026, 3, 1), Decimal(2), Decimal(2), Decimal(35)),
        ("MILK-B", date(2026, 3, 8), Decimal(3), Decimal(3), Decimal(35)),
    ]


def test_expiry_rolls_over_at_pakistan_midnight(monkeypatch):
    instant = datetime(2026, 12, 9, 18, 59, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz):
            return instant.astimezone(tz)

    monkeypatch.setattr(models, "datetime", FrozenDateTime)
    assert models.pakistan_today() == date(2026, 12, 9)
    instant += timedelta(minutes=1)
    assert models.pakistan_today() == date(2026, 12, 10)


def test_batch_lookup_labels_and_expiry_windows(monkeypatch):
    today = date(2026, 12, 10)
    monkeypatch.setattr(models, "pakistan_today", lambda: today)
    product = models.add_product("Date test milk", "100", "1", "0", "")
    expired = receive_batch(product, "2", "YESTERDAY", today - timedelta(days=1))
    receive_batch(product, "1", "SAME-DAY", today)
    receive_batch(product, "1", "WEEK", today + timedelta(days=7))
    receive_batch(product, "1", "FORTNIGHT", today + timedelta(days=14))
    receive_batch(product, "1", "MONTH", today + timedelta(days=30))
    receive_batch(product, "1", "UNKNOWN-LOT", None)
    empty = receive_batch(product, "1", "EMPTY-LOT", today)
    models.write_off_batch(empty["id"], "1", "Damaged")
    with TestClient(app) as client:
        endpoint = "/admin/checkout/lookup"
        product_code = f"product:{product.id}"
        found = client.get(endpoint, params={"code": product_code}).json()
        assert found["id"] == product.id and Decimal(found["unbatched_remaining"]) == 1
        assert [batch["batch_number"] for batch in found["batches"]] == [
            "YESTERDAY", "SAME-DAY", "WEEK", "FORTNIGHT", "MONTH", "UNKNOWN-LOT",
        ]
        assert found["batches"][1]["expiry_text"] == "2026-12-10 (Expires today)"
        assert found["batches"][-1]["expiry_text"] == "Unknown expiry"
        exact = client.get(endpoint, params={"code": expired["code"], "mode": "id"}).json()
        assert exact["id"] == product.id and exact["batch"]["id"] == expired["id"]
        assert exact["batch"]["alert"] == "Batch YESTERDAY expired on 2026-12-09."
        page = client.get("/admin/checkout", params={"code": product_code}).text
        assert 'role="alert">Batch YESTERDAY expired on 2026-12-09.' in page
        assert "Select or scan the batch printed on the item." in page
        label = client.get(f"/admin/batches/{expired['id']}/label")
        assert all(text in label.text for text in (product.name, expired["code"], "YESTERDAY", "2026-12-09"))
        png = client.get(f"/admin/batches/{expired['id']}/qr.png")
        assert png.headers["content-type"] == "image/png" and png.content.startswith(b"\x89PNG")
        assert client.get(endpoint, params={"code": "batch:9223372036854775808"}).status_code == 404
        for window, expected in (
            ("expired", ["YESTERDAY"]), ("7", ["SAME-DAY", "WEEK"]),
            ("14", ["SAME-DAY", "WEEK", "FORTNIGHT"]),
            ("30", ["SAME-DAY", "WEEK", "FORTNIGHT", "MONTH"]),
        ):
            filtered = client.get("/admin/expiring-stock", params={"window": window}).text
            names = ["YESTERDAY", "SAME-DAY", "WEEK", "FORTNIGHT", "MONTH", "UNKNOWN-LOT", "EMPTY-LOT"]
            assert [name for name in names if f">{name} " in filtered] == expected
            assert sorted(expected, key=filtered.index) == expected


def test_checkout_rechecks_expiry_stock_and_batch_ownership(test_database, monkeypatch):
    today = date(2026, 12, 10)
    monkeypatch.setattr(models, "pakistan_today", lambda: today)
    product = models.add_product("Tracked item", "100", "0", "0", "")
    other = models.add_product("Other item", "100", "1", "0", "")
    expired = receive_batch(product, "2", "PAST", today - timedelta(days=1))
    current = receive_batch(product, "2", "TODAY", today)
    payload = checkout_payload([(product, "1")], "100.00")
    with TestClient(app) as client:
        result = client.post("/admin/checkout", json=payload)
        assert result.status_code == 409 and "Select or scan the batch" in result.json()["detail"]
        payload["items"][0]["batch_id"] = expired["id"]
        for endpoint in ("/admin/checkout/quote", "/admin/checkout"):
            result = client.post(endpoint, json=payload)
            assert result.status_code == 409 and result.json()["detail"] == "Batch PAST expired on 2026-12-09."
        payload["items"][0]["product_id"] = other.id
        assert client.post("/admin/checkout", json=payload).status_code == 409
        payload["items"][0].update(product_id=product.id, batch_id=current["id"], quantity="2")
        payload["expected_total"] = "200.00"
        assert client.post("/admin/checkout/quote", json=payload).status_code == 200
        models.write_off_batch(current["id"], "1", "Damaged")
        assert "only 1 piece" in client.post("/admin/checkout", json=payload).json()["detail"]
        payload["items"][0]["quantity"] = "1"
        payload["expected_total"] = "100.00"
        assert client.post("/admin/checkout/quote", json=payload).status_code == 200
        today += timedelta(days=1)
        result = client.post("/admin/checkout", json=payload)
        assert result.status_code == 409 and result.json()["detail"] == "Batch TODAY expired on 2026-12-10."
    assert models.get_product(product.id).quantity == 3
    with test_database() as connection:
        assert connection.execute("SELECT count(*) FROM pos_receipts").fetchone() == (0,)


def test_batch_fifo_and_resellable_or_damaged_returns(test_database, monkeypatch):
    today = date(2026, 12, 10)
    monkeypatch.setattr(models, "pakistan_today", lambda: today)
    product = models.add_product("Batch eggs", "100", "1", "0", "")
    older = receive_batch(product, "3", "OLDER", today)
    chosen = receive_batch(product, "5", "CHOSEN", today + timedelta(days=1))
    with test_database() as connection:
        # Give the chosen batch two layers at different costs so allocation order is observable.
        connection.execute(
            "UPDATE inventory_cost_layers SET quantity = 2, remaining = 2 WHERE batch_id = %s", (chosen["id"],),
        )
        connection.execute(
            "INSERT INTO inventory_cost_layers (product_id, unit, quantity, remaining, unit_cost, batch_id) "
            "VALUES (%s, 'piece', 3, 3, 50, %s)", (product.id, chosen["id"]),
        )
    payload = checkout_payload([(product, "3"), (product, "1")], "400.00")
    payload["items"][0]["batch_id"] = chosen["id"]
    payload["items"][1]["batch_id"] = older["id"]
    with TestClient(app) as client:
        result = client.post("/admin/checkout", json=payload)
        assert result.status_code == 200
        receipt_url = result.json()["receipt_url"]
        assert "CHOSEN" in client.get(receipt_url).text
        assert client.post("/admin/checkout", json=payload).json()["receipt_url"] == receipt_url
        payload["items"][1].pop("batch_id")
        assert client.post("/admin/checkout", json=payload).status_code == 409
    assert models.get_product(product.id).quantity == 5
    with test_database() as connection:
        sale_id = connection.execute("SELECT id FROM sales WHERE batch_id = %s", (chosen["id"],)).fetchone()[0]
        allocations = connection.execute(
            """
            SELECT l.batch_id, l.unit_cost, a.quantity, l.remaining
            FROM sale_cost_allocations AS a JOIN inventory_cost_layers AS l ON l.id = a.layer_id
            WHERE a.sale_id = %s ORDER BY a.id
            """,
            (sale_id,),
        ).fetchall()
    assert allocations == [(chosen["id"], Decimal(35), Decimal(2), Decimal(0)),
                           (chosen["id"], Decimal(50), Decimal(1), Decimal(2))]
    assert models.get_stock_batch(older["id"])["remaining"] == 2
    models.record_sale_return(sale_id, "1", "damaged", "Cracked", uuid4())
    assert models.get_product(product.id).quantity == 5
    assert models.get_stock_batch(chosen["id"])["remaining"] == 2
    today += timedelta(days=2)
    models.record_sale_return(sale_id, "2", "resellable", "Returned unopened", uuid4())
    assert models.get_product(product.id).quantity == 7
    returned = models.get_stock_batch(chosen["id"])
    assert returned["remaining"] == 4 and returned["expires_on"] == date(2026, 12, 11)
    with test_database() as connection:
        assert connection.execute(
            "SELECT batch_id, unit_cost FROM inventory_cost_layers WHERE return_id IS NOT NULL ORDER BY id",
        ).fetchall() == [(chosen["id"], Decimal(35)), (chosen["id"], Decimal(50))]
    with TestClient(app) as client:
        retry_sale = checkout_payload([(product, "1")], "100.00")
        retry_sale["items"][0]["batch_id"] = chosen["id"]
        assert client.post("/admin/checkout", json=retry_sale).json()["detail"] == "Batch CHOSEN expired on 2026-12-11."


def test_batch_waste_updates_layers_stock_and_history(test_database):
    product = models.add_product("Yogurt", "100", "1", "0", "")
    expired = receive_batch(product, "2", "PAST", models.pakistan_today() - timedelta(days=1))
    valid = receive_batch(product, "3", "FRESH", models.pakistan_today() + timedelta(days=2))
    route = f"/admin/batches/{expired['id']}/waste"
    with TestClient(app) as client:
        invalid = client.post(route, data={"quantity": "3", "reason": "Expired"})
        assert invalid.status_code == 409 and 'value="Expired"' in invalid.text
        assert client.post(route, data={"quantity": "1", "reason": " "}).status_code == 422
        assert models.get_product(product.id).quantity == 6
        history = client.post(route, data={"quantity": "2", "reason": "Expired"})
        assert history.status_code == 200
        assert "Waste" in history.text and f"Batch PAST ({expired['code']}) · Expired" in history.text
        assert "PAST" not in client.get("/admin/expiring-stock?window=expired").text
    assert models.get_product(product.id).quantity == 4
    assert models.get_stock_batch(expired["id"])["remaining"] == 0
    assert models.get_stock_batch(valid["id"])["remaining"] == 3
    with test_database() as connection:
        assert connection.execute(
            "SELECT batch_id, note, quantity_change, balance FROM stock_movements WHERE kind = 'waste'",
        ).fetchall() == [(expired["id"], "Expired", Decimal(-2), Decimal(4))]
