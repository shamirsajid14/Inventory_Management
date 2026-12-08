from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from psycopg import sql
import pytest

from database import connect_db
import models


ROOT = Path(__file__).resolve().parents[1]
PRE_FIFO_SCRIPTS = (
    "schema.sql", "categories.sql", "migrations/001_stock_movements.sql",
    "migrations/002_suppliers.sql", "migrations/003_purchase_orders.sql", "migrations/004_sales_returns.sql",
)
FIFO_MIGRATION = "migrations/005_fifo_costs.sql"
POS_MIGRATIONS = (
    "migrations/006_product_barcodes.sql", "migrations/007_pos_receipts.sql",
    "migrations/008_cash_register.sql", "migrations/009_pos_discounts.sql",
)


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
                     product_barcodes, pos_receipts, register_shifts
            RESTART IDENTITY
            """
        )
