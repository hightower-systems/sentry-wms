"""Sales pick invariants. Set PICK_COMMIT_TESTS=1 only on an isolated test DB.

Committed mode deliberately leaves synthetic audit history until the next suite
reset. Each state read uses a new connection, including after concurrent HTTP calls.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from threading import Barrier
import uuid

import psycopg2
import pytest
from sqlalchemy.orm import sessionmaker

import db_test_context
import models.database as database
from tests import conftest
from tests.test_admin import _web_user_with_pages
from tests.test_cancel_sales_order_service import _insert_item
from tests.test_wave_picking import _create_extra_so


COMMIT = os.environ.get("PICK_COMMIT_TESTS") == "1"


@pytest.fixture(autouse=True)
def transactions(_db_transaction, monkeypatch):
    if not COMMIT:
        yield
        return
    assert database.DATABASE_URL == os.environ["TEST_DATABASE_URL"]
    conftest._seed_database()
    original = db_test_context.get_raw_connection()
    with closing(psycopg2.connect(database.DATABASE_URL)) as writer:
        writer.autocommit = True
        db_test_context.set_raw_connection(writer)
        monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=database.engine))
        try:
            yield
        finally:
            db_test_context.set_raw_connection(original)


def sql(query, *args):
    def execute(conn):
        with conn.cursor() as cur:
            cur.execute(query, args)
            if cur.description:
                return cur.fetchall()
    if COMMIT and query.startswith("SELECT"):
        with closing(psycopg2.connect(database.DATABASE_URL)) as reader:
            return execute(reader)
    return execute(db_test_context.get_raw_connection())


def post(client, headers, action, **data):
    return client.post("/api/picking/" + action, json=data, headers=headers)


def setup_pick(client, headers, pooled=True):
    item = _insert_item()
    sql("INSERT INTO inventory(item_id, bin_id, warehouse_id, quantity_on_hand, quantity_allocated)"
        " VALUES (%s, 3, 1, 10, 3)", item)
    names = [uuid.uuid4().hex[:12] for _ in range(2 if pooled else 1)]
    orders = [_create_extra_so(name, "Fixture", [(item, qty)]) for name, qty in zip(names, (2, 3))]
    if pooled:
        r = post(client, headers, "wave-create", so_ids=orders, warehouse_id=1)
    else:
        r = post(client, headers, "create-batch", so_identifiers=names, warehouse_id=1)
    assert r.status_code == 200, r.get_json()
    batch = r.get_json()["batch_id"]
    task, = sql("SELECT pick_task_id, quantity_to_pick FROM pick_tasks WHERE batch_id=%s", batch)
    return item, orders, batch, dict(pick_task_id=task[0], scanned_barcode="0123456789012",
                                    quantity_picked=task[1])


def stock(item):
    return sql("SELECT quantity_on_hand, quantity_allocated - quantity_count_hold,"
               " quantity_count_hold FROM inventory WHERE item_id=%s ORDER BY inventory_id", item)


def lines(orders):
    return sql("SELECT quantity_picked, quantity_allocated FROM sales_order_lines"
               " WHERE so_id=ANY(%s) ORDER BY so_id", orders)


def effects(task):
    return sql("SELECT COUNT(*) FROM audit_log WHERE action_type='PICK'"
               " AND details->>'pick_task_id'=%s", str(task["pick_task_id"]))[0][0]


def test_wave_short_and_count(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers)
    partial = dict(task, quantity_picked=1)
    assert post(client, auth_headers, "confirm", **partial).status_code == 400
    assert effects(task) == 0
    assert stock(item) == [(10, 8, 0)]
    assert lines(orders) == [(0, 2), (0, 3)]
    tid = task["pick_task_id"]
    for _ in range(2):
        r = post(client, auth_headers, "short", pick_task_id=tid, quantity_available=1)
        assert r.get_json()["task"]["shortage"] == 4
    assert effects(task) == 1
    assert lines(orders) == [(1, 2), (0, 3)]
    assert sql("SELECT quantity_picked, short_quantity FROM wave_pick_breakdown"
               " WHERE pick_task_id=%s ORDER BY so_id", tid) == [(1, 1), (0, 3)]
    assert stock(item) == [(9, 3, 4)]
    assert post(client, auth_headers, "cancel-batch", batch_id=batch).status_code == 200
    assert stock(item) == [(10, 3, 4)]
    assert lines(orders) == [(0, 0), (0, 0)]
    assert post(client, auth_headers, "confirm", **task).status_code == 400
    count(client, auth_headers, item, 10)
    assert stock(item) == [(10, 3, 0)]


def count(client, headers, item, observed):
    create = client.post("/api/inventory/cycle-count/create", headers=headers,
                         json={"warehouse_id": 1, "bin_ids": [3]})
    cid = create.get_json()["counts"][0]["count_id"]
    line = sql("SELECT count_line_id FROM cycle_count_lines WHERE count_id=%s AND item_id=%s",
               cid, item)[0][0]
    response = client.post("/api/inventory/cycle-count/submit", headers=headers, json={
        "count_id": cid, "lines": [{"count_line_id": line, "counted_quantity": observed}]})
    assert response.status_code == 200, response.get_json()
    return cid


def test_short_variance_requires_approval(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers)
    r = post(client, auth_headers, "short", pick_task_id=task["pick_task_id"], quantity_available=1)
    assert r.status_code == 200
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 200
    cid = count(client, auth_headers, item, 5)
    assert stock(item) == [(9, 3, 4)]
    adj = sql("SELECT adjustment_id FROM inventory_adjustments WHERE cycle_count_id=%s", cid)[0][0]
    for _ in range(2):
        response = client.post("/api/admin/adjustments/review", headers=auth_headers, json={
            "decisions": [{"adjustment_id": adj, "action": "approve"}]})
        assert response.status_code == 200, response.get_json()
    assert stock(item) == [(5, 3, 0)]


@pytest.mark.parametrize("picked", [False, True])
def test_wave_revert_preserves_siblings(client, auth_headers, picked):
    item, orders, batch, task = setup_pick(client, auth_headers)
    if picked:
        assert post(client, auth_headers, "confirm", **task).status_code == 200
    before = stock(item), lines(orders)
    for order in orders:
        r = client.post(f"/api/admin/sales-orders/{order}/cancel", headers=auth_headers, json={})
        assert r.status_code == 400
        assert "batch" in r.get_json()["error"]
        assert (stock(item), lines(orders)) == before
    for _ in range(2):
        assert post(client, auth_headers, "cancel-batch", batch_id=batch).status_code == 200
    assert stock(item) == [(10, 3, 0)]
    assert lines(orders) == [(0, 0), (0, 0)]
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 400


def test_lots_block_before_any_debit_or_release(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers, pooled=False)
    sql("UPDATE inventory SET lot_number='L', quantity_on_hand=5, quantity_allocated=2"
        " WHERE item_id=%s", item)
    sql("INSERT INTO inventory(item_id, bin_id, warehouse_id, quantity_on_hand, quantity_allocated,"
        " lot_number) VALUES (%s, 3, 1, 5, 1, 'M')", item)
    for _ in range(2):
        assert post(client, auth_headers, "confirm", **task).status_code == 400
    assert post(client, auth_headers, "short", pick_task_id=task["pick_task_id"],
                quantity_available=1).status_code == 400
    assert post(client, auth_headers, "cancel-batch", batch_id=batch).status_code == 409
    assert stock(item) == [(5, 2, 0), (5, 1, 0)]
    assert effects(task) == 0 and lines(orders) == [(0, 2)]


def test_retry_validates_answer_and_site(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers, pooled=False)
    first = post(client, auth_headers, "confirm", **task)
    assert first.status_code == 200
    assert post(client, auth_headers, "confirm", **task).get_json() == first.get_json()
    for change in ({"quantity_picked": 1}, {"scanned_barcode": "wrong"}):
        assert post(client, auth_headers, "confirm", **{**task, **change}).status_code == 400
    assert post(client, auth_headers, "short", pick_task_id=task["pick_task_id"],
                quantity_available=1).status_code == 400
    _, headers = _web_user_with_pages(client, [], username="another_picker")
    assert post(client, headers, "confirm", **task).status_code == 400
    foreign = sql("INSERT INTO warehouses(warehouse_code,warehouse_name)"
                  " VALUES (%s,'Other') RETURNING warehouse_id", uuid.uuid4().hex[:6])[0][0]
    sql("UPDATE pick_batches SET warehouse_id=%s WHERE batch_id=%s", foreign, batch)
    assert post(client, headers, "confirm", **task).status_code == 403
    assert stock(item) == [(8, 3, 0)] and effects(task) == 1


def overlap(app, headers, *actions):
    start = Barrier(len(actions))

    def worker(action):
        with app.test_client() as caller:
            start.wait(timeout=10)
            return post(caller, headers, action[0], **action[1])

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(worker, actions))


@pytest.mark.skipif(not COMMIT, reason="Needs independent HTTP transactions and a disposable DB")
@pytest.mark.parametrize("action", ["confirm", "short"])
def test_concurrent_scans(app, client, auth_headers, action):
    item, orders, batch, task = setup_pick(client, auth_headers, pooled=False)
    args = task if action == "confirm" else dict(pick_task_id=task["pick_task_id"], quantity_available=1)
    a, b = overlap(app, auth_headers, (action, args), (action, args))
    assert a.status_code == b.status_code == 200
    assert a.get_json() == b.get_json()
    assert effects(task) == 1
    assert stock(item) == ([(8, 3, 0)] if action == "confirm" else [(9, 3, 1)])
    assert lines(orders) == ([(2, 2)] if action == "confirm" else [(1, 2)])


@pytest.mark.skipif(not COMMIT, reason="Needs independent HTTP transactions and a disposable DB")
def test_terminal_race(app, client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers)
    assert post(client, auth_headers, "confirm", **task).status_code == 200
    data = {"batch_id": batch}
    complete, cancel, retry = overlap(app, auth_headers, ("complete-batch", data),
                                       ("cancel-batch", data), ("confirm", task))
    assert retry.status_code in (200, 400)
    assert effects(task) == 1
    status = sql("SELECT status FROM pick_batches WHERE batch_id=%s", batch)[0][0]
    sales = sql("SELECT status FROM sales_orders WHERE so_id=ANY(%s)", orders)
    events = sql("SELECT aggregate_id FROM integration_events WHERE event_type='pick.confirmed'"
                 " AND aggregate_id=ANY(%s) ORDER BY aggregate_id", orders)
    if status == "COMPLETED":
        assert cancel.status_code == 409
        assert complete.status_code == 200 and sales == [("PICKED",)] * 2
        assert events == [(order,) for order in orders]
        assert stock(item) == [(5, 3, 0)] and lines(orders) == [(2, 2), (3, 3)]
    else:
        assert cancel.status_code == 200
        assert status == "CANCELLED" and complete.status_code == 400
        assert not events and sales == [("OPEN",)] * 2
        assert stock(item) == [(10, 3, 0)] and lines(orders) == [(0, 0)] * 2


@pytest.mark.parametrize("first", [0, 1])
def test_completed_wave_release_is_per_order(client, auth_headers, first):
    item, orders, batch, task = setup_pick(client, auth_headers)
    assert post(client, auth_headers, "confirm", **task).status_code == 200
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 200
    tid = task["pick_task_id"]
    for i in (first, 1 - first):
        url = f"/api/admin/sales-orders/{orders[i]}"
        detail = client.get(url, headers=auth_headers).get_json()
        assert [(t["pick_task_id"], t["quantity_picked"]) for t in detail["pick_tasks"]] == [(tid, 2+i)]
        body = {"new_status": "OPEN", "release_pick_task_ids": [tid]}
        assert client.post(url + "/revert-status", headers=auth_headers, json=body).status_code == 200
        assert client.post(url + "/revert-status", headers=auth_headers, json=body).status_code == 400
        if i == first:
            assert stock(item) == [(7+i, 3, 0)]
            assert lines(orders)[1-i] == (3-i, 3-i)
            assert sql("SELECT status FROM pick_tasks WHERE pick_task_id=%s", tid) == [("PICKED",)]
    assert stock(item) == [(10, 3, 0)]
    assert lines(orders) == [(0, 0)] * 2
    assert sql("SELECT status FROM pick_tasks WHERE pick_task_id=%s", tid) == [("RELEASED",)]


def test_completion_cannot_regress_a_packed_order(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers, pooled=False)
    assert post(client, auth_headers, "confirm", **task).status_code == 200
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 200
    sql("UPDATE sales_orders SET status='PACKED' WHERE so_id=%s", orders[0])
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 400
    cancel = post(client, auth_headers, "cancel-batch", batch_id=batch)
    assert cancel.status_code == 409 and cancel.get_json()["released_tasks"] == 0
    release = client.post(f"/api/admin/pick-batches/{batch}/delete", headers=auth_headers)
    assert release.status_code == 409 and release.get_json()["released_tasks"] == 0
    assert sql("SELECT status FROM sales_orders WHERE so_id=%s", orders[0]) == [("PACKED",)]
    assert sql("SELECT COUNT(*) FROM integration_events WHERE event_type='pick.confirmed'"
               " AND aggregate_id=%s", orders[0]) == [(1,)]
    assert stock(item) == [(8, 3, 0)]


def test_existing_lots_excluded_at_planning(client, auth_headers):
    item = _insert_item()
    for lot in ("L", "M"):
        sql("INSERT INTO inventory(item_id, bin_id, warehouse_id, quantity_on_hand, lot_number)"
            " VALUES (%s, 3, 1, 5, %s)", item, lot)
    name = uuid.uuid4().hex[:10]
    order = _create_extra_so(name, "Fixture", [(item, 2)])
    assert post(client, auth_headers, "create-batch", warehouse_id=1, so_identifiers=[name]).status_code == 409
    assert post(client, auth_headers, "wave-create", warehouse_id=1, so_ids=[order]).status_code == 409
    assert stock(item) == [(5, 0, 0)] * 2
    assert lines([order]) == [(0, 0)]


def test_foreign_short_marker_cannot_close_a_new_batch(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers, pooled=False)
    assert post(client, auth_headers, "confirm", **task).status_code == 200
    sql("UPDATE sales_order_lines SET quantity_ordered=3 WHERE so_id=%s", orders[0])
    other = sql("INSERT INTO pick_batches (batch_number,warehouse_id,status)"
                " VALUES (%s,1,'CANCELLED') RETURNING batch_id", uuid.uuid4().hex[:10])[0][0]
    sql("INSERT INTO pick_tasks (batch_id, so_id, so_line_id, item_id, bin_id,"
        " quantity_to_pick, pick_sequence, status) SELECT %s, so_id, so_line_id, item_id,"
        " 3, 1, 1, 'SHORT' FROM sales_order_lines WHERE so_id=%s", other, orders[0])
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 400
    assert sql("SELECT status FROM sales_orders WHERE so_id=%s", orders[0]) == [("OPEN",)]
    assert stock(item) == [(8, 3, 0)]


def test_hold_cannot_be_reserved_or_released_by_a_stale_count(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers)
    snap = client.post("/api/inventory/cycle-count/create", headers=auth_headers,
                       json={"warehouse_id": 1, "bin_ids": [3]}).get_json()["counts"][0]["count_id"]
    count_line = sql("SELECT count_line_id FROM cycle_count_lines WHERE item_id=%s AND count_id=%s",
                     item, snap)[0][0]
    assert post(client, auth_headers, "short", pick_task_id=task["pick_task_id"],
                quantity_available=0).status_code == 200
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 200
    stale = client.post("/api/inventory/cycle-count/submit", headers=auth_headers, json={
        "count_id": snap, "lines": [{"count_line_id": count_line, "counted_quantity": 10}]})
    assert stale.status_code == 409
    name = uuid.uuid4().hex[:10]
    _create_extra_so(name, "Fixture", [(item, 3)])
    assert post(client, auth_headers, "create-batch", warehouse_id=1, so_identifiers=[name]).status_code == 409
    assert stock(item) == [(10, 3, 5)]


@pytest.mark.skipif(not COMMIT, reason="requires separate committed HTTP transactions")
def test_completed_wave_cancel_concurrent_physical_returns(app, client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers)
    assert post(client, auth_headers, "confirm", **task).status_code == 200
    assert post(client, auth_headers, "complete-batch", batch_id=batch).status_code == 200
    assert stock(item) == [(5, 3, 0)]
    url = f"/api/admin/sales-orders/{orders[0]}"
    assert client.post(url + "/cancel", headers=auth_headers, json={}).status_code == 200
    assert stock(item) == [(5, 3, 0)]
    line, held = sql("SELECT so_line_id, quantity_unconfirmed FROM sales_order_lines WHERE so_id=%s", orders[0])[0]
    assert held == 2
    barrier = Barrier(2)

    def submit():
        with app.test_client() as worker:
            barrier.wait(timeout=5)
            res = worker.post(url + "/confirm-cancel-picks", headers=auth_headers,
                              json={"lines": [{"so_line_id": line, "quantity_in_hand": 2}]})
            assert res.status_code == 200, res.get_json()
            return res.get_json()["returned"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == [0, 2]
    assert stock(item) == [(5, 3, 0), (2, 0, 0)]
    assert sql("SELECT quantity_picked FROM sales_order_lines WHERE so_id=%s", orders[1]) == [(3,)]
    assert sql("SELECT count(*) FROM audit_log WHERE entity_id=%s AND action_type='CONFIRM_CANCEL_PICKS'",
               orders[0]) == [(1,)]


@pytest.mark.skipif(not COMMIT, reason="requires independent commits")
def test_concurrent_reopens_compete_and_repick(app, client, auth_headers):
    item = _insert_item()
    sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (%s,3,1,2)", item)
    names = [uuid.uuid4().hex[:12] for _ in range(2)]
    orders = [_create_extra_so(n, "Fixture", [(item, 2)]) for n in names]
    urls = [f"/api/admin/sales-orders/{sid}" for sid in orders]
    tokens = []
    for url in urls:
        assert client.post(url + "/cancel", headers=auth_headers, json={}).status_code == 200
        tokens.append(client.get(url, headers=auth_headers).get_json()["sales_order"]["cancel_log_id"])
    barrier = Barrier(3)

    def attempt(index):
        with app.test_client() as worker:
            barrier.wait(timeout=5)
            response = worker.post(urls[index] + "/reopen", headers=auth_headers,
                                   json={"cancel_log_id": tokens[index]})
            return response.status_code, response.get_json().get("reserved")

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(attempt, [0, 1, 0]))
    assert sorted(results) == [(200, 0), (200, 2), (409, None)]
    assert stock(item) == [(2, 2, 0)]
    assert sql("SELECT COUNT(*) FROM integration_events WHERE event_type='salesorderedit.completed' "
               "AND aggregate_id=ANY(%s)", orders) == [(2,)]
    winner = lines(orders).index((0, 2))
    response = post(client, auth_headers, "create-batch", warehouse_id=1, so_identifiers=[names[winner]])
    assert response.status_code == 200, response.get_json()
    assert stock(item) == [(2, 2, 0)]
    assert sql("SELECT quantity_reopened FROM inventory WHERE item_id=%s", item) == [(0,)]
    tid = sql("SELECT pick_task_id FROM pick_tasks WHERE batch_id=%s", response.get_json()["batch_id"])[0][0]
    assert post(client, auth_headers, "confirm", pick_task_id=tid,
                scanned_barcode="0123456789012", quantity_picked=2).status_code == 200
    assert stock(item) == [(0, 0, 0)]


@pytest.mark.skipif(not COMMIT, reason="requires independent commits")
def test_reopen_during_inbound_resend(app, client, auth_headers, monkeypatch):
    from tests.test_inbound_cancel import _build_registry, _insert_token_and_allowlist, _push_so
    from tests.test_cancel_sales_order_service import _insert_so_line

    source = "repeat-" + uuid.uuid4().hex[:8]
    token = uuid.uuid4().hex
    monkeypatch.setitem(app.config, "MAPPING_REGISTRY", None)
    _build_registry(app, source)
    _insert_token_and_allowlist(source, token)

    def send(caller, hour, status):
        return _push_so(caller, token, external_id="REOPEN-1",
                        version=f"2026-05-08T{hour}:00:00Z", status=status)

    canonical = send(client, 10, "OPEN").get_json()["canonical_id"]
    sid = sql("SELECT so_id FROM sales_orders WHERE external_id=%s", canonical)[0][0]
    item = _insert_item()
    _insert_so_line(sid, item)
    sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (%s,3,1,2)", item)
    assert send(client, 12, "CANCELLED").status_code == 201
    url = f"/api/admin/sales-orders/{sid}"
    cancel = client.get(url, headers=auth_headers).get_json()["sales_order"]["cancel_log_id"]
    barrier = Barrier(2)

    def worker(resend):
        with app.test_client() as caller:
            barrier.wait(timeout=5)
            if resend:
                return send(caller, 12, "CANCELLED").status_code
            return caller.post(url + "/reopen", headers=auth_headers, json={"cancel_log_id": cancel}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(worker, [True, False])) == [200, 200]
    assert stock(item) == [(2, 2, 0)]
    assert sql("SELECT status FROM sales_orders WHERE so_id=%s", sid) == [('OPEN',)]
    assert sql("SELECT count(*) FROM integration_events WHERE aggregate_id=%s "
               "AND event_type='salesorderedit.completed'", sid) == [(1,)]


@pytest.mark.skipif(not COMMIT, reason="requires independent commits")
@pytest.mark.parametrize("receive", [True, False])
def test_approval_during_physical_movement(app, client, auth_headers, receive):
    if receive:
        item, bid = 1, 1
        sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (1,1,1,10)")
        path = "/api/receiving/receive"
        payload = {"po_id": 1, "items": [{"item_id": 1, "quantity": 3, "bin_id": 1}]}
    else:
        item, _, _, payload = setup_pick(client, auth_headers, pooled=False)
        bid = 3
        path = "/api/picking/confirm"
    adj = sql("INSERT INTO inventory_adjustments(item_id,bin_id,warehouse_id,quantity_change,"
              "reason_code,status,adjusted_by,external_id) VALUES (%s,%s,1,-2,'CORRECTION',"
              "'PENDING','counter',gen_random_uuid()) RETURNING adjustment_id", item, bid)[0][0]
    barrier = Barrier(2)

    def submit(action):
        with app.test_client() as worker:
            barrier.wait(timeout=5)
            res = worker.post(action[0], json=action[1], headers=auth_headers)
            assert res.status_code == 200, res.get_json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(submit, [(path, payload), ("/api/admin/adjustments/review",
            {"decisions": [{"adjustment_id": adj, "action": "approve"}]})]))
    assert sql("SELECT quantity_on_hand FROM inventory WHERE item_id=%s AND bin_id=%s",
               item, bid) == [(11 if receive else 6,)]
    assert sql("SELECT payload->>'quantity_delta' FROM integration_events WHERE "
               "aggregate_type='inventory_adjustment' AND aggregate_id=%s", adj) == [('-2',)]


@pytest.mark.parametrize("action", ["status", "admin-pick", "partial-fulfill", "allocation"])
def test_active_wave_rejects_competing_changes(client, auth_headers, action):
    item, orders, batch, task = setup_pick(client, auth_headers)
    sid = orders[1]
    lid = sql("SELECT so_line_id FROM sales_order_lines WHERE so_id=%s", sid)[0][0]
    url = f"/api/admin/sales-orders/{sid}"
    before = stock(item), lines(orders)
    if action == "status":
        result = client.put(url, json={"status": "CANCELLED"}, headers=auth_headers)
    elif action == "allocation":
        result = client.patch(f"{url}/lines/{lid}/allocation", json={"delta": -1}, headers=auth_headers)
    else:
        fields = {"quantity": 1, "bin_id": 3} if action == "admin-pick" else {"short_qty": 1}
        result = client.post(f"{url}/{action}", headers=auth_headers,
                             json={"lines": [{"so_line_id": lid, **fields}]})
    assert result.status_code == (422 if action == "admin-pick" else 409)
    assert (stock(item), lines(orders)) == before
    assert post(client, auth_headers, "cancel-batch", batch_id=batch).status_code == 200
    assert stock(item) == [(10, 3, 0)]


def test_admin_cancellation_releases_only_its_own_bin(client, auth_headers):
    item, orders, batch, task = setup_pick(client, auth_headers, pooled=False)
    sql("INSERT INTO inventory(item_id, bin_id, warehouse_id, quantity_on_hand)"
        " VALUES (%s, 4, 1, 20)", item)
    url = "/api/admin/sales-orders"
    response = client.post(url, headers=auth_headers, json={
        "so_number": uuid.uuid4().hex, "warehouse_id": 1,
        "lines": [{"item_id": item, "quantity_ordered": 4}],
    })
    assert response.status_code == 200
    sid = response.get_json()["sales_order"]["so_id"]

    def claims():
        return sql("SELECT bin_id, quantity_allocated, quantity_reopened FROM inventory"
                   " WHERE item_id=%s ORDER BY bin_id", item)

    lid = sql("SELECT so_line_id FROM sales_order_lines WHERE so_id=%s", sid)[0][0]
    assert claims() == [(3, 5, 0), (4, 4, 4)]
    for delta, expected in [(-2, 2), (1, 3)]:
        changed = client.patch(f"{url}/{sid}/lines/{lid}/allocation",
                               headers=auth_headers, json={"delta": delta})
        assert changed.status_code == 200
        assert claims() == [(3, 5, 0), (4, expected, expected)]
    assert client.post(f"{url}/{sid}/cancel", headers=auth_headers, json={}).status_code == 200
    assert claims() == [(3, 5, 0), (4, 0, 0)]
    assert post(client, auth_headers, "confirm", **task).status_code == 200


@pytest.mark.parametrize("source", ["legacy", "legacy-ambiguous", "phone-pick", "phone-cancel", "phone-lot"])
def test_other_batch_keeps_its_bin(client, auth_headers, source):
    from _wms_token_helpers import insert_token, delete_token
    from tests.test_pos_checkout import _card_body, _post

    item = _insert_item()
    sql("INSERT INTO inventory(item_id, bin_id, warehouse_id, quantity_on_hand)"
        " VALUES (%s, 3, 1, 2), (%s, 4, 1, 6)", item, item)
    first = uuid.uuid4().hex
    _create_extra_so(first, "First", [(item, 2)])
    batch = post(client, auth_headers, "create-batch", so_identifiers=[first], warehouse_id=1)
    assert batch.status_code == 200
    task, = sql("SELECT pick_task_id FROM pick_tasks WHERE batch_id=%s AND bin_id=3",
                batch.get_json()["batch_id"])

    def balances():
        return sql("SELECT bin_id, quantity_on_hand, quantity_allocated, quantity_reopened"
                   " FROM inventory WHERE item_id=%s ORDER BY bin_id", item)

    if source.startswith("legacy"):
        name = uuid.uuid4().hex
        sid = _create_extra_so(name, "Legacy", [(item, 2)])
        sql("UPDATE sales_order_lines SET quantity_allocated=2 WHERE so_id=%s", sid)
        sql("UPDATE inventory SET quantity_allocated=2 WHERE item_id=%s AND bin_id=4", item)
        if source == "legacy-ambiguous":
            sql("UPDATE inventory SET quantity_allocated=3 WHERE item_id=%s AND bin_id=4", item)
            before = balances()
            _, headers = _web_user_with_pages(client, [], uuid.uuid4().hex[:10])
            response = post(client, headers, "create-batch", so_identifiers=[name], warehouse_id=1)
            assert response.status_code == 400
            assert "legacy" in response.get_json()["error"]
            response = client.post(f"/api/admin/sales-orders/{sid}/cancel", headers=auth_headers, json={})
            assert response.status_code == 400
            assert balances() == before
            assert lines([sid]) == [(0, 2)]
            assert sql("SELECT status FROM sales_orders WHERE so_id=%s", sid) == [("OPEN",)]
            return
    else:
        if source == "phone-lot":
            sql("UPDATE inventory SET lot_number='L1' WHERE item_id=%s AND bin_id=4", item)
        token = uuid.uuid4().hex
        tid = insert_token(plaintext=token, warehouse_ids=[1], endpoints=["pos.dispatch"])
        try:
            sku, code = sql("SELECT sku,bin_code FROM items CROSS JOIN bins"
                            " WHERE item_id=%s AND bin_id=4", item)[0]
            body = _card_body(qty=2, sku=sku, bin_id=code)
            body["is_phone_order"] = True
            result = _post(client, token, body)
            if source == "phone-lot":
                assert result.status_code == 422
                assert balances() == [(3, 2, 2, 0), (4, 6, 0, 0)]
                return
            assert result.status_code == 200, result.get_json()
            name = result.get_json()["so_number"]
            assert _post(client, token, body).get_json()["so_number"] == name
        finally:
            delete_token(tid)
        sid = sql("SELECT so_id FROM sales_orders WHERE so_number=%s", name)[0][0]
        assert balances() == [(3, 2, 2, 0), (4, 6, 2, 2)]

    if source == "phone-cancel":
        response = client.post(f"/api/admin/sales-orders/{sid}/cancel", headers=auth_headers, json={})
        assert response.status_code == 200
    else:
        _, headers = _web_user_with_pages(client, [], uuid.uuid4().hex[:10])
        second = post(client, headers, "create-batch", so_identifiers=[name], warehouse_id=1)
        assert second.status_code == 200, second.get_json()
        second_task, = sql("SELECT pick_task_id FROM pick_tasks WHERE batch_id=%s AND bin_id=4",
                           second.get_json()["batch_id"])
        assert post(client, headers, "confirm", pick_task_id=second_task[0],
                    scanned_barcode="0123456789012", quantity_picked=2).status_code == 200
    assert post(client, auth_headers, "confirm", pick_task_id=task[0],
                scanned_barcode="0123456789012", quantity_picked=2).status_code == 200
    assert balances() == [(3, 0, 0, 0), (4, 6 if source == "phone-cancel" else 4, 0, 0)]


def test_partially_picked_order_cancels_to_physical_review(client, auth_headers):
    item = _insert_item()
    sql("INSERT INTO inventory(item_id, bin_id, warehouse_id, quantity_on_hand)"
        " VALUES (%s, 3, 1, 5)", item)
    sid = _create_extra_so(uuid.uuid4().hex, "Partial", [(item, 3)])
    lid = sql("SELECT so_line_id FROM sales_order_lines WHERE so_id=%s", sid)[0][0]
    url = f"/api/admin/sales-orders/{sid}"
    response = client.post(url + "/admin-pick", headers=auth_headers, json={
        "lines": [{"so_line_id": lid, "bin_id": 3, "quantity": 1}],
    })
    assert response.status_code == 200
    assert client.post(url + "/cancel", headers=auth_headers, json={}).status_code == 200
    assert stock(item) == [(4, 0, 0)]
    assert sql("SELECT quantity_unconfirmed,quantity_allocated FROM sales_order_lines"
               " WHERE so_line_id=%s", lid) == [(1, 0)]


def _variance(client, headers, item, observed):
    cid = count(client, headers, item, observed)
    return sql("SELECT adjustment_id FROM inventory_adjustments WHERE cycle_count_id=%s", cid)[0][0]


def _approve(client, headers, *ids):
    response = client.post("/api/admin/adjustments/review", headers=headers, json={
        "decisions": [{"adjustment_id": aid, "action": "approve"} for aid in ids]})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


@pytest.mark.skipif(not COMMIT, reason="requires independent commits")
@pytest.mark.parametrize("observed", [8, 12])
def test_overlapping_reviews_apply_only_latest_snapshot(app, client, auth_headers, observed):
    item = _insert_item()
    sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (%s,3,1,10)", item)
    old = _variance(client, auth_headers, item, 7)
    new = _variance(client, auth_headers, item, observed)
    barrier = Barrier(2)

    def review(ids):
        with app.test_client() as worker:
            barrier.wait(timeout=5)
            return _approve(worker, auth_headers, *ids)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(review, [(old, new), (new, old)]))
    assert sum(r["approved"] for r in results) == 1
    assert all([h["adjustment_id"] for h in r["held_for_recount"]] == [old] for r in results)
    assert stock(item) == [(observed, 0, 0)]
    assert sql("SELECT aggregate_id, event_type, payload->>'quantity_delta' FROM integration_events"
               " WHERE aggregate_type='inventory_adjustment' AND aggregate_id=ANY(%s) ORDER BY event_type",
               [old, new]) == [(new, kind, str(observed - 10)) for kind in
                               ("cycle_count.adjusted", "inventoryadjusted.completed")]


def test_matching_recount_supersedes_only_explicitly_scanned_item(client, auth_headers):
    first, second = _insert_item(), _insert_item()
    for item in [first, second]:
        sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (%s,3,1,10)", item)
    old = _variance(client, auth_headers, first, 8)
    other = _variance(client, auth_headers, second, 9)
    count(client, auth_headers, first, 10)
    result = _approve(client, auth_headers, old, other)
    assert result["approved"] == 1
    assert [h["adjustment_id"] for h in result["held_for_recount"]] == [old]
    assert stock(first) == [(10, 0, 0)]
    assert stock(second) == [(9, 0, 0)]


def test_stale_count_hold_does_not_abort_review(client, auth_headers):
    held, other = _insert_item(), _insert_item()
    for item in (held, other):
        sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (%s,3,1,10)", item)
    sql("UPDATE inventory SET quantity_count_hold=2,quantity_allocated=2 WHERE item_id=%s", held)
    stale = _variance(client, auth_headers, held, 8)
    good = _variance(client, auth_headers, other, 9)
    sql("UPDATE inventory SET quantity_on_hand=13,updated_at=clock_timestamp() WHERE item_id=%s", held)
    result = _approve(client, auth_headers, good, stale)
    assert result["approved"] == 1
    assert [h["adjustment_id"] for h in result["held_for_recount"]] == [stale]
    assert stock(held) == [(13, 0, 2)]
    assert stock(other) == [(9, 0, 0)]


@pytest.mark.skipif(not COMMIT, reason="requires independent receipt and count commits")
def test_count_delta_preserves_later_receipt(client, auth_headers):
    sql("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand) VALUES (1,1,1,10)")
    created = client.post("/api/inventory/cycle-count/create", headers=auth_headers,
                          json={"warehouse_id": 1, "bin_ids": [1]})
    cid = created.get_json()["counts"][0]["count_id"]
    line = sql("SELECT count_line_id FROM cycle_count_lines WHERE count_id=%s AND item_id=1", cid)[0][0]
    result = client.post("/api/inventory/cycle-count/submit", headers=auth_headers, json={
        "count_id": cid, "lines": [{"count_line_id": line, "counted_quantity": 8}]})
    aid = result.get_json()["summary"]["adjustments"][0]["adjustment_id"]
    received = client.post("/api/receiving/receive", headers=auth_headers, json={
        "po_id": 1, "items": [{"item_id": 1, "quantity": 3, "bin_id": 1}]})
    assert received.status_code == 200
    assert _approve(client, auth_headers, aid)["approved"] == 1
    assert sql("SELECT quantity_on_hand FROM inventory WHERE item_id=1 AND bin_id=1") == [(11,)]


def test_two_unexpected_observations_create_one_balance(client, auth_headers):
    item = _insert_item()
    ids = []
    for _ in range(2):
        created = client.post("/api/inventory/cycle-count/create", headers=auth_headers,
                              json={"warehouse_id": 1, "bin_ids": [3]})
        cid = created.get_json()["counts"][0]["count_id"]
        result = client.post("/api/inventory/cycle-count/submit", headers=auth_headers, json={
            "count_id": cid, "lines": [{"unexpected": True, "item_id": item, "counted_quantity": 3}]})
        ids.append(result.get_json()["summary"]["adjustments"][0]["adjustment_id"])
    review = _approve(client, auth_headers, *ids)
    assert review["approved"] == 1
    assert review["held_for_recount"][0]["adjustment_id"] == ids[0]
    assert stock(item) == [(3, 0, 0)]
