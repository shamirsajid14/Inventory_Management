"""Optional fictional inventory for the Compose database."""

from os import getenv

import models


PRODUCTS = (
    ("Demo Eggs", "120", "8", "1", "Demo Dairy", "dozen"),
    ("Demo Rice", "100", "15.500", "2", "Demo Grains", "kg"),
    ("Demo Jam", "180", "12", "2", "Demo Pantry", "piece"),
)


def main():
    if getenv("PGHOST") != "db" or getenv("PGDATABASE") != "inventory_demo":
        raise SystemExit("Run demo_data.py in the Compose app service against inventory_demo.")
    with models.connect_db() as connection:
        if connection.execute("SELECT current_database()").fetchone()[0] != "inventory_demo":
            raise SystemExit("Could not verify the Compose database.")
    existing = {product[1] for product in models.get_products()}
    added = 0
    for product in PRODUCTS:
        if product[0] not in existing:
            models.add_product(*product)
            added += 1
    print(f"Fictional demo products added: {added}")


if __name__ == "__main__":
    main()
