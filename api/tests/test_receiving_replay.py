"""Receive replay, line choice, reversal and over-receipt invariants.

Races and the lost response need real commits. They run with PICK_COMMIT_TESTS=1
on an isolated test DB; every other test runs in both modes.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import socket
from threading import Barrier, Thread
import time
import uuid

import pytest
from werkzeug.serving import make_server

import routes.receiving as receiving
from tests.test_cancel_sales_order_service import _insert_item
from tests.test_cancellation_scope import operator, other  # noqa: F401
from tests.test_pick_conservation import COMMIT, sql, transactions  # noqa: F401

STAGING, SHELF = 1, 3
committed = pytest.mark.skipif(not COMMIT, reason="needs real commits")


def make_po(*quantities, item=None, warehouse=1):
    item = item or _insert_item()
    po = sql("INSERT INTO purchase_orders (po_number, warehouse_id, status, external_id)"
             " VALUES (%s, %s, 'OPEN', gen_random_uuid()) RETURNING po_id",
             uuid.uuid4().hex, warehouse)[0][0]
    return item, po, [
        sql("INSERT INTO purchase_order_lines (po_id, item_id, quantity_ordered, line_number)"
            " VALUES (%s, %s, %s, %s) RETURNING po_line_id", po, item, quantity, number)[0][0]
        for number, quantity in enumerate(quantities, 1)]


def body(po, item, quantity=2, key=None, **entry):
    return {"po_id": po, "idempotency_key": key or str(uuid.uuid4()),
            "items": [{"item_id": item, "quantity": quantity, "bin_id": STAGING, **entry}]}


def receive(client, headers, data):
    return client.post("/api/receiving/receive", json=data, headers=headers)


def cancel(client, headers, po, receipts):
    return client.post("/api/receiving/cancel", headers=headers,
                       json={"po_id": po, "receipt_ids": receipts})


def unreceive(client, headers, receipt):
    return client.post(f"/api/admin/receipts/{receipt}/unreceive", json={}, headers=headers)


def on_hand(item):
    return sql("SELECT COALESCE(SUM(quantity_on_hand), 0)::int FROM inventory WHERE item_id=%s", item)[0][0]


def received(po):
    return [row[0] for row in sql(
        "SELECT quantity_received FROM purchase_order_lines WHERE po_id=%s ORDER BY line_number", po)]


def receipts(po):
    return [row[0] for row in sql(
        "SELECT receipt_id FROM item_receipts WHERE po_id=%s ORDER BY receipt_id", po)]


def events(ids, kind="receipt.completed"):
    return sql("SELECT COUNT(*) FROM integration_events WHERE event_type=%s"
               " AND aggregate_id=ANY(%s)", kind, ids)[0][0]


def audits(po, action="RECEIVE"):
    return sql("SELECT COUNT(*) FROM audit_log WHERE action_type=%s"
               " AND entity_type='PO' AND entity_id=%s", action, po)[0][0]


def race(app, *calls):
    """Run each call(client) at the same moment on its own client and session."""
    barrier = Barrier(len(calls))

    def run(call):
        with app.test_client() as client:
            barrier.wait()
            return call(client)
    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def lose_response_then_retry(app, headers, data):
    """Send over a real socket, hang up once the commit is visible, then retry
    from two clients at once. Returns the committed receipts and the retries."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        payload = json.dumps(data).encode()
        with socket.create_connection(("127.0.0.1", server.server_port)) as scanner:
            scanner.sendall(
                b"POST /api/receiving/receive HTTP/1.1\r\nHost: test\r\nConnection: close\r\n"
                b"Content-Type: application/json\r\nAuthorization: "
                + headers["Authorization"].encode()
                + b"\r\nContent-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload)
            deadline = time.monotonic() + 10
            while not receipts(data["po_id"]) and time.monotonic() < deadline:
                time.sleep(0.02)
        original = receipts(data["po_id"])
    finally:
        server.shutdown()
        server.server_close()
    return original, race(app, *[lambda c: receive(c, headers, data)] * 2)


@committed
def test_lost_response_then_two_clients_retry(app, auth_headers):
    item, po, _ = make_po(10)
    original, retries = lose_response_then_retry(app, auth_headers, body(po, item))
    assert len(original) == 1
    assert received(po) == [2] and on_hand(item) == 2
    assert receipts(po) == original
    for response in retries:
        assert response.status_code == 200
        assert response.get_json()["receipt_ids"] == original
        assert response.get_json()["replayed"] is True
    assert events(original) == audits(po) == 1


@committed
def test_first_attempts_overlap(app, auth_headers):
    item, po, _ = make_po(10)
    data = body(po, item)
    answers = [r.get_json() for r in race(app, *[lambda c: receive(c, auth_headers, data)] * 5)]
    assert {tuple(a["receipt_ids"]) for a in answers} == {tuple(receipts(po))}
    assert sum(not a.get("replayed") for a in answers) == 1
    assert received(po) == [2] and on_hand(item) == 2


@committed
def test_one_key_on_two_pos_at_once(app, auth_headers):
    item, first, _ = make_po(10)
    _, second, _ = make_po(10, item=item)
    key = str(uuid.uuid4())
    codes = [r.status_code for r in race(
        app, *[lambda c, po=po: receive(c, auth_headers, body(po, item, key=key)) for po in (first, second)])]
    assert sorted(codes) == [200, 409]
    assert on_hand(item) == 2


def test_retry_answers_after_the_po_completes(client, auth_headers):
    item, po, _ = make_po(2)
    data = body(po, item)
    first = receive(client, auth_headers, data).get_json()
    assert first["po_status"] == "RECEIVED"
    sql("UPDATE purchase_orders SET status='CLOSED' WHERE po_id=%s", po)
    assert receive(client, auth_headers, data).get_json() == {**first, "replayed": True}
    # Absent and null optional fields are the same command.
    data["items"][0]["lot_number"] = None
    assert receive(client, auth_headers, data).get_json()["receipt_ids"] == first["receipt_ids"]
    assert received(po) == [2] and on_hand(item) == 2


@pytest.mark.parametrize("change", [
    {"quantity": 3}, {"bin_id": SHELF}, {"lot_number": "L"}, {"notes": "n"}, "po", "extra"])
def test_changed_payload_conflicts(client, auth_headers, change):
    item, po, _ = make_po(10)
    data = body(po, item)
    assert receive(client, auth_headers, data).status_code == 200
    if change == "po":
        data["po_id"] = make_po(10, item=item)[1]
    elif change == "extra":
        data["items"] = data["items"] * 2
    else:
        data["items"][0].update(change)
    response = receive(client, auth_headers, data)
    assert response.status_code == 409
    assert response.get_json()["kind"] == "idempotency_conflict"
    assert received(po) == [2] and on_hand(item) == 2


def test_new_delivery_and_unkeyed_client(client, auth_headers):
    item, po, _ = make_po(10)
    ids = [receive(client, auth_headers, body(po, item)).get_json()["receipt_ids"] for _ in range(2)]
    assert ids[0] != ids[1]
    old = body(po, item)
    del old["idempotency_key"]
    assert "replayed" not in receive(client, auth_headers, old).get_json()
    assert received(po) == [6] and on_hand(item) == 6


def test_replay_requires_access_to_the_po(client, auth_headers, operator, other):  # noqa: F811
    item, po, _ = make_po(10)
    data = body(po, item)
    first = receive(client, auth_headers, data).get_json()
    # Another operator at the same site settles the command on a shared scanner.
    assert receive(client, operator, data).get_json()["receipt_ids"] == first["receipt_ids"]
    sql("UPDATE purchase_orders SET warehouse_id=%s WHERE po_id=%s", other, po)
    response = receive(client, operator, data)
    assert response.status_code == 404
    assert "receipt_ids" not in response.get_json()


@pytest.mark.parametrize("bad", [
    {"bin_id": 99999999}, {"item_id": 99999999}, {"quantity": 99}])
def test_bad_last_row_rolls_back_and_frees_the_key(client, auth_headers, bad):
    sql("UPDATE app_settings SET value='false' WHERE key='allow_over_receiving'")
    item, po, _ = make_po(10)
    data = body(po, item)
    good = data["items"][0]
    data["items"] = [good, {**good, "quantity": 1}, {**good, **bad}]
    assert receive(client, auth_headers, data).status_code in (400, 404)
    assert received(po) == [0] and on_hand(item) == 0
    assert receipts(po) == [] and audits(po) == 0
    assert sql("SELECT 1 FROM receiving_commands WHERE idempotency_key=%s",
               data["idempotency_key"]) == []
    data["items"] = [good]
    assert receive(client, auth_headers, data).status_code == 200
    assert received(po) == [2]


def test_failure_before_commit_leaves_nothing(client, auth_headers, monkeypatch):
    item, po, _ = make_po(10)
    data = body(po, item)
    with monkeypatch.context() as patch:
        def fail(*_):
            raise RuntimeError("worker lost")
        patch.setattr(receiving, "store_receive_result", fail)
        with pytest.raises(RuntimeError):
            receive(client, auth_headers, data)
    assert received(po) == [0] and on_hand(item) == 0 and receipts(po) == []
    assert "replayed" not in receive(client, auth_headers, data).get_json()
    assert received(po) == [2]


def test_repeated_sku_needs_a_line(client, auth_headers):
    item, po, lines = make_po(2, 5)
    refused = receive(client, auth_headers, body(po, item))
    assert refused.status_code == 400
    assert refused.get_json()["kind"] == "ambiguous_line"
    assert refused.get_json()["po_line_ids"] == lines
    _, _, foreign = make_po(5, item=item)
    assert receive(client, auth_headers, body(po, item, po_line_id=foreign[0])).status_code == 400
    assert received(po) == [0, 0] and on_hand(item) == 0

    data = body(po, item, po_line_id=lines[0])
    data["items"].append({**data["items"][0], "po_line_id": lines[1], "quantity": 4})
    response = receive(client, auth_headers, data).get_json()
    assert received(po) == [2, 4] and response["po_status"] == "PARTIAL"
    assert receive(client, auth_headers, data).get_json()["receipt_ids"] == response["receipt_ids"]
    data["items"][0]["po_line_id"], data["items"][1]["po_line_id"] = lines[1], lines[0]
    assert receive(client, auth_headers, data).status_code == 409
    # A reversal returns the units to the line that received them.
    assert cancel(client, auth_headers, po, response["receipt_ids"][:1]).status_code == 200
    assert received(po) == [0, 4]


@pytest.mark.parametrize("value, status", [("true", 200), (None, 400), ("false", 400)])
def test_over_receipt_follows_the_visible_setting(client, auth_headers, value, status):
    sql("DELETE FROM app_settings WHERE key LIKE 'allow_over_%%'")
    # The unlisted name the server used to read has no say.
    sql("INSERT INTO app_settings (key, value) VALUES ('allow_over_receipt', %s)",
        "false" if status == 200 else "true")
    if value:
        saved = client.put("/api/admin/settings", headers=auth_headers,
                           json={"settings": {"allow_over_receiving": value}})
        assert saved.status_code == 200
    item, po, _ = make_po(2)
    data = body(po, item, 3)
    response = receive(client, auth_headers, data)
    assert response.status_code == status
    assert received(po) == [3 if status == 200 else 0]
    if status == 200:
        assert len(response.get_json()["warnings"]) == 1
        assert receive(client, auth_headers, data).get_json()["warnings"] == response.get_json()["warnings"]


def test_reversal_keeps_evidence_and_a_late_retry_adds_nothing(client, auth_headers):
    item, po, lines = make_po(10)
    data = body(po, item, notes="dock 2")
    ids = receive(client, auth_headers, data).get_json()["receipt_ids"]
    row = sql("SELECT to_jsonb(r) FROM item_receipts r WHERE receipt_id=%s", ids[0])[0][0]

    assert cancel(client, auth_headers, po, ids).get_json()["reversed"] == 1
    again = cancel(client, auth_headers, po, ids).get_json()
    assert (again["reversed"], again["already_reversed"]) == (0, ids)
    assert receive(client, auth_headers, data).get_json()["receipt_ids"] == ids

    assert received(po) == [0] and on_hand(item) == 0 and receipts(po) == []
    assert sql("SELECT receipt, source, bin_decrements, stock_moved, reversed_by"
               " FROM receipt_reversals WHERE receipt_id=%s", ids[0]) == [
        (row, "mobile_cancel", [{"bin_id": STAGING, "quantity": 2}], False, "admin")]
    assert audits(po, "RECEIVE_CANCEL") == 1


@committed
@pytest.mark.parametrize("pair", ["cancels", "unreceives", "both"])
def test_competing_reversals_restore_once(app, auth_headers, pair):
    item, po, _ = make_po(10)
    with app.test_client() as client:
        first = receive(client, auth_headers, body(po, item)).get_json()["receipt_ids"]
        receive(client, auth_headers, body(po, item))
    calls = {"c": lambda c: cancel(c, auth_headers, po, first),
             "u": lambda c: unreceive(c, auth_headers, first[0])}
    chosen = {"cancels": "cccc", "unreceives": "uuuu", "both": "cucu"}[pair]
    answers = race(app, *[calls[c] for c in chosen])
    won = [r for r, c in zip(answers, chosen)
           if r.status_code == 200 and (c == "u" or r.get_json()["reversed"])]
    assert len(won) == 1
    assert all(r.status_code == (200 if c == "c" else 404)
               for r, c in zip(answers, chosen) if r is not won[0])
    assert received(po) == [2] and on_hand(item) == 2
    assert len(receipts(po)) == 1
    assert sql("SELECT payload->'lines'->0->>'quantity_reversed' FROM integration_events"
               " WHERE event_type='receipt.cancelled' AND aggregate_id=%s", first[0]) == [('2',)]
    assert audits(po, "RECEIVE_CANCEL") == 1
    assert sql("SELECT COUNT(*) FROM receipt_reversals WHERE receipt_id=%s", first[0]) == [(1,)]


@committed
def test_retry_races_a_reversal(app, auth_headers):
    item, po, _ = make_po(10)
    data = body(po, item)
    with app.test_client() as client:
        ids = receive(client, auth_headers, data).get_json()["receipt_ids"]
    retry, undo = race(app, lambda c: receive(c, auth_headers, data),
                       lambda c: cancel(c, auth_headers, po, ids))
    assert retry.get_json()["receipt_ids"] == ids and undo.get_json()["reversed"] == 1
    assert received(po) == [0] and on_hand(item) == 0


@pytest.mark.parametrize("why", ["moved", "reserved"])
def test_unavailable_stock_is_flagged_not_floored(client, auth_headers, why):
    item, po, _ = make_po(10)
    data = body(po, item, 1)
    data["items"].append({**data["items"][0], "quantity": 2})
    ids = receive(client, auth_headers, data).get_json()["receipt_ids"]
    if why == "moved":
        moved = client.post("/api/putaway/confirm", headers=auth_headers, json={
            "item_id": item, "from_bin_id": STAGING, "to_bin_id": SHELF, "quantity": 2})
        assert moved.status_code == 200, moved.get_json()
    else:
        sql("UPDATE inventory SET quantity_allocated=2 WHERE item_id=%s", item)
    response = cancel(client, auth_headers, po, ids)
    assert response.status_code == 409
    assert response.get_json()["kind"] == "stock_moved"
    assert response.get_json()["receipts"] == [
        {"receipt_id": ids[1], "item_id": item, "bin_id": STAGING, "quantity": 2, "available": 0}]
    assert received(po) == [3] and on_hand(item) == 3 and receipts(po) == ids
    assert not sql("SELECT 1 FROM integration_events WHERE event_type='receipt.cancelled'"
                   " AND aggregate_id=ANY(%s)", ids)

    response = unreceive(client, auth_headers, ids[1])
    if why == "reserved":
        assert response.status_code == 409 and on_hand(item) == 3
        return
    assert response.get_json()["stock_moved"] is True
    assert response.get_json()["bin_decrements"] == [
        {"bin_id": STAGING, "quantity": 1}, {"bin_id": SHELF, "quantity": 1}]
    assert sql("SELECT stock_moved FROM receipt_reversals WHERE receipt_id=%s", ids[1]) == [(True,)]
    assert received(po) == [1] and on_hand(item) == 1


@pytest.mark.parametrize("reverse", ["cancel", "unreceive"])
def test_reversal_leaves_other_lots_alone(client, auth_headers, reverse):
    item, po, _ = make_po(10)
    ids = [receive(client, auth_headers, body(po, item, lot_number=lot)).get_json()["receipt_ids"][0]
           for lot in ("A", "B")]
    if reverse == "cancel":
        response = cancel(client, auth_headers, po, ids[1:])
    else:
        response = unreceive(client, auth_headers, ids[1])
    assert response.status_code == 200
    assert sql("SELECT lot_number, quantity_on_hand FROM inventory WHERE item_id=%s"
               " ORDER BY lot_number", item) == [("A", 2), ("B", 0)]
