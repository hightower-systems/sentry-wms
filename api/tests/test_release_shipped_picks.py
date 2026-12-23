"""Releasing a pick never credits units that shipped.

Two admin actions put picked units back on the bin: revert-status with
release_pick_task_ids, and deleting an active pick batch. Both must refuse
once the units have shipped and leave every table as it was. Voiding the
shipment is what makes the units releasable again.
"""

import threading
import time
import uuid

import psycopg2
import pytest
from sqlalchemy.orm import sessionmaker

import models.database as database
import services.picking_service as picking
import services.sales_order_service as sales_orders
from _wms_token_helpers import insert_token
from db_test_context import get_raw_connection
from services import token_cache

UPC = {1: "100000000001", 2: "100000000002"}
BIN = {1: 3, 2: 4}

# Everything a release writes, or could be expected to announce.
WATCHED = (
    "inventory", "inventory_adjustments", "sales_orders", "sales_order_lines",
    "pick_batches", "pick_tasks", "wave_pick_breakdown", "item_fulfillments",
    "item_fulfillment_lines", "audit_log", "integration_events",
)


def _exec(sql, params=()):
    cur = get_raw_connection().cursor()
    cur.execute(sql, params)
    rows = cur.fetchall() if cur.description else None
    cur.close()
    return rows


def _snapshot():
    return {t: _exec(f"SELECT row_to_json(x)::text FROM {t} x ORDER BY 1") for t in WATCHED}


def _on_hand(item_id):
    return _exec(
        "SELECT quantity_on_hand FROM inventory WHERE item_id = %s AND bin_id = %s",
        (item_id, BIN[item_id]),
    )[0][0]


def _create_so(lines):
    so_number = f"SO-RSHIP-{uuid.uuid4().hex[:8]}"
    so_id = _exec(
        "INSERT INTO sales_orders (so_number, so_barcode, customer_name, status,"
        " warehouse_id, created_by, external_id)"
        " VALUES (%s, %s, 'Cust', 'OPEN', 1, 'admin', gen_random_uuid()) RETURNING so_id",
        (so_number, so_number),
    )[0][0]
    for n, (item_id, qty) in enumerate(lines, 1):
        _exec(
            "INSERT INTO sales_order_lines (so_id, item_id, quantity_ordered, line_number)"
            " VALUES (%s, %s, %s, %s)", (so_id, item_id, qty, n),
        )
    return so_id, so_number


def _ok(resp):
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _confirm(client, headers, batch_id, item_id):
    task_id, qty = _exec(
        "SELECT pick_task_id, quantity_to_pick FROM pick_tasks WHERE batch_id = %s AND item_id = %s",
        (batch_id, item_id),
    )[0]
    _ok(client.post("/api/picking/confirm", headers=headers, json={
        "pick_task_id": task_id, "scanned_barcode": UPC[item_id], "quantity_picked": qty,
    }))
    return task_id


def _pooled_pick(client, headers, *quantities):
    """One completed wave pooling item 1 over an order per quantity."""
    orders = [_create_so([(1, q)]) for q in quantities]
    batch_id = _ok(client.post("/api/picking/wave-create", headers=headers, json={
        "so_ids": [so_id for so_id, _ in orders], "warehouse_id": 1,
    }))["batch_id"]
    task_id = _confirm(client, headers, batch_id, 1)
    _ok(client.post("/api/picking/complete-batch", headers=headers, json={"batch_id": batch_id}))
    return orders, task_id


def _single_pick(client, headers):
    order = _create_so([(1, 2)])
    batch_id = _ok(client.post("/api/picking/create-batch", headers=headers, json={
        "so_identifiers": [order[1]], "warehouse_id": 1,
    }))["batch_id"]
    task_id = _confirm(client, headers, batch_id, 1)
    _ok(client.post("/api/picking/complete-batch", headers=headers, json={"batch_id": batch_id}))
    return order, task_id


def _ship(client, headers, so_id):
    _ok(client.put(f"/api/admin/sales-orders/{so_id}", headers=headers, json={
        "status": "SHIPPED", "tracking_number": "RSHIP-1", "ship_method": "USPS",
    }))


def _void(client, so_number):
    token_cache.clear()
    plaintext = f"dockd-rship-{uuid.uuid4()}"
    insert_token(
        name="Pack Station", plaintext=plaintext, warehouse_ids=[1], event_types=[],
        inbound_resources=[], source_system=None, endpoints=["dockd.dispatch"],
    )
    _ok(client.post(
        f"/api/v1/dockd/orders/{so_number}/void-ship",
        json={"reason": "label voided", "operator_username": "admin",
              "idempotency_key": str(uuid.uuid4())},
        headers={"X-WMS-Token": plaintext},
    ))
    token_cache.clear()


