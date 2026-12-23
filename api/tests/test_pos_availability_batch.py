"""POST /api/v1/pos/availability-batch contract.

Each SKU must follow GET /api/v1/pos/availability: same quantity, and
omitted exactly where that endpoint answers 404.
"""

import uuid

import pytest
from sqlalchemy import event

import models.database as db
from _wms_token_helpers import delete_token, insert_token
from db_test_context import get_raw_connection
from services import token_cache
from services.rate_limit import limiter

URL = "/api/v1/pos/availability-batch"


@pytest.fixture(autouse=True)
def _fresh_token_cache():
    token_cache.clear()
    yield
    token_cache.clear()


@pytest.fixture()
def make_token(seed_data):
    ids = []

    def _make(warehouse_ids, **overrides):
        plaintext = f"pos-batch-{uuid.uuid4()}"
        kwargs = {
            "event_types": [],
            "inbound_resources": [],
            "endpoints": ["pos.dispatch"],
            **overrides,
        }
        ids.append(
            insert_token(plaintext=plaintext, warehouse_ids=warehouse_ids, **kwargs)
        )
        return {"X-WMS-Token": plaintext}

    yield _make
    for token_id in ids:
        delete_token(token_id)


def _exec(sql, params):
    cur = get_raw_connection().cursor()
    cur.execute(sql, params)
    value = cur.fetchone()[0]
    cur.close()
    return value


def _warehouse():
    code = f"b-{uuid.uuid4().hex[:8]}"
    return _exec(
        "INSERT INTO warehouses (warehouse_code, warehouse_name) "
        "VALUES (%s, %s) RETURNING warehouse_id",
        (code, code),
    )


def _bin(warehouse_id):
    code = f"B-{uuid.uuid4().hex[:8]}"
    return _exec(
        "INSERT INTO bins (zone_id, warehouse_id, bin_code, bin_barcode, external_id) "
        "VALUES (1, %s, %s, %s, %s) RETURNING bin_id",
        (warehouse_id, code, code, str(uuid.uuid4())),
    )


def _item(name="Batch Item", is_active=True):
    sku = f"BATCH-{uuid.uuid4().hex[:8]}"
    item_id = _exec(
        "INSERT INTO items (sku, item_name, is_active, external_id) "
        "VALUES (%s, %s, %s, %s) RETURNING item_id",
        (sku, name, is_active, str(uuid.uuid4())),
    )
    return sku, item_id


def _stock(item_id, bin_id, warehouse_id, on_hand, allocated=0, lot=None):
    _exec(
        "INSERT INTO inventory (item_id, bin_id, warehouse_id, quantity_on_hand, "
        "quantity_allocated, lot_number) VALUES (%s, %s, %s, %s, %s, %s) "
        "RETURNING inventory_id",
        (item_id, bin_id, warehouse_id, on_hand, allocated, lot),
    )


def _quantities(resp):
    assert resp.status_code == 200, resp.get_json()
    return {i["sku"]: i["qty_available"] for i in resp.get_json()["items"]}


def _single(client, headers, sku):
    """The single endpoint's total, or None where it answers 404."""
    resp = client.get(f"/api/v1/pos/availability?sku={sku}", headers=headers)
    if resp.status_code == 404:
        return None
    assert resp.status_code == 200
    return sum(w["qty_available"] for w in resp.get_json()["availability"])


class TestAuth:
    def test_missing_token_returns_401(self, client, seed_data):
        assert client.post(URL, json={"skus": ["TST-001"]}).status_code == 401

    @pytest.mark.parametrize(
        "overrides", [{"endpoints": ["events.poll"]}, {"event_types": ["ship.confirmed"]}]
    )
    def test_non_pos_token_returns_403(self, client, make_token, overrides):
        headers = make_token([1], **overrides)
        resp = client.post(URL, json={"skus": ["TST-001"]}, headers=headers)
        assert resp.status_code == 403


