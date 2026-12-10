BEGIN;

ALTER TABLE public.purchase_delivery_items
    ADD COLUMN batch_id BIGINT,
    ADD CONSTRAINT purchase_delivery_items_batch_fk
        FOREIGN KEY (batch_id, product_id) REFERENCES public.stock_batches(id, product_id);

-- Preserve delivery identities if batches were already recorded under migration 010.
UPDATE public.purchase_delivery_items AS item
SET batch_id = layer.batch_id
FROM public.inventory_cost_layers AS layer
WHERE (item.order_id, item.delivery_id, item.product_id) =
      (layer.order_id, layer.delivery_id, layer.product_id)
  AND layer.batch_id IS NOT NULL;

ALTER TABLE public.sales
    DROP CONSTRAINT sales_receipt_product_key,
    ADD COLUMN batch_id BIGINT,
    ADD CONSTRAINT sales_batch_fk
        FOREIGN KEY (batch_id, product_id) REFERENCES public.stock_batches(id, product_id);

-- Standalone sales have no receipt and may repeat for the same product.
CREATE UNIQUE INDEX sales_receipt_product_batch_idx
    ON public.sales (receipt_id, product_id, batch_id) NULLS NOT DISTINCT WHERE receipt_id IS NOT NULL;

ALTER TABLE public.stock_movements
    ADD COLUMN batch_id BIGINT,
    ADD CONSTRAINT stock_movements_batch_fk
        FOREIGN KEY (batch_id, product_id) REFERENCES public.stock_batches(id, product_id),
    DROP CONSTRAINT stock_movements_kind_check,
    DROP CONSTRAINT stock_movements_change_check,
    ADD CONSTRAINT stock_movements_kind_check
        CHECK (kind IN ('restock', 'removal', 'sale', 'correction', 'return', 'waste')),
    ADD CONSTRAINT stock_movements_change_check CHECK (
        (kind IN ('restock', 'return') AND quantity_change > 0)
        OR (kind IN ('removal', 'sale', 'waste') AND quantity_change < 0)
        OR (kind = 'correction' AND quantity_change <> 0)
    ),
    ADD CONSTRAINT stock_movements_waste_check
        CHECK (kind <> 'waste' OR (batch_id IS NOT NULL AND note IS NOT NULL AND btrim(note) <> ''));

COMMIT;
