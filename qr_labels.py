from io import BytesIO

import qrcode

PRODUCT_QR_PREFIX = "product:"


def product_qr_payload(product_id: int) -> str:
    return f"{PRODUCT_QR_PREFIX}{product_id}"


def make_product_qr(code: str) -> bytes:
    image = qrcode.make(code)

    with BytesIO() as output:
        image.save(output)
        return output.getvalue()
