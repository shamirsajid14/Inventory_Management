BEGIN;

CREATE TABLE public.tax_rates (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label VARCHAR(80) NOT NULL CHECK (btrim(label) <> ''),
    rate NUMERIC(5, 2) NOT NULL CHECK (rate BETWEEN 0 AND 100),
    active BOOLEAN NOT NULL DEFAULT true,
    is_default BOOLEAN NOT NULL DEFAULT false,
    CHECK (NOT is_default OR active)
);
CREATE UNIQUE INDEX tax_rates_one_default_idx ON public.tax_rates (is_default) WHERE is_default;

CREATE TABLE public.discount_presets (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label VARCHAR(80) NOT NULL CHECK (btrim(label) <> ''),
    kind TEXT NOT NULL CHECK (kind IN ('fixed', 'percent')),
    value NUMERIC(22, 2) NOT NULL CHECK (value BETWEEN 0 AND 99999999999999999999.99),
    active BOOLEAN NOT NULL DEFAULT true,
    CHECK (kind <> 'percent' OR value <= 100)
);

ALTER TABLE public.products
    ADD COLUMN tax_rate_id INTEGER REFERENCES public.tax_rates(id) ON DELETE SET NULL,
    ADD COLUMN tax_exempt BOOLEAN NOT NULL DEFAULT false,
    ADD CONSTRAINT products_tax_choice_check CHECK (NOT tax_exempt OR tax_rate_id IS NULL);
CREATE INDEX products_tax_rate_idx ON public.products (tax_rate_id);

ALTER TABLE public.sales
    ADD COLUMN tax_rate_id INTEGER REFERENCES public.tax_rates(id) ON DELETE RESTRICT,
    ADD COLUMN tax_label VARCHAR(80),
    ADD COLUMN tax_rate NUMERIC(5, 2) CHECK (tax_rate BETWEEN 0 AND 100),
    ADD COLUMN tax_amount NUMERIC(22, 2) NOT NULL DEFAULT 0,
    ADD COLUMN discount_preset_id INTEGER REFERENCES public.discount_presets(id) ON DELETE RESTRICT,
    ADD COLUMN discount_label VARCHAR(80),
    ADD CONSTRAINT sales_tax_snapshot_check CHECK (
        (tax_rate_id IS NULL AND tax_label IS NULL AND tax_rate IS NULL AND tax_amount = 0)
        OR (tax_rate_id IS NOT NULL AND tax_label IS NOT NULL AND tax_rate IS NOT NULL
            AND receipt_id IS NOT NULL AND charged_amount IS NOT NULL AND tax_amount BETWEEN 0 AND charged_amount)
    ),
    ADD CONSTRAINT sales_discount_preset_snapshot_check CHECK (
        (discount_preset_id IS NULL AND discount_label IS NULL)
        OR (discount_preset_id IS NOT NULL AND discount_label IS NOT NULL AND discount_kind IS NOT NULL)
    );
CREATE INDEX sales_tax_rate_idx ON public.sales (tax_rate_id);
CREATE INDEX sales_discount_preset_idx ON public.sales (discount_preset_id);

ALTER TABLE public.sale_returns
    ADD COLUMN tax_refund NUMERIC(22, 2) NOT NULL DEFAULT 0 CHECK (tax_refund BETWEEN 0 AND refund_amount);

COMMIT;
