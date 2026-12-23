"""Cancellation permissions must hold even with a valid page or handheld grant."""
import uuid

import bcrypt
import pytest

from db_test_context import get_raw_connection
from tests.test_cancel_sales_order_service import _insert_item, _insert_so, _insert_so_line


def _query(sql, args=()):
    with get_raw_connection().cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall() if cur.description else None


@pytest.fixture
def operator(client):
    name = f"scope-{uuid.uuid4().hex[:8]}"
    password = bcrypt.hashpw(b"test", bcrypt.gensalt(rounds=4)).decode()
    user_id = _query(
        "INSERT INTO users (username, password_hash, full_name, role, warehouse_id,"
        " warehouse_ids, allowed_functions, external_id)"
        " VALUES (%s, %s, 'Operator', 'USER', 1, ARRAY[1], '{receive}', gen_random_uuid())"
        " RETURNING user_id", (name, password),
    )[0][0]
    for key in ("sales-orders", "backorders", "fraud", "picking-tickets", "receiving", "purchase-orders"):
        _query("INSERT INTO user_page_permissions (user_id, page_key) VALUES (%s, %s)",
               (user_id, key))
    response = client.post("/api/auth/login", json={"username": name, "password": "test"})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.get_json()['token']}"}


@pytest.fixture
def other():
    return _query(
        "INSERT INTO warehouses (warehouse_code, warehouse_name) VALUES (%s, 'Other')"
        " RETURNING warehouse_id", (uuid.uuid4().hex[:8],),
    )[0][0]


def _state():
    # Compare full rows, including reservation, audit and outbox state.
    return [_query(f"SELECT * FROM {table} ORDER BY 1") for table in (
        "sales_orders", "sales_order_lines", "inventory", "inventory_adjustments",
        "purchase_orders", "purchase_order_lines", "item_receipts", "pick_tasks",
        "pick_batch_orders", "audit_log", "integration_events",
    )]


@pytest.mark.parametrize("action", ["cancel", "cancel-backorder", "cascade", "detail", "related"])
def test_order_and_child_require_warehouse_access(client, operator, other, action):
    parent = _insert_so()
    child = _insert_so(warehouse_id=other)
    _query("UPDATE sales_orders SET parent_so_id = %s, order_type = 'backorder'"
           " WHERE so_id = %s", (parent, child))
    before = _state()
    base = "/api/admin/sales-orders"
    if action == "related":
        response = client.get(f"{base}/{parent}/related", headers=operator)
        assert response.status_code == 200
        assert [r["so_id"] for r in response.get_json()["records"]] == [parent]
    else:
        if action == "detail":
            response = client.get(f"{base}/{child}", headers=operator)
        elif action == "cascade":
            response = client.post(f"{base}/{parent}/cancel", json={}, headers=operator)
        else:
            response = client.post(f"{base}/{child}/{action}", json={}, headers=operator)
        assert response.status_code in (403, 404)
        assert "current_status" not in response.get_json()
    assert _state() == before


def test_lists_and_local_child_hide_foreign_parent(client, operator, other):
    parent = _insert_so(warehouse_id=other, status="WAITING_STOCK")
    child = _insert_so(status="WAITING_STOCK")
    _query("UPDATE sales_orders SET parent_so_id = %s, order_type = 'backorder'"
           " WHERE so_id = %s", (parent, child))
    before = _state()
    base = "/api/admin/sales-orders"
    rows = client.get(f"{base}?include_parent=true", headers=operator).get_json()["sales_orders"]
    assert parent not in {row["so_id"] for row in rows}
    assert next(row for row in rows if row["so_id"] == child)["parent_so_id"] is None
    detail = client.get(f"{base}/{child}", headers=operator).get_json()["sales_order"]
    assert detail["parent_so_id"] is None and detail["parent_so_number"] is None
    related = client.get(f"{base}/{child}/related", headers=operator).get_json()["records"]
    assert [(r["so_id"], r["parent_so_id"]) for r in related] == [(child, None)]
    backorders = client.get("/api/admin/backorders", headers=operator).get_json()["backorders"]
    assert parent not in {row["so_id"] for row in backorders}
    assert next(row for row in backorders if row["so_id"] == child)["parent_so_number"] is None
    assert _state() == before


