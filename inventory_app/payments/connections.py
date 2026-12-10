import json
from os import getenv

from cryptography.fernet import Fernet, InvalidToken
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from inventory_app.inventory import models
from inventory_app.payments import providers as payment_providers
from inventory_app.database import staff_id


METHODS = {"card": "Card terminal", "wallet": "Wallet/QR"}


def _cipher():
    try:
        return Fernet(getenv("PAYMENT_SETTINGS_KEY", "").encode("ascii"))
    except (ValueError, UnicodeError):
        raise models.InventoryError("Set a valid PAYMENT_SETTINGS_KEY in the deployment to use saved credentials.", status=503) from None


def _decrypt(ciphertext):
    if ciphertext is None:
        return {}
    try:
        return json.loads(_cipher().decrypt(bytes(ciphertext)))
    except (InvalidToken, ValueError):
        raise models.InventoryError("Saved credentials could not be opened with the deployment key.", status=503) from None


def list_connections():
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT c.id, c.method, c.provider, c.mode, c.current_revision, c.enabled, c.test_passed,
                   c.tested_at AT TIME ZONE 'Asia/Karachi' AS tested_at,
                   c.changed_at AT TIME ZONE 'Asia/Karachi' AS changed_at,
                   r.configured_fields, a.username AS changed_by
            FROM payment_connections AS c
            JOIN payment_connection_revisions AS r ON r.id = c.current_revision
            LEFT JOIN staff_accounts AS a ON a.id = c.changed_by
            ORDER BY c.method, c.id
            """
        ).fetchall()


def _connection(cursor, connection_id, *, lock=False):
    row = cursor.execute(
        """
        SELECT c.*, r.encrypted_credentials
        FROM payment_connections AS c LEFT JOIN payment_connection_revisions AS r ON r.id = c.current_revision
        WHERE c.id = %s
        """ + (" FOR UPDATE OF c" if lock else ""),
        (connection_id,),
    ).fetchone()
    if row is None:
        raise models.InventoryError("Payment connection not found.", status=404)
    return row


def _audit(cursor, connection_id, action):
    actor = staff_id.get()
    cursor.execute(
        """
        INSERT INTO staff_audit (staff_id, staff_name, action, record_type, record_id)
        VALUES (%s, (SELECT username FROM staff_accounts WHERE id = %s), %s, 'payment connection', %s)
        """,
        (actor, actor, action, connection_id),
    )


def _credentials(spec, entries, saved):
    credentials = saved.copy()
    for field in spec.fields:
        value = entries.get(field.name, "")
        if value.strip():
            if len(value) > 1024 or "\x00" in value:
                raise models.InventoryError(f"Enter a valid value for {field.label}.")
            credentials[field.name] = value
        if field.required and not credentials.get(field.name):
            raise models.InventoryError(f"{field.label} is required for this provider.")
    return credentials


def save_connection(connection_id, entries):
    try:
        with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
            previous = _connection(cursor, connection_id, lock=True) if connection_id is not None else None
            source = previous if previous is not None else entries
            method, provider, mode = (source.get(key, "") for key in ("method", "provider", "mode"))
            spec = payment_providers.provider_spec(provider)
            if method not in spec.methods or not payment_providers.supports_mode(spec, mode):
                raise models.InventoryError("Choose a method and mode supported by the provider.")

            saved = _decrypt(previous["encrypted_credentials"]) if previous else {}
            credentials = _credentials(spec, entries, saved)
            if previous is not None and credentials == saved:
                return
            encrypted = _cipher().encrypt(json.dumps(credentials).encode()) if credentials else None
            if previous is None:
                connection_id = cursor.execute(
                    "INSERT INTO payment_connections (method, provider, mode, changed_by) VALUES (%s, %s, %s, %s) RETURNING id",
                    (method, provider, mode, staff_id.get()),
                ).fetchone()["id"]
            revision = cursor.execute(
                """
                INSERT INTO payment_connection_revisions (connection_id, encrypted_credentials, configured_fields, created_by)
                VALUES (%s, %s, %s, %s) RETURNING id
                """,
                (connection_id, encrypted, sorted(credentials), staff_id.get()),
            ).fetchone()["id"]
            cursor.execute(
                """
                UPDATE payment_connections SET current_revision = %s, tested_at = NULL, test_passed = NULL,
                    enabled = false, changed_at = clock_timestamp(), changed_by = %s WHERE id = %s
                """,
                (revision, staff_id.get(), connection_id),
            )
            _audit(cursor, connection_id, "payment connection saved")
    except UniqueViolation:
        raise models.InventoryError("That method, provider, and mode already have a connection. Edit it below.", status=409) from None


def _build_adapter(row):
    return payment_providers.configured_adapter(row["provider"], row["mode"], _decrypt(row["encrypted_credentials"]))


def test_connection(connection_id):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        saved = _connection(cursor, connection_id)
    try:
        passed = _build_adapter(saved).test_connection() is True
    except models.InventoryError:
        passed = False
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        current = _connection(cursor, connection_id, lock=True)
        if current["current_revision"] != saved["current_revision"]:
            raise models.InventoryError("The connection changed during the test. Test the current settings.", status=409)
        cursor.execute(
            """
            UPDATE payment_connections SET tested_at = clock_timestamp(), test_passed = %s, enabled = enabled AND %s,
                changed_at = clock_timestamp(), changed_by = %s WHERE id = %s
            """,
            (passed, passed, staff_id.get(), connection_id),
        )
        _audit(cursor, connection_id, "payment connection test passed" if passed else "payment connection test failed")
    return passed


def set_enabled(connection_id, enabled):
    try:
        with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
            row = _connection(cursor, connection_id, lock=True)
            if enabled:
                spec = payment_providers.provider_spec(row["provider"])
                if not payment_providers.supports_mode(spec, row["mode"]) or not payment_providers.mode_enabled(row["mode"]):
                    raise models.InventoryError("The deployment or provider does not support this mode.", status=409)
                if not row["test_passed"]:
                    raise models.InventoryError("Test the saved connection successfully before enabling it.", status=409)
                _build_adapter(row)
            if row["enabled"] != enabled:
                cursor.execute(
                    "UPDATE payment_connections SET enabled = %s, changed_at = clock_timestamp(), changed_by = %s WHERE id = %s",
                    (enabled, staff_id.get(), connection_id),
                )
                _audit(cursor, connection_id, "payment connection enabled" if enabled else "payment connection disabled")
    except UniqueViolation:
        raise models.InventoryError("Disable the current connection for this payment method first.", status=409) from None


def _available_provider(rows, allow_fallback):
    if not rows and allow_fallback and payment_providers.mode_enabled("sandbox"):
        return "test"
    return next((row["provider"] for row in rows
                 if row["enabled"] and payment_providers.mode_enabled(row["mode"])), None)


def checkout_options(*, allow_fallback=True):
    rows = list_connections()
    return {method: provider for method in METHODS
            if (provider := _available_provider([row for row in rows if row["method"] == method], allow_fallback)) is not None}


def checkout_revision(cursor, method, provider, *, allow_fallback=True):
    with cursor.connection.cursor(row_factory=dict_row) as settings:
        rows = settings.execute(
            """
            SELECT c.provider, c.mode, c.enabled, c.current_revision, r.encrypted_credentials
            FROM payment_connections AS c JOIN payment_connection_revisions AS r ON r.id = c.current_revision
            WHERE c.method = %s FOR SHARE OF c
            """,
            (method,),
        ).fetchall()
    if _available_provider(rows, allow_fallback) != provider:
        raise models.InventoryError("No enabled connection is available for that payment method and provider.", status=409)
    if not rows:
        payment_providers.adapter(provider)
        return None
    selected = next(row for row in rows if row["enabled"])
    _build_adapter(selected)
    return selected["current_revision"]


def attempt_adapter(provider, revision_id):
    if revision_id is None:
        return payment_providers.adapter(provider)
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            """
            SELECT c.provider, c.mode, r.encrypted_credentials
            FROM payment_connection_revisions AS r JOIN payment_connections AS c ON c.id = r.connection_id
            WHERE r.id = %s AND c.provider = %s
            """,
            (revision_id, provider),
        ).fetchone()
    if row is None:
        raise models.InventoryError("Payment connection revision not found.", status=404)
    return _build_adapter(row)
