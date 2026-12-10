BEGIN;

CREATE TABLE payment_checkouts (
    id UUID PRIMARY KEY,
    staff_id INTEGER REFERENCES staff_accounts(id),
    shift_id BIGINT NOT NULL REFERENCES register_shifts(id),
    request_data JSONB NOT NULL,
    total NUMERIC(22,2) NOT NULL CHECK (total > 0),
    cash_tendered NUMERIC(22,2) NOT NULL CHECK (cash_tendered >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed', 'expired', 'declined', 'failed')),
    receipt_id BIGINT UNIQUE REFERENCES pos_receipts(id),
    CHECK ((status = 'completed') = (receipt_id IS NOT NULL))
);

CREATE TABLE payment_checkout_lines (
    checkout_id UUID NOT NULL REFERENCES payment_checkouts(id),
    line_no INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    batch_id BIGINT,
    unit TEXT NOT NULL,
    quantity NUMERIC(13,3) NOT NULL CHECK (quantity > 0),
    snapshot JSONB NOT NULL,
    PRIMARY KEY (checkout_id, line_no),
    FOREIGN KEY (batch_id, product_id) REFERENCES stock_batches(id, product_id)
);
CREATE INDEX payment_checkout_lines_product_idx ON payment_checkout_lines(product_id, batch_id);

CREATE TABLE payment_attempts (
    id UUID PRIMARY KEY,
    checkout_id UUID REFERENCES payment_checkouts(id),
    receipt_id BIGINT REFERENCES pos_receipts(id),
    method TEXT NOT NULL CHECK (method IN ('cash','card','wallet')),
    provider TEXT NOT NULL,
    amount NUMERIC(22,2) NOT NULL CHECK (amount >= 0),
    currency CHAR(3) NOT NULL CHECK (currency = 'PKR'),
    status TEXT NOT NULL CHECK (status IN ('pending','timed_out','declined','confirmed','refund_pending','refunded')),
    scenario TEXT,
    provider_reference TEXT,
    reversal_reference TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (provider, provider_reference),
    UNIQUE (checkout_id, method),
    CHECK ((checkout_id IS NULL) <> (receipt_id IS NULL))
);
CREATE INDEX payment_attempts_receipt_idx ON payment_attempts(receipt_id);

CREATE TABLE payment_events (
    provider TEXT NOT NULL,
    event_id UUID NOT NULL,
    attempt_id UUID NOT NULL REFERENCES payment_attempts(id),
    payload_hash CHAR(64) NOT NULL,
    PRIMARY KEY (provider, event_id)
);

CREATE TABLE payment_return_requests (
    id UUID PRIMARY KEY,
    sale_id INTEGER NOT NULL REFERENCES sales(id),
    staff_id INTEGER REFERENCES staff_accounts(id),
    shift_id BIGINT NOT NULL REFERENCES register_shifts(id),
    quantity NUMERIC(13,3) NOT NULL CHECK (quantity > 0),
    condition TEXT NOT NULL CHECK (condition IN ('resellable','damaged')),
    reason VARCHAR(250) NOT NULL,
    amount NUMERIC(22,2) NOT NULL CHECK (amount >= 0),
    tax_refund NUMERIC(22,2) NOT NULL CHECK (tax_refund BETWEEN 0 AND amount),
    sale_return_id BIGINT UNIQUE REFERENCES sale_returns(id)
);
CREATE UNIQUE INDEX payment_one_pending_return_per_sale ON payment_return_requests(sale_id) WHERE sale_return_id IS NULL;

CREATE TABLE payment_refunds (
    id UUID PRIMARY KEY,
    request_id UUID NOT NULL REFERENCES payment_return_requests(id),
    attempt_id UUID NOT NULL REFERENCES payment_attempts(id),
    amount NUMERIC(22,2) NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL CHECK (status IN ('pending','confirmed')),
    provider_reference TEXT,
    UNIQUE (request_id, attempt_id)
);
CREATE INDEX payment_refunds_attempt_idx ON payment_refunds(attempt_id);

-- Keep the cash ledger of existing receipts, including receipts predating register shifts.
INSERT INTO payment_attempts (id, receipt_id, method, provider, amount, currency, status)
SELECT gen_random_uuid(), id, 'cash', 'cash', total, 'PKR', 'confirmed' FROM pos_receipts;

ALTER TABLE pos_receipts DROP CONSTRAINT pos_receipts_cash_check,
    ADD CONSTRAINT pos_receipts_cash_check CHECK (
        (shift_id IS NULL AND cash_tendered IS NULL AND change_due IS NULL)
        OR (shift_id IS NOT NULL AND cash_tendered IS NOT NULL AND change_due IS NOT NULL
            AND cash_tendered >= 0 AND change_due >= 0 AND cash_tendered - change_due BETWEEN 0 AND total)
    );

-- A paid checkout keeps its tax and discount snapshots if settings are removed before settlement.
ALTER TABLE sales DROP CONSTRAINT sales_tax_snapshot_check, DROP CONSTRAINT sales_discount_preset_snapshot_check,
    ADD CONSTRAINT sales_tax_snapshot_check CHECK (
        (tax_rate_id IS NULL AND tax_label IS NULL AND tax_rate IS NULL AND tax_amount = 0)
        OR (tax_label IS NOT NULL AND tax_rate IS NOT NULL AND receipt_id IS NOT NULL
            AND charged_amount IS NOT NULL AND tax_amount BETWEEN 0 AND charged_amount)
    ),
    ADD CONSTRAINT sales_discount_preset_snapshot_check CHECK (
        (discount_preset_id IS NULL AND discount_label IS NULL)
        OR (discount_label IS NOT NULL AND discount_kind IS NOT NULL)
    );

CREATE FUNCTION reserved_stock(p_product INTEGER, p_unit TEXT, p_batch BIGINT, p_exclude UUID DEFAULT NULL)
RETURNS NUMERIC LANGUAGE SQL STABLE AS $$
    SELECT COALESCE(sum(l.quantity), 0)
    FROM payment_checkout_lines AS l JOIN payment_checkouts AS c ON c.id = l.checkout_id
    WHERE l.product_id = p_product AND l.unit = p_unit AND l.batch_id IS NOT DISTINCT FROM p_batch
      AND c.status = 'pending' AND c.expires_at > statement_timestamp() AND c.id IS DISTINCT FROM p_exclude
$$;

COMMIT;