def test_foreign_receiving_bin_refused_even_for_admin(client, auth_headers, other):
    so_id = _insert_so(status="PICKED", warehouse_id=other)
    line = _insert_so_line(so_id, _insert_item(), qty_picked=2, status="PICKED")
    before = _state()
    response = client.post(f"/api/admin/sales-orders/{so_id}/cancel", headers=auth_headers,
                           json={"lines": [{"so_line_id": line, "quantity_in_hand": 2}]})
    assert response.status_code in (400, 403, 409)
    assert _state() == before


def test_local_operator_cancels_once(client, operator):
    so_id = _insert_so(status="PICKED")
    item = _insert_item()
    line = _insert_so_line(so_id, item, qty_picked=2, status="PICKED")
    body = {"lines": [{"so_line_id": line, "quantity_in_hand": 2}]}
    url = f"/api/admin/sales-orders/{so_id}/cancel"
    assert client.post(url, headers=operator, json=body).status_code == 200
    assert _query("SELECT warehouse_id, bin_id, quantity_on_hand FROM inventory"
                  " WHERE item_id = %s", (item,)) == [(1, 1, 2)]
    assert _query("SELECT status FROM sales_orders WHERE so_id = %s", (so_id,)) == [("CANCELLED",)]
    after = _state()
    assert client.post(url, headers=operator, json=body).status_code == 200
    assert _state() == after


@pytest.mark.parametrize("setting", [None, "99999999", "invalid"])
def test_bad_receiving_bin_cannot_restore_stock(client, operator, setting):
    so_id = _insert_so(status="PICKED")
    line = _insert_so_line(so_id, _insert_item(), qty_picked=2, status="PICKED")
    if setting is None:
        _query("DELETE FROM app_settings WHERE key = 'default_receiving_bin'")
    else:
        _query("UPDATE app_settings SET value = %s WHERE key = 'default_receiving_bin'", (setting,))
    before = _state()
    response = client.post(f"/api/admin/sales-orders/{so_id}/cancel", headers=operator,
                           json={"lines": [{"so_line_id": line, "quantity_in_hand": 2}]})
    assert response.status_code in (400, 403, 409)
    assert _state() == before


def _po(warehouse):
    return _query(
        "INSERT INTO purchase_orders (po_number, warehouse_id, status, external_id)"
        " VALUES (%s, %s, 'CLOSED', gen_random_uuid()) RETURNING po_id",
        (uuid.uuid4().hex, warehouse),
    )[0][0]


def test_receipt_reversal_checks_parent_even_when_nothing_matches(client, operator, other):
    foreign, local = _po(other), _po(1)
    before = _state()
    for pid, code in [(foreign, 404), (99999999, 404), (local, 200)]:
        response = client.post("/api/receiving/cancel", headers=operator,
                               json={"po_id": pid, "receipt_ids": [99999999]})
        assert response.status_code == code
        if code == 200:
            assert response.get_json()["reversed"] == 0
        assert _state() == before


