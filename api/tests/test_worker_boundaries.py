"""Connector tasks must keep the requested warehouse and scrub diagnostic text."""
from contextlib import closing
import os
from types import SimpleNamespace
import uuid

import psycopg2
import pytest

from jobs import sync_tasks
from tests import conftest


@pytest.mark.parametrize("operation", ["orders", "health", "fulfillment", "exception", "reference", "ordinary"])
def test_worker_state_and_diagnostics(operation, monkeypatch, caplog):
    assert os.environ["DATABASE_URL"] == os.environ["TEST_DATABASE_URL"]
    monkeypatch.setattr(conftest.db, "SessionLocal", conftest._ORIGINAL_SESSION_LOCAL)
    name = f"fixture-{uuid.uuid4().hex[:10]}"
    marker = "synthetic-marker"
    message = f"Unavailable https://example.invalid/check?api_key={marker}"
    reads = []
    retries = []

    class Connector:
        def __init__(self, config):
            assert config == {"site": 1}

        def sync_orders(self, since):
            if operation == "exception":
                raise RuntimeError(message)
            return SimpleNamespace(success=False, records_synced=0, errors=[message])

        def test_connection(self):
            return SimpleNamespace(connected=False, message=message)

        def push_fulfillment(self, **kwargs):
            if operation in ("reference", "ordinary"):
                ref = message if operation == "reference" else "FUL-42"
                return SimpleNamespace(success=True, external_id=ref, error=None)
            return SimpleNamespace(success=False, external_id=None, error=message)

    def credentials(connector, site):
        reads.append((connector, site))
        return {"site": site}

    monkeypatch.setattr(sync_tasks.registry, "get", lambda key: Connector)
    monkeypatch.setattr(sync_tasks, "get_all_credentials_standalone", credentials)
    with closing(psycopg2.connect(os.environ["TEST_DATABASE_URL"])) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO warehouses(warehouse_code, warehouse_name) "
                    "VALUES (%s, 'Other fixture') RETURNING warehouse_id", (name,))
        other = cur.fetchone()[0]
        kind = "orders" if operation in ("orders", "exception") else "fulfillment"
        cur.execute("INSERT INTO sync_state(connector_name,warehouse_id,sync_type,last_error_message)"
                    " VALUES (%s,%s,%s,'unchanged')", (name, other, kind))
        conn.commit()
        try:
            if operation == "health":
                result = sync_tasks.fulfillment_health_check.run(name, 1)
            elif operation in ("fulfillment", "reference", "ordinary"):
                result = sync_tasks.push_fulfillment.run(name, 1, "test", "test", "test")
            elif operation == "exception":
                task = SimpleNamespace(retry=lambda exc: retries.append(str(exc)) or RuntimeError("retry"))
                with pytest.raises(RuntimeError, match="retry"):
                    sync_tasks._run_sync(task, name, 1, "orders", "sync_orders")
                result = retries
            else:
                result = sync_tasks.sync_orders.run(name, 1)
            assert reads == [(name, 1)]
            with closing(psycopg2.connect(os.environ["TEST_DATABASE_URL"])) as reader, reader.cursor() as check:
                check.execute("SELECT warehouse_id,last_error_message FROM sync_state "
                              "WHERE connector_name=%s", (name,))
                rows = dict(check.fetchall())
            assert rows[other] == "unchanged"
            if operation in ("reference", "ordinary"):
                assert result == {"success": True, "external_id": None if operation == "reference" else "FUL-42"}
            else:
                assert "Unavailable" in rows[1]
            assert marker not in str(rows[1]) + caplog.text + str(result)
        finally:
            conn.rollback()
            cur.execute("DELETE FROM sync_state WHERE connector_name=%s", (name,))
            cur.execute("DELETE FROM warehouses WHERE warehouse_id=%s", (other,))
            conn.commit()
