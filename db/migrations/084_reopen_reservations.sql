BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE cycle_counts ADD COLUMN IF NOT EXISTS snapshot_checked BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE sales_orders ADD COLUMN IF NOT EXISTS reopen_log_id BIGINT;
ALTER TABLE inventory ADD COLUMN IF NOT EXISTS quantity_reopened INT NOT NULL DEFAULT 0
    CHECK (quantity_reopened >= 0 AND (quantity_reopened = 0 OR
           quantity_reopened + quantity_count_hold <= quantity_allocated));
CREATE TABLE IF NOT EXISTS reopen_reservations (
    so_line_id INT REFERENCES sales_order_lines(so_line_id),
    inventory_id INT REFERENCES inventory(inventory_id),
    quantity INT NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (so_line_id, inventory_id)
);
COMMIT;
