"""A pick never takes more units than its bin holds.

A bin can empty between allocation and confirmation, for example when a
putaway moves the units. The confirm used to floor the bin at zero and
credit the order anyway, which left the moved units as phantom stock.
"""

import threading
import uuid

import psycopg2
import pytest
from sqlalchemy.orm import sessionmaker

import models.database as database
import services.picking_service as picking_service
from db_test_context import get_raw_connection

ITEM_ID = 1
SKU = "TST-001"
UPC = "100000000001"
QTY = 4


def _execute(sql, params=()):
    cur = get_raw_connection().cursor()
    cur.execute(sql, params)
    rows = cur.fetchall() if cur.description else None
    cur.close()
    return rows


def _order(so_number, quantity):
    so_id = _execute(
        "INSERT INTO sales_orders (so_number, so_barcode, customer_name, status, warehouse_id, external_id) "
        "VALUES (%s, %s, 'Cust', 'OPEN', 1, gen_random_uuid()) RETURNING so_id",
        (so_number, so_number),
    )[0][0]
    _execute(
        "INSERT INTO sales_order_lines (so_id, item_id, quantity_ordered, line_number, status) "
        "VALUES (%s, %s, %s, 1, 'PENDING')",
        (so_id, ITEM_ID, quantity),
    )
    return so_id


def _task_of(batch_id):
    task_id, bin_id, quantity = _execute(
        "SELECT pick_task_id, bin_id, quantity_to_pick FROM pick_tasks WHERE batch_id = %s",
        (batch_id,),
    )[0]
    assert quantity == QTY
    return {"id": task_id, "bin_id": bin_id, "batch_id": batch_id}