def test_receipt_reversal_only_touches_its_own_po(client, operator, other, seed_data):
    po_id = seed_data["po_id"]
    foreign, local = _po(other), _po(1)
    line, item = _query("SELECT po_line_id, item_id FROM purchase_order_lines"
                        " WHERE po_id = %s ORDER BY po_line_id LIMIT 1", (po_id,))[0]
    receipt = _query(
        "INSERT INTO item_receipts (po_id, po_line_id, item_id, quantity_received,"
        " bin_id, warehouse_id, received_by, external_id) VALUES (%s, %s, %s, 1, 1, 1, 'operator', gen_random_uuid())"
        " RETURNING receipt_id", (po_id, line, item),
    )[0][0]
    _query("INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand)"
           " VALUES (%s, 1, 1, 1)", (item,))

    def reverse(pid):
        return client.post("/api/receiving/cancel", headers=operator,
                           json={"po_id": pid, "receipt_ids": [receipt]})

    before = _state()
    assert reverse(foreign).status_code == 404
    assert reverse(local).status_code == 400
    assert _state() == before
    _query("UPDATE item_receipts SET warehouse_id = %s WHERE receipt_id = %s", (other, receipt))
    before = _state()
    assert reverse(po_id).get_json()["reversed"] == 0
    assert _state() == before
    _query("UPDATE item_receipts SET warehouse_id = 1 WHERE receipt_id = %s", (receipt,))
    _query("UPDATE purchase_order_lines SET po_id = %s WHERE po_line_id = %s", (foreign, line))
    before = _state()
    assert reverse(po_id).get_json()["reversed"] == 0
    assert _state() == before
    _query("UPDATE purchase_order_lines SET po_id = %s WHERE po_line_id = %s", (po_id, line))
    assert reverse(po_id).get_json()["reversed"] == 1
    after = _state()
    assert reverse(po_id).get_json()["reversed"] == 0
    assert _state() == after


def test_held_picks_are_cumulative_and_scoped(client, operator, other):
    order = _insert_so(status="PACKED")
    item = _insert_item()
    line = _insert_so_line(order, item, qty_picked=2, qty_packed=2, status="PACKED")
    url = f"/api/admin/sales-orders/{order}"
    assert client.post(url + "/cancel", json={}, headers=operator).status_code == 200
    assert _query("SELECT * FROM inventory WHERE item_id=%s", (item,)) == []
    assert client.get(url, headers=operator).get_json()["lines"][0]["quantity_unconfirmed"] == 2

    def submit(*counts):
        return client.post(url + "/confirm-cancel-picks", headers=operator, json={
            "lines": [{"so_line_id": line, "quantity_in_hand": qty} for qty in counts]})

    before = _state()
    for counts in ((), (1, 1), (True,), (-1,), (3,), ("1",), (0.5,)):
        assert submit(*counts).status_code == 409
        assert _state() == before
    for total in (0, 1, 2):
        assert submit(total).status_code == 200
        assert _query("SELECT quantity_unconfirmed, quantity_cancel_returned FROM sales_order_lines "
                      "WHERE so_line_id=%s", (line,)) == [(2-total, total)]
        assert _query("SELECT COALESCE(sum(quantity_on_hand),0) FROM inventory WHERE item_id=%s AND bin_id=1",
                      (item,))[0][0] == total
        queue = client.get("/api/admin/sales-orders?unconfirmed_picks=true",
                           headers=operator).get_json()["sales_orders"]
        assert (order in {r["so_id"] for r in queue}) == (total < 2)
        after = _state()
        assert submit(total).get_json()["returned"] == 0
        assert _state() == after
    assert submit(1).status_code == 409
    assert _state() == after
    _query("UPDATE sales_orders SET warehouse_id=%s WHERE so_id=%s", (other, order))
    assert submit(2).status_code == 403


def test_parent_cancel_does_not_credit_picked_child(client, auth_headers):
    parent = _insert_so()
    child = _insert_so(status="PICKED")
    _query("UPDATE sales_orders SET order_type='backorder', parent_so_id=%s WHERE so_id=%s", (parent, child))
    item = _insert_item()
    line = _insert_so_line(child, item, qty_picked=2, status="PICKED")
    for _ in range(2):
        assert client.post(f"/api/admin/sales-orders/{parent}/cancel", json={}, headers=auth_headers).status_code == 200
        assert _query("SELECT quantity_unconfirmed FROM sales_order_lines WHERE so_line_id=%s", (line,)) == [(2,)]
        assert _query("SELECT * FROM inventory WHERE item_id=%s", (item,)) == []
    assert client.put(f"/api/admin/sales-orders/{child}", headers=auth_headers,
                      json={"status": "OPEN"}).status_code == 409


