"""Returns must never enter an outbound pick.

A return SO (the <orig>-RMA) is OPEN while its goods are on the way back, the
same status a pickable sale has. Every handheld path that takes an order into
a pick has to refuse it by order_type, and refusing must change nothing.
"""

import uuid

import pytest
from sqlalchemy import text as sa_text

from constants import (
    ORDER_TYPE_BACKORDER,
    ORDER_TYPE_EXCHANGE,
    ORDER_TYPE_REPLACEMENT,
    ORDER_TYPE_SALE,
)
from services.sales_order_service import create_rma

ITEM = 1  # seeded, stocked in a pickable bin
SALE = "SO-2026-001"
SALE_ID = 1


@pytest.fixture()
def db(_db_transaction):
    return _db_transaction


def _rma(db):
    """A real RMA off the seeded sale, for an item that is in stock, so
    nothing but its type can keep it out of a pick."""
    line_id = db.execute(
        sa_text("SELECT so_line_id FROM sales_order_lines WHERE so_id = :s AND item_id = :i"),
        {"s": SALE_ID, "i": ITEM},
    ).scalar()
    return create_rma(
        db,
        original_so_id=SALE_ID,
        lines=[{"item_id": ITEM, "quantity": 1, "original_so_line_id": line_id}],
        created_by="admin",
    )


def _order(db, order_type):
    number = f"GATE-{uuid.uuid4().hex[:8]}"
    so_id = db.execute(
        sa_text(
            "INSERT INTO sales_orders (so_number, so_barcode, status, warehouse_id, "
            "                          order_type, created_by, external_id) "
            "VALUES (:n, :n, 'OPEN', 1, :t, 'admin', gen_random_uuid()) RETURNING so_id"
        ),
        {"n": number, "t": order_type},
    ).scalar()
    db.execute(
        sa_text(
            "INSERT INTO sales_order_lines (so_id, item_id, quantity_ordered, line_number) "
            "VALUES (:s, :i, 1, 1)"
        ),
        {"s": so_id, "i": ITEM},
    )
    return {"so_id": so_id, "so_number": number}


def _set_type(db, so_id, order_type):
    """Stand in for a batch opened before the gate existed: the pick was
    built while nothing checked the type."""
    db.execute(
        sa_text("UPDATE sales_orders SET order_type = :t WHERE so_id = :s"),
        {"t": order_type, "s": so_id},
    )


def _state(db):
    """Everything a pick writes to."""
    def rows(sql):
        return [tuple(r) for r in db.execute(sa_text(sql)).fetchall()]
    return {
        "batches": rows("SELECT batch_id, status FROM pick_batches ORDER BY 1"),
        "tasks": rows(
            "SELECT pick_task_id, status, quantity_picked FROM pick_tasks ORDER BY 1"
        ),
        "shares": rows("SELECT id, quantity_picked FROM wave_pick_breakdown ORDER BY 1"),
        "inventory": rows(
            "SELECT inventory_id, quantity_on_hand, quantity_allocated FROM inventory ORDER BY 1"
        ),
        "lines": rows(
            "SELECT so_line_id, quantity_allocated, quantity_picked "
            "  FROM sales_order_lines ORDER BY 1"
        ),
        "orders": rows("SELECT so_id, status FROM sales_orders ORDER BY 1"),
    }


def _post(client, headers, path, **body):
    return client.post(f"/api/picking/{path}", json=body, headers=headers)


def _validate(client, headers, barcode):
    return _post(client, headers, "wave-validate", barcode=barcode, warehouse_id=1)


def _batch(client, headers, *numbers):
    return _post(client, headers, "create-batch", so_identifiers=list(numbers), warehouse_id=1)


def _wave(client, headers, *so_ids, **extra):
    return _post(client, headers, "wave-create", so_ids=list(so_ids), warehouse_id=1, **extra)


def _batch_tasks(db, batch_id):
    return db.execute(
        sa_text(
            "SELECT pt.pick_task_id, pt.quantity_to_pick, i.upc "
            "  FROM pick_tasks pt JOIN items i ON i.item_id = pt.item_id "
            " WHERE pt.batch_id = :b ORDER BY pt.pick_task_id"
        ),
        {"b": batch_id},
    ).fetchall()