@pytest.fixture(params=["standard", "pooled"])
def task(request, client, auth_headers):
    """One pending pick of QTY units: for a single order, or pooled over two."""
    if request.param == "standard":
        _order("SO-BIN-1", QTY)
        resp = client.post(
            "/api/picking/create-batch",
            json={"so_identifiers": ["SO-BIN-1"], "warehouse_id": 1},
            headers=auth_headers,
        )
    else:
        so_ids = [_order("SO-BIN-1", 1), _order("SO-BIN-2", QTY - 1)]
        resp = client.post(
            "/api/picking/wave-create",
            json={"so_ids": so_ids, "warehouse_id": 1},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.get_json()
    return {**_task_of(resp.get_json()["batch_id"]), "kind": request.param}


def _set_bin(task, on_hand, allocated=QTY):
    _execute(
        "UPDATE inventory SET quantity_on_hand = %s, quantity_allocated = %s "
        "WHERE item_id = %s AND bin_id = %s",
        (on_hand, allocated, ITEM_ID, task["bin_id"]),
    )


def _bin(task):
    return _execute(
        "SELECT quantity_on_hand, quantity_allocated FROM inventory "
        "WHERE item_id = %s AND bin_id = %s ORDER BY inventory_id",
        (ITEM_ID, task["bin_id"]),
    )


def _picked(task):
    return _execute(
        "SELECT COALESCE(SUM(sol.quantity_picked), 0) FROM sales_order_lines sol "
        "JOIN pick_batch_orders pbo ON pbo.so_id = sol.so_id WHERE pbo.batch_id = %s",
        (task["batch_id"],),
    )[0][0]


def _everything(task):
    """All rows a pick can write, plus the audit, adjustment and event counts."""
    return (
        _execute("SELECT * FROM pick_tasks WHERE pick_task_id = %s", (task["id"],)),
        _execute(
            "SELECT * FROM wave_pick_breakdown WHERE pick_task_id = %s ORDER BY id", (task["id"],)
        ),
        _execute(
            "SELECT sol.* FROM sales_order_lines sol JOIN pick_batch_orders pbo "
            "ON pbo.so_id = sol.so_id WHERE pbo.batch_id = %s ORDER BY sol.so_line_id",
            (task["batch_id"],),
        ),
        _execute("SELECT * FROM inventory WHERE item_id = %s ORDER BY inventory_id", (ITEM_ID,)),
        _execute(
            "SELECT (SELECT COUNT(*) FROM audit_log), (SELECT COUNT(*) FROM integration_events), "
            "       (SELECT COUNT(*) FROM inventory_adjustments)"
        ),
    )


def _post(client, headers, task, action, quantity):
    body = {"pick_task_id": task["id"]}
    if action == "confirm":
        body.update(scanned_barcode=UPC, quantity_picked=quantity)
    else:
        body.update(quantity_available=quantity)
    return client.post(f"/api/picking/{action}", json=body, headers=headers)


@pytest.mark.parametrize(
    "action, on_hand, quantity",
    [("confirm", 0, QTY), ("confirm", QTY - 1, QTY), ("short", 0, 1), ("short", 1, 2)],
)
def test_pick_above_bin_on_hand_is_refused_and_writes_nothing(
    client, auth_headers, task, action, on_hand, quantity
):
    _set_bin(task, on_hand)
    before = _everything(task)

    # A retry of the refused request is refused the same way.
    for _ in range(2):
        resp = _post(client, auth_headers, task, action, quantity)

        assert resp.status_code == 409
        data = resp.get_json()
        assert data["error_type"] == "insufficient_bin_stock"
        assert data["sku"] == SKU
        assert data["quantity_on_hand"] == on_hand
        assert data["quantity_requested"] == quantity
        assert data["bin_code"] in data["error"]
        assert f"shows {on_hand} of {SKU}" in data["error"]
        assert _everything(task) == before


def test_pick_is_refused_when_the_bin_has_no_inventory_row(client, auth_headers, task):
    _execute(
        "DELETE FROM inventory WHERE item_id = %s AND bin_id = %s", (ITEM_ID, task["bin_id"])
    )
    before = _everything(task)

    for action, quantity in (("confirm", QTY), ("short", 1)):
        resp = _post(client, auth_headers, task, action, quantity)
        assert resp.status_code == 409
        assert resp.get_json()["quantity_on_hand"] == 0
        assert _everything(task) == before


def test_refused_confirm_can_be_shorted_to_what_the_bin_holds(client, auth_headers, task):
    _set_bin(task, 1)
    assert _post(client, auth_headers, task, "confirm", QTY).status_code == 409

    assert _post(client, auth_headers, task, "short", 1).status_code == 200

    assert _bin(task) == [(0, 0)]
    assert _picked(task) == 1


def test_short_to_zero_on_an_empty_bin_releases_the_reservation(client, auth_headers, task):
    _set_bin(task, 0)

    assert _post(client, auth_headers, task, "short", 0).status_code == 200

    assert _bin(task) == [(0, 0)]
    assert _picked(task) == 0


@pytest.mark.parametrize("action, quantity", [("confirm", QTY), ("short", 2)])
def test_pick_of_exactly_the_bin_applies_once(client, auth_headers, task, action, quantity):
    _set_bin(task, quantity)

    first = _post(client, auth_headers, task, action, quantity)
    after_first = _everything(task)
    # The bin is empty now, so a repeat must be answered from the finished
    # task and never reach the stock check.
    second = _post(client, auth_headers, task, action, quantity)

    assert first.status_code == 200
    assert second.status_code == 400
    assert "already" in second.get_json()["error"].lower()
    assert _everything(task) == after_first
    assert _bin(task) == [(0, 0)]
    assert _picked(task) == quantity


def test_pick_leaves_other_orders_reservations(client, auth_headers, task):
    _set_bin(task, QTY + 3, allocated=QTY + 3)

    assert _post(client, auth_headers, task, "confirm", QTY).status_code == 200

    assert _bin(task) == [(3, 3)]


def test_partial_confirm_credits_only_what_left_the_bin(client, auth_headers, task):
    """A pooled task has no way to say which order a partial confirm was for,
    and it used to credit every order in full: the same phantom units."""
    _set_bin(task, 2)
    before = _everything(task)

    resp = _post(client, auth_headers, task, "confirm", 2)

    if task["kind"] == "pooled":
        assert resp.status_code == 400
        assert "short" in resp.get_json()["error"].lower()
        assert _everything(task) == before
    else:
        assert resp.status_code == 200
        assert _bin(task) == [(0, 0)]
        assert _picked(task) == 2


def _add_lot(task, on_hand, allocated):
    _execute(
        "INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand, "
        "quantity_allocated, lot_number) VALUES (%s, %s, 1, %s, %s, 'LOT-B')",
        (ITEM_ID, task["bin_id"], on_hand, allocated),
    )


def test_pick_spans_the_lots_in_a_bin_without_deducting_twice(client, auth_headers, task):
    _set_bin(task, 3, allocated=3)
    _add_lot(task, 5, 1)

    assert _post(client, auth_headers, task, "confirm", QTY).status_code == 200

    assert _bin(task) == [(0, 0), (4, 0)]


def test_pick_takes_the_reserved_lot_first(client, auth_headers, task):
    _set_bin(task, 5, allocated=0)
    _add_lot(task, 5, QTY)

    assert _post(client, auth_headers, task, "confirm", QTY).status_code == 200

    assert _bin(task) == [(5, 0), (1, 0)]


@pytest.fixture()
def two_tasks_one_bin():
    """Committed rows: two pending picks of 2 on a bin that holds 3."""
    tag = uuid.uuid4().hex[:8]
    upc = str(uuid.uuid4().int)[:12]
    conn = psycopg2.connect(database.DATABASE_URL)
    conn.autocommit = True
    cur = conn.cursor()

    def insert(sql, params):
        cur.execute(sql, params)
        return cur.fetchone()[0]

    item_id = insert(
        "INSERT INTO items (sku, item_name, upc, external_id) "
        "VALUES (%s, 'Widget', %s, gen_random_uuid()) RETURNING item_id",
        (f"LAST-{tag}", upc),
    )
    cur.execute(
        "INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand, quantity_allocated) "
        "VALUES (%s, 3, 1, 3, 4)",
        (item_id,),
    )
    batch_id = insert(
        "INSERT INTO pick_batches (batch_number, warehouse_id, assigned_to, status) "
        "VALUES (%s, 1, 'admin', 'IN_PROGRESS') RETURNING batch_id",
        (f"BATCH-LAST-{tag}",),
    )
    so_ids, task_ids = [], []
    for n in (1, 2):
        so_ids.append(insert(
            "INSERT INTO sales_orders (so_number, customer_name, status, warehouse_id, external_id) "
            "VALUES (%s, 'Cust', 'OPEN', 1, gen_random_uuid()) RETURNING so_id",
            (f"SO-LAST-{tag}-{n}",),
        ))
        line_id = insert(
            "INSERT INTO sales_order_lines "
            "(so_id, item_id, quantity_ordered, quantity_allocated, line_number, status) "
            "VALUES (%s, %s, 2, 2, 1, 'OPEN') RETURNING so_line_id",
            (so_ids[-1], item_id),
        )
        task_ids.append(insert(
            "INSERT INTO pick_tasks "
            "(batch_id, so_id, so_line_id, item_id, bin_id, quantity_to_pick, pick_sequence, status) "
            "VALUES (%s, %s, %s, %s, 3, 2, 1, 'PENDING') RETURNING pick_task_id",
            (batch_id, so_ids[-1], line_id, item_id),
        ))

    def state():
        cur.execute(
            "SELECT quantity_on_hand, quantity_allocated FROM inventory WHERE item_id = %s", (item_id,)
        )
        stock = cur.fetchone()
        cur.execute(
            "SELECT quantity_picked FROM sales_order_lines WHERE item_id = %s ORDER BY quantity_picked",
            (item_id,),
        )
        return stock, [r[0] for r in cur.fetchall()]

    yield {"ids": task_ids, "upc": upc, "state": state}

    cur.execute("DELETE FROM pick_tasks WHERE batch_id = %s", (batch_id,))
    cur.execute("DELETE FROM pick_batches WHERE batch_id = %s", (batch_id,))
    cur.execute("DELETE FROM inventory WHERE item_id = %s", (item_id,))
    cur.execute("DELETE FROM sales_order_lines WHERE item_id = %s", (item_id,))
    cur.execute("DELETE FROM sales_orders WHERE so_id = ANY(%s)", (so_ids,))
    cur.execute("DELETE FROM items WHERE item_id = %s", (item_id,))
    conn.close()


def test_two_picks_racing_for_the_last_units_cannot_both_win(monkeypatch, two_tasks_one_bin):
    # audit_log refuses deletes, so a committed audit row would outlive the
    # test. The first pick through waits here, with its stock write still
    # uncommitted, until the other pick has started.
    other_started = threading.Event()
    monkeypatch.setattr(
        picking_service, "write_audit_log", lambda *a, **k: other_started.wait(timeout=5)
    )
    session_factory = sessionmaker(bind=database.engine)
    barrier = threading.Barrier(2)
    outcomes = []

    def worker(task_id):
        session = session_factory()
        try:
            barrier.wait(timeout=5)
            picking_service.confirm_pick(session, task_id, two_tasks_one_bin["upc"], 2, "admin")
            outcomes.append("picked")
        except picking_service.InsufficientBinStockError as exc:
            session.rollback()
            outcomes.append(exc.quantity_on_hand)
        finally:
            session.close()

    threads = [threading.Thread(target=worker, args=(t,)) for t in two_tasks_one_bin["ids"]]
    for t in threads:
        t.start()
    other_started.wait(timeout=0.5)
    other_started.set()
    for t in threads:
        t.join(timeout=20)

    assert sorted(outcomes, key=str) == [1, "picked"]
    assert two_tasks_one_bin["state"]() == ((1, 2), [0, 2])
