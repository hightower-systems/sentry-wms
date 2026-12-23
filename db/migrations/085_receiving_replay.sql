-- 085: a receive command and its result commit with the stock it moved, and a
-- reversed receipt keeps its evidence.
--
-- receiving_commands is not pruned. A scanner can retry long after the first
-- attempt, and a forgotten key would book the delivery again.
--
-- receipt_reversals holds the deleted item_receipts row, so every existing
-- reader of item_receipts still sees live receipts only.
BEGIN;
SET LOCAL lock_timeout = '5s';
-- Old seeds enabled this setting but the API refused overages. Require
-- opt-in once on upgrade. Re-running 085 must preserve later admin changes.
DO $$
BEGIN
    IF to_regclass('receiving_commands') IS NULL THEN
        UPDATE app_settings SET value = 'false', updated_at = NOW()
        WHERE key = 'allow_over_receiving' AND value = 'true';
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS receiving_commands (
    idempotency_key UUID PRIMARY KEY,
    po_id INT NOT NULL REFERENCES purchase_orders(po_id),
    request_sha256 CHAR(64) NOT NULL,
    response JSONB,  -- NULL only inside the transaction that claims the key
    created_by VARCHAR(100) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS receipt_reversals (
    receipt_id INT PRIMARY KEY,  -- no FK: the live receipt is gone
    po_id INT NOT NULL REFERENCES purchase_orders(po_id),
    receipt JSONB NOT NULL,
    source VARCHAR(20) NOT NULL,
    bin_decrements JSONB NOT NULL,
    stock_moved BOOLEAN NOT NULL,
    reason VARCHAR(500),
    reversed_by VARCHAR(100) NOT NULL,
    reversed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
COMMIT;
