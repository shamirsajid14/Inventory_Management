BEGIN;

CREATE TABLE staff_location_assignments (
    staff_id INTEGER NOT NULL REFERENCES staff_accounts(id) ON DELETE CASCADE,
    location_id INTEGER NOT NULL REFERENCES stock_locations(id) ON DELETE CASCADE,
    PRIMARY KEY (staff_id, location_id)
);

INSERT INTO staff_location_assignments (staff_id, location_id)
SELECT id, 1 FROM staff_accounts WHERE role = 'cashier';

ALTER TABLE register_shifts
    ADD COLUMN location_id INTEGER NOT NULL DEFAULT 1 REFERENCES stock_locations(id),
    ADD COLUMN opened_by INTEGER REFERENCES staff_accounts(id);

DROP INDEX register_shifts_one_open_idx;
CREATE UNIQUE INDEX register_shifts_one_open_idx
    ON register_shifts (location_id, opened_by) NULLS NOT DISTINCT WHERE closed_at IS NULL;

COMMIT;