def _revert(client, headers, so_id, new_status, task_ids):
    return client.post(
        f"/api/admin/sales-orders/{so_id}/revert-status", headers=headers,
        json={"new_status": new_status, "release_pick_task_ids": task_ids},
    )


def _delete_batch(client, headers, batch_id):
    return client.post(f"/api/admin/pick-batches/{batch_id}/delete", headers=headers)


def _offered(client, headers, so_id):
    body = _ok(client.get(f"/api/admin/sales-orders/{so_id}", headers=headers))
    return [p["pick_task_id"] for p in body["pick_tasks"]]


def _assert_refused(resp, before):
    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()["kind"] == "order_shipped"
    assert _snapshot() == before


# ----------------------------------------------------------------------
# Revert Status / Release Picked Quantities
# ----------------------------------------------------------------------


@pytest.mark.parametrize("target", ["SHIPPED", "PACKED", "PICKED", "OPEN"])
@pytest.mark.parametrize("pooled", [False, True])
def test_a_release_loaded_before_the_order_shipped_is_refused(
    client, auth_headers, target, pooled,
):
    """The dialog was opened while the order was PICKED; it shipped before
    the operator pressed release."""
    if pooled:
        (_, (so_id, _)), task_id = _pooled_pick(client, auth_headers, 1, 2)
    else:
        (so_id, _), task_id = _single_pick(client, auth_headers)
    assert _offered(client, auth_headers, so_id) == [task_id]
    _ship(client, auth_headers, so_id)
    before = _snapshot()

    _assert_refused(_revert(client, auth_headers, so_id, target, [task_id]), before)
    # A retry of the same request is refused the same way.
    _assert_refused(_revert(client, auth_headers, so_id, target, [task_id]), before)
    assert _offered(client, auth_headers, so_id) == []


@pytest.mark.parametrize("target", ["PICKED", "OPEN"])
def test_demoting_the_header_does_not_make_shipped_units_releasable(client, auth_headers, target):
    """Revert Status can take a shipped order back to PICKED without a void.
    The shipment is still on record, so its units still cannot be released."""
    (_, (so_id, _)), task_id = _pooled_pick(client, auth_headers, 1, 2)
    _ship(client, auth_headers, so_id)
    _ok(_revert(client, auth_headers, so_id, "PICKED", []))
    before = _snapshot()

    _assert_refused(_revert(client, auth_headers, so_id, target, [task_id]), before)
    assert _offered(client, auth_headers, so_id) == []


def test_an_unshipped_order_still_releases_its_share_of_a_pooled_pick(client, auth_headers):
    ((shipped, _), (waiting, _)), task_id = _pooled_pick(client, auth_headers, 1, 2)
    _ship(client, auth_headers, shipped)
    on_hand = _on_hand(1)

    body = _ok(_revert(client, auth_headers, waiting, "OPEN", [task_id]))

    assert [r["quantity"] for r in body["released_pick_tasks"]] == [2]
    assert _on_hand(1) == on_hand + 2
    # The shipped order's share is untouched, so the task stays PICKED.
    assert _exec("SELECT quantity_picked, quantity_shipped FROM sales_order_lines"
                 " WHERE so_id = %s", (shipped,)) == [(1, 1)]
    assert _exec("SELECT status FROM pick_tasks WHERE pick_task_id = %s", (task_id,)) == [("PICKED",)]


@pytest.mark.parametrize("pooled", [False, True])
def test_voiding_the_shipment_makes_its_picks_releasable_again(client, auth_headers, pooled):
    if pooled:
        (_, (so_id, so_number)), task_id = _pooled_pick(client, auth_headers, 1, 2)
    else:
        (so_id, so_number), task_id = _single_pick(client, auth_headers)
    _ship(client, auth_headers, so_id)
    _void(client, so_number)
    on_hand = _on_hand(1)

    assert _offered(client, auth_headers, so_id) == [task_id]
    _ok(_revert(client, auth_headers, so_id, "OPEN", [task_id]))

    assert _on_hand(1) == on_hand + 2


# ----------------------------------------------------------------------
# Picking Batches > release
# ----------------------------------------------------------------------


