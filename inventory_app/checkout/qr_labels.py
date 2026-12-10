from io import BytesIO

import qrcode

PRODUCT_QR_PREFIX = "product:"
BATCH_QR_PREFIX = "batch:"


def product_qr_payload(product_id: int) -> str:
    return f"{PRODUCT_QR_PREFIX}{product_id}"


def batch_qr_payload(batch_id: int) -> str:
    return f"{BATCH_QR_PREFIX}{batch_id}"


def make_product_qr(code: str) -> bytes:
    image = qrcode.make(code)

    with BytesIO() as output:
        image.save(output)
        return output.getvalue()
