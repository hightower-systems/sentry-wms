"""Tests for schema_upgrade_check.py. Needs psql, pg_dump and a disposable
PostgreSQL server reachable through the libpq environment variables.

    python3 -m unittest discover -s .github/scripts -v
"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import schema_upgrade_check as suc

SCHEMA = suc.REPO / "db" / "schema.sql"

# Each statement changes a copy of the current schema and must be reported.
DRIFT = {
    "missing column": "ALTER TABLE items DROP COLUMN mpn",
    "column type": "ALTER TABLE items ALTER COLUMN mpn TYPE VARCHAR(65)",
    "nullability": "ALTER TABLE items ALTER COLUMN mpn SET NOT NULL",
    "default": "ALTER TABLE items ALTER COLUMN mpn SET DEFAULT 'a, b'",
    "missing index": "DROP INDEX idx_so_external_txn",
    "constraint name": "ALTER TABLE sales_orders RENAME CONSTRAINT "
    "sales_orders_order_type_check TO renamed_check",
    "check body": "ALTER TABLE sales_orders "
    "DROP CONSTRAINT sales_orders_order_type_check, "
    "ADD CONSTRAINT sales_orders_order_type_check CHECK (order_type IN ('sale'))",
    "foreign key action": "ALTER TABLE sales_orders "
    "DROP CONSTRAINT sales_orders_parent_so_id_fkey, "
    "ADD CONSTRAINT sales_orders_parent_so_id_fkey FOREIGN KEY (parent_so_id) "
    "REFERENCES sales_orders(so_id) ON DELETE CASCADE",
    "disabled trigger": "ALTER TABLE wms_tokens "
    "DISABLE TRIGGER tr_wms_tokens_revocation_notify",
    "sequence ownership": "ALTER SEQUENCE channel_availability_version_seq "
    "OWNED BY channel_availability.current_version",
    "privileges": "GRANT SELECT ON items TO PUBLIC",
    "function body": "CREATE OR REPLACE FUNCTION probe() RETURNS text "
    "LANGUAGE plpgsql AS $$ BEGIN\nRETURN '-- two';\nEND $$",
}


class NormalizeTest(unittest.TestCase):
    def test_comments_removed_but_quoted_text_kept(self):
        source = (
            "BEGIN\n"
            "    -- it's a whole line\n"
            "    a := 1; -- trailing\n"
            "    b := '-- kept'' -- kept';\n"
            "    c := E'\\' -- kept';\n"
            "    d := $q$ -- kept $q$;\n"
            '    e := "-- kept";\n'
            "    /* it's /* nested */ -- kept */\n"
            "END"
        )
        expected = source.replace("    -- it's a whole line\n", "").replace(
            " -- trailing", ""
        )
        self.assertEqual(suc.strip_line_comments(source), expected)

    def test_column_order_ignored_but_definitions_kept(self):
        table = "CREATE TABLE public.t (\n    {},\n    {}\n);\n"
        a, b = "a numeric(12,2)", "b text DEFAULT 'x, (y'::text"
        self.assertEqual(
            suc.normalize(table.format(a, b)), suc.normalize(table.format(b, a))
        )
        self.assertNotEqual(
            suc.normalize(table.format(a, b)),
            suc.normalize(table.format(a, b.replace("x, (y", "(y, x"))),
        )


class DatabaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fresh = cls.enterClassContext(suc.temporary_database("test"))
        suc.psql(cls.fresh, "-f", str(SCHEMA))
        suc.psql(
            cls.fresh,
            "-c",
            "CREATE FUNCTION probe() RETURNS text LANGUAGE plpgsql "
            "AS $$ BEGIN\nRETURN '-- one';\nEND $$",
        )
        cls.fresh_dump = suc.dump_schema(cls.fresh)

    def diff_after(self, sql):
        with suc.temporary_database("changed", template=self.fresh) as changed:
            suc.psql(changed, "-c", sql)
            return suc.schema_diff(suc.dump_schema(changed), self.fresh_dump)

    def test_structural_drift_is_reported(self):
        for name, sql in DRIFT.items():
            with self.subTest(name):
                self.assertTrue(self.diff_after(sql))

    def test_cosmetic_differences_are_ignored(self):
        cosmetic = {
            "column order": "ALTER TABLE items DROP COLUMN upc CASCADE; "
            "ALTER TABLE items ADD COLUMN upc VARCHAR(50); "
            "CREATE INDEX ix_items_upc ON items(upc)",
            "object comment": "COMMENT ON TABLE items IS 'different'",
            "function comment": "CREATE OR REPLACE FUNCTION probe() RETURNS text "
            "LANGUAGE plpgsql AS $$ BEGIN\n  -- it's new\nRETURN '-- one'; -- note\nEND $$",
        }
        for name, sql in cosmetic.items():
            with self.subTest(name):
                self.assertEqual(self.diff_after(sql), [])

    def test_migration_082_repairs_fresh_installs(self):
        migration = next((suc.REPO / "db" / "migrations").glob("082_*.sql"))
        old_name = (
            "ALTER TABLE sales_orders RENAME CONSTRAINT "
            "sales_orders_idempotency_key_uniq TO sales_orders_idempotency_key_key;"
        )
        unowned = "ALTER SEQUENCE audit_log_log_id_seq OWNED BY NONE;"
        states = {
            "already aligned": "SELECT 1;",
            "earlier fresh install": unowned + old_name,
            "both constraints": unowned + old_name + "ALTER TABLE sales_orders "
            "ADD CONSTRAINT sales_orders_idempotency_key_uniq "
            "UNIQUE (idempotency_key);",
        }
        for name, sql in states.items():
            with (
                self.subTest(name),
                suc.temporary_database("repair", template=self.fresh) as database,
            ):
                suc.psql(database, "-c", sql)
                for _ in range(2):  # the second run must be a no-op
                    suc.psql(database, "-f", str(migration))
                    self.assertEqual(
                        suc.schema_diff(suc.dump_schema(database), self.fresh_dump), []
                    )


class CommandTest(unittest.TestCase):
    """End to end, with the current schema standing in for the baseline."""

    def run_check(self, migrations):
        with tempfile.TemporaryDirectory() as directory:
            for name, sql in migrations.items():
                (Path(directory) / name).write_text(sql)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                status = suc.main(
                    ["--baseline", str(SCHEMA), "--migrations", directory]
                )
        return status, output.getvalue()

    def test_match(self):
        # 028 predates the range, so its broken SQL must never run. 029 and
        # 030 only work in order.
        status, output = self.run_check(
            {
                "028_old.sql": "broken;",
                "029_add.sql": "CREATE TABLE step (id INT);",
                "030_drop.sql": "DROP TABLE step;",
            }
        )
        self.assertEqual(status, 0, output)

    def test_drift(self):
        status, output = self.run_check(
            {"029_drift.sql": "ALTER TABLE items ADD COLUMN drift_probe INT;"}
        )
        self.assertEqual(status, 1, output)
        self.assertIn("-    drift_probe integer,", output)

    def test_failing_migration(self):
        status, output = self.run_check({"029_bad.sql": "SELECT 1;\nbroken;"})
        self.assertEqual(status, 2, output)
        self.assertIn("029_bad.sql:2", output)

    def test_unnumbered_migration(self):
        status, output = self.run_check({"oops.sql": "SELECT 1;"})
        self.assertEqual(status, 2, output)


if __name__ == "__main__":
    unittest.main()