def _shipped_from_open_batch(client, headers, *, floor_pick=True):
    """An order that ships while its handheld batch is still active: the floor
    picked item 1 (pooled with a second order), the office admin-picked item 2,
    which completed the order. Without floor_pick the office picked both."""
    so_id, so_number = _create_so([(1, 2), (2, 1)])
    other_id, _ = _create_so([(1, 1)])
    batch_id = _ok(client.post("/api/picking/wave-create", headers=headers, json={
        "so_ids": [so_id, other_id], "warehouse_id": 1,
    }))["batch_id"]
    if floor_pick:
        _confirm(client, headers, batch_id, 1)
    lines = _exec(
        "SELECT so_line_id, item_id, quantity_ordered - quantity_picked FROM sales_order_lines"
        " WHERE so_id = %s AND quantity_ordered > quantity_picked", (so_id,),
    )
    _ok(client.post(f"/api/admin/sales-orders/{so_id}/admin-pick", headers=headers, json={
        "lines": [{"so_line_id": sol, "bin_id": BIN[item], "quantity": qty}
                  for sol, item, qty in lines],
    }))
    _ship(client, headers, so_id)
    return so_number, batch_id


@pytest.mark.parametrize("action", ["cancel-batch", "create-batch", "wave-create"])
def test_handheld_cannot_release_shipped_picks(client, auth_headers, action):
    so_number, batch_id = _shipped_from_open_batch(client, auth_headers)
    new_id, new_number = _create_so([(1, 1)])
    payload = {
        "cancel-batch": {"batch_id": batch_id},
        "create-batch": {"so_identifiers": [new_number], "warehouse_id": 1},
        "wave-create": {"so_ids": [new_id], "warehouse_id": 1},
    }[action]
    before = _snapshot()
    response = client.post(f"/api/picking/{action}", headers=auth_headers, json=payload)
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["shipped_orders"] == [so_number]
    assert _snapshot() == before


def test_releasing_a_batch_with_shipped_picks_is_refused(client, auth_headers):
    so_number, batch_id = _shipped_from_open_batch(client, auth_headers)
    before = _snapshot()

    for _ in range(2):
        resp = _delete_batch(client, auth_headers, batch_id)
        assert resp.status_code == 409, resp.get_json()
        assert resp.get_json()["error"] == "batch_has_shipped_orders"
        assert resp.get_json()["shipped_orders"] == [so_number]
        assert _snapshot() == before


def test_releasing_a_batch_is_refused_after_a_header_only_demotion(client, auth_headers):
    so_number, batch_id = _shipped_from_open_batch(client, auth_headers)
    so_id = _exec("SELECT so_id FROM sales_orders WHERE so_number = %s", (so_number,))[0][0]
    _ok(_revert(client, auth_headers, so_id, "PICKED", []))
    before = _snapshot()

    assert _delete_batch(client, auth_headers, batch_id).status_code == 409
    assert _snapshot() == before


def test_a_batch_releases_once_the_shipment_is_voided(client, auth_headers):
    so_number, batch_id = _shipped_from_open_batch(client, auth_headers)
    _void(client, so_number)
    on_hand = _on_hand(1)

    _ok(_delete_batch(client, auth_headers, batch_id))

    assert _on_hand(1) == on_hand + 3
    assert _exec("SELECT status FROM pick_batches WHERE batch_id = %s", (batch_id,)) == [("CANCELLED",)]


def test_a_batch_that_never_picked_the_shipped_units_still_releases(client, auth_headers):
    """The shipped order's tasks on this batch are all PENDING, so releasing
    it only frees reservations."""
    _, batch_id = _shipped_from_open_batch(client, auth_headers, floor_pick=False)
    on_hand = _on_hand(1), _on_hand(2)

    _ok(_delete_batch(client, auth_headers, batch_id))

    assert (_on_hand(1), _on_hand(2)) == on_hand
    assert _exec("SELECT DISTINCT status FROM pick_tasks WHERE batch_id = %s",
                 (batch_id,)) == [("SKIPPED",)]


# ----------------------------------------------------------------------
# A ship in flight when the release arrives
# ----------------------------------------------------------------------