def _confirm(client, headers, task):
    return _post(
        client, headers, "confirm", pick_task_id=task.pick_task_id,
        scanned_barcode=task.upc, quantity_picked=task.quantity_to_pick,
    )


def _assert_refused(resp, so_number):
    assert resp.status_code == 400, resp.get_json()
    error = resp.get_json()["error"]
    assert so_number in error
    assert "is a return and cannot be picked" in error


class TestReturnsCannotEnterAPick:
    def test_rma_barcode_scan_is_refused(self, client, auth_headers, db):
        rma = _rma(db)
        resp = _validate(client, auth_headers, rma["so_number"])
        _assert_refused(resp, rma["so_number"])
        assert resp.get_json()["valid"] is False

    def test_rma_barcode_differing_from_its_number_is_refused(self, client, auth_headers, db):
        rma = _rma(db)
        db.execute(
            sa_text("UPDATE sales_orders SET so_barcode = 'RMA-LABEL-1' WHERE so_id = :s"),
            {"s": rma["so_id"]},
        )
        _assert_refused(_validate(client, auth_headers, "RMA-LABEL-1"), rma["so_number"])
        _assert_refused(_batch(client, auth_headers, "RMA-LABEL-1"), rma["so_number"])

    def test_received_rma_names_the_type_not_the_status(self, client, auth_headers, db):
        """"must be OPEN" would send the picker looking for a way to open it."""
        rma = _rma(db)
        db.execute(
            sa_text("UPDATE sales_orders SET status = 'RECEIVED' WHERE so_id = :s"),
            {"s": rma["so_id"]},
        )
        _assert_refused(_validate(client, auth_headers, rma["so_number"]), rma["so_number"])

    @pytest.mark.parametrize("with_sale", [False, True])
    def test_batch_is_refused_whole(self, client, auth_headers, db, with_sale):
        rma = _rma(db)
        before = _state(db)
        numbers = [SALE, rma["so_number"]] if with_sale else [rma["so_number"]]
        _assert_refused(_batch(client, auth_headers, *numbers), rma["so_number"])
        assert _state(db) == before

    @pytest.mark.parametrize("with_sale", [False, True])
    def test_wave_is_refused_whole(self, client, auth_headers, db, with_sale):
        """so_ids come from the client, so a handheld that skipped (or cached
        a result from before) the barcode check still cannot build the wave."""
        rma = _rma(db)
        before = _state(db)
        so_ids = [SALE_ID, rma["so_id"]] if with_sale else [rma["so_id"]]
        _assert_refused(_wave(client, auth_headers, *so_ids), rma["so_number"])
        assert _state(db) == before

    @pytest.mark.parametrize("path", ["batch", "wave"])
    def test_refusal_keeps_the_pickers_open_batch(self, client, auth_headers, db, path):
        """Starting a pick cancels the picker's previous one. A refused start
        must not."""
        rma = _rma(db)
        assert _batch(client, auth_headers, SALE).status_code == 200
        before = _state(db)
        resp = (
            _batch(client, auth_headers, rma["so_number"]) if path == "batch"
            else _wave(client, auth_headers, rma["so_id"])
        )
        _assert_refused(resp, rma["so_number"])
        assert _state(db) == before

    def test_excluding_the_return_lets_the_sale_through(self, client, auth_headers, db):
        rma = _rma(db)
        resp = _wave(
            client, auth_headers, SALE_ID, rma["so_id"], exclude_so_ids=[rma["so_id"]],
        )
        assert resp.status_code == 200
        assert [o["so_id"] for o in resp.get_json()["orders"]] == [SALE_ID]