class TestQuantities:
    def test_response_shape_and_header(self, client, make_token):
        resp = client.post(URL, json={"skus": ["TST-001"]}, headers=make_token([1]))
        assert resp.status_code == 200
        assert resp.headers["X-Sentry-Canonical-Model"] == "DRAFT-v1"
        body = resp.get_json()
        assert set(body) == {"items"}
        [item] = body["items"]
        assert set(item) == {"sku", "name", "qty_available"}
        assert item["sku"] == "TST-001"
        assert item["name"]
        assert item["qty_available"] == 50

    def test_matches_single_endpoint_for_every_stock_shape(self, client, make_token):
        wh_a, wh_b, hidden = _warehouse(), _warehouse(), _warehouse()
        a1, a2, b1, h1 = _bin(wh_a), _bin(wh_a), _bin(wh_b), _bin(hidden)
        headers = make_token([wh_a, wh_b])
        expected = {}

        sku, item = _item()  # summed over bins and warehouses, hidden excluded
        _stock(item, a1, wh_a, 10, 3)
        _stock(item, a2, wh_a, 4)
        _stock(item, b1, wh_b, 5)
        _stock(item, h1, hidden, 100)
        expected[sku] = 16

        sku, item = _item()  # an over-allocated bin does not reduce another
        _stock(item, a1, wh_a, 2, 7)
        _stock(item, b1, wh_b, 6)
        expected[sku] = 6

        sku, item = _item()  # lots net within one bin
        _stock(item, a1, wh_a, 8, 0, "L1")
        _stock(item, a1, wh_a, 0, 3, "L2")
        expected[sku] = 5

        sku, item = _item()  # fully allocated in scope, nothing elsewhere
        _stock(item, a1, wh_a, 9, 9)
        expected[sku] = 0

        sku, item = _item()  # empty bins on both sides of the scope
        _stock(item, a1, wh_a, 0)
        _stock(item, h1, hidden, 0)
        expected[sku] = 0

        sku, _ = _item()  # no inventory rows at all
        expected[sku] = 0

        sku, item = _item()  # out-of-scope stock only
        _stock(item, h1, hidden, 7)
        expected[sku] = None

        sku, item = _item()  # empty in scope, stocked out of scope
        _stock(item, a1, wh_a, 0)
        _stock(item, h1, hidden, 7)
        expected[sku] = None

        sku, item = _item()  # one hidden lot has stock though its bin nets to 0
        _stock(item, h1, hidden, 5, 0, "L1")
        _stock(item, h1, hidden, 0, 5, "L2")
        expected[sku] = None

        sku, item = _item(is_active=False)
        _stock(item, a1, wh_a, 5)
        expected[sku] = None

        got = _quantities(client.post(URL, json={"skus": list(expected)}, headers=headers))
        assert got == {k: v for k, v in expected.items() if v is not None}
        assert {s: _single(client, headers, s) for s in expected} == expected


class TestScope:
    def test_unknown_and_out_of_scope_are_indistinguishable(self, client, make_token):
        hidden = _warehouse()
        sku, item = _item()
        _stock(item, _bin(hidden), hidden, 7)
        headers = make_token([1])
        out_of_scope = client.post(URL, json={"skus": [sku]}, headers=headers)
        unknown = client.post(URL, json={"skus": ["NEVER-EXISTED"]}, headers=headers)
        assert out_of_scope.status_code == unknown.status_code == 200
        assert out_of_scope.data == unknown.data
        assert out_of_scope.get_json() == {"items": []}

    def test_omission_leaves_visible_items(self, client, make_token):
        resp = client.post(
            URL, json={"skus": ["NEVER-EXISTED", "TST-001"]}, headers=make_token([1])
        )
        assert _quantities(resp) == {"TST-001": 50}

    def test_token_without_warehouses_sees_nothing(self, client, make_token):
        headers = make_token([1])
        # insert_token maps [] to [1], so empty the cached row's scope.
        client.post(URL, json={"skus": ["TST-001"]}, headers=headers)
        from middleware.auth_middleware import _hash_token

        row = token_cache.get_by_hash(_hash_token(headers["X-WMS-Token"]))
        row["warehouse_ids"] = []
        resp = client.post(URL, json={"skus": ["TST-001"]}, headers=headers)
        assert _quantities(resp) == {}


