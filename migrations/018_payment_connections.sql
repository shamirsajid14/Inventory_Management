BEGIN;

CREATE TABLE payment_connections (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    method TEXT NOT NULL CHECK (method IN ('card', 'wallet')),
    provider TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('sandbox', 'live')),
    current_revision BIGINT,
    tested_at TIMESTAMPTZ,
    test_passed BOOLEAN,
    enabled BOOLEAN NOT NULL DEFAULT false,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    changed_by INTEGER REFERENCES staff_accounts(id),
    UNIQUE (method, provider, mode),
    CHECK ((tested_at IS NULL) = (test_passed IS NULL)),
    CHECK (NOT enabled OR (current_revision IS NOT NULL AND test_passed IS TRUE))
);
CREATE UNIQUE INDEX payment_connections_enabled_method_idx ON payment_connections(method) WHERE enabled;

CREATE TABLE payment_connection_revisions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    connection_id INTEGER NOT NULL REFERENCES payment_connections(id),
    encrypted_credentials BYTEA,
    configured_fields TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    created_by INTEGER REFERENCES staff_accounts(id),
    UNIQUE (connection_id, id),
    CHECK ((encrypted_credentials IS NULL) = (cardinality(configured_fields) = 0))
);
ALTER TABLE payment_connections ADD CONSTRAINT payment_connection_current_revision_fk
    FOREIGN KEY (id, current_revision) REFERENCES payment_connection_revisions(connection_id, id);

ALTER TABLE payment_attempts ADD COLUMN connection_revision_id BIGINT REFERENCES payment_connection_revisions(id),
    ADD CONSTRAINT payment_attempt_connection_check CHECK (method <> 'cash' OR connection_revision_id IS NULL);
CREATE INDEX payment_attempts_connection_idx ON payment_attempts(connection_revision_id);

COMMIT;
