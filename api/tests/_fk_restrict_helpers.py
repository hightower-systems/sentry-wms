"""Assertion helper for ON DELETE RESTRICT foreign keys.

PostgreSQL 18 reports a delete blocked by RESTRICT as SQLSTATE 23001
(restrict_violation). PostgreSQL 17 and earlier report 23503
(foreign_key_violation). Each server version has exactly one correct
code, so the expected class is picked from the server version instead
of accepting either one.
"""

import psycopg2
import pytest
from psycopg2 import sql


def restrict_error_class(server_version):
    """Exception class PostgreSQL raises for a RESTRICT-blocked delete."""
    if server_version >= 180000:
        return psycopg2.errors.RestrictViolation
    return psycopg2.errors.ForeignKeyViolation


def assert_delete_restricted(conn, *, parent, child, constraint):
    """Delete ``parent`` and prove ``constraint`` really blocked it.

    ``parent`` and ``child`` are ``(table, key_column, key_value)``.
    Must run inside an open transaction: the caller stages rows without
    committing and closes the connection, so the server discards them
    however the test ends.
    """
    assert not conn.autocommit, "stage rows in a transaction, not autocommit"

    def count(cur, table, column, value):
        cur.execute(
            sql.SQL("SELECT COUNT(*) FROM {} WHERE {} = %s").format(
                sql.Identifier(table), sql.Identifier(column)
            ),
            (value,),
        )
        return cur.fetchone()[0]

    with conn.cursor() as cur:
        assert count(cur, *parent) == 1, "parent row was not staged"
        assert count(cur, *child) == 1, "child row was not staged"

        cur.execute("SAVEPOINT before_delete")
        table, column, value = parent
        with pytest.raises(psycopg2.IntegrityError) as exc:
            cur.execute(
                sql.SQL("DELETE FROM {} WHERE {} = %s").format(
                    sql.Identifier(table), sql.Identifier(column)
                ),
                (value,),
            )
        expected = restrict_error_class(conn.server_version)
        assert type(exc.value) is expected, (
            f"expected {expected.__name__} from server {conn.server_version}, "
            f"got {type(exc.value).__name__}: {exc.value}"
        )
        blocked_by = exc.value.diag.constraint_name
        assert blocked_by == constraint, (
            f"delete was blocked by {blocked_by}, expected {constraint}"
        )

        cur.execute("ROLLBACK TO SAVEPOINT before_delete")
        assert count(cur, *parent) == 1, "parent row must survive the delete"
        assert count(cur, *child) == 1, "child row must survive the delete"
