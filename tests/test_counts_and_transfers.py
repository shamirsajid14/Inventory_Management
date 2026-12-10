from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.inventory import models
from inventory_app.inventory import stock_counts
from inventory_app.inventory import stock_transfers
from test_stock_batches import receive_batch


def test_stale_count_requires_recount_and_posts_once():
    product = models.add_product("Counted tea", "100", "3", "0", "")
    with TestClient(app) as client:
        start = client.post("/admin/stock-counts", data={"scope": "product", "product_id": product.id, "location_id": 1})
        assert start.status_code == 200
        count_id = int(start.url.path.rsplit("/", 1)[-1])
        path = f"/admin/stock-counts/{count_id}"
        _, lines = stock_counts.count_details(count_id)
        assert client.post(path, data={"intent": "submit", f"counted_{lines[0]['id']}": "2"}).status_code == 200
        models.add_stock(product.id, "1")
        assert client.post(path, data={"intent": "approve"}).status_code == 409
        assert models.get_product(product.id).quantity == 4
        assert client.post(path, data={"intent": "refresh"}).status_code == 200
        _, lines = stock_counts.count_details(count_id)
        assert lines[0]["expected"] == 4 and lines[0]["counted"] is None
        assert client.post(path, data={"intent": "submit", f"counted_{lines[0]['id']}": "3"}).status_code == 200
        for _ in range(2):
            assert client.post(path, data={"intent": "approve"}).status_code == 200
        assert models.get_product(product.id).quantity == 3
        header, _ = stock_counts.count_details(count_id)
        assert header["status"] == "posted" and header["counter"] == header["approver"] == "test-owner"


def test_transfer_preserves_batch_expiry_and_fifo_layer_value(test_database):
    product = models.add_product("Transfer yogurt", "100", "0", "0", "")
    expiry = models.pakistan_today() + timedelta(days=5)
    batch = receive_batch(product, "3", "YOGURT-A", expiry)
    location = stock_transfers.create_location("Shop counter")
    transfer = stock_transfers.create_transfer(1, location)
    stock_transfers.save_item(transfer, product.id, batch["id"], "2")
    for _ in range(2):
        stock_transfers.change_status(transfer, "dispatch")
    assert stock_transfers.transfer_details(transfer)[0]["status"] == "in_transit"
    assert stock_transfers.location_stock(location) == []
    assert models.get_stock_batch(batch["id"], location_id=1)["remaining"] == 1
    for _ in range(2):
        stock_transfers.change_status(transfer, "receive")
    assert stock_transfers.transfer_details(transfer)[0]["status"] == "received"
    at_destination = models.get_stock_batch(batch["id"], location_id=location)
    assert at_destination["remaining"] == 2 and at_destination["expires_on"] == expiry
    assert models.get_product(product.id).quantity == 3
    with test_database() as conn:
        assert conn.execute(
            "SELECT unit_cost, remaining FROM inventory_cost_layers WHERE transfer_id = %s", (transfer,),
        ).fetchall() == [(Decimal("35"), Decimal("2"))]
        assert conn.execute(
            "SELECT kind, location_id FROM stock_movements WHERE transfer_id = %s ORDER BY id", (transfer,),
        ).fetchall() == [("transfer_dispatch", 1), ("transfer_receipt", location)]
