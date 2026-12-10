BEGIN;

CREATE TABLE public.stock_batches (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_id INTEGER NOT NULL
        REFERENCES public.products(id) ON DELETE CASCADE,
    batch_number VARCHAR(80)
        CHECK (batch_number IS NULL OR btrim(batch_number) <> ''),
    expires_on DATE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CHECK (batch_number IS NOT NULL OR expires_on IS NOT NULL),
    UNIQUE (id, product_id)
);

ALTER TABLE public.inventory_cost_layers
    ADD COLUMN batch_id BIGINT,
    ADD CONSTRAINT inventory_cost_layers_batch_fk
        FOREIGN KEY (batch_id, product_id)
        REFERENCES public.stock_batches(id, product_id);

CREATE INDEX stock_batches_product_expiry_idx
    ON public.stock_batches (product_id, expires_on);

CREATE INDEX inventory_cost_layers_available_batch_idx
    ON public.inventory_cost_layers (batch_id)
    WHERE batch_id IS NOT NULL AND remaining > 0;

COMMIT;