class TestDuplicatesAndOrder:
    def test_duplicates_collapse_to_first_position(self, client, make_token):
        resp = client.post(
            URL,
            json={"skus": ["TST-002", "TST-001", "TST-002", "TST-001"]},
            headers=make_token([1]),
        )
        assert [i["sku"] for i in resp.get_json()["items"]] == ["TST-002", "TST-001"]
        assert _quantities(resp)["TST-001"] == 50


class TestCapAndMalformed:
    def test_32_accepted_33_rejected(self, client, make_token):
        headers = make_token([1])
        skus = [f"NOPE-{n}" for n in range(33)]
        assert client.post(URL, json={"skus": skus[:32]}, headers=headers).status_code == 200
        resp = client.post(URL, json={"skus": skus}, headers=headers)
        assert resp.status_code == 422
        assert resp.get_json()["error_kind"] == "invalid_body"

    def test_cap_counts_duplicates(self, client, make_token):
        resp = client.post(URL, json={"skus": ["TST-001"] * 33}, headers=make_token([1]))
        assert resp.status_code == 422

    def test_sku_length_boundary_matches_single_endpoint(self, client, make_token):
        headers = make_token([1])
        assert _quantities(client.post(URL, json={"skus": ["A" * 64]}, headers=headers)) == {}
        assert client.post(URL, json={"skus": ["A" * 65]}, headers=headers).status_code == 422

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            [],
            None,
            "TST-001",
            {"skus": None},
            {"skus": []},
            {"skus": "TST-001"},
            {"skus": {"TST-001": 1}},
            {"skus": [1]},
            {"skus": [None]},
            {"skus": [["TST-001"]]},
            {"skus": [""]},
            {"skus": ["has space"]},
            {"skus": ["TST-001\n"]},
            {"skus": ["TST-001\x00"]},
            {"skus": ["TST-001", "bad@sku"]},
            {"skus": ["TST-001"], "warehouse_ids": [2]},
        ],
    )
    def test_malformed_body_returns_422(self, client, make_token, payload):
        resp = client.post(URL, json=payload, headers=make_token([1]))
        assert resp.status_code == 422
        assert resp.get_json()["error_kind"] == "invalid_body"
        assert resp.headers["X-Sentry-Canonical-Model"] == "DRAFT-v1"

    @pytest.mark.parametrize(
        "data,content_type",
        [
            (b"{not json", "application/json"),
            (b"", "application/json"),
            (b"\xff\xfe", "application/json"),
            (b'{"skus": ["TST-001"]}', "text/plain"),
        ],
    )
    def test_non_json_body_returns_422(self, client, make_token, data, content_type):
        resp = client.post(
            URL, data=data, content_type=content_type, headers=make_token([1])
        )
        assert resp.status_code == 422

    def test_oversized_body_returns_413(self, client, make_token, monkeypatch):
        monkeypatch.setenv("SENTRY_POS_MAX_BODY_KB", "16")
        resp = client.post(
            URL, data=b" " * (16 * 1024 + 1), content_type="application/json",
            headers=make_token([1]),
        )
        assert resp.status_code == 413


class TestCost:
    def test_full_batch_is_one_query(self, client, make_token):
        skus = [_item()[0] for _ in range(32)]
        headers = make_token([1])
        client.post(URL, json={"skus": skus[:1]}, headers=headers)  # warm token cache

        statements = []

        def _record(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", _record)
        try:
            resp = client.post(URL, json={"skus": skus}, headers=headers)
        finally:
            event.remove(db.engine, "before_cursor_execute", _record)
        assert len(_quantities(resp)) == 32
        reads = [s for s in statements if "inventory" in s or "items" in s]
        assert len(reads) == 1, statements

    def test_full_batch_spends_one_rate_limit_charge(
        self, client, make_token, monkeypatch
    ):
        headers = make_token([1])
        charges = []
        real_incr = limiter._storage.incr

        def _incr(key, expiry, amount=1, **kwargs):
            charges.append((key, amount))
            return real_incr(key, expiry, amount=amount, **kwargs)

        monkeypatch.setattr(limiter._storage, "incr", _incr)
        skus = [f"NOPE-{n}" for n in range(32)]
        assert client.post(URL, json={"skus": skus}, headers=headers).status_code == 200
        route_charges = [c for c in charges if "pos.availability_batch/120/" in c[0]]
        assert [amount for _, amount in route_charges] == [1], charges
