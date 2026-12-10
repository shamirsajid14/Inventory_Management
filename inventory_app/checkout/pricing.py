from dataclasses import dataclass
from decimal import Decimal

from psycopg.errors import ForeignKeyViolation, RestrictViolation
from psycopg.rows import dict_row

from inventory_app.inventory import models
from inventory_app.payments.cash_register import cash_amount


@dataclass(frozen=True)
class TaxRate:
    id: int | None
    label: str
    rate: Decimal


@dataclass(frozen=True)
class DiscountPreset:
    id: int | None
    label: str
    kind: str
    value: Decimal


def checkout_taxes(cursor, product_ids):
    cursor.execute(
        """
        SELECT p.id, t.id, t.label, t.rate
        FROM products AS p
        JOIN tax_rates AS t
            ON t.id = COALESCE(p.tax_rate_id, (SELECT id FROM tax_rates WHERE is_default))
           AND t.active
        WHERE p.id = ANY(%s) AND NOT p.tax_exempt
        """,
        (list(product_ids),),
    )
    return {product_id: TaxRate(*rate) for product_id, *rate in cursor.fetchall()}


def checkout_presets(cursor, preset_ids):
    cursor.execute(
        "SELECT id, label, kind, value FROM discount_presets WHERE active AND id = ANY(%s)",
        (list(preset_ids),),
    )
    return {row[0]: DiscountPreset(*row) for row in cursor.fetchall()}


def available_presets():
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id, label, kind, value FROM discount_presets WHERE active ORDER BY lower(label), id")
        return [DiscountPreset(*row) for row in cursor.fetchall()]


def settings():
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        taxes = cursor.execute(
            """
            SELECT t.*, EXISTS (SELECT 1 FROM sales WHERE tax_rate_id = t.id) AS used
            FROM tax_rates AS t ORDER BY is_default DESC, lower(label), id
            """
        ).fetchall()
        discounts = cursor.execute(
            """
            SELECT d.*, EXISTS (SELECT 1 FROM sales WHERE discount_preset_id = d.id) AS used
            FROM discount_presets AS d ORDER BY lower(label), id
            """
        ).fetchall()
        products = cursor.execute(
            """
            SELECT p.id, p.name, p.tax_exempt, p.tax_rate_id, t.label AS tax_label, t.active AS tax_active
            FROM products AS p LEFT JOIN tax_rates AS t ON t.id = p.tax_rate_id
            ORDER BY lower(p.name), p.id
            """
        ).fetchall()
        return taxes, discounts, products


def _setting_label(raw):
    label = (raw or "").strip()
    if not label or len(label) > 80 or "\x00" in label:
        raise models.InventoryError("Enter a name of 1 to 80 characters.", "label")
    return label


def save_tax(rate_id, label, rate, *, active, default):
    label = _setting_label(label)
    rate = models.decimal_value(
        rate, "Tax rate", "rate", Decimal(100), models.PAISA, "Tax rate allows up to two decimal places.",
    )
    default = active and default
    with models.connect_db() as connection, connection.cursor() as cursor:
        # Serialize changes to the single default and keep checkout snapshots stable through commit.
        cursor.execute("LOCK TABLE tax_rates IN SHARE ROW EXCLUSIVE MODE")
        if default:
            cursor.execute("UPDATE tax_rates SET is_default = false WHERE is_default")
        if rate_id is None:
            cursor.execute(
                "INSERT INTO tax_rates (label, rate, active, is_default) VALUES (%s, %s, %s, %s)",
                (label, rate, active, default),
            )
        else:
            cursor.execute(
                "UPDATE tax_rates SET label = %s, rate = %s, active = %s, is_default = %s WHERE id = %s",
                (label, rate, active, default, rate_id),
            )
            if not cursor.rowcount:
                raise models.InventoryError("Tax rate not found.", status=404)


def save_discount(preset_id, label, kind, value, *, active):
    label = _setting_label(label)
    if kind not in {"fixed", "percent"}:
        raise models.InventoryError("Choose a fixed or percentage discount.", "kind")
    value = cash_amount(value, "Discount")
    if kind == "percent" and value > 100:
        raise models.InventoryError("A percentage discount must be from 0 to 100.", "value")
    with models.connect_db() as connection, connection.cursor() as cursor:
        if preset_id is None:
            cursor.execute(
                "INSERT INTO discount_presets (label, kind, value, active) VALUES (%s, %s, %s, %s)",
                (label, kind, value, active),
            )
        else:
            cursor.execute(
                "UPDATE discount_presets SET label = %s, kind = %s, value = %s, active = %s WHERE id = %s",
                (label, kind, value, active, preset_id),
            )
            if not cursor.rowcount:
                raise models.InventoryError("Discount preset not found.", status=404)


def set_product_tax(product_id, rate_id, *, exempt=False):
    with models.connect_db() as connection, connection.cursor() as cursor:
        cursor.execute("LOCK TABLE tax_rates IN SHARE MODE")
        models._read_product(cursor, product_id, lock=True)
        if rate_id is not None:
            cursor.execute("SELECT 1 FROM tax_rates WHERE id = %s AND active", (rate_id,))
            if cursor.fetchone() is None:
                raise models.InventoryError("Select an active tax rate.", "tax_choice", 409)
        cursor.execute(
            "UPDATE products SET tax_rate_id = %s, tax_exempt = %s WHERE id = %s",
            (rate_id, exempt, product_id),
        )


def remove_setting(kind, setting_id):
    try:
        with models.connect_db() as connection, connection.cursor() as cursor:
            if kind == "tax":
                cursor.execute("LOCK TABLE tax_rates IN SHARE ROW EXCLUSIVE MODE")
                cursor.execute("DELETE FROM tax_rates WHERE id = %s", (setting_id,))
            else:
                cursor.execute("DELETE FROM discount_presets WHERE id = %s", (setting_id,))
            if not cursor.rowcount:
                raise models.InventoryError("Setting not found.", status=404)
    except (ForeignKeyViolation, RestrictViolation):
        raise models.InventoryError("This setting has been used in a sale. Deactivate it to keep its history.", status=409) from None