@pytest.mark.parametrize("invalid", ["lot", "inactive"])
def test_failed_return_preserves_custody(client, auth_headers, invalid):
    order = _insert_so(status="PICKED")
    item = _insert_item()
    line = _insert_so_line(order, item, qty_picked=2, status="PICKED")
    url = f"/api/admin/sales-orders/{order}"
    assert client.post(url + "/cancel", headers=auth_headers, json={}).status_code == 200
    if invalid == "lot":
        _query("UPDATE items SET is_lot_tracked=true WHERE item_id=%s", (item,))
    else:
        _query("UPDATE bins SET is_active=false WHERE bin_id=1")
    before = _state()
    result = client.post(url + "/confirm-cancel-picks", headers=auth_headers,
                         json={"lines": [{"so_line_id": line, "quantity_in_hand": 2}]})
    assert result.status_code in (403, 409)
    assert _state() == before


def test_reopen_settled_sale_once(client, operator):
    order = _insert_so(status="PICKED")
    item = _insert_item()
    line = _insert_so_line(order, item, qty_picked=2, status="PICKED")
    _query("INSERT INTO inventory(item_id,bin_id,warehouse_id,quantity_on_hand,quantity_allocated)"
           " VALUES (%s,3,1,5,2)", (item,))
    url = f"/api/admin/sales-orders/{order}"
    assert client.post(url + "/cancel", headers=operator, json={}).status_code == 200
    token = client.get(url, headers=operator).get_json()["sales_order"]["cancel_log_id"]

    def attempt():
        return client.post(url + "/reopen", headers=operator, json={"cancel_log_id": token})

    assert attempt().status_code == 409
    assert client.post(url + "/confirm-cancel-picks", headers=operator, json={
        "lines": [{"so_line_id": line, "quantity_in_hand": 2}]}).status_code == 200
    assert attempt().get_json() == {"status": "OPEN", "reserved": 2}
    after = _state()
    assert attempt().status_code == 409
    assert _state() == after
    assert _query("SELECT quantity_on_hand,quantity_allocated FROM inventory WHERE item_id=%s AND bin_id=3",
                  (item,)) == [(5, 4)]
    assert _query("SELECT payload->>'status' FROM integration_events WHERE aggregate_id=%s "
                  "AND event_type='salesorderedit.completed'", (order,)) == [('OPEN',)]
    assert client.post(url + "/cancel", headers=operator, json={}).status_code == 409
    cycle = client.get(url, headers=operator).get_json()["sales_order"]["reopen_log_id"]
    assert client.post(url + "/cancel", headers=operator, json={"reopen_log_id": cycle}).status_code == 200
    assert client.post(url + "/confirm-cancel-picks", headers=operator, json={
        "lines": [{"so_line_id": line, "quantity_in_hand": 2}]}).status_code == 409
    assert _query("SELECT quantity_allocated FROM inventory WHERE item_id=%s AND bin_id=3", (item,)) == [(2,)]
    assert attempt().status_code == 409


def test_foreign_reopen_hidden(client, operator, other):
    order = _insert_so(warehouse_id=other)
    _insert_so_line(order, _insert_item())
    _query("UPDATE sales_orders SET status='CANCELLED' WHERE so_id=%s", (order,))
    before = _state()
    result = client.post(f"/api/admin/sales-orders/{order}/reopen", headers=operator,
                         json={"cancel_log_id": 1})
    assert result.status_code == 404
    assert _state() == before


