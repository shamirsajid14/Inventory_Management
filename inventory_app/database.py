import os
from contextvars import ContextVar
from pathlib import Path

from dotenv import load_dotenv
import psycopg


load_dotenv(Path(__file__).resolve().parents[1] / ".env")
staff_id = ContextVar("staff_id", default=None)
staff_locations = ContextVar("staff_locations", default=None)


def connect_db(*, dbname=None, autocommit=False):
    return psycopg.connect(
        host=os.getenv("PGHOST", "localhost"),
        port=os.getenv("PGPORT", "5432"),
        dbname=dbname or os.getenv("PGDATABASE", "inventory_db"),
        user=os.getenv("PGUSER", "postgres"),
        password=os.getenv("PGPASSWORD"),
        autocommit=autocommit,
        options=f"-c inventory.staff_id={staff_id.get()}" if staff_id.get() is not None else None,
    )
