BEGIN;

CREATE TABLE public.register_shifts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    open_request_id UUID NOT NULL UNIQUE,
    opened_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    starting_cash NUMERIC(22, 2) NOT NULL CHECK (starting_cash BETWEEN 0 AND 99999999999999999999.99),
    close_request_id UUID UNIQUE,
    closed_at TIMESTAMPTZ,
    counted_cash NUMERIC(22, 2) CHECK (counted_cash BETWEEN 0 AND 99999999999999999999.99),
    expected_cash NUMERIC,
    CHECK ((closed_at IS NULL AND close_request_id IS NULL AND counted_cash IS NULL AND expected_cash IS NULL)
        OR (closed_at IS NOT NULL AND close_request_id IS NOT NULL AND counted_cash IS NOT NULL AND expected_cash IS NOT NULL))
);

CREATE UNIQUE INDEX register_shifts_one_open_idx ON public.register_shifts ((true)) WHERE closed_at IS NULL;

ALTER TABLE public.pos_receipts
    ADD COLUMN shift_id BIGINT REFERENCES public.register_shifts(id),
    ADD COLUMN cash_tendered NUMERIC(22, 2),
    ADD COLUMN change_due NUMERIC(22, 2),
    ADD CONSTRAINT pos_receipts_cash_check CHECK (
        (shift_id IS NULL AND cash_tendered IS NULL AND change_due IS NULL)
        OR (shift_id IS NOT NULL AND cash_tendered IS NOT NULL AND change_due IS NOT NULL
            AND cash_tendered BETWEEN 0 AND 99999999999999999999.99
            AND change_due >= 0 AND cash_tendered - change_due = total)
    );
CREATE INDEX pos_receipts_shift_idx ON public.pos_receipts (shift_id);

ALTER TABLE public.sale_returns ADD COLUMN shift_id BIGINT REFERENCES public.register_shifts(id);
CREATE INDEX sale_returns_shift_idx ON public.sale_returns (shift_id);

COMMIT;
