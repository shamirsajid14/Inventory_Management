BEGIN;

DO $$
DECLARE duplicate RECORD;
BEGIN
    FOR duplicate IN
        WITH existing AS (
            SELECT id, 'receipt' AS kind FROM pos_receipts
            UNION ALL SELECT id, 'purchase order' FROM purchase_orders
            UNION ALL SELECT id, 'return' FROM sale_returns
        )
        SELECT id, string_agg(kind, ', ' ORDER BY kind) AS kinds
        FROM existing GROUP BY id HAVING count(*) > 1 ORDER BY id
    LOOP
        RAISE NOTICE 'Shared legacy document number % (%). Original references are retained.',
            duplicate.id, duplicate.kinds;
    END LOOP;
END
$$;

CREATE TABLE public.document_numbers (
    number BIGINT PRIMARY KEY CHECK (number > 0),
    reserved_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

-- Historical references were primary keys scoped to each document type.
-- Reserve their numeric values globally without renumbering overlapping references.
INSERT INTO public.document_numbers (number)
SELECT id FROM public.pos_receipts
UNION SELECT id FROM public.purchase_orders
UNION SELECT id FROM public.sale_returns;

CREATE FUNCTION public.document_number_candidate() RETURNS BIGINT
LANGUAGE SQL VOLATILE AS $$
    SELECT 100000000000 + floor(random() * 900000000000)::bigint
$$;

CREATE FUNCTION public.reserve_document_number() RETURNS BIGINT
LANGUAGE plpgsql AS $$
DECLARE candidate BIGINT;
BEGIN
    FOR attempt IN 1..32 LOOP
        candidate := public.document_number_candidate();
        INSERT INTO public.document_numbers (number) VALUES (candidate) ON CONFLICT DO NOTHING;
        IF FOUND THEN
            RETURN candidate;
        END IF;
    END LOOP;
    RAISE EXCEPTION 'Could not reserve a document number';
END
$$;

ALTER TABLE public.pos_receipts ADD COLUMN document_number BIGINT UNIQUE REFERENCES public.document_numbers(number);
ALTER TABLE public.purchase_orders ADD COLUMN document_number BIGINT UNIQUE REFERENCES public.document_numbers(number);
ALTER TABLE public.sale_returns ADD COLUMN document_number BIGINT UNIQUE REFERENCES public.document_numbers(number);
UPDATE public.pos_receipts SET document_number = id;
UPDATE public.purchase_orders SET document_number = id;
UPDATE public.sale_returns SET document_number = id;
ALTER TABLE public.pos_receipts ALTER COLUMN document_number SET NOT NULL,
    ALTER COLUMN document_number SET DEFAULT public.reserve_document_number();
ALTER TABLE public.purchase_orders ALTER COLUMN document_number SET NOT NULL,
    ALTER COLUMN document_number SET DEFAULT public.reserve_document_number();
ALTER TABLE public.sale_returns ALTER COLUMN document_number SET NOT NULL,
    ALTER COLUMN document_number SET DEFAULT public.reserve_document_number();

COMMIT;
