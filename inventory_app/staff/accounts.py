import argparse
from dataclasses import dataclass
from getpass import getpass
import hashlib
import hmac
import re
import secrets

from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from inventory_app.inventory import models


ROLES = {"cashier": 1, "manager": 2, "owner": 3}
LANDINGS = {"cashier": "/admin/checkout", "manager": "/admin/manager", "owner": "/admin/owner"}
SESSION_COOKIE = "inventory_session"
SESSION_SECONDS = 12 * 60 * 60


@dataclass(frozen=True)
class Staff:
    id: int
    username: str
    role: str

    def can(self, role):
        return ROLES[self.role] >= ROLES[role]


def _hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)


def _new_password(password):
    if not 12 <= len(password) <= 128:
        raise models.InventoryError("Use a password of 12 to 128 characters.")
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}:{_hash(password, salt).hex()}"


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_session(cursor, account_id):
    token = secrets.token_urlsafe(32)
    cursor.execute("DELETE FROM staff_sessions WHERE staff_id = %s AND expires_at <= now()", (account_id,))
    cursor.execute(
        "INSERT INTO staff_sessions VALUES (%s, %s, now() + make_interval(secs => %s))",
        (_token_hash(token), account_id, SESSION_SECONDS),
    )
    return token


def sign_in(username, password, selected_role):
    if selected_role not in ROLES or len(username) > 40 or len(password) > 128:
        return None
    with models.connect_db() as connection, connection.cursor() as cursor:
        row = cursor.execute(
            "SELECT id, password_hash, role FROM staff_accounts WHERE username = %s AND active FOR SHARE",
            (username.strip().lower(),),
        ).fetchone()
        salt, expected = row[1].split(":") if row else ("00" * 16, "00" * 64)
        valid_password = hmac.compare_digest(_hash(password, bytes.fromhex(salt)).hex(), expected)
        if not valid_password or row is None or row[2] != selected_role:
            return None
        return new_session(cursor, row[0]), row[2]


def session_staff(token):
    if not token or len(token) != 43:
        return None
    with models.connect_db() as connection:
        row = connection.execute(
            """
            SELECT a.id, a.username, a.role FROM staff_sessions AS s
            JOIN staff_accounts AS a ON a.id = s.staff_id
            WHERE s.token_hash = %s AND s.expires_at > now() AND a.active
            """,
            (_token_hash(token),),
        ).fetchone()
        return Staff(*row) if row is not None else None


def sign_out(token):
    if token:
        with models.connect_db() as connection:
            connection.execute("DELETE FROM staff_sessions WHERE token_hash = %s", (_token_hash(token),))


def save_account(account_id, username, role, password, *, active=True, bootstrap=False, location_ids=None):
    username = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,39}", username):
        raise models.InventoryError("Use 2 to 40 letters, numbers, dots, underscores or hyphens for the username.")
    if role not in ROLES:
        raise models.InventoryError("Choose a staff role.")
    password_hash = _new_password(password) if password or account_id is None else None
    try:
        with models.connect_db() as connection, connection.cursor() as cursor:
            cursor.execute("LOCK TABLE staff_accounts IN SHARE ROW EXCLUSIVE MODE")
            if bootstrap and cursor.execute("SELECT EXISTS (SELECT 1 FROM staff_accounts WHERE role = 'owner')").fetchone()[0]:
                raise models.InventoryError("An owner account already exists.")
            if account_id is None:
                cursor.execute(
                    "INSERT INTO staff_accounts (username, role, password_hash, active) VALUES (%s, %s, %s, %s) RETURNING id",
                    (username, role, password_hash, active),
                )
                _save_locations(cursor, cursor.fetchone()[0], role, location_ids if location_ids is not None else ([1] if role == 'cashier' else []))
                return
            if role != "owner" or not active:
                other = cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM staff_accounts WHERE active AND role = 'owner' AND id <> %s)",
                    (account_id,),
                ).fetchone()[0]
                if not other:
                    raise models.InventoryError("Keep at least one active owner.")
            cursor.execute(
                """
                UPDATE staff_accounts SET username = %s, role = %s, active = %s,
                    password_hash = COALESCE(%s, password_hash) WHERE id = %s
                """,
                (username, role, active, password_hash, account_id),
            )
            if not cursor.rowcount:
                raise models.InventoryError("Staff account not found.", status=404)
            if location_ids is not None or role == 'owner':
                _save_locations(cursor, account_id, role, location_ids or [])
            if password_hash or not active:
                cursor.execute("DELETE FROM staff_sessions WHERE staff_id = %s", (account_id,))
    except UniqueViolation:
        raise models.InventoryError("That username is already in use.", status=409) from None


def _save_locations(cursor, account_id, role, location_ids):
    cursor.execute("DELETE FROM staff_location_assignments WHERE staff_id = %s", (account_id,))
    if role != "owner":
        for location in set(location_ids):
            models.require_location(cursor, location)
            cursor.execute("INSERT INTO staff_location_assignments VALUES (%s, %s)", (account_id, location))


def location_ids(account):
    if account.role == "owner":
        return None
    with models.connect_db() as connection:
        return [row[0] for row in connection.execute(
            "SELECT location_id FROM staff_location_assignments WHERE staff_id = %s ORDER BY location_id",
            (account.id,),
        )]


def accounts():
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("SELECT id, username, role, active, ARRAY(SELECT location_id FROM staff_location_assignments WHERE staff_id = a.id) AS location_ids FROM staff_accounts AS a ORDER BY username").fetchall()


def audit_history(search):
    with models.connect_db() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT staff_name, occurred_at AT TIME ZONE 'Asia/Karachi' AS occurred_at, action, record_type, record_id
            FROM staff_audit
            WHERE concat_ws(' ', staff_name, action, record_type, record_id) ILIKE %s
            ORDER BY id DESC LIMIT 100
            """,
            (f"%{search}%",),
        ).fetchall()


def main():
    parser = argparse.ArgumentParser(description="Create the first inventory owner.")
    parser.add_argument("username")
    args = parser.parse_args()
    password = getpass("Owner password: ")
    if password != getpass("Confirm password: "):
        parser.exit(1, "Passwords did not match.\n")
    try:
        save_account(None, args.username, "owner", password, bootstrap=True)
    except models.InventoryError as error:
        parser.exit(1, f"{error}\n")
    print("Owner account created.")
