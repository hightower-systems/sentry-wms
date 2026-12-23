"""Committed adjustment checks, including visibility to a new connection."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
import uuid
from contextlib import closing

import psycopg2
import pytest
from tests import conftest


def connect():
    return closing(psycopg2.connect(os.environ["TEST_DATABASE_URL"]))


@pytest.fixture
def pending(monkeypatch):
    monkeypatch.setattr(conftest.db, "SessionLocal", conftest._ORIGINAL_SESSION_LOCAL)
    items = []

    def create(stock, delta=-2, allocated=0, lot=None, warehouse=1):
        with connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO items (sku,item_name,upc,external_id) "
                        "VALUES (%s,'Count fixture','0',gen_random_uuid()) RETURNING item_id",
                        (f'COUNT-{uuid.uuid4().hex[:12]}',))
            item = cur.fetchone()[0]
            items.append(item)
            if stock is not None:
                cur.execute("INSERT INTO inventory (item_id,bin_id,warehouse_id,quantity_on_hand,"
                            "quantity_allocated,lot_number) VALUES (%s,3,1,%s,%s,%s)",
                            (item, stock, allocated, lot))
            cur.execute("INSERT INTO inventory_adjustments (item_id,bin_id,warehouse_id,"
                        "quantity_change,reason_code,status,adjusted_by,external_id) "
                        "VALUES (%s,3,%s,%s,'CORRECTION','PENDING','counter',gen_random_uuid()) "
                        "RETURNING adjustment_id", (item, warehouse, delta))
            adj = cur.fetchone()[0]
            conn.commit()
            return adj

    yield create
    with connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM integration_events WHERE aggregate_type='inventory_adjustment' "
                    "AND aggregate_id IN (SELECT adjustment_id FROM inventory_adjustments "
                    "WHERE item_id=ANY(%s))", (items,))
        for table in ('inventory_adjustments', 'inventory', 'items'):
            cur.execute(f"DELETE FROM {table} WHERE item_id=ANY(%s)", (items,))
        conn.commit()


def review(client, headers, *ids):
    res = client.post('/api/admin/adjustments/review', headers=headers, json={
        'decisions': [{'adjustment_id': adj, 'action': 'approve'} for adj in ids]})
    assert res.status_code == 200, res.get_json()
    return res.get_json()


def read(adj):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT a.status, i.quantity_on_hand,
                   ARRAY(SELECT (payload->>'quantity_delta')::int FROM integration_events
                         WHERE aggregate_type='inventory_adjustment' AND aggregate_id=a.adjustment_id)
            FROM inventory_adjustments a LEFT JOIN inventory i USING(item_id,bin_id)
            WHERE adjustment_id=%s""", (adj,))
        return cur.fetchone()


@pytest.mark.parametrize("stock,kwargs", [
    (1, {}), (None, {}), (3, {'allocated': 2}), (4, {'lot': 'A'}), (4, {'warehouse': 2}),
])
def test_hold(client, auth_headers, pending, stock, kwargs):
    adj = pending(stock, **kwargs)
    body = review(client, auth_headers, adj)
    assert read(adj) == ('PENDING', stock, [])
    assert body['approved'] == 0
    assert body['held_for_recount'][0]['adjustment_id'] == adj


def test_exact_mixed_retry(client, auth_headers, pending):
    held, exact = pending(1), pending(2)
    body = review(client, auth_headers, held, exact)
    assert body['approved'] == 1
    assert review(client, auth_headers, held, exact)['approved'] == 0
    assert read(held) == ('PENDING', 1, [])
    assert read(exact) == ('APPROVED', 0, [-2])


def test_receipt_after_observation(client, auth_headers, pending):
    adj = pending(10)
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE inventory SET quantity_on_hand=quantity_on_hand+3 "
                    "WHERE item_id=(SELECT item_id FROM inventory_adjustments WHERE adjustment_id=%s)",
                    (adj,))
        conn.commit()
    review(client, auth_headers, adj)
    assert read(adj) == ('APPROVED', 11, [-2])


@pytest.mark.parametrize('movement,expected', [
    (3, ('APPROVED', 11, [-2])),
    (-9, ('PENDING', 1, [])),
])
def test_approval_waits_for_stock_writer(app, auth_headers, pending, movement, expected):
    adj = pending(10)
    with ThreadPoolExecutor(max_workers=1) as pool, connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE inventory SET quantity_on_hand=quantity_on_hand+%s "
                    "WHERE item_id=(SELECT item_id FROM inventory_adjustments WHERE adjustment_id=%s)",
                    (movement, adj))
        future = pool.submit(review, app.test_client(), auth_headers, adj)
        # Observe the actual wait, not just the order the threads started.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cur.execute("SELECT EXISTS (SELECT FROM pg_stat_activity "
                        "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))")
            if cur.fetchone()[0]:
                break
            cur.execute("SELECT pg_stat_clear_snapshot()")
            time.sleep(0.02)
        else:
            pytest.fail("Approval never waited for the stock writer")
        conn.commit()
        future.result(timeout=5)
    assert read(adj) == expected
