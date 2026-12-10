from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from psycopg import sql
import pytest
from fastapi.testclient import TestClient

from inventory_app.database import connect_db
from inventory_app.inventory import models
from inventory_app.staff import accounts as staff


ROOT = Path(__file__).resolve().parents[1]
PRE_FIFO_SCRIPTS = (
    "sql/schema.sql", "sql/categories.sql", "migrations/001_stock_movements.sql",
    "migrations/002_suppliers.sql", "migrations/003_purchase_orders.sql", "migrations/004_sales_returns.sql",
)
FIFO_MIGRATION = "migrations/005_fifo_costs.sql"
POS_MIGRATIONS = (
    "migrations/006_product_barcodes.sql", "migrations/007_pos_receipts.sql",
    "migrations/008_cash_register.sql", "migrations/009_pos_discounts.sql",
    "migrations/010_stock_batches.sql", "migrations/011_batch_tracking_links.sql",
    "migrations/012_taxes_and_discount_presets.sql",
    "migrations/013_document_numbers.sql",
    "migrations/014_staff_and_audit.sql",
    "migrations/015_payment_integration.sql",
    "migrations/016_physical_stock_counts.sql",
    "migrations/017_locations_and_transfers.sql",
    "migrations/018_payment_connections.sql",
    "migrations/019_staff_location_permissions.sql",
)
TEST_SESSION = "t" * 43


@contextmanager
def disposable_database(scripts):
    name = f"inventory_test_{uuid4().hex}"
    identifier = sql.Identifier(name)
    with connect_db(dbname="postgres", autocommit=True) as maintenance:
        maintenance.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
    try:
        def connect():
            connection = connect_db(dbname=name)
            if connection.info.dbname != name:
                connection.close()
                raise RuntimeError("Integration tests reached an unexpected database.")
            return connection

        with connect() as connection:
            connection.autocommit = True
            for script in scripts:
                connection.execute((ROOT / script).read_text(encoding="utf-8"))
        yield connect
    finally:
        with connect_db(dbname="postgres", autocommit=True) as maintenance:
            maintenance.execute(sql.SQL("DROP DATABASE {}").format(identifier))


@pytest.fixture(scope="session")
def test_database():
    with disposable_database((*PRE_FIFO_SCRIPTS, FIFO_MIGRATION, *POS_MIGRATIONS)) as connect:
        yield connect


@pytest.fixture
def fifo_upgrade_database(monkeypatch):
    with disposable_database(PRE_FIFO_SCRIPTS) as connect:
        monkeypatch.setattr(models, "connect_db", connect)
        yield connect, "\n".join((ROOT / script).read_text(encoding="utf-8")
                                 for script in (FIFO_MIGRATION, *POS_MIGRATIONS))


@pytest.fixture(autouse=True)
def isolated_inventory(test_database, monkeypatch):
    monkeypatch.setattr(models, "connect_db", test_database)
    with test_database() as connection:
        connection.execute(
            """
            TRUNCATE purchase_delivery_items, purchase_deliveries, purchase_order_items, purchase_orders,
                     product_suppliers, suppliers, stock_movements, sale_returns, sales, products, categories,
                     inventory_cost_layers, sale_cost_allocations, return_cost_allocations,
                     product_barcodes, pos_receipts, register_shifts, stock_batches, tax_rates, discount_presets,
                     document_numbers, staff_sessions, staff_audit, staff_accounts,
                     payment_checkouts, payment_checkout_lines, payment_attempts, payment_events,
                     payment_return_requests, payment_refunds, stock_counts, stock_count_lines,
                     stock_locations, stock_transfers, stock_transfer_items, stock_transfer_allocations,
                     payment_connections, payment_connection_revisions, staff_location_assignments
            RESTART IDENTITY
            """
        )
        connection.execute("INSERT INTO stock_locations (name) VALUES ('Main stockroom')")
        owner = connection.execute(
            "INSERT INTO staff_accounts (username, password_hash, role) VALUES ('test-owner', 'unused', 'owner') RETURNING id",
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO staff_sessions VALUES (%s, %s, now() + interval '1 day')", (staff._token_hash(TEST_SESSION), owner),
        )
    original_init = TestClient.__init__

    def authenticated_client(self, *args, **kwargs):
        kwargs.setdefault("cookies", {staff.SESSION_COOKIE: TEST_SESSION})
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", authenticated_client)
