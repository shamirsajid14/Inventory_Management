from fastapi.testclient import TestClient

from inventory_app.web import app
from inventory_app.inventory import models
from inventory_app.checkout.qr_labels import make_product_qr, product_qr_payload


def test_mixed_batch_uses_same_id_payload_on_each_label_and_reprint(test_database):
    eggs = models.add_product("Label eggs", "120", "1", "0", "Dairy", "dozen")
    rice = models.add_product("Label rice", "100", "2", "0", "Grains", "kg")
    with test_database() as connection:
        connection.execute("INSERT INTO product_barcodes VALUES (%s, %s)", (str(eggs.id), rice.id))
    with TestClient(app) as client:
        assert "/admin/products/labels" in client.get("/admin/products").text
        picker = client.get("/admin/products/labels")
        assert "Dairy" in picker.text and "Grains" in picker.text
        selection = {
            "layout": "a4", f"selected_{eggs.id}": "1", f"copies_{eggs.id}": "24",
            f"selected_{rice.id}": "1", f"copies_{rice.id}": "2",
        }
        preview = client.post("/admin/products/labels", data=selection)
        assert preview.status_code == 200
        assert preview.text.count("label-page-a4") == 2
        egg_qr = f"/admin/products/{eggs.id}/qr.png"
        rice_qr = f"/admin/products/{rice.id}/qr.png"
        assert preview.text.count(egg_qr) == 24 and preview.text.count(rice_qr) == 2
        assert f"<span>{eggs.id}</span>" in preview.text and f"<span>{rice.id}</span>" in preview.text
        single = client.post("/admin/products/labels", data={**selection, "layout": "single", f"copies_{eggs.id}": "1"})
        assert single.text.count("label-page-single") == 3 and egg_qr in single.text
        for product, url in ((eggs, egg_qr), (rice, rice_qr)):
            image = client.get(url)
            assert image.headers["content-type"] == "image/png"
            payload = product_qr_payload(product.id)
            assert image.content == make_product_qr(payload) == client.get(url).content
            assert client.get("/admin/checkout/lookup", params={"code": payload}).json()["id"] == product.id
            assert client.get("/admin/checkout/lookup", params={"code": str(product.id), "mode": "id"}).json()["id"] == product.id


def test_batch_requires_existing_selection_and_valid_copies():
    rice = models.add_product("Rice", "100", "2", "0", "", "kg")
    with TestClient(app) as client:
        for fields in (
            {"layout": "a4"},
            {"layout": "a4", f"selected_{rice.id}": "1", f"copies_{rice.id}": "0"},
            {"layout": "a4", "selected_99": "1", "copies_99": "10"},
            {"layout": "unknown", f"selected_{rice.id}": "1", f"copies_{rice.id}": "1"},
        ):
            assert client.post("/admin/products/labels", data=fields).status_code == 422
        assert client.get("/admin/products/99/qr.png").status_code == 404
