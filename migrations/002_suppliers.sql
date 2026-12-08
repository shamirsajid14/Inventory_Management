BEGIN;

CREATE TABLE public.suppliers (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name VARCHAR(150) NOT NULL CHECK (btrim(name) <> ''),
    contact_name VARCHAR(150),
    phone VARCHAR(40),
    email VARCHAR(254),
    lead_time_days INTEGER CHECK (lead_time_days >= 0),
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE public.product_suppliers (
    product_id INTEGER NOT NULL
        REFERENCES public.products(id) ON DELETE CASCADE,
    supplier_id INTEGER NOT NULL
        REFERENCES public.suppliers(id),
    PRIMARY KEY (product_id, supplier_id)
);

CREATE INDEX product_suppliers_supplier_id_idx
    ON public.product_suppliers (supplier_id);

COMMIT;