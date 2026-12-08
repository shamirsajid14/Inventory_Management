BEGIN;

CREATE TABLE public.product_barcodes (
    barcode VARCHAR(64) PRIMARY KEY
        CHECK (barcode ~ '^[0-9A-Za-z][0-9A-Za-z._-]*$'),
    product_id INTEGER NOT NULL
        REFERENCES public.products(id) ON DELETE CASCADE
);

CREATE INDEX product_barcodes_product_id_idx
    ON public.product_barcodes (product_id);

COMMIT;