@pytest.mark.parametrize("method,path,body", [
    ("GET", "picking-ticket", None),
    ("PUT", "", {"status": "CANCELLED"}),
    ("PATCH", "address", {"shipping_address_city": "Example"}),
    ("PATCH", "memo", {"memo": "Example"}),
    ("POST", "push-to-queue", {}),
    ("POST", "revert-status", {"new_status": "OPEN"}),
    ("GET", "lines/{line}/available-bins", None),
    ("POST", "admin-pick", {"lines": [{"so_line_id": 1, "quantity": 1, "bin_id": 1}]}),
    ("POST", "partial-fulfill", {"lines": [{"so_line_id": 1, "short_qty": 1}]}),
    ("POST", "admin-ship", {}),
    ("POST", "create-rma", {"lines": [{"item_id": 1, "quantity": 1}]}),
    ("POST", "receive-return", {"item_id": 1, "quantity": 1, "warehouse_id": 1, "bin_id": 1}),
    ("POST", "lines", {"item_id": 1, "quantity_ordered": 1}),
    ("PATCH", "lines/{line}", {"quantity_ordered": 3}),
    ("DELETE", "lines/{line}", None),
    ("PATCH", "lines/{line}/allocation", {"delta": 1}),
])
def test_order_routes_hide_other_warehouses(client, operator, other, method, path, body):
    order = _insert_so(warehouse_id=other)
    line = _insert_so_line(order, _insert_item())
    before = _state()
    url = f"/api/admin/sales-orders/{order}"
    if path:
        url += "/" + path.format(line=line)
    response = client.open(url, method=method, headers=operator, json=body)
    assert response.status_code == 404
    assert response.get_json() == {"error": "Sales order not found"}
    assert _state() == before


def test_print_batch_checks_every_order_before_writing(client, operator, other):
    local, foreign = _insert_so(), _insert_so(warehouse_id=other)
    url = "/api/admin/sales-orders/mark-printed"
    before = _state()
    denied = client.post(url, headers=operator, json={"so_ids": [local, foreign]})
    assert denied.status_code == 404
    assert _state() == before
    response = client.post(url, headers=operator, json={"so_ids": [local, local]})
    assert response.status_code == 200
    assert [row["so_id"] for row in response.get_json()["marked"]] == [local]


def test_explicit_destination_requires_warehouse_access(client, operator, other):
    order, item = _insert_so(), _insert_item()
    before = _state()
    base = "/api/admin/sales-orders"
    create = client.post(base, headers=operator, json={
        "so_number": uuid.uuid4().hex, "warehouse_id": other,
        "lines": [{"item_id": item, "quantity_ordered": 1}],
    })
    assert create.status_code == 403
    receive = client.post(f"{base}/{order}/receive-return", headers=operator, json={
        "item_id": item, "quantity": 1, "warehouse_id": other, "bin_id": 1,
    })
    assert receive.status_code == 403
    assert _state() == before


def test_local_memo_update_remains_available(client, operator):
    order = _insert_so()
    response = client.patch(f"/api/admin/sales-orders/{order}/memo",
                            headers=operator, json={"memo": "Checked"})
    assert response.status_code == 200
    assert _query("SELECT memo FROM sales_orders WHERE so_id = %s", (order,)) == [("Checked",)]


def test_short_pick_history_respects_warehouse_grants(client, operator, other):
    for site in (1, other):
        _query("INSERT INTO audit_log(action_type, entity_type, entity_id, user_id, warehouse_id, details)"
               " VALUES ('PICK', 'SO', 1, 'fixture', %s, jsonb_build_object('type', 'SHORT_PICK',"
               " 'sku', %s::text))", (site, f"fixture-{site}"))
    url = "/api/admin/short-picks"
    rows = client.get(url, headers=operator).get_json()["short_picks"]
    assert [r["sku"] for r in rows if (r["sku"] or "").startswith("fixture-")] == ["fixture-1"]
    assert client.get(f"{url}?warehouse_id={other}", headers=operator).status_code == 403
    local = client.get(f"{url}?warehouse_id=1", headers=operator)
    assert local.status_code == 200
    assert local.get_json()["short_picks"] == rows


