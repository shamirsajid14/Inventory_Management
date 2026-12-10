BEGIN;

CREATE TABLE stock_locations (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name VARCHAR(100) NOT NULL CHECK (btrim(name) <> '')
);
CREATE UNIQUE INDEX stock_locations_name_idx ON stock_locations (lower(name));
INSERT INTO stock_locations (name) VALUES ('Main stockroom');

ALTER TABLE inventory_cost_layers ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);
CREATE INDEX inventory_cost_layers_location_idx ON inventory_cost_layers (location_id, product_id, batch_id, id) WHERE remaining > 0;
ALTER TABLE sales ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);
ALTER TABLE pos_receipts ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);
ALTER TABLE payment_checkouts ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);
ALTER TABLE purchase_orders ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);
ALTER TABLE purchase_deliveries ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);
ALTER TABLE stock_counts ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id);

CREATE TABLE stock_transfers (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_number BIGINT UNIQUE NOT NULL DEFAULT public.reserve_document_number() REFERENCES document_numbers(number),
    source_id INTEGER NOT NULL REFERENCES stock_locations(id),
    destination_id INTEGER NOT NULL REFERENCES stock_locations(id),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','in_transit','received','cancelled')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    created_by INTEGER REFERENCES staff_accounts(id),
    dispatched_at TIMESTAMPTZ,
    dispatched_by INTEGER REFERENCES staff_accounts(id),
    received_at TIMESTAMPTZ,
    received_by INTEGER REFERENCES staff_accounts(id),
    CHECK (source_id <> destination_id),
    CHECK ((status IN ('in_transit','received')) = (dispatched_at IS NOT NULL)),
    CHECK ((status = 'received') = (received_at IS NOT NULL))
);

CREATE TABLE stock_transfer_items (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id BIGINT NOT NULL REFERENCES stock_transfers(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    batch_id BIGINT,
    unit TEXT NOT NULL CHECK (unit IN ('piece','kg','dozen')),
    quantity NUMERIC(13,3) NOT NULL CHECK (quantity > 0),
    FOREIGN KEY (batch_id, product_id) REFERENCES stock_batches(id, product_id),
    UNIQUE NULLS NOT DISTINCT (transfer_id, product_id, batch_id)
);
CREATE TABLE stock_transfer_allocations (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id BIGINT NOT NULL REFERENCES stock_transfer_items(id),
    layer_id BIGINT NOT NULL REFERENCES inventory_cost_layers(id),
    quantity NUMERIC(13,3) NOT NULL CHECK (quantity > 0),
    unit_cost NUMERIC,
    UNIQUE (item_id, layer_id)
);
ALTER TABLE inventory_cost_layers ADD COLUMN transfer_id BIGINT REFERENCES stock_transfers(id);

ALTER TABLE stock_movements ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id),
    ADD COLUMN location_balance NUMERIC(13,3),
    ADD COLUMN transfer_id BIGINT REFERENCES stock_transfers(id),
    DROP CONSTRAINT stock_movements_kind_check,
    DROP CONSTRAINT stock_movements_change_check,
    ADD CONSTRAINT stock_movements_kind_check CHECK (
        kind IN ('restock','removal','sale','correction','return','waste','transfer_dispatch','transfer_receipt')
    ),
    ADD CONSTRAINT stock_movements_change_check CHECK (
        (kind IN ('restock','return','transfer_receipt') AND quantity_change > 0)
        OR (kind IN ('removal','sale','waste','transfer_dispatch') AND quantity_change < 0)
        OR (kind = 'correction' AND quantity_change <> 0)
    ),
    ADD CONSTRAINT stock_movements_transfer_check CHECK (
        (kind IN ('transfer_dispatch','transfer_receipt')) = (transfer_id IS NOT NULL)
    );
UPDATE stock_movements SET location_balance = balance;
ALTER TABLE stock_movements ALTER COLUMN location_balance SET NOT NULL;
CREATE INDEX stock_movement_location_version_idx ON stock_movements (product_id, location_id, id DESC);

CREATE FUNCTION stock_movement_location_balance() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.location_balance := COALESCE(NEW.location_balance, NEW.balance);
    RETURN NEW;
END
$$;
CREATE TRIGGER stock_movement_location_balance BEFORE INSERT ON stock_movements
FOR EACH ROW EXECUTE FUNCTION stock_movement_location_balance();

CREATE FUNCTION inventory_version(p_product INTEGER, p_location INTEGER) RETURNS BIGINT LANGUAGE SQL STABLE AS $$
    SELECT COALESCE(max(id), 0) FROM stock_movements WHERE product_id = p_product AND location_id = p_location
$$;

DROP FUNCTION reserved_stock(INTEGER, TEXT, BIGINT, UUID);
CREATE FUNCTION reserved_stock(p_product INTEGER, p_unit TEXT, p_batch BIGINT, p_exclude UUID, p_location INTEGER)
RETURNS NUMERIC LANGUAGE SQL STABLE AS $$
    SELECT COALESCE(sum(l.quantity), 0)
    FROM payment_checkout_lines AS l JOIN payment_checkouts AS c ON c.id = l.checkout_id
    WHERE l.product_id = p_product AND l.unit = p_unit AND l.batch_id IS NOT DISTINCT FROM p_batch
      AND c.location_id = p_location AND c.status = 'pending' AND c.expires_at > statement_timestamp()
      AND c.id IS DISTINCT FROM p_exclude
$$;

COMMIT;
