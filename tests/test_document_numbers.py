from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from inventory_app.web import CartItem
from inventory_app.payments import cash_register
from inventory_app.inventory import models
from inventory_app.checkout import pos


def test_registry_retries_a_forced_collision(test_database):
    class UndoCandidate(Exception):
        pass

    try:
        with test_database() as conn:
            conn.execute("INSERT INTO document_numbers (number) VALUES (100000000000)")
            conn.execute("CREATE TEMP SEQUENCE candidates START WITH 100000000000")
            conn.execute("""
                CREATE OR REPLACE FUNCTION public.document_number_candidate() RETURNS BIGINT
                LANGUAGE SQL VOLATILE AS $$ SELECT nextval('pg_temp.candidates') $$
            """)
            assert conn.execute("SELECT reserve_document_number()").fetchone()[0] == 100000000001
            raise UndoCandidate
    except UndoCandidate:
        pass


def test_concurrent_checkout_retries_reserve_one_receipt(test_database):
    product = models.add_product("Concurrent tea", "10", "2", "0", "")
    shift = cash_register.open_shift("0", uuid4())
    token, barrier = uuid4(), Barrier(2)

    def checkout():
        barrier.wait(timeout=5)
        return pos.checkout([CartItem(product_id=product.id, quantity="1")], token, "10.00", shift, "10")

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = [workers.submit(checkout) for _ in range(2)]
        number = first.result(timeout=15)
        assert second.result(timeout=15) == number
    with test_database() as conn:
        assert conn.execute("SELECT number FROM document_numbers").fetchall() == [(number,)]
    assert pos.receipt(number)[0]["number"] == number
    assert models.get_product(product.id).quantity == 1
