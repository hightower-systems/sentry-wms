"""POST /api/receiving/cancel gives back exactly what the receipts booked in.

The handheld cancel used to read its receipts without a lock and to floor the
stock reversal at zero in the receiving bin only. Two cancels arriving
together took the goods out twice, and a cancel after put-away took nothing
out and still deleted the receipt, leaving stock with no receipt behind it.
"""

import threading
import time
import uuid

import psycopg2
import pytest
from sqlalchemy.orm import sessionmaker

import models.database as database
import routes.receiving as receiving_routes
import services.receiving_service as receiving_service
from db_test_context import get_raw_connection
from services.events_schema_registry import get_validator
from tests.test_warehouse_path_arg import _create_user_and_login

STAGING_BIN = 1
SHELF_BIN = 4


class Stock:
    """One PO in warehouse 1 whose items are held nowhere else."""

    def __init__(self, cur, items=1, ordered=10):
        self.cur = cur
        self.tag = uuid.uuid4().hex[:8]
        self.po_id = self.one(
            "INSERT INTO purchase_orders (po_number, po_barcode, warehouse_id, external_id) "
            "VALUES (%s, %s, 1, gen_random_uuid()) RETURNING po_id",
            f"PO-CXL-{self.tag}", f"PO-CXL-{self.tag}",
        )
        self.items = []
        for n in range(1, items + 1):
            item_id = self.one(
                "INSERT INTO items (sku, item_name, upc, external_id) "
                "VALUES (%s, 'Widget', %s, gen_random_uuid()) RETURNING item_id",
                f"CXL-{self.tag}-{n}", str(uuid.uuid4().int)[:12],
            )
            self.items.append(item_id)
            cur.execute(
                "INSERT INTO purchase_order_lines (po_id, item_id, quantity_ordered, line_number) "
                "VALUES (%s, %s, %s, %s)", (self.po_id, item_id, ordered, n),
            )

    def one(self, sql, *params):
        self.cur.execute(sql, params)
        row = self.cur.fetchone()
        return row[0] if row else None

    def stock(self, item_id, bin_id, on_hand, allocated=0, lot=None):
        return self.one(
            "INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand, "
            "                       quantity_allocated, lot_number) "
            "VALUES (%s, %s, 1, %s, %s, %s) RETURNING inventory_id",
            item_id, bin_id, on_hand, allocated, lot,
        )

    def receipt(self, item_id, qty):
        """Book a receipt on the PO without its stock."""
        self.cur.execute(
            "UPDATE purchase_order_lines SET quantity_received = quantity_received + %s, "
            "       status = 'PARTIAL' WHERE po_id = %s AND item_id = %s",
            (qty, self.po_id, item_id),
        )
        self.cur.execute(
            "UPDATE purchase_orders SET status = 'PARTIAL' WHERE po_id = %s", (self.po_id,)
        )
        return self.one(
            "INSERT INTO item_receipts (po_id, po_line_id, item_id, quantity_received, bin_id, "
            "                           warehouse_id, received_by, external_id) "
            "SELECT po_id, po_line_id, item_id, %s, %s, 1, 'admin', gen_random_uuid() "
            "  FROM purchase_order_lines WHERE po_id = %s AND item_id = %s RETURNING receipt_id",
            qty, STAGING_BIN, self.po_id, item_id,
        )

    def on_hand(self, item_id, bin_id=None):
        return self.one(
            "SELECT COALESCE(SUM(quantity_on_hand), 0)::int FROM inventory "
            " WHERE item_id = %s AND (%s::int IS NULL OR bin_id = %s)",
            item_id, bin_id, bin_id,
        )

    def received(self, item_id):
        return self.one(
            "SELECT quantity_received FROM purchase_order_lines WHERE po_id = %s AND item_id = %s",
            self.po_id, item_id,
        )

    def po_status(self):
        return self.one("SELECT status FROM purchase_orders WHERE po_id = %s", self.po_id)

    def receipts(self):
        self.cur.execute(
            "SELECT receipt_id FROM item_receipts WHERE po_id = %s ORDER BY 1", (self.po_id,)
        )
        return [r[0] for r in self.cur.fetchall()]

    def events(self, receipt_id):
        self.cur.execute(
            "SELECT payload FROM integration_events WHERE aggregate_type = 'item_receipt' "
            "   AND event_type = 'receipt.cancelled' AND aggregate_id = %s", (receipt_id,),
        )
        return [r[0] for r in self.cur.fetchall()]

    def audits(self):
        self.cur.execute(
            "SELECT details, warehouse_id, user_id FROM audit_log WHERE entity_type = 'PO' "
            "   AND action_type = 'RECEIVE_CANCEL' AND entity_id = %s ORDER BY log_id",
            (self.po_id,),
        )
        return self.cur.fetchall()


