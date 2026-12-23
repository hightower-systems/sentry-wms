"""A cycle count is approved only against the stock it was counted against.

A count stores a variance against the bin as it stood when the count was
opened, and approval adds that variance to whatever the bin holds now. If
the bin moved in between, the movement was applied twice: 10 on hand, 1
moved out, 9 counted is a variance of -1, and approving it took the bin to
8 while 9 were on the shelf. A stale count line now stays PENDING for a
recount, with no stock change and nothing on the outbox.
"""

import os
import threading
import time
import uuid

import psycopg2
import pytest

from db_test_context import get_raw_connection

WH = 1
BIN = 3  # A-01-01
OTHER_BIN = 4


def _exec(sql, params=()):
    cur = get_raw_connection().cursor()
    cur.execute(sql, params)
    row = cur.fetchone() if cur.description else None
    cur.close()
    return row


def _item(stock=None, allocated=0):
    item_id = _exec(
        "INSERT INTO items (sku, item_name, upc, external_id) "
        "VALUES (%s, 'Widget', '0', gen_random_uuid()) RETURNING item_id",
        (f"T-STALE-{uuid.uuid4().hex[:8]}",))[0]
    if stock is not None:
        _exec("INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand, "
              " quantity_allocated) VALUES (%s, %s, %s, %s, %s)",
              (item_id, BIN, WH, stock, allocated))
    return item_id


def _open_count(client, headers):
    resp = client.post("/api/inventory/cycle-count/create",
                       json={"warehouse_id": WH, "bin_ids": [BIN]}, headers=headers)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["counts"][0]["count_id"]


def _submit(client, headers, count_id, counted):
    """Submit {item_id: counted}; an item not in the snapshot goes in as
    unexpected, as the handheld sends it. Returns {item_id: adjustment_id}."""
    lines = []
    for item_id, qty in counted.items():
        line = _exec("SELECT count_line_id FROM cycle_count_lines "
                     " WHERE count_id = %s AND item_id = %s", (count_id, item_id))
        lines.append({"count_line_id": line[0], "counted_quantity": qty} if line else
                     {"unexpected": True, "item_id": item_id, "counted_quantity": qty})
    resp = client.post("/api/inventory/cycle-count/submit",
                       json={"count_id": count_id, "lines": lines}, headers=headers)
    assert resp.status_code == 200, resp.get_json()
    cur = get_raw_connection().cursor()
    cur.execute("SELECT item_id, adjustment_id FROM inventory_adjustments "
                " WHERE cycle_count_id = %s", (count_id,))
    found = dict(cur.fetchall())
    cur.close()
    return found


def _move(client, headers, item_id, qty, from_bin=BIN, to_bin=OTHER_BIN):
    resp = client.post("/api/transfers/move", json={
        "item_id": item_id, "from_bin_id": from_bin, "to_bin_id": to_bin,
        "warehouse_id": WH, "quantity": qty}, headers=headers)
    assert resp.status_code == 200, resp.get_json()


def _review(client, headers, *adj_ids, action="approve"):
    resp = client.post("/api/admin/adjustments/review", json={"decisions": [
        {"adjustment_id": a, "action": action} for a in adj_ids]}, headers=headers)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _on_hand(item_id, bin_id=BIN):
    return _exec("SELECT COALESCE(SUM(quantity_on_hand), 0) FROM inventory "
                 " WHERE item_id = %s AND bin_id = %s", (item_id, bin_id))[0]


def _allocated(item_id):
    return _exec("SELECT SUM(quantity_allocated) FROM inventory "
                 " WHERE item_id = %s AND bin_id = %s", (item_id, BIN))[0]


def _status(adj_id):
    return _exec("SELECT status FROM inventory_adjustments WHERE adjustment_id = %s",
                 (adj_id,))[0]


def _events(adj_id):
    return _exec("SELECT COUNT(*) FROM integration_events "
                 " WHERE aggregate_type = 'inventory_adjustment' AND aggregate_id = %s",
                 (adj_id,))[0]


