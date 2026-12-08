BEGIN;

CREATE TABLE public.pos_receipts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id UUID NOT NULL UNIQUE,
    request_lines JSONB NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    total NUMERIC(22, 2) NOT NULL CHECK (total >= 0)
);

ALTER TABLE public.sales
    ADD COLUMN receipt_id BIGINT REFERENCES public.pos_receipts(id),
    ADD COLUMN receipt_product_name VARCHAR(100),
    ADD CONSTRAINT sales_receipt_name_check CHECK ((receipt_id IS NULL) = (receipt_product_name IS NULL)),
    ADD CONSTRAINT sales_receipt_product_key UNIQUE (receipt_id, product_id);

COMMIT;