def _cancel(client, headers, po_id, receipt_ids):
    return client.post(
        "/api/receiving/cancel",
        json={"po_id": po_id, "receipt_ids": receipt_ids, "warehouse_id": 1},
        headers=headers,
    )


def _receive(client, headers, s, item_id, qty, lot=None):
    resp = client.post(
        "/api/receiving/receive",
        json={"po_id": s.po_id, "items": [
            {"item_id": item_id, "quantity": qty, "bin_id": STAGING_BIN, "lot_number": lot},
        ]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["receipt_ids"][0]


def _putaway(client, headers, item_id, qty):
    resp = client.post(
        "/api/putaway/confirm",
        json={"item_id": item_id, "from_bin_id": STAGING_BIN, "to_bin_id": SHELF_BIN,
              "quantity": qty},
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_json()


@pytest.fixture()
def po():
    cur = get_raw_connection().cursor()
    yield Stock(cur, items=2)
    cur.close()


class TestReversal:
    def test_handheld_operator_reverses_everything_once(self, client, po):
        # No admin page grant: the handheld permission is all this route needs.
        headers = _create_user_and_login(client, "receive_test", [1])
        item = po.items[0]
        rid = _receive(client, headers, po, item, 4)

        resp = _cancel(client, headers, po.po_id, [rid])

        assert resp.status_code == 200
        assert resp.get_json() == {"message": "Cancelled 1 receipt(s)", "reversed": 1}
        assert (po.on_hand(item), po.received(item), po.po_status()) == (0, 0, "OPEN")
        assert po.receipts() == []
        (payload,) = po.events(rid)
        assert payload["lines"][0]["quantity_reversed"] == 4
        assert list(get_validator("receipt.cancelled", 1).iter_errors(payload)) == []
        ((details, warehouse_id, _),) = po.audits()
        assert warehouse_id == 1
        assert details["source"] == "handheld_cancel"
        assert (details["receipt_id"], details["quantity_reversed"]) == (rid, 4)
        assert details["bin_decrements"] == [{"bin_id": STAGING_BIN, "quantity": 4}]

    @pytest.mark.parametrize("moved", [2, 5])
    def test_units_already_put_away_come_off_the_shelf(self, client, auth_headers, po, moved):
        item = po.items[0]
        rid = _receive(client, auth_headers, po, item, 5)
        _putaway(client, auth_headers, item, moved)

        assert _cancel(client, auth_headers, po.po_id, [rid]).status_code == 200
        assert po.on_hand(item, STAGING_BIN) == 0
        assert po.on_hand(item, SHELF_BIN) == 0
        assert po.received(item) == 0
        assert len(po.events(rid)) == 1

    def test_keeps_the_receipts_not_named(self, client, auth_headers, po):
        a, b = po.items
        first = _receive(client, auth_headers, po, a, 3)
        second = _receive(client, auth_headers, po, b, 2)

        assert _cancel(client, auth_headers, po.po_id, [first]).get_json()["reversed"] == 1
        assert (po.on_hand(a), po.on_hand(b)) == (0, 2)
        assert po.receipts() == [second]
        assert po.po_status() == "PARTIAL"
        assert po.events(second) == []

    def test_two_lots_in_the_receiving_bin_reverse_from_their_own_lot(
        self, client, auth_headers, po,
    ):
        item = po.items[0]
        lot_a = _receive(client, auth_headers, po, item, 3, lot="A")
        lot_b = _receive(client, auth_headers, po, item, 2, lot="B")

        def lots():
            po.cur.execute(
                "SELECT lot_number, quantity_on_hand FROM inventory WHERE item_id = %s", (item,)
            )
            return dict(po.cur.fetchall())

        assert _cancel(client, auth_headers, po.po_id, [lot_b]).status_code == 200
        assert lots() == {"A": 3, "B": 0}
        assert _cancel(client, auth_headers, po.po_id, [lot_a]).status_code == 200
        assert lots() == {"A": 0, "B": 0}

    def test_receipt_spread_over_two_lots_of_the_receiving_bin(self, client, auth_headers, po):
        # Unlotted receipt, and the bin's free stock is split across lots.
        item = po.items[0]
        rid = po.receipt(item, 5)
        po.stock(item, STAGING_BIN, 3, lot="A")
        po.stock(item, STAGING_BIN, 2, lot="B")

        assert _cancel(client, auth_headers, po.po_id, [rid]).status_code == 200
        assert po.on_hand(item) == 0


class TestRepeats:
    def test_receipt_listed_twice_counts_once(self, client, auth_headers, po):
        item = po.items[0]
        po.stock(item, SHELF_BIN, 10)
        rid = _receive(client, auth_headers, po, item, 4)
        assert _cancel(client, auth_headers, po.po_id, [rid, rid]).get_json()["reversed"] == 1
        assert po.on_hand(item) == 10
        assert len(po.events(rid)) == len(po.audits()) == 1

    def test_retry_is_a_harmless_success(self, client, auth_headers, po):
        item = po.items[0]
        po.stock(item, SHELF_BIN, 10)
        rid = _receive(client, auth_headers, po, item, 4)
        assert _cancel(client, auth_headers, po.po_id, [rid]).get_json()["reversed"] == 1
        # The office closes the PO before the handheld's retry lands.
        po.cur.execute("UPDATE purchase_orders SET status = 'CLOSED' WHERE po_id = %s", (po.po_id,))

        resp = _cancel(client, auth_headers, po.po_id, [rid])

        assert resp.status_code == 200
        assert resp.get_json() == {"message": "Cancelled 0 receipt(s)", "reversed": 0}
        assert po.on_hand(item) == 10
        assert len(po.events(rid)) == len(po.audits()) == 1
        assert po.po_status() == "CLOSED"


class TestRefusals:
    def test_reserved_stock_refuses_the_whole_cancel(self, client, auth_headers, po):
        a, b = po.items
        good = _receive(client, auth_headers, po, a, 3)
        short = _receive(client, auth_headers, po, b, 5)
        po.cur.execute("UPDATE inventory SET quantity_allocated = 1 WHERE item_id = %s", (b,))

        resp = _cancel(client, auth_headers, po.po_id, [good, short])

        assert resp.status_code == 409
        body = resp.get_json()
        assert body["error"]
        assert body["kind"] == "insufficient_available"
        assert body["receipt_id"] == short
        assert (body["warehouse_available"], body["receipt_quantity"]) == (4, 5)
        # The first receipt could have been reversed; nothing may be half done.
        assert (po.on_hand(a), po.on_hand(b)) == (3, 5)
        assert (po.received(a), po.received(b)) == (3, 5)
        assert po.receipts() == [good, short]
        assert po.po_status() == "PARTIAL"
        assert po.audits() == po.events(good) == po.events(short) == []

    def test_two_receipts_cannot_share_the_same_free_units(self, client, auth_headers, po):
        item = po.items[0]
        rids = [po.receipt(item, 3), po.receipt(item, 3)]
        po.stock(item, STAGING_BIN, 5)
        assert _cancel(client, auth_headers, po.po_id, rids).status_code == 409
        assert po.on_hand(item) == 5
        assert po.receipts() == rids

    def test_other_warehouse_receipt_is_skipped(self, client, auth_headers, po):
        item = po.items[0]
        rid = _receive(client, auth_headers, po, item, 4)
        other = po.one(
            "INSERT INTO warehouses (warehouse_code, warehouse_name) VALUES (%s, 'Other') "
            "RETURNING warehouse_id", f"W{po.tag}",
        )
        headers = _create_user_and_login(client, "receive_other", [other])

        # Naming warehouse 1 in the body is a 403 before the route runs.
        assert _cancel(client, headers, po.po_id, [rid]).status_code == 403
        resp = client.post("/api/receiving/cancel",
                           json={"po_id": po.po_id, "receipt_ids": [rid]}, headers=headers)

        assert resp.status_code == 200
        assert resp.get_json()["reversed"] == 0
        assert po.on_hand(item) == 4
        assert po.receipts() == [rid]

    def test_return_receipt_is_refused(self, client, auth_headers, po):
        # A customer return has no PO, so it can belong to none the caller names.
        item = po.items[0]
        po.stock(item, STAGING_BIN, 2)
        rid = po.one(
            "INSERT INTO item_receipts (item_id, quantity_received, bin_id, warehouse_id, "
            "                           received_by, external_id) "
            "VALUES (%s, 2, %s, 1, 'admin', gen_random_uuid()) RETURNING receipt_id",
            item, STAGING_BIN,
        )
        resp = _cancel(client, auth_headers, po.po_id, [rid])
        assert resp.status_code == 400
        assert resp.get_json()["mismatched_receipt_ids"] == [rid]
        assert po.on_hand(item) == 2


# ---------------------------------------------------------------------------
# Real sessions and committed rows: the shared savepoint session above cannot
# show one transaction waiting on another.
# ---------------------------------------------------------------------------


@pytest.fixture()
def live(monkeypatch, client, auth_headers):
    """Committed PO with a receipt of 4 (item A) and of 3 (item B), stocked in
    staging, plus 10 unrelated units of A on a shelf."""
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=database.engine))
    # audit_log refuses deletes, so a committed row would outlive the test.
    audits = []

    def record_audit(*args, **kwargs):
        audits.append(kwargs["details"])
        time.sleep(0.3)  # hold the transaction open so the other request overlaps

    monkeypatch.setattr(receiving_service, "write_audit_log", record_audit)
    monkeypatch.setattr(receiving_routes, "write_audit_log", record_audit)

    conn = psycopg2.connect(database.DATABASE_URL)
    conn.autocommit = True
    cur = conn.cursor()
    s = Stock(cur, items=2)
    a, b = s.items
    s.rids = [s.receipt(a, 4), s.receipt(b, 3)]
    s.stock(a, STAGING_BIN, 4)
    s.stock(b, STAGING_BIN, 3)
    s.stock(a, SHELF_BIN, 10)
    s.audit_details = audits
    yield s
    cur.execute("DELETE FROM integration_events WHERE aggregate_type = 'item_receipt' "
                "AND aggregate_id = ANY(%s)", (s.rids,))
    cur.execute("DELETE FROM item_receipts WHERE po_id = %s", (s.po_id,))
    cur.execute("DELETE FROM inventory WHERE item_id = ANY(%s)", (s.items,))
    cur.execute("DELETE FROM purchase_order_lines WHERE po_id = %s", (s.po_id,))
    cur.execute("DELETE FROM purchase_orders WHERE po_id = %s", (s.po_id,))
    cur.execute("DELETE FROM items WHERE item_id = ANY(%s)", (s.items,))
    conn.close()


class _Request(threading.Thread):
    def __init__(self, app, headers, path, body, barrier=None):
        super().__init__(daemon=True)
        self.app, self.headers, self.path, self.body = app, headers, path, body
        self.barrier, self.status, self.json = barrier, None, None
        self.start()

    def run(self):
        client = self.app.test_client()
        if self.barrier:
            self.barrier.wait()
        resp = client.post(self.path, json=self.body, headers=self.headers)
        self.status, self.json = resp.status_code, resp.get_json()

    def result(self):
        self.join(timeout=20)
        assert not self.is_alive(), "request never finished"
        return self.status, self.json


def _wait_until_blocked(cur, pid):
    """Wait until some other session is queued behind backend ``pid``."""
    deadline = time.time() + 10
    while time.time() < deadline:
        cur.execute(
            "SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (pid,)
        )
        if cur.fetchone():
            return
        time.sleep(0.02)
    pytest.fail("request did not wait for the held lock")


@pytest.fixture()
def holder():
    conn = psycopg2.connect(database.DATABASE_URL)
    yield conn
    conn.rollback()
    conn.close()


class TestConcurrency:
    def _body(self, s, rids):
        return {"po_id": s.po_id, "receipt_ids": rids}

    def test_two_cancels_together_reverse_once(self, app, auth_headers, live):
        barrier = threading.Barrier(2)
        body = self._body(live, live.rids[:1])
        requests = [
            _Request(app, auth_headers, "/api/receiving/cancel", body, barrier) for _ in range(2)
        ]
        results = [r.result() for r in requests]

        assert [status for status, _ in results] == [200, 200]
        assert sorted(body["reversed"] for _, body in results) == [0, 1]
        assert live.on_hand(live.items[0]) == 10
        assert live.received(live.items[0]) == 0
        assert len(live.events(live.rids[0])) == 1
        assert len(live.audit_details) == 1

    def test_handheld_and_admin_together_reverse_once(self, app, auth_headers, live):
        barrier = threading.Barrier(2)
        rid = live.rids[0]
        handheld = _Request(app, auth_headers, "/api/receiving/cancel",
                            self._body(live, [rid]), barrier)
        admin = _Request(app, auth_headers, f"/api/admin/receipts/{rid}/unreceive", {}, barrier)
        outcome = (handheld.result()[1].get("reversed"), admin.result()[0])

        assert outcome in {(1, 404), (0, 200)}
        assert live.on_hand(live.items[0]) == 10
        assert len(live.events(rid)) == 1
        assert len(live.audit_details) == 1

    def test_reservation_that_lands_first_is_respected(self, app, auth_headers, live, holder):
        rid, item = live.rids[1], live.items[1]
        cur = holder.cursor()
        cur.execute("UPDATE inventory SET quantity_allocated = 1 WHERE item_id = %s", (item,))
        request = _Request(app, auth_headers, "/api/receiving/cancel", self._body(live, [rid]))
        _wait_until_blocked(live.cur, holder.get_backend_pid())
        holder.commit()

        status, body = request.result()
        assert (status, body["kind"]) == (409, "insufficient_available")
        assert live.on_hand(item) == 3
        assert live.receipts() == live.rids
        assert live.events(rid) == []

    @pytest.mark.parametrize("surface", ["handheld", "admin"])
    def test_waits_on_the_po_before_touching_stock(
        self, app, auth_headers, live, holder, surface,
    ):
        # POST /receive locks the PO, then stock. Taking them the other way
        # round would deadlock against a scan on the same PO.
        rid = live.rids[0]
        path, body = {
            "handheld": ("/api/receiving/cancel", self._body(live, [rid])),
            "admin": (f"/api/admin/receipts/{rid}/unreceive", {}),
        }[surface]
        cur = holder.cursor()
        cur.execute("SELECT 1 FROM purchase_orders WHERE po_id = %s FOR UPDATE", (live.po_id,))
        request = _Request(app, auth_headers, path, body)
        _wait_until_blocked(live.cur, holder.get_backend_pid())
        cur.execute(
            "SELECT 1 FROM inventory WHERE item_id = ANY(%s) FOR UPDATE NOWAIT", (live.items,)
        )
        holder.commit()
        assert request.result()[0] == 200
        assert live.on_hand(live.items[0]) == 10

    def test_no_audit_row_is_written_while_waiting_for_stock(
        self, app, auth_headers, live, holder,
    ):
        # An audit insert locks the whole chain until commit, and every stock
        # move writes one last. Waiting for the second receipt's stock after
        # auditing the first would deadlock with the move that holds it.
        cur = holder.cursor()
        cur.execute("SELECT 1 FROM inventory WHERE item_id = %s FOR UPDATE", (live.items[1],))
        request = _Request(app, auth_headers, "/api/receiving/cancel", self._body(live, live.rids))
        _wait_until_blocked(live.cur, holder.get_backend_pid())
        assert live.audit_details == []
        holder.commit()
        status, body = request.result()
        assert (status, body["reversed"]) == (200, 2)
        assert len(live.audit_details) == 2
        assert [len(live.events(r)) for r in live.rids] == [1, 1]