def _backdate(count_id, item_id):
    """Each test is one transaction, so NOW() never advances. Put the stock
    row and then the count in the past; a later movement stamps NOW()."""
    _exec("UPDATE inventory SET updated_at = NOW() - INTERVAL '2 hours' "
          " WHERE item_id = %s", (item_id,))
    _exec("UPDATE cycle_counts SET created_at = NOW() - INTERVAL '1 hour' "
          " WHERE count_id = %s", (count_id,))


def _assert_held(body, adj_id, on_hand):
    assert body["approved"] == 0
    assert [(h["adjustment_id"], h["quantity_on_hand"])
            for h in body["held_for_recount"]] == [(adj_id, on_hand)]
    assert "ecount the bin" in body["held_for_recount"][0]["reason"]
    assert _status(adj_id) == "PENDING"
    assert _events(adj_id) == 0


class TestNoMovement:
    @pytest.mark.parametrize("counted", [7, 0, 12])
    def test_an_unmoved_bin_is_approved(self, client, auth_headers, counted):
        item_id = _item(10)
        count_id = _open_count(client, auth_headers)
        adj = _submit(client, auth_headers, count_id, {item_id: counted})[item_id]
        _backdate(count_id, item_id)
        body = _review(client, auth_headers, adj)
        assert (body["approved"], body["held_for_recount"]) == (1, [])
        assert _on_hand(item_id) == counted
        assert _status(adj) == "APPROVED"
        assert _events(adj) == 2  # cycle_count.adjusted + inventoryadjusted.completed

    def test_an_unexpected_item_is_approved(self, client, auth_headers):
        item_id = _item()
        adj = _submit(client, auth_headers, _open_count(client, auth_headers),
                      {item_id: 4})[item_id]
        assert _review(client, auth_headers, adj)["approved"] == 1
        assert _on_hand(item_id) == 4

    def test_allocated_stock_that_did_not_move_is_approved(self, client, auth_headers):
        item_id = _item(10, allocated=3)
        adj = _submit(client, auth_headers, _open_count(client, auth_headers),
                      {item_id: 9})[item_id]
        assert _review(client, auth_headers, adj)["approved"] == 1
        assert (_on_hand(item_id), _allocated(item_id)) == (9, 3)

    def test_lots_are_compared_as_one_total(self, client, auth_headers):
        """The snapshot sums a bin's lots, so the check must as well."""
        item_id = _item()
        for lot, qty in (("LOT-A", 7), ("LOT-B", 5)):
            _exec("INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand, "
                  " lot_number) VALUES (%s, %s, %s, %s, %s)", (item_id, BIN, WH, qty, lot))
        adj = _submit(client, auth_headers, _open_count(client, auth_headers),
                      {item_id: 11})[item_id]
        assert _review(client, auth_headers, adj)["approved"] == 1
        assert _on_hand(item_id) == 11


