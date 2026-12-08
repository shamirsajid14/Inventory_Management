BEGIN;

ALTER TABLE public.sales
    ADD COLUMN discount_kind TEXT CHECK (discount_kind IN ('fixed', 'percent')),
    ADD COLUMN discount_value NUMERIC(22, 2),
    ADD COLUMN discount_amount NUMERIC(22, 2) NOT NULL DEFAULT 0
        CHECK (discount_amount BETWEEN 0 AND 99999999999999999999.99),
    ADD COLUMN charged_amount NUMERIC(22, 2)
        CHECK (charged_amount BETWEEN 0 AND 99999999999999999999.99),
    ADD CONSTRAINT sales_discount_check CHECK (
        (discount_kind IS NULL AND discount_value IS NULL AND discount_amount = 0)
        OR (receipt_id IS NOT NULL AND charged_amount IS NOT NULL AND discount_kind IS NOT NULL
            AND discount_value IS NOT NULL AND discount_value BETWEEN 0 AND 99999999999999999999.99
            AND ((discount_kind = 'fixed' AND discount_value = discount_amount)
                 OR (discount_kind = 'percent' AND discount_value <= 100)))
    );

COMMIT;
