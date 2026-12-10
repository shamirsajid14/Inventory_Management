BEGIN;

CREATE TABLE stock_counts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('product','category','all')),
    reference VARCHAR(100) NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','review','posted')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    started_by INTEGER REFERENCES staff_accounts(id),
    counted_by INTEGER REFERENCES staff_accounts(id),
    approved_by INTEGER REFERENCES staff_accounts(id),
    posted_at TIMESTAMPTZ,
    CHECK ((status = 'posted') = (posted_at IS NOT NULL))
);

CREATE TABLE stock_count_lines (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    count_id BIGINT NOT NULL REFERENCES stock_counts(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    batch_id BIGINT,
    unit TEXT NOT NULL CHECK (unit IN ('piece','kg','dozen')),
    expected NUMERIC(13,3) NOT NULL CHECK (expected >= 0),
    counted NUMERIC(13,3) CHECK (counted >= 0),
    difference NUMERIC(13,3) GENERATED ALWAYS AS (counted - expected) STORED,
    stock_version BIGINT NOT NULL,
    FOREIGN KEY (batch_id, product_id) REFERENCES stock_batches(id, product_id),
    UNIQUE NULLS NOT DISTINCT (count_id, product_id, batch_id)
);

COMMIT;
