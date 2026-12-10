BEGIN;

CREATE TABLE staff_accounts (
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username VARCHAR(40) NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('cashier', 'manager', 'owner')),
    active BOOLEAN NOT NULL DEFAULT true
);

CREATE TABLE staff_sessions (
    token_hash CHAR(64) PRIMARY KEY,
    staff_id INTEGER NOT NULL REFERENCES staff_accounts(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX staff_sessions_account_idx ON staff_sessions (staff_id);

CREATE TABLE staff_audit (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    staff_id INTEGER REFERENCES staff_accounts(id),
    staff_name VARCHAR(40),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    action TEXT NOT NULL,
    record_type TEXT NOT NULL,
    record_id BIGINT NOT NULL
);

CREATE FUNCTION audit_inventory_change() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    actor INTEGER := NULLIF(current_setting('inventory.staff_id', true), '')::integer;
    username TEXT;
    data JSONB;
    action_name TEXT := TG_ARGV[0];
BEGIN
    IF TG_TABLE_NAME = 'register_shifts' THEN
        IF OLD.closed_at IS NOT NULL OR NEW.closed_at IS NULL THEN
            RETURN NEW;
        END IF;
    END IF;
    SELECT a.username INTO username FROM staff_accounts AS a WHERE a.id = actor;
    data := CASE WHEN TG_OP = 'DELETE' THEN to_jsonb(OLD) ELSE to_jsonb(NEW) END;
    IF TG_TABLE_NAME = 'stock_movements' THEN
        action_name := data->>'kind';
    ELSIF TG_TABLE_NAME IN ('tax_rates', 'discount_presets', 'staff_accounts') THEN
        action_name := action_name || ' ' || lower(TG_OP);
    END IF;
    INSERT INTO staff_audit (staff_id, staff_name, action, record_type, record_id)
    VALUES (actor, username, action_name, TG_ARGV[1], (data->>'id')::bigint);
    IF TG_TABLE_NAME = 'sales' AND data->>'discount_kind' IS NOT NULL THEN
        INSERT INTO staff_audit (staff_id, staff_name, action, record_type, record_id)
        VALUES (actor, username, 'discount applied', 'sale', (data->>'id')::bigint);
    END IF;
    RETURN NULL;
END
$$;

CREATE TRIGGER audit_sale AFTER INSERT ON sales FOR EACH ROW EXECUTE FUNCTION audit_inventory_change('sale', 'sale');
CREATE TRIGGER audit_refund AFTER INSERT ON sale_returns FOR EACH ROW EXECUTE FUNCTION audit_inventory_change('refund', 'return');
CREATE TRIGGER audit_movement AFTER INSERT ON stock_movements FOR EACH ROW EXECUTE FUNCTION audit_inventory_change('stock', 'stock movement');
CREATE TRIGGER audit_tax AFTER INSERT OR UPDATE OR DELETE ON tax_rates FOR EACH ROW
    EXECUTE FUNCTION audit_inventory_change('tax rate', 'tax rate');
CREATE TRIGGER audit_preset AFTER INSERT OR UPDATE OR DELETE ON discount_presets FOR EACH ROW
    EXECUTE FUNCTION audit_inventory_change('discount preset', 'discount preset');
CREATE TRIGGER audit_product_tax AFTER UPDATE OF tax_rate_id, tax_exempt ON products FOR EACH ROW
    WHEN (OLD.tax_rate_id IS DISTINCT FROM NEW.tax_rate_id OR OLD.tax_exempt IS DISTINCT FROM NEW.tax_exempt)
    EXECUTE FUNCTION audit_inventory_change('product tax changed', 'product');
CREATE TRIGGER audit_shift AFTER UPDATE OF closed_at ON register_shifts FOR EACH ROW
    EXECUTE FUNCTION audit_inventory_change('shift closed', 'register shift');
CREATE TRIGGER audit_staff AFTER INSERT OR UPDATE ON staff_accounts FOR EACH ROW
    EXECUTE FUNCTION audit_inventory_change('staff', 'staff account');

COMMIT;
