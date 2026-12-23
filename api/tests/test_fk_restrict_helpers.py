"""Regression tests for the RESTRICT assertion and its cleanup path.

The migration tests used to commit their fixture rows and delete them
only after the one exception they expected. On PostgreSQL 18 a
different exception arrived, the allowlist rows stayed committed, and
every later test that boots the app failed the mapping cross-check.
"""

import importlib
import os

import psycopg2
import pytest

from _fk_restrict_helpers import assert_delete_restricted, restrict_error_class

TABLES = (
    "inbound_source_systems_allowlist",
    "wms_tokens",
    "inbound_items",
    "inbound_purchase_orders",
    "inbound_sales_orders",
    "connectors",
    "webhook_subscriptions",
    "webhook_deliveries",
)


def _committed_counts():
    """Row counts seen by a separate connection, i.e. committed only."""
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        cur = conn.cursor()
        counts = {}
        for table in TABLES:
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            counts[table] = cur.fetchone()[0]
        return counts
    finally:
        conn.close()


@pytest.mark.parametrize(
    "server_version,sqlstate",
    [(160004, "23503"), (179999, "23503"), (180000, "23001"), (190000, "23001")],
)
def test_expected_sqlstate_follows_server_version(server_version, sqlstate):
    assert restrict_error_class(server_version) is psycopg2.errors.lookup(sqlstate)


@pytest.mark.parametrize(
    "module_name,class_name,test_name",
    [
        (
            "test_inbound_items_migration",
            "TestInboundItemsBehavior",
            "test_token_delete_with_inbound_row_raises_restrict",
        ),
        (
            "test_inbound_purchase_orders_migration",
            "TestInboundPurchaseOrdersBehavior",
            "test_token_delete_with_inbound_row_raises_restrict",
        ),
        (
            "test_inbound_sales_orders_migration",
            "TestInboundSalesOrdersBehavior",
            "test_token_delete_with_inbound_row_raises_restrict",
        ),
        (
            "test_webhook_deliveries_migration",
            "TestWebhookDeliveriesRestrictForeignKey",
            "test_subscription_delete_blocked_by_delivery_row",
        ),
    ],
    ids=["items", "purchase_orders", "sales_orders", "webhook_deliveries"],
)
def test_unexpected_failure_commits_nothing(
    monkeypatch, module_name, class_name, test_name
):
    """Fail the real migration test after its rows are staged."""
    module = importlib.import_module(module_name)
    staged = []

    class Unexpected(Exception):
        pass

    def fail(conn, *, parent, child, constraint):
        cur = conn.cursor()
        for table, column, value in (parent, child):
            cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = %s", (value,))
            staged.append(cur.fetchone()[0])
        raise Unexpected

    monkeypatch.setattr(module, "assert_delete_restricted", fail)
    before = _committed_counts()
    with pytest.raises(Unexpected):
        getattr(getattr(module, class_name)(), test_name)()
    assert staged == [1, 1], "the failure must hit while rows are staged"
    assert _committed_counts() == before


@pytest.fixture()
def fk_tables():
    """Temporary parent/child pair; the rollback on close removes it."""
    conn = psycopg2.connect(os.environ["DATABASE_URL"])

    def make(on_delete):
        cur = conn.cursor()
        cur.execute("CREATE TEMP TABLE fk_parent (id INT PRIMARY KEY)")
        cur.execute(
            "CREATE TEMP TABLE fk_child (id INT PRIMARY KEY, parent_id INT "
            "CONSTRAINT fk_child_parent REFERENCES fk_parent(id) "
            f"ON DELETE {on_delete})"
        )
        cur.execute("INSERT INTO fk_parent VALUES (1)")
        cur.execute("INSERT INTO fk_child VALUES (1, 1)")
        return conn

    try:
        yield make
    finally:
        conn.close()


def _check(conn, constraint="fk_child_parent"):
    assert_delete_restricted(
        conn,
        parent=("fk_parent", "id", 1),
        child=("fk_child", "id", 1),
        constraint=constraint,
    )


def test_helper_accepts_restrict(fk_tables):
    _check(fk_tables("RESTRICT"))


def test_helper_rejects_delete_that_succeeds(fk_tables):
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        _check(fk_tables("CASCADE"))


def test_helper_rejects_other_constraint(fk_tables):
    with pytest.raises(AssertionError, match="fk_child_parent"):
        _check(fk_tables("RESTRICT"), constraint="some_other_fkey")
