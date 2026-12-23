"""Run inside the disposable API container. Replace only the outbound HTTP transport."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import psycopg2
from services.webhook_dispatcher import dispatch, main, signing

URL = os.environ["DATABASE_URL"]
SECRET = os.environ["FIXTURE_SECRET"].encode()
LEDGER = "/receiver/effects.sqlite"
phase = sys.argv[1]


def query(statement, params=()):
    conn = psycopg2.connect(URL)
    try:
        with conn, conn.cursor() as cursor:
            cursor.execute(statement, params)
            return cursor.fetchall() if cursor.description else []
    finally:
        conn.close()


def receive(
    self, *, body, timestamp, signature, event_id, signed_body_for_assertion, **kwargs
):
    assert body == signed_body_for_assertion
    assert (
        signing.verify_signature(
            timestamp, body, signature, [signing.SecretMaterial(SECRET, generation=1)]
        )
        == 1
    )
    envelope = json.loads(body)
    assert (
        envelope["event_id"] == event_id
        and envelope["event_type"] == "receipt.completed"
    )
    with sqlite3.connect(LEDGER) as db:
        db.execute("INSERT INTO attempts VALUES (?)", (event_id,))
        db.execute("INSERT OR IGNORE INTO effects VALUES (?,?)", (event_id, body))
        assert (
            db.execute("SELECT body FROM effects WHERE id=?", (event_id,)).fetchone()[0]
            == body
        )
    if phase == "crash":
        # Receiver committed. No acknowledgement or sender cursor update.
        os._exit(73)
    return SimpleNamespace(status_code=204, error_kind=None, error_detail=None)


def ledger():
    with sqlite3.connect(LEDGER) as db:
        return [
            row[0] for row in db.execute("SELECT id FROM attempts ORDER BY rowid")
        ], [row[0] for row in db.execute("SELECT id FROM effects ORDER BY id")]


def send_receipt(client, headers, key, quantity=1):
    body = {"po_id": 1, "items": [{"item_id": 1, "quantity": quantity, "bin_id": 1}]}
    if key:
        body["idempotency_key"] = key
    return client.post("/api/receiving/receive", headers=headers, json=body)


def balances():
    return query("""SELECT (SELECT count(*) FROM item_receipts),
        (SELECT sum(quantity_on_hand) FROM inventory WHERE bin_id=1 AND item_id=1),
        (SELECT quantity_received FROM purchase_order_lines WHERE po_id=1 AND item_id=1),
        (SELECT count(*) FROM integration_events WHERE event_type='receipt.completed'),
        (SELECT count(*) FROM receiving_commands WHERE response IS NOT NULL)""")[0]


def run():
    assert query(
        "SELECT current_user,rolsuper FROM pg_roles WHERE rolname=current_user"
    ) == [("warehouse_owner", False)]
    try:
        psycopg2.connect(URL, password="incorrect").close()
    except psycopg2.OperationalError as exc:
        assert "password authentication failed" in str(exc)
    else:
        raise AssertionError("PostgreSQL accepted an invalid password")
    from app import create_app

    client = create_app().test_client()
    login = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": os.environ["FIXTURE_PASSWORD"]},
    )
    assert login.status_code == 200, login.status_code
    headers = {"Authorization": "Bearer " + login.get_json()["token"]}
    key = os.environ["COMMAND_KEY"]
    if phase == "old":
        response = send_receipt(client, headers, key)
        assert response.status_code == 400 and response.json["details"][0]["loc"] == [
            "idempotency_key"
        ]
        assert query("SELECT count(*) FROM item_receipts") == [(0,)]
        assert send_receipt(client, headers, None).status_code == 200
        assert balances() == (1, 1, 1, 1, 0)
        print(
            "v1.37 API on upgraded schema rejected keyed payload and accepted legacy request."
        )
        return
    if phase == "legacy":
        response = send_receipt(client, headers, None)
        assert response.status_code == 200 and balances() == (1, 1, 1, 1, 0)
        print(
            "Legacy unkeyed request accepted once. No replay record. Do not retry blindly."
        )
        return
    if phase == "before":
        with sqlite3.connect(LEDGER) as db:
            db.executescript(
                "CREATE TABLE attempts(id INTEGER); CREATE TABLE effects(id INTEGER PRIMARY KEY, body BLOB);"
            )
        query(
            "INSERT INTO connectors(connector_id,display_name) VALUES ('trial','Trial')"
        )
        sub = query("""INSERT INTO webhook_subscriptions(connector_id,display_name,delivery_url)
                    VALUES ('trial','Trial','https://restore.invalid/receipt') RETURNING subscription_id""")[
            0
        ][0]
        query(
            "INSERT INTO webhook_secrets(subscription_id,generation,secret_ciphertext) VALUES (%s,1,%s)",
            (sub, signing._get_fernet().encrypt(SECRET)),
        )
        assert send_receipt(client, headers, key).status_code == 200
        assert balances() == (1, 1, 1, 1, 1)
        crash = subprocess.run(
            [sys.executable, __file__, "crash"], check=False, timeout=45
        )
        assert crash.returncode == 73, crash.returncode
    first = query(
        "SELECT event_id FROM integration_events WHERE event_type='receipt.completed'"
    )[0][0]
    assert query(
        "SELECT event_id,d.status,last_delivered_event_id FROM webhook_deliveries d JOIN "
        "webhook_subscriptions s USING(subscription_id)"
    ) == [(first, "in_flight", 0)]
    assert ledger() == ([first], [first])
    assert balances() == (1, 1, 1, 1, 1)
    print(
        phase, "receiver accepted event, sender in_flight, cursor zero, one stock unit"
    )
    if phase == "before":
        return
    original = query("SELECT receipt_id FROM item_receipts")[0][0]
    retry = send_receipt(client, headers, key)
    assert (
        retry.status_code == 200
        and retry.json["replayed"]
        and retry.json["receipt_ids"] == [original]
    )
    assert send_receipt(client, headers, key, 2).status_code == 409
    assert balances() == (1, 1, 1, 1, 1)
    print(
        "Prior key returned original receipt. Changed quantity rejected. Balances unchanged."
    )
    assert send_receipt(client, headers, os.environ["NEXT_KEY"]).status_code == 200
    assert balances() == (2, 2, 2, 2, 2)
    second = query("SELECT max(event_id) FROM integration_events")[0][0]
    assert second > first
    worker = subprocess.Popen([sys.executable, __file__, "resume"])
    try:
        for _ in range(150):
            assert worker.poll() is None
            if query("SELECT last_delivered_event_id FROM webhook_subscriptions") == [
                (second,)
            ]:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("dispatcher failed to catch up")
    finally:
        worker.terminate()
        worker.wait(timeout=40)
    assert worker.returncode == 0, worker.returncode
    assert ledger() == ([first, first, second], [first, second])
    assert query(
        "SELECT event_id,status FROM webhook_deliveries ORDER BY event_id"
    ) == [(first, "succeeded"), (second, "succeeded")]
    assert balances() == (2, 2, 2, 2, 2)
    print(
        "One replacement dispatcher. Three sends, two distinct effects. Both deliveries succeeded, cursor caught up."
    )


if phase in ("crash", "resume"):
    URL = os.environ["DISPATCHER_DATABASE_URL"]
    assert query("SELECT current_user,has_table_privilege('inventory','UPDATE')") == [
        ("sentry_dispatcher", False)
    ]
    os.environ["DATABASE_URL"] = URL
    from services.webhook_dispatcher.dispatcher_health import HealthMonitor

    assert query(
        "SELECT has_table_privilege('notification_webhooks','SELECT'), "
        "has_any_column_privilege('webhook_secrets','UPDATE')"
    ) == [(False, False)]
    assert query("SELECT count(*) FROM dispatcher_alert_destinations") == [(1,)]
    assert HealthMonitor(URL).run_checks() == []
    dispatch.HttpClient.send = receive
    main()
else:
    run()
