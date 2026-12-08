BEGIN;

ALTER TABLE public.sales ADD COLUMN unit TEXT CHECK (unit IN ('kg', 'dozen', 'piece'));

-- The sale movement records the unit at the time of sale, even if the product has since changed.
UPDATE public.sales AS s
SET unit = m.unit
FROM public.stock_movements AS m
WHERE m.sale_id = s.id AND m.kind = 'sale' AND m.product_id = s.product_id
  AND m.quantity_change = -s.quantity;

CREATE TABLE public.sale_returns (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sale_id INTEGER NOT NULL REFERENCES public.sales(id) ON DELETE RESTRICT,
    quantity NUMERIC NOT NULL CHECK (
        quantity > 0 AND quantity <= 9999999999.999 AND quantity = trunc(quantity, 3)
        AND (unit <> 'piece' OR quantity = trunc(quantity))
        AND (unit <> 'dozen' OR mod(quantity, 0.5) = 0)
    ),
    unit TEXT NOT NULL CHECK (unit IN ('kg', 'dozen', 'piece')),
    refund_amount NUMERIC NOT NULL CHECK (
        refund_amount >= 0 AND refund_amount < 'Infinity'::numeric
        AND refund_amount = trunc(refund_amount, 2)
    ),
    condition TEXT NOT NULL CHECK (condition IN ('resellable', 'damaged')),
    reason VARCHAR(250) NOT NULL CHECK (btrim(reason) <> ''),
    returned_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    request_id UUID NOT NULL UNIQUE
);

CREATE INDEX sale_returns_sale_id_idx ON public.sale_returns (sale_id, id);

ALTER TABLE public.stock_movements
    ADD COLUMN return_id BIGINT UNIQUE REFERENCES public.sale_returns(id) ON DELETE RESTRICT,
    DROP CONSTRAINT stock_movements_kind_check,
    DROP CONSTRAINT stock_movements_check,
    ADD CONSTRAINT stock_movements_kind_check
        CHECK (kind IN ('restock', 'removal', 'sale', 'correction', 'return')),
    ADD CONSTRAINT stock_movements_change_check CHECK (
        (kind IN ('restock', 'return') AND quantity_change > 0)
        OR (kind IN ('removal', 'sale') AND quantity_change < 0)
        OR (kind = 'correction' AND quantity_change <> 0)
    ),
    ADD CONSTRAINT stock_movements_return_check CHECK ((kind = 'return') = (return_id IS NOT NULL));

COMMIT;
