-- ============================================================
-- Migration 082: align fresh installs with upgraded databases (#217)
-- ============================================================
-- db/schema.sql and the migration sequence had drifted apart in two
-- places, so a database created from db/schema.sql differed from one
-- upgraded through the migrations:
--
--   1. audit_log_log_id_seq was not owned by audit_log.log_id, so
--      TRUNCATE audit_log RESTART IDENTITY did not reset it and
--      DROP TABLE audit_log left it behind.
--   2. The UNIQUE constraint on sales_orders.idempotency_key was named
--      sales_orders_idempotency_key_key. Migration 056 names it
--      sales_orders_idempotency_key_uniq.
--
-- This moves such a database to the migration-built shape. It changes
-- nothing on a database that was upgraded through the migrations, and
-- it is safe to re-run. No rows, log_id values or sequence positions
-- change, and no index is rebuilt.
--
-- Running migration 056 against a fresh install would have added the
-- _uniq constraint next to the _key one. In that case the redundant
-- _key constraint is dropped; _uniq covers the same column.
--
-- v1.8.0 migration discipline (V-213): SET lock_timeout /
-- statement_timeout, BEGIN/COMMIT-wrapped. The ALTERs take brief locks
-- on audit_log and sales_orders.
-- ============================================================

SET lock_timeout = '5s';
SET statement_timeout = '60s';

BEGIN;

ALTER SEQUENCE audit_log_log_id_seq OWNED BY audit_log.log_id;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'sales_orders'::regclass
           AND conname = 'sales_orders_idempotency_key_key'
    ) THEN
        IF EXISTS (
            SELECT 1 FROM pg_constraint
             WHERE conrelid = 'sales_orders'::regclass
               AND conname = 'sales_orders_idempotency_key_uniq'
        ) THEN
            ALTER TABLE sales_orders
                DROP CONSTRAINT sales_orders_idempotency_key_key;
        ELSE
            ALTER TABLE sales_orders
                RENAME CONSTRAINT sales_orders_idempotency_key_key
                TO sales_orders_idempotency_key_uniq;
        END IF;
    END IF;
END $$;

COMMIT;
