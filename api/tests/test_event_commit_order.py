"""Outbox readers must not lose an event whose transaction commits late.

event_id is drawn from the sequence at INSERT. Before migration 086 a reader
that delivered a higher id and advanced its cursor never saw a lower id that
committed afterwards. Every test here uses real commits, the shipped readers
and a new connection per read, then compares delivered identities to the
committed rows. Rows are keyed by aggregate_id because an event_id is only
final once its transaction commits.
"""

import json
import threading
import time
import uuid
from contextlib import closing

import psycopg2
import pytest
from sqlalchemy.orm import sessionmaker

import models.database as database
from _polling_helpers import DEFAULT_TEST_ENDPOINTS, hash_token
from services import token_cache
from services.events_service import emit_event
from services.snapshot_keeper import SnapshotKeeper
from services.webhook_dispatcher.dispatch import deliver_one
from services.webhook_dispatcher.http_client import HttpResponse
from test_webhook_dispatcher_dispatch import _make_subscription


AGGREGATE = "commit_order_test"
EVENT_TYPE = "receipt.completed"
GATE_S = 2.2  # readers hold events back for two seconds


@pytest.fixture(autouse=True)
def committed(_db_transaction, monkeypatch):
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=database.engine))
    monkeypatch.setenv("SENTRY_VALIDATE_EVENT_SCHEMAS", "false")
    sql(f"DELETE FROM integration_events WHERE aggregate_type = '{AGGREGATE}'")
    yield
    sql(f"DELETE FROM integration_events WHERE aggregate_type = '{AGGREGATE}'")


def sql(query, *args):
    with closing(psycopg2.connect(database.DATABASE_URL)) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(query, args or None)
            return cur.fetchall() if cur.description else None


class Writer:
    """One application transaction, left open until commit() or rollback()."""

    def __init__(self, *aggregate_ids, delta=0):
        self.db = sessionmaker(bind=database.engine)()
        for aggregate_id in aggregate_ids:
            self.emit(aggregate_id, delta)

    def emit(self, aggregate_id, delta=0):
        return emit_event(
            self.db, EVENT_TYPE, 1, AGGREGATE, aggregate_id, uuid.uuid4(), 1,
            uuid.uuid4(), {"key": aggregate_id, "delta": delta},
        )

    def commit(self):
        self.db.commit()
        self.db.close()

    def rollback(self):
        self.db.rollback()
        self.db.close()


def committed_rows():
    return sql(
        "SELECT aggregate_id, event_id FROM integration_events "
        " WHERE aggregate_type = %s ORDER BY event_id", AGGREGATE,
    )


def horizon():
    return sql("SELECT COALESCE(MAX(event_id), 0) FROM integration_events")[0][0]


@pytest.fixture()
def token():
    plaintext = f"commit-order-{uuid.uuid4()}"
    token_id = sql(
        "INSERT INTO wms_tokens (token_name, token_hash, warehouse_ids, event_types, endpoints)"
        " VALUES (%s, %s, '{1}', %s, %s) RETURNING token_id",
        plaintext, hash_token(plaintext), [EVENT_TYPE], list(DEFAULT_TEST_ENDPOINTS),
    )[0][0]
    token_cache.clear()
    yield {"X-WMS-Token": plaintext}
    sql("DELETE FROM snapshot_scans WHERE created_by_token_id = %s", token_id)
    sql("DELETE FROM wms_tokens WHERE token_id = %s", token_id)
    token_cache.clear()


class Poller:
    """An existing consumer: stores next_cursor and ignores ids at or below
    its watermark, as docs/api/webhooks.md has always told it to."""

    def __init__(self, client, headers, after):
        self.client, self.headers, self.cursor = client, headers, after
        self.watermark = after
        self.received, self.applied = [], []

    def poll(self):
        body = self.client.get(
            f"/api/v1/events?after={self.cursor}", headers=self.headers).get_json()
        self.cursor = body["next_cursor"]
        self.accept(body["events"])
        return body["events"]

    def accept(self, events):
        for event in events:
            self.received.append(event["data"]["key"])
            if event["event_id"] > self.watermark:
                self.watermark = event["event_id"]
                self.applied.append(event["data"]["key"])