class TestBatchOpenedBeforeTheGate:
    """A return already inside an open batch cannot be picked or completed,
    and cancelling the batch is a clean way out."""

    def _open(self, client, headers, db, path):
        order = _order(db, ORDER_TYPE_SALE)
        # The sale is first, so on a pooled wave task it is the task's own
        # order and the return is only a breakdown share.
        resp = (
            _batch(client, headers, SALE, order["so_number"]) if path == "batch"
            else _wave(client, headers, SALE_ID, order["so_id"])
        )
        assert resp.status_code == 200, resp.get_json()
        batch_id = resp.get_json()["batch_id"]
        task_id = db.execute(
            sa_text(
                "SELECT pt.pick_task_id FROM pick_tasks pt "
                "  LEFT JOIN wave_pick_breakdown wb ON wb.pick_task_id = pt.pick_task_id "
                " WHERE pt.batch_id = :b AND COALESCE(wb.so_id, pt.so_id) = :s"
            ),
            {"b": batch_id, "s": order["so_id"]},
        ).scalar()
        task = next(t for t in _batch_tasks(db, batch_id) if t.pick_task_id == task_id)
        return order, batch_id, task

    @pytest.mark.parametrize("path", ["batch", "wave"])
    def test_confirm_and_short_are_refused(self, client, auth_headers, db, path):
        order, _, task = self._open(client, auth_headers, db, path)
        _set_type(db, order["so_id"], "return")
        before = _state(db)
        _assert_refused(_confirm(client, auth_headers, task), order["so_number"])
        _assert_refused(
            _post(client, auth_headers, "short",
                  pick_task_id=task.pick_task_id, quantity_available=0),
            order["so_number"],
        )
        assert _state(db) == before

    @pytest.mark.parametrize("path", ["batch", "wave"])
    def test_complete_is_refused_and_cancel_restores(self, client, auth_headers, db, path):
        stock = _state(db)["inventory"]
        order, batch_id, _ = self._open(client, auth_headers, db, path)
        for task in _batch_tasks(db, batch_id):
            assert _confirm(client, auth_headers, task).status_code == 200
        _set_type(db, order["so_id"], "return")
        before = _state(db)
        _assert_refused(
            _post(client, auth_headers, "complete-batch", batch_id=batch_id),
            order["so_number"],
        )
        assert _state(db) == before

        assert _post(
            client, auth_headers, "cancel-batch", batch_id=batch_id,
        ).status_code == 200
        after = _state(db)
        assert after["inventory"] == stock
        assert dict(after["orders"])[order["so_id"]] == "OPEN"
        # The sale it shared the batch with can be picked straight away.
        assert _batch(client, auth_headers, SALE).status_code == 200


class TestValidOutboundStillFlows:
    @pytest.mark.parametrize("path", ["batch", "wave"])
    @pytest.mark.parametrize("order_type", [
        ORDER_TYPE_SALE, ORDER_TYPE_BACKORDER, ORDER_TYPE_REPLACEMENT, ORDER_TYPE_EXCHANGE,
    ])
    def test_scan_pick_and_complete(self, client, auth_headers, db, path, order_type):
        order = _order(db, order_type)
        scan = _validate(client, auth_headers, order["so_number"])
        assert scan.status_code == 200
        assert scan.get_json()["so_id"] == order["so_id"]

        resp = (
            _batch(client, auth_headers, order["so_number"]) if path == "batch"
            else _wave(client, auth_headers, order["so_id"])
        )
        assert resp.status_code == 200, resp.get_json()
        batch_id = resp.get_json()["batch_id"]
        for task in _batch_tasks(db, batch_id):
            assert _confirm(client, auth_headers, task).status_code == 200
        assert _post(
            client, auth_headers, "complete-batch", batch_id=batch_id,
        ).status_code == 200
        assert dict(_state(db)["orders"])[order["so_id"]] == "PICKED"


def test_a_return_refused_for_picking_is_still_received(client, auth_headers, db):
    rma = _rma(db)
    _assert_refused(_validate(client, auth_headers, rma["so_number"]), rma["so_number"])
    bin_id = db.execute(
        sa_text("SELECT bin_id FROM bins WHERE warehouse_id = 1 ORDER BY bin_id LIMIT 1")
    ).scalar()
    resp = client.post(
        f"/api/admin/sales-orders/{rma['so_id']}/receive-return",
        json={"item_id": ITEM, "quantity": 1, "warehouse_id": 1, "bin_id": bin_id},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.get_json()
    assert dict(_state(db)["orders"])[rma["so_id"]] == "RECEIVED"