@pytest.fixture()
def committed_pick():
    """A picked order on an active batch, committed so two real sessions see it."""
    conn = psycopg2.connect(database.DATABASE_URL)
    conn.autocommit = True
    cur = conn.cursor()
    tag = uuid.uuid4().hex[:8]

    def insert(sql, params):
        cur.execute(sql, params)
        return cur.fetchone()[0]

    item = insert("INSERT INTO items (sku, item_name, upc, external_id) VALUES"
                  " (%s, 'Widget', %s, gen_random_uuid()) RETURNING item_id", (f"RSHIP-{tag}", tag))
    so = insert("INSERT INTO sales_orders (so_number, customer_name, status, warehouse_id, external_id)"
                " VALUES (%s, 'Cust', 'PICKED', 1, gen_random_uuid()) RETURNING so_id", (f"SO-RSHIP-{tag}",))
    line = insert("INSERT INTO sales_order_lines (so_id, item_id, quantity_ordered, quantity_allocated,"
                  " quantity_picked, line_number, status) VALUES (%s, %s, 2, 2, 2, 1, 'PICKED')"
                  " RETURNING so_line_id", (so, item))
    inv = insert("INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand)"
                 " VALUES (%s, 3, 1, 8) RETURNING inventory_id", (item,))
    batch = insert("INSERT INTO pick_batches (batch_number, warehouse_id, assigned_to, status)"
                   " VALUES (%s, 1, 'admin', 'OPEN') RETURNING batch_id", (f"BATCH-RSHIP-{tag}",))
    task = insert("INSERT INTO pick_tasks (batch_id, so_id, so_line_id, item_id, bin_id, quantity_to_pick,"
                  " quantity_picked, pick_sequence, status) VALUES (%s, %s, %s, %s, 3, 2, 2, 1, 'PICKED')"
                  " RETURNING pick_task_id", (batch, so, line, item))

    def state():
        cur.execute(
            "SELECT i.quantity_on_hand, l.quantity_picked, l.quantity_allocated, t.status, b.status,"
            "       (SELECT COUNT(*) FROM audit_log WHERE entity_type = 'SO' AND entity_id = %s),"
            "       (SELECT COUNT(*) FROM integration_events WHERE aggregate_id = %s"
            "           AND aggregate_type = 'sales_order')"
            "  FROM inventory i, sales_order_lines l, pick_tasks t, pick_batches b"
            " WHERE i.inventory_id = %s AND l.so_line_id = %s AND t.pick_task_id = %s"
            "   AND b.batch_id = %s", (so, so, inv, line, task, batch))
        return cur.fetchone()

    def blocked_by(pid):
        cur.execute("SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (pid,))
        return cur.fetchone() is not None

    yield {"so": so, "batch": batch, "task": task, "state": state, "blocked_by": blocked_by}

    for sql, param in (
        ("DELETE FROM pick_tasks WHERE batch_id = %s", batch),
        ("DELETE FROM pick_batches WHERE batch_id = %s", batch),
        ("DELETE FROM inventory WHERE item_id = %s", item),
        ("DELETE FROM sales_order_lines WHERE so_id = %s", so),
        ("DELETE FROM sales_orders WHERE so_id = %s", so),
        ("DELETE FROM items WHERE item_id = %s", item),
    ):
        cur.execute(sql, (param,))
    conn.close()


@pytest.mark.parametrize("path", ["revert", "batch"])
def test_a_release_waiting_on_a_ship_sees_the_shipped_order(committed_pick, path):
    ids = committed_pick
    before = ids["state"]()
    caught = []

    def release():
        session = sessionmaker(bind=database.engine)()
        try:
            if path == "revert":
                sales_orders.revert_sales_order_status(
                    session, so_id=ids["so"], new_status="PICKED",
                    release_pick_task_ids=[ids["task"]], username="admin",
                )
            else:
                picking.full_revert_batch(
                    session, batch_id=ids["batch"], username="admin",
                )
        except Exception as exc:  # asserted below
            caught.append(exc)
        finally:
            session.rollback()
            session.close()

    # What every ship path does: lock the order, stamp header and lines, commit.
    shipper = psycopg2.connect(database.DATABASE_URL)
    try:
        cur = shipper.cursor()
        cur.execute("SELECT status FROM sales_orders WHERE so_id = %s FOR UPDATE", (ids["so"],))
        worker = threading.Thread(target=release)
        worker.start()
        deadline = time.monotonic() + 15
        while not ids["blocked_by"](shipper.info.backend_pid):
            assert worker.is_alive() and time.monotonic() < deadline, "release must wait on the order lock"
            time.sleep(0.02)
        cur.execute("UPDATE sales_order_lines SET quantity_shipped = quantity_picked WHERE so_id = %s",
                    (ids["so"],))
        cur.execute("UPDATE sales_orders SET status = 'SHIPPED' WHERE so_id = %s", (ids["so"],))
        shipper.commit()
        worker.join(15)
        assert not worker.is_alive()
    finally:
        shipper.close()

    expected = sales_orders.RevertNotAllowed if path == "revert" else picking.BatchHasShippedOrder
    assert [type(e) for e in caught] == [expected]
    assert ids["state"]() == before