class TestMovementHoldsTheCount:
    def test_moved_before_the_shelf_was_counted(self, client, auth_headers):
        """The count already saw the move: applying -1 would take it twice."""
        item_id = _item(10)
        count_id = _open_count(client, auth_headers)
        _move(client, auth_headers, item_id, 1)
        adj = _submit(client, auth_headers, count_id, {item_id: 9})[item_id]
        _assert_held(_review(client, auth_headers, adj), adj, 9)
        assert _on_hand(item_id) == 9

    def test_moved_after_submit(self, client, auth_headers):
        item_id = _item(10)
        adj = _submit(client, auth_headers, _open_count(client, auth_headers),
                      {item_id: 12})[item_id]
        _move(client, auth_headers, item_id, 4)
        _assert_held(_review(client, auth_headers, adj), adj, 6)
        assert _on_hand(item_id) == 6

    def test_stock_arrived_then_was_scanned_as_unexpected(self, client, auth_headers):
        """The bin was empty when the count opened, then 5 were put away
        and scanned. Approving +5 would book them a second time."""
        item_id = _item()
        _exec("INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand) "
              "VALUES (%s, %s, %s, 5)", (item_id, OTHER_BIN, WH))
        count_id = _open_count(client, auth_headers)
        _move(client, auth_headers, item_id, 5, from_bin=OTHER_BIN, to_bin=BIN)
        adj = _submit(client, auth_headers, count_id, {item_id: 5})[item_id]
        _assert_held(_review(client, auth_headers, adj), adj, 5)
        assert _on_hand(item_id) == 5

    def test_allocated_units_were_picked(self, client, auth_headers):
        """A pick takes on-hand and the reservation down together, so what
        is available never changes. The count is stale all the same, and
        the hold leaves the remaining reservation alone."""
        item_id = _item(10, allocated=4)
        count_id = _open_count(client, auth_headers)
        _exec("UPDATE inventory SET quantity_on_hand = quantity_on_hand - 2, "
              "       quantity_allocated = quantity_allocated - 2, updated_at = NOW() "
              " WHERE item_id = %s AND bin_id = %s", (item_id, BIN))
        adj = _submit(client, auth_headers, count_id, {item_id: 8})[item_id]
        _assert_held(_review(client, auth_headers, adj), adj, 8)
        assert (_on_hand(item_id), _allocated(item_id)) == (8, 2)

    @pytest.mark.parametrize("gone", [
        "UPDATE inventory SET quantity_on_hand = 0 WHERE item_id = %s",
        "DELETE FROM inventory WHERE item_id = %s",
    ])
    def test_the_stock_is_missing(self, client, auth_headers, gone):
        """An addition used to pass here: only deductions were checked."""
        item_id = _item(3)
        adj = _submit(client, auth_headers, _open_count(client, auth_headers),
                      {item_id: 5})[item_id]
        _exec(gone, (item_id,))
        _assert_held(_review(client, auth_headers, adj), adj, 0)
        assert _on_hand(item_id) == 0

    def test_out_and_back_to_the_same_quantity(self, client, auth_headers):
        """1 moved out, 9 counted, 1 moved back: on-hand matches the
        snapshot again, yet nothing is missing."""
        item_id = _item(10)
        count_id = _open_count(client, auth_headers)
        _backdate(count_id, item_id)
        _move(client, auth_headers, item_id, 1)
        adj = _submit(client, auth_headers, count_id, {item_id: 9})[item_id]
        _move(client, auth_headers, item_id, 1, from_bin=OTHER_BIN, to_bin=BIN)
        _assert_held(_review(client, auth_headers, adj), adj, 10)
        assert _on_hand(item_id) == 10


class TestTheSameVarianceTwice:
    def test_two_counts_of_one_bin_apply_once(self, client, auth_headers):
        item_id = _item(10)
        first = _open_count(client, auth_headers)
        second = _open_count(client, auth_headers)
        adj1 = _submit(client, auth_headers, first, {item_id: 8})[item_id]
        adj2 = _submit(client, auth_headers, second, {item_id: 8})[item_id]
        body = _review(client, auth_headers, adj1, adj2)
        assert body["approved"] == 1
        assert [h["adjustment_id"] for h in body["held_for_recount"]] == [adj2]
        assert _on_hand(item_id) == 8
        assert (_status(adj1), _status(adj2)) == ("APPROVED", "PENDING")
        assert _events(adj2) == 0

    def test_recount_then_reject_the_stale_line(self, client, auth_headers):
        """The guidance works end to end, and a retry stays held."""
        item_id = _item(10)
        stale_count = _open_count(client, auth_headers)
        _move(client, auth_headers, item_id, 1)
        stale = _submit(client, auth_headers, stale_count, {item_id: 8})[item_id]
        _assert_held(_review(client, auth_headers, stale), stale, 9)
        fresh = _submit(client, auth_headers, _open_count(client, auth_headers),
                        {item_id: 8})[item_id]
        assert _review(client, auth_headers, fresh)["approved"] == 1
        assert _on_hand(item_id) == 8
        _assert_held(_review(client, auth_headers, stale), stale, 8)
        assert _review(client, auth_headers, stale, action="reject")["rejected"] == 1
        assert _on_hand(item_id) == 8
        assert _events(stale) == 0

    def test_only_the_stale_line_of_a_count_is_held(self, client, auth_headers):
        moved, still = _item(10), _item(10)
        count_id = _open_count(client, auth_headers)
        adjs = _submit(client, auth_headers, count_id, {moved: 9, still: 9})
        _move(client, auth_headers, moved, 1)
        body = _review(client, auth_headers, adjs[moved], adjs[still])
        assert body["approved"] == 1
        assert [h["adjustment_id"] for h in body["held_for_recount"]] == [adjs[moved]]
        assert (_on_hand(moved), _on_hand(still)) == (9, 9)


