-- A short report is a reason to count, not a stock correction. Keep the
-- disputed portion inside allocated stock so existing availability readers
-- continue to exclude it. Existing allocations start with no count hold.
SET lock_timeout = '5s';
SET statement_timeout = '120s';
BEGIN;
-- Older scanners released the missing portion without recording a hold.
-- Never infer a physical quantity from those reports during cutover.
LOCK TABLE pick_batches, pick_tasks IN SHARE MODE;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'inventory'::regclass
                   AND attname = 'quantity_count_hold' AND NOT attisdropped)
       AND EXISTS (
           SELECT 1 FROM pick_tasks t JOIN pick_batches b USING (batch_id)
           WHERE b.status IN ('OPEN', 'IN_PROGRESS') AND t.so_id IS NOT NULL
             AND t.status = 'SHORT' AND t.quantity_picked < t.quantity_to_pick
       ) THEN
        RAISE EXCEPTION 'Resolve active legacy short picks and reconcile their bins before migration 082';
    END IF;
END $$;
ALTER TABLE inventory ADD COLUMN IF NOT EXISTS quantity_count_hold INT NOT NULL DEFAULT 0;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'inventory'::regclass
                   AND conname = 'inventory_pick_count_hold') THEN
        ALTER TABLE inventory ADD CONSTRAINT inventory_pick_count_hold
            CHECK (quantity_count_hold = 0 OR
                   (quantity_count_hold > 0 AND quantity_count_hold <= quantity_allocated));
    END IF;
END $$;
COMMIT;
