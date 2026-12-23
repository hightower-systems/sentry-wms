-- A picked unit already left inventory. Historical cancellations have
-- already been settled by the old application and must not be credited again.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE sales_order_lines
    ADD COLUMN IF NOT EXISTS quantity_unconfirmed INT NOT NULL DEFAULT 0 CHECK (quantity_unconfirmed >= 0),
    ADD COLUMN IF NOT EXISTS quantity_cancel_returned INT CHECK (quantity_cancel_returned >= 0);
CREATE INDEX IF NOT EXISTS ix_sales_order_lines_unconfirmed ON sales_order_lines(so_id)
    WHERE quantity_unconfirmed > 0;
COMMIT;