@pytest.fixture(scope="module")
def committed():
    """Rows the race tests commit, removed once the per-test transactions
    have let go of their locks."""
    rows = []
    yield rows
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    conn.autocommit = True
    cur = conn.cursor()
    for item_id, count_id in rows:
        cur.execute("DELETE FROM inventory_adjustments WHERE item_id = %s", (item_id,))
        cur.execute("DELETE FROM cycle_count_lines WHERE count_id = %s", (count_id,))
        cur.execute("DELETE FROM cycle_counts WHERE count_id = %s", (count_id,))
        cur.execute("DELETE FROM inventory WHERE item_id = %s", (item_id,))
        cur.execute("DELETE FROM items WHERE item_id = %s", (item_id,))
    conn.close()


class TestMovementDuringApproval:
    @pytest.mark.parametrize("start,counted", [(3, 5), (None, 5)])
    def test_an_uncommitted_receipt_is_waited_for(
            self, client, auth_headers, committed, start, counted):
        """Another transaction is adding 2 when the approval arrives, to a
        stocked bin and to one with no inventory row to lock."""
        conn = psycopg2.connect(os.environ["DATABASE_URL"])
        cur = conn.cursor()
        cur.execute("INSERT INTO items (sku, item_name, upc, external_id) "
                    "VALUES (%s, 'Widget', '0', gen_random_uuid()) RETURNING item_id",
                    (f"T-STALE-{uuid.uuid4().hex[:8]}",))
        item_id = cur.fetchone()[0]
        if start is not None:
            cur.execute("INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand) "
                        "VALUES (%s, %s, %s, %s)", (item_id, BIN, WH, start))
        cur.execute("INSERT INTO cycle_counts (warehouse_id, bin_id, status, external_id) "
                    "VALUES (%s, %s, 'VARIANCE', gen_random_uuid()) RETURNING count_id", (WH, BIN))
        count_id = cur.fetchone()[0]
        cur.execute("INSERT INTO cycle_count_lines (count_id, item_id, expected_quantity, "
                    " counted_quantity, counted_by, counted_at) "
                    "VALUES (%s, %s, %s, %s, 'admin', NOW())",
                    (count_id, item_id, start or 0, counted))
        cur.execute("INSERT INTO inventory_adjustments (item_id, bin_id, warehouse_id, "
                    " quantity_change, reason_code, status, adjusted_by, cycle_count_id, external_id) "
                    "VALUES (%s, %s, %s, %s, 'CYCLE_COUNT', 'PENDING', 'counter', %s, "
                    " gen_random_uuid()) RETURNING adjustment_id",
                    (item_id, BIN, WH, counted - (start or 0), count_id))
        adj = cur.fetchone()[0]
        conn.commit()
        committed.append((item_id, count_id))

        result = {}
        try:
            # What add_inventory does: advisory lock, then the row.
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (item_id, BIN))
            if start is None:
                cur.execute("INSERT INTO inventory (item_id, bin_id, warehouse_id, "
                            " quantity_on_hand) VALUES (%s, %s, %s, 2)", (item_id, BIN, WH))
            else:
                cur.execute("UPDATE inventory SET quantity_on_hand = quantity_on_hand + 2, "
                            " updated_at = NOW() WHERE item_id = %s", (item_id,))
            t = threading.Thread(
                target=lambda: result.update(body=_review(client, auth_headers, adj)))
            t.start()
            time.sleep(0.5)
            waited = t.is_alive()
            conn.commit()
            t.join(10)
            assert waited, "approval must wait for the receipt"
            assert not t.is_alive()
            _assert_held(result["body"], adj, (start or 0) + 2)
            assert _on_hand(item_id) == (start or 0) + 2
        finally:
            conn.close()
