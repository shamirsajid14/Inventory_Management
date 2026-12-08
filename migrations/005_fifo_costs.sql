BEGIN;

LOCK TABLE public.products IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE public.inventory_cost_layers (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES public.products(id) ON DELETE CASCADE,
    unit TEXT NOT NULL CHECK (unit IN ('kg', 'dozen', 'piece')),
    quantity NUMERIC(13, 3) NOT NULL CHECK (quantity > 0),
    remaining NUMERIC(13, 3) NOT NULL CHECK (remaining >= 0 AND remaining <= quantity),
    unit_cost NUMERIC(10, 2) CHECK (unit_cost BETWEEN 0 AND 99999999.99),
    order_id INTEGER,
    delivery_id INTEGER,
    return_id BIGINT REFERENCES public.sale_returns(id),
    CHECK ((order_id IS NULL) = (delivery_id IS NULL)),
    CHECK (delivery_id IS NULL OR (unit_cost IS NOT NULL AND return_id IS NULL)),
    UNIQUE (order_id, delivery_id, product_id),
    FOREIGN KEY (order_id, delivery_id, product_id)
        REFERENCES public.purchase_delivery_items(order_id, delivery_id, product_id)
);

CREATE INDEX inventory_cost_layers_available_idx
    ON public.inventory_cost_layers (product_id, id) WHERE remaining > 0;
CREATE INDEX inventory_cost_layers_product_idx ON public.inventory_cost_layers (product_id);

CREATE TABLE public.sale_cost_allocations (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sale_id INTEGER NOT NULL REFERENCES public.sales(id),
    layer_id BIGINT NOT NULL REFERENCES public.inventory_cost_layers(id),
    quantity NUMERIC(13, 3) NOT NULL CHECK (quantity > 0),
    UNIQUE (sale_id, layer_id)
);

CREATE TABLE public.return_cost_allocations (
    return_id BIGINT NOT NULL REFERENCES public.sale_returns(id),
    sale_allocation_id BIGINT NOT NULL REFERENCES public.sale_cost_allocations(id),
    quantity NUMERIC(13, 3) NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (return_id, sale_allocation_id)
);

CREATE INDEX return_cost_allocations_sale_allocation_idx
    ON public.return_cost_allocations (sale_allocation_id);
CREATE INDEX sale_returns_returned_at_idx ON public.sale_returns (returned_at);

-- Prior receipts do not establish the valuation of stock still on hand.
INSERT INTO public.inventory_cost_layers (product_id, unit, quantity, remaining)
SELECT id, COALESCE(unit, 'piece'), quantity, quantity FROM public.products WHERE quantity > 0;

COMMIT;
