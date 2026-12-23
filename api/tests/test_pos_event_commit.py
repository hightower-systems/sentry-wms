"""Real deferred-trigger contention on an isolated POS checkout."""
from contextlib import closing

import psycopg2
import pytest

import models.database as database
from tests.test_pick_conservation import COMMIT, sql, transactions  # noqa: F401
from tests.test_pos_checkout_backorder import _backorder_body, _post, pos_token  # noqa: F401


@pytest.mark.skipif(not COMMIT, reason="needs real commits")
def test_backorder_publication_timeout_is_retryable(client, pos_token, monkeypatch):
    monkeypatch.setenv("BACKORDER_WAREHOUSE_CODE", "APT-LAB")
    monkeypatch.setenv("SENTRY_POS_LOCK_TIMEOUT_MS", "150")
    body = _backorder_body()
    key = body["idempotency_key"]
    orders = "SELECT COUNT(*) FROM sales_orders WHERE idempotency_key=%s"
    events = ("SELECT COUNT(*) FROM integration_events WHERE source_txn_id=%s"
              " AND event_type='backorder.opened'")
    with closing(psycopg2.connect(database.DATABASE_URL)) as blocker:
        with blocker.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended('integration_events.commit_order', 0))")
            response = _post(client, pos_token["plaintext"], body)
            assert response.status_code == 503, response.get_json()
            assert response.headers["Retry-After"] == "1"
            assert sql(orders, key) == sql(events, key) == [(0,)]
    for _ in range(2):
        assert _post(client, pos_token["plaintext"], body).status_code == 200
    assert sql(orders, key) == sql(events, key) == [(1,)]