class GroupPoller(Poller):
    """The same consumer with its cursor held by the server."""

    def __init__(self, client, headers, after):
        super().__init__(client, headers, after)
        self.group = f"commit-order-{uuid.uuid4().hex[:12]}"
        sql("INSERT INTO connectors (connector_id, display_name) VALUES (%s, 'Fixture')", self.group)
        sql("INSERT INTO consumer_groups (consumer_group_id, connector_id, last_cursor)"
            " VALUES (%s, %s, %s)", self.group, self.group, after)

    def poll(self):
        body = self.client.get(
            f"/api/v1/events?consumer_group={self.group}", headers=self.headers).get_json()
        self.accept(body["events"])
        ack = self.client.post("/api/v1/events/ack", headers=self.headers, json={
            "consumer_group": self.group, "cursor": body["next_cursor"]})
        assert ack.status_code == 200, ack.get_json()
        return body["events"]

    def close(self):
        sql("DELETE FROM consumer_groups WHERE consumer_group_id = %s", self.group)
        sql("DELETE FROM connectors WHERE connector_id = %s", self.group)


class Endpoint(Poller):
    """Webhook consumer. send() is the only stubbed part of delivery."""

    def __init__(self, after):
        super().__init__(None, None, after)
        self.subscription_id, _, self.cleanup = _make_subscription(
            subscription_filter={"event_types": [EVENT_TYPE], "warehouse_ids": [1]})
        sql("UPDATE webhook_subscriptions SET last_delivered_event_id = %s"
            " WHERE subscription_id = %s", after, self.subscription_id)

    def send(self, body, **_):
        self.accept([json.loads(body)])
        return HttpResponse(status_code=200, error_kind=None, error_detail=None)

    def poll(self):
        with closing(psycopg2.connect(database.DATABASE_URL)) as conn:
            while deliver_one(conn, self.subscription_id, self):
                pass


@pytest.fixture(params=["client_cursor", "consumer_group", "webhook"])
def consumer(request, client, token):
    after = horizon()
    if request.param == "client_cursor":
        yield Poller(client, token, after)
    elif request.param == "consumer_group":
        reader = GroupPoller(client, token, after)
        yield reader
        reader.close()
    else:
        reader = Endpoint(after)
        yield reader
        reader.cleanup()


def test_late_commit_reaches_a_reader_that_already_advanced(consumer):
    late = Writer(1, 2)
    Writer(3).commit()
    time.sleep(GATE_S)
    consumer.poll()
    assert consumer.received == [3]

    late.commit()
    time.sleep(GATE_S)
    consumer.poll()
    consumer.poll()

    committed = [key for key, _ in committed_rows()]
    assert consumer.received == committed == [3, 1, 2]
    assert consumer.applied == committed, "a watermark consumer must not discard the late event"


def test_rolled_back_writer_does_not_hold_readers(consumer):
    abandoned = Writer(1)
    Writer(2).commit()
    time.sleep(GATE_S)
    consumer.poll()
    abandoned.rollback()
    Writer(3).commit()
    time.sleep(GATE_S)
    consumer.poll()
    assert consumer.received == consumer.applied == [2, 3]


def test_redelivery_has_one_effect(client, token):
    start = horizon()
    late = Writer(1)
    Writer(2).commit()
    late.commit()
    time.sleep(GATE_S)
    endpoint = Endpoint(start)
    try:
        endpoint.poll()
        sql("INSERT INTO webhook_deliveries (subscription_id, event_id, attempt_number,"
            " status, scheduled_at, secret_generation)"
            " SELECT subscription_id, event_id, 1, 'pending', NOW(), 1"
            "   FROM webhook_deliveries WHERE subscription_id = %s", endpoint.subscription_id)
        endpoint.poll()
        assert sorted(endpoint.received) == [1, 1, 2, 2]
        assert endpoint.applied == [2, 1]
    finally:
        endpoint.cleanup()

    poller = Poller(client, token, start)
    poller.poll()
    poller.cursor = start
    poller.poll()
    assert poller.received == [2, 1, 2, 1]
    assert poller.applied == [2, 1]


