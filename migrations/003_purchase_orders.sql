BEGIN;

CREATE TABLE public.purchase_orders (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id INTEGER NOT NULL REFERENCES public.suppliers(id),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'ordered', 'partially_received', 'received', 'cancelled')),
    expected_delivery_date DATE
);

-- Use explicit precision checks so an invalid input is rejected before any rounding.
CREATE TABLE public.purchase_order_items (
    order_id INTEGER NOT NULL REFERENCES public.purchase_orders(id),
    product_id INTEGER NOT NULL REFERENCES public.products(id),
    unit TEXT NOT NULL CHECK (unit IN ('piece', 'dozen', 'kg')),
    quantity_ordered NUMERIC NOT NULL CHECK (
        quantity_ordered > 0 AND quantity_ordered <= 9999999999.999
        AND quantity_ordered = trunc(quantity_ordered, 3)
        AND (unit <> 'piece' OR quantity_ordered = trunc(quantity_ordered))
        AND (unit <> 'dozen' OR mod(quantity_ordered, 0.5) = 0)
    ),
    unit_cost NUMERIC NOT NULL CHECK (
        unit_cost BETWEEN 0 AND 99999999.99 AND unit_cost = trunc(unit_cost, 2)
    ),
    PRIMARY KEY (order_id, product_id),
    UNIQUE (order_id, product_id, unit)
);

CREATE INDEX purchase_order_items_product_idx ON public.purchase_order_items (product_id);

CREATE TABLE public.purchase_deliveries (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES public.purchase_orders(id),
    request_id UUID NOT NULL UNIQUE,
    received_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (order_id, id)
);

CREATE TABLE public.purchase_delivery_items (
    order_id INTEGER NOT NULL,
    delivery_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    unit TEXT NOT NULL,
    quantity_received NUMERIC NOT NULL CHECK (
        quantity_received > 0 AND quantity_received <= 9999999999.999
        AND quantity_received = trunc(quantity_received, 3)
        AND (unit <> 'piece' OR quantity_received = trunc(quantity_received))
        AND (unit <> 'dozen' OR mod(quantity_received, 0.5) = 0)
    ),
    PRIMARY KEY (order_id, delivery_id, product_id),
    FOREIGN KEY (order_id, delivery_id) REFERENCES public.purchase_deliveries(order_id, id),
    FOREIGN KEY (order_id, product_id, unit) REFERENCES public.purchase_order_items(order_id, product_id, unit)
);

COMMIT;