def _admin_receipt(site, bin_id):
    po = _po(site)
    item = _insert_item()
    line = _query(
        "INSERT INTO purchase_order_lines (po_id,item_id,quantity_ordered,quantity_received,line_number)"
        " VALUES (%s,%s,3,2,1) RETURNING po_line_id", (po, item),
    )[0][0]
    receipt = _query(
        "INSERT INTO item_receipts (po_id,po_line_id,item_id,quantity_received,bin_id,warehouse_id,"
        " received_by,external_id) VALUES (%s,%s,%s,2,%s,%s,'fixture',gen_random_uuid())"
        " RETURNING receipt_id", (po, line, item, bin_id, site),
    )[0][0]
    _query("INSERT INTO inventory (item_id,bin_id,warehouse_id,quantity_on_hand)"
           " VALUES (%s,%s,%s,2)", (item, bin_id, site))
    return po, line, receipt, item


def _other_bin(site):
    zone = _query("INSERT INTO zones(warehouse_id,zone_code,zone_name,zone_type)"
                  " VALUES (%s,'TEST','Fixture','STORAGE') RETURNING zone_id", (site,))[0][0]
    return _query("INSERT INTO bins(zone_id,warehouse_id,bin_code,bin_barcode,external_id)"
                  " VALUES (%s,%s,'TEST','TEST',gen_random_uuid()) RETURNING bin_id", (zone, site))[0][0]


def test_admin_receipt_access_follows_parent_site(client, operator, other, auth_headers):
    po, _, rid, _ = _admin_receipt(other, _other_bin(other))
    empty = _po(other)
    before = _state()
    for pid in (po, empty, 99999999):
        response = client.get(f"/api/admin/purchase-orders/{pid}/receipts", headers=operator)
        assert response.status_code == 404
    for receipt in (rid, 99999999):
        response = client.post(f"/api/admin/receipts/{receipt}/unreceive", headers=operator, json={})
        assert response.status_code == 404
        assert response.get_json()["kind"] == "not_found"
    assert _state() == before
    response = client.get(f"/api/admin/purchase-orders/{po}/receipts", headers=auth_headers)
    assert [r["receipt_id"] for r in response.get_json()["receipts"]] == [rid]
    assert client.post(f"/api/admin/receipts/{rid}/unreceive", headers=auth_headers, json={}).status_code == 200


@pytest.mark.parametrize("mismatch", ["parent", "receipt", "line", "bin", "item"])
def test_admin_receipt_rejects_inconsistent_links(client, operator, other, mismatch):
    po, line, rid, item = _admin_receipt(1, 1)
    if mismatch == "parent":
        _query("UPDATE purchase_orders SET warehouse_id=%s WHERE po_id=%s", (other, po))
    elif mismatch == "receipt":
        _query("UPDATE item_receipts SET warehouse_id=%s WHERE receipt_id=%s", (other, rid))
    elif mismatch == "line":
        _query("UPDATE purchase_order_lines SET po_id=%s WHERE po_line_id=%s", (_po(other), line))
    elif mismatch == "bin":
        _query("UPDATE item_receipts SET bin_id=%s WHERE receipt_id=%s", (_other_bin(other), rid))
    else:
        _query("UPDATE purchase_order_lines SET item_id=%s WHERE po_line_id=%s", (_insert_item(), line))
    before = _state()
    response = client.get(f"/api/admin/purchase-orders/{po}/receipts", headers=operator)
    if mismatch == "parent":
        assert response.status_code == 404
    else:
        assert response.status_code == 200
        assert response.get_json()["receipts"] == []
    response = client.post(f"/api/admin/receipts/{rid}/unreceive", headers=operator, json={})
    assert response.status_code == 404
    assert _state() == before


