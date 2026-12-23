"""Exercise admin changes and machine authentication across committed transactions."""
from contextlib import closing
from datetime import datetime, timezone
import os
import uuid

import psycopg2
import pytest

from middleware import auth_middleware
from services import token_cache


@pytest.fixture
def issued(client, auth_headers, monkeypatch):
    from tests import conftest
    # Do not reuse the suite's savepoint for an independent machine request.
    assert os.environ["DATABASE_URL"] == os.environ["TEST_DATABASE_URL"]
    monkeypatch.setattr(conftest.db, "SessionLocal", conftest._ORIGINAL_SESSION_LOCAL)
    token_cache.clear()
    res = client.post("/api/admin/tokens", headers=auth_headers, json={
        "token_name": f"lifecycle-{uuid.uuid4().hex[:10]}",
        "warehouse_ids": [1], "event_types": ["receipt.completed"], "endpoints": ["events.poll"],
    })
    assert res.status_code == 201
    body = res.get_json()
    try:
        yield body
    finally:
        with closing(psycopg2.connect(os.environ["TEST_DATABASE_URL"])) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM wms_tokens WHERE token_id=%s", (body["token_id"],))
            conn.commit()
        token_cache.clear()


def check_poll(machine, credential, expected, site=1):
    status = machine.get("/api/v1/events", query_string={"after": 0, "warehouse_id": site},
                       headers={"X-WMS-Token": credential}).status_code
    assert status == expected


def test_rotate_then_revoke(app, client, issued, auth_headers):
    machine = app.test_client()
    url = f"/api/admin/tokens/{issued['token_id']}"
    original = issued["token"]
    check_poll(machine, original, 200)
    check_poll(machine, original, 403, 2)
    rotation = client.post(url + "/rotate", headers=auth_headers)
    assert rotation.status_code == 200
    replacement = rotation.get_json()["token"]
    check_poll(machine, original, 401)
    check_poll(machine, replacement, 200)
    check_poll(machine, replacement, 403, 2)
    assert client.post(url + "/revoke", headers=auth_headers).status_code == 200
    check_poll(machine, replacement, 401)


@pytest.mark.parametrize("action", ["rotate", "revoke"])
def test_invalidation_during_lookup(app, client, issued, auth_headers, monkeypatch, action):
    machine = app.test_client()
    fetch = token_cache._fetch_by_hash

    def fetch_across_commit(key):
        row = fetch(key)
        monkeypatch.setattr(token_cache, "_fetch_by_hash", fetch)
        response = client.post(f"/api/admin/tokens/{issued['token_id']}/{action}", headers=auth_headers)
        assert response.status_code == 200
        return row

    monkeypatch.setattr(token_cache, "_fetch_by_hash", fetch_across_commit)
    check_poll(machine, issued["token"], 401)
    check_poll(machine, issued["token"], 401)


def test_expiry_is_exclusive_on_cache_hit(app, issued, monkeypatch):
    machine = app.test_client()
    check_poll(machine, issued["token"], 200)
    expiry = datetime.fromisoformat(issued["expires_at"])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            return expiry.astimezone(tz)

    monkeypatch.setattr(auth_middleware, "datetime", Clock)
    check_poll(machine, issued["token"], 401)


def _remote_api(pipe, delayed, release):
    """Spawn a separate app with no Redis and hold actual PG invalidations."""
    from app import create_app

    invalidate = token_cache._invalidate_token_id_local

    def hold(token_id):
        delayed.set()
        release.wait(60)
        invalidate(token_id)

    token_cache._invalidate_token_id_local = hold
    token_cache.start_invalidation_subscriber = lambda url: None
    remote = create_app().test_client()
    while True:
        request = pipe.recv()
        if request is None:
            break
        credential, site = request
        response = remote.get("/api/v1/events", query_string={"after": 0, "warehouse_id": site},
                              headers={"X-WMS-Token": credential})
        pipe.send(response.status_code)


def test_remote_worker_during_notification_delay(client, auth_headers, issued):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    delayed, release = ctx.Event(), ctx.Event()
    worker = ctx.Process(target=_remote_api, args=(child, delayed, release))
    worker.start()
    child.close()

    def status(credential, site=1):
        parent.send((credential, site))
        assert parent.poll(30), "remote API did not respond"
        return parent.recv()

    try:
        original = issued["token"]
        url = f"/api/admin/tokens/{issued['token_id']}"
        assert status(original) == 200
        assert status(original, 2) == 403
        rotation = client.post(url + "/rotate", headers=auth_headers)
        assert rotation.status_code == 200
        replacement = rotation.get_json()["token"]
        old_status = status(original)
        assert status(replacement) == 200
        assert status(replacement, 2) == 403
        # Change the grant without sending an admin invalidation. The remote
        # worker must see both the restriction and restoration immediately.
        with closing(psycopg2.connect(os.environ["TEST_DATABASE_URL"])) as conn, conn.cursor() as cur:
            conn.autocommit = True
            for sites, expected in [([], 403), ([1], 200)]:
                cur.execute("UPDATE wms_tokens SET warehouse_ids=%s WHERE token_id=%s",
                            (sites, issued["token_id"]))
                assert status(replacement) == expected
        assert client.post(url + "/revoke", headers=auth_headers).status_code == 200
        assert delayed.wait(5), "expected the PostgreSQL notification"
        revoked_status = status(replacement)
        assert (old_status, revoked_status) == (401, 401)
        release.set()
        assert status(replacement) == 401
    finally:
        release.set()
        if worker.is_alive():
            parent.send(None)
        parent.close()
        worker.join(5)
        if worker.is_alive():
            worker.terminate()
            worker.join()
