from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from inventory_app.web import app
from inventory_app.payments import cash_register
from inventory_app.inventory import models
from test_checkout import checkout_payload


def test_open_close_replay_and_cash_refund_in_later_shift(test_database):
    product = models.add_product("Register rice", "120", "5", "0", "", "kg")
    with TestClient(app) as client:
        opening = {"request_id": str(uuid4()), "starting_cash": "500.00"}
        path = client.post("/admin/register", data=opening, follow_redirects=False).headers["location"]
        assert client.post("/admin/register", data=opening, follow_redirects=False).headers["location"] == path
        assert client.post("/admin/register", data={**opening, "request_id": str(uuid4())}).status_code == 409
        payload = checkout_payload([(product, "2")], "240.00", tender="300.00")
        assert client.post("/admin/checkout", json={**payload, "cash_tendered": "200"}).status_code == 422
        receipt_url = client.post("/admin/checkout", json=payload).json()["receipt_url"]
        shift_id = payload["shift_id"]
        receipt = client.get(receipt_url).text
        assert "Rs 300.00" in receipt and "Rs 60.00" in receipt
        closing = {"request_id": str(uuid4()), "counted_cash": "735.00"}
        closed = client.post(path, data=closing)
        assert closed.status_code == 200 and "Rs 740.00" in closed.text and "Rs -5.00" in closed.text
        assert client.post(path, data=closing).status_code == 200
        assert client.post(path, data={**closing, "counted_cash": "800.00"}).status_code == 409
        assert client.post("/admin/checkout", json=payload).json()["receipt_url"] == receipt_url
        sale_id = models.get_sales_page(1)[1].items[0].id
        token = uuid4()
        with pytest.raises(models.InventoryError, match="Open a register shift"):
            models.record_sale_return(sale_id, "0.5", "resellable", "Test refund", token)
        next_shift = cash_register.open_shift("100.00", uuid4())
        assert next_shift != shift_id
        stale = {**payload, "request_id": str(uuid4())}
        assert client.post("/admin/checkout", json=stale).status_code == 409
        refunded = models.record_sale_return(sale_id, "0.5", "resellable", "Test refund", token)
        assert refunded.refund == 60
        cash_register.close_shift(next_shift, "40", uuid4())
        assert models.record_sale_return(sale_id, "0.5", "resellable", "Test refund", token).replayed
    assert cash_register.get_shift(shift_id)["expected"] == 740
    next_summary = cash_register.get_shift(next_shift)
    assert next_summary["refunds"] == 60 and next_summary["expected"] == next_summary["counted_cash"] == 40
    with test_database() as connection:
        assert connection.execute("SELECT shift_id FROM sale_returns").fetchone()[0] == next_shift


def test_concurrent_shift_opening_allows_only_one_register_shift():
    def open_register(_):
        try:
            return cash_register.open_shift("100", uuid4())
        except models.InventoryError as failure:
            assert failure.status == 409
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(open_register, range(2)))
    assert sum(result is not None for result in results) == 1