def test_admin_receipt_local_reversal_once(client, operator):
    po, line, rid, item = _admin_receipt(1, 1)
    history = f"/api/admin/purchase-orders/{po}/receipts"
    reverse = f"/api/admin/receipts/{rid}/unreceive"
    assert [r["receipt_id"] for r in client.get(history, headers=operator).get_json()["receipts"]] == [rid]
    assert client.post(reverse, headers=operator, json={}).status_code == 200
    assert client.get(history, headers=operator).get_json()["receipts"] == []
    assert _query("SELECT quantity_on_hand FROM inventory WHERE item_id=%s", (item,)) == [(0,)]
    assert _query("SELECT quantity_received FROM purchase_order_lines WHERE po_line_id=%s", (line,)) == [(0,)]
    after = _state()
    assert client.post(reverse, headers=operator, json={}).status_code == 404
    assert _state() == after


def test_admin_receipt_putaway_cannot_debit_foreign_bin(client, operator, other):
    po, line, rid, item = _admin_receipt(1, 1)
    # Simulate inconsistent historical inventory. One unit is still local.
    _query("UPDATE inventory SET quantity_on_hand=1 WHERE item_id=%s", (item,))
    _query("INSERT INTO inventory (item_id,bin_id,warehouse_id,quantity_on_hand)"
           " VALUES (%s,%s,1,3)", (item, _other_bin(other)))
    before = _state()
    response = client.post(f"/api/admin/receipts/{rid}/unreceive", headers=operator, json={})
    assert response.status_code == 409
    assert _state() == before


def test_purchase_order_pages_scope_rows_totals_and_changes(client, operator, other):
    po, line, _, item = _admin_receipt(other, _other_bin(other))
    local = _po(1)
    base = "/api/admin/purchase-orders"
    number = _query("SELECT po_number FROM purchase_orders WHERE po_id=%s", (po,))[0][0]
    before = _state()
    for params in ({"q": number}, {"q": number, "include_archived": "true"}):
        result = client.get(base, query_string=params, headers=operator).get_json()
        assert result["total"] == 0 and result["purchase_orders"] == []
    for method, path, body in [
        ("GET", "", None),
        ("PUT", "", {"status": "OPEN"}),
        ("POST", "/close", {}),
        ("POST", "/reopen", {}),
        ("POST", "/lines", {"item_id": item, "quantity_ordered": 2}),
        ("PATCH", f"/lines/{line}", {"quantity_ordered": 5}),
        ("DELETE", f"/lines/{line}", None),
    ]:
        response = client.open(f"{base}/{po}{path}", headers=operator, method=method, json=body)
        assert response.status_code == 404
    denied = client.post(base, headers=operator, json={
        "po_number": uuid.uuid4().hex, "warehouse_id": other,
        "lines": [{"item_id": item, "quantity_ordered": 1}],
    })
    assert denied.status_code == 403
    assert _state() == before
    assert client.get(f"{base}/{local}", headers=operator).status_code == 200
    assert client.post(f"{base}/{local}/reopen", headers=operator, json={}).status_code == 200
    assert _query("SELECT status FROM purchase_orders WHERE po_id=%s", (local,)) == [("OPEN",)]


def test_late_cancellation_totals_credit_only_the_increase(client, operator):
    sid = _insert_so(status="PICKED")
    item = _insert_item()
    line = _insert_so_line(sid, item, qty_picked=2, status="PICKED")
    url = f"/api/admin/sales-orders/{sid}/cancel"
    assert client.post(url, headers=operator, json={}).status_code == 200
    for qty in (0, 1, 2):
        body = {"lines": [{"so_line_id": line, "quantity_in_hand": qty}]}
        assert client.post(url, headers=operator, json=body).status_code == 200
        assert _query("SELECT quantity_unconfirmed,quantity_cancel_returned FROM sales_order_lines"
                      " WHERE so_line_id=%s", (line,)) == [(2 - qty, qty)]
        assert _query("SELECT COALESCE(sum(quantity_on_hand),0) FROM inventory"
                      " WHERE item_id=%s AND bin_id=1", (item,)) == [(qty,)]
        settled = _state()
        assert client.post(url, headers=operator, json=body).status_code == 200
        assert _state() == settled