def test_snapshot_boundary_matches_its_rows(client, token):
    """Baseline plus the events after snapshot_event_id equals stock on hand.

    One writer is open while the snapshot is taken and one committed inside
    the two-second gate. Neither may be missed or counted twice.
    """
    def move(writer, inventory_id, delta):
        writer.db.connection().exec_driver_sql(
            "UPDATE inventory SET quantity_on_hand = quantity_on_hand + %s"
            " WHERE inventory_id = %s", (delta, inventory_id))

    def on_hand():
        return sql("SELECT SUM(quantity_on_hand) FROM inventory WHERE warehouse_id = 1")[0][0]

    seeded = sql("SELECT inventory_id, quantity_on_hand FROM inventory"
                 " WHERE warehouse_id = 1 ORDER BY 1 LIMIT 2")
    (row_id, _), (other_id, _) = seeded
    before = on_hand()
    keeper = SnapshotKeeper(heartbeat_file="/tmp/keeper-commit-order")
    stop = threading.Event()

    def keep():
        while not stop.is_set():
            keeper._promote_pending()
            keeper._reap_completed_or_timed_out()
            time.sleep(0.05)

    thread = threading.Thread(target=keep)
    late = Writer(1, delta=100)
    move(late, other_id, 100)
    try:
        old = Writer(2, delta=10)
        move(old, row_id, 10)
        old.commit()
        time.sleep(GATE_S)
        recent = Writer(3, delta=1)
        move(recent, row_id, 1)
        recent.commit()

        thread.start()
        response = client.get("/api/v1/snapshot/inventory?warehouse_id=1&limit=2000", headers=token)
        body = response.get_json()
        assert response.status_code == 200, body
        assert body["next_cursor"] is None
        baseline = sum(r["quantity_on_hand"] for r in body["rows"])
        assert baseline == before + 11

        late.commit()
        time.sleep(GATE_S)
        poller = Poller(client, token, body["snapshot_event_id"])
        deltas = [e["data"]["delta"] for e in poller.poll()]
        assert deltas == [100]
        assert baseline + sum(deltas) == on_hand() == before + 111
    finally:
        stop.set()
        if thread.ident:
            thread.join()
        keeper._graceful_shutdown()
        late.db.close()
        for inventory_id, quantity in seeded:
            sql("UPDATE inventory SET quantity_on_hand = %s WHERE inventory_id = %s",
                quantity, inventory_id)


def test_publication_waits_for_the_previous_commit():
    """A final id is never visible while a lower final id is uncommitted."""
    first, second = Writer(1), Writer(2)
    first.db.connection().exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
    thread = threading.Thread(target=second.commit)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not sql("SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
                      " AND wait_event_type = 'Lock' AND wait_event = 'advisory'"):
            assert time.monotonic() < deadline, "the second commit did not wait"
            time.sleep(0.02)
        assert committed_rows() == []
    finally:
        first.commit()
        thread.join(5)
    assert [key for key, _ in committed_rows()] == [1, 2]


def test_repeatable_read_writer_is_published_in_commit_order():
    late = Writer()
    late.db.connection().exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    late.emit(1)
    Writer(2).commit()
    late.commit()
    assert [key for key, _ in committed_rows()] == [2, 1]


def test_clock_stepping_back_does_not_expose_a_gap(client, token):
    start = horizon()
    Writer(1).commit()
    sql("UPDATE integration_events SET visible_at = clock_timestamp() + INTERVAL '2 seconds'"
        " WHERE aggregate_type = %s", AGGREGATE)
    Writer(2).commit()
    poller = Poller(client, token, start)
    deadline = time.monotonic() + 8
    while len(poller.received) < 2 and time.monotonic() < deadline:
        poller.poll()
        time.sleep(0.2)
    assert poller.received == [1, 2]


def test_uncontended_event_keeps_its_inserted_id():
    writer = Writer()
    provisional = writer.emit(1)
    writer.commit()
    assert committed_rows() == [(1, provisional)]


def test_sequence_does_not_preallocate():
    """A cached sequence hands out blocks, which breaks commit order."""
    assert sql("SELECT seqcache FROM pg_sequence WHERE seqrelid ="
               " 'integration_events_event_id_seq'::regclass") == [(1,)]


def test_repeatable_read_across_backward_clock_step(consumer):
    late = Writer()
    late.db.connection().exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    late.emit(2)
    Writer(1).commit()
    sql("UPDATE integration_events SET visible_at = clock_timestamp() + INTERVAL '3 seconds'"
        " WHERE aggregate_type = %s", AGGREGATE)
    late.commit()
    assert [key for key, _ in committed_rows()] == [1, 2]
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline and len(consumer.received) < 2:
        consumer.poll()
        time.sleep(0.2)
    assert consumer.received == [1, 2]
    assert consumer.applied == [1, 2]
