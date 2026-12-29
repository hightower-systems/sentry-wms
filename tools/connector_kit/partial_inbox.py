"""Offline reference subscriber for a single dispatch followed by remainder cancellation."""
import hashlib
import json
import sqlite3
from contextlib import closing

KINDS = ("ship.partial", "ship.remainder_cancelled")
FIELDS = ("quantity_ordered", "quantity_shipped", "quantity_cancelled", "quantity_remaining")


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


class Inbox:
    def __init__(self, path, site, store, order, line, ordered):
        self.path = path
        self.scope = json.dumps([site, store, order, line])
        self.ordered = ordered
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS inbox(
                scope TEXT, revision INTEGER, fingerprint TEXT, ordered INTEGER,
                shipped INTEGER, PRIMARY KEY(scope, revision))""")

    def state(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT revision, ordered, shipped FROM inbox WHERE scope=? ORDER BY revision",
                              (self.scope,)).fetchall()
        if any(row[1] != self.ordered for row in rows):
            raise ValueError("order changed")
        if not rows:
            return "awaiting dispatch"
        if rows[0][0] == 2:
            return "missing dispatch; request backfill"
        return "closed partial" if len(rows) == 2 else "remainder reserved"

    def _validate(self, event):
        if ("payload" in event) == ("data" in event):
            raise ValueError("ambiguous envelope")
        p = event.get("payload", event.get("data"))
        if not isinstance(p, dict) or event.get("aggregate_type") != "sales_order":
            raise ValueError("invalid envelope")
        ids = [p.get(k) for k in ("source_system", "sales_order_external_id", "external_line_id")]
        if json.dumps([event.get("warehouse_id"), *ids]) != self.scope:
            raise ValueError("outside subscription")
        rev = p.get("revision")
        if (type(event.get("event_version")) is not int or event["event_version"] != 1
                or type(rev) is not int or rev not in (1, 2) or event.get("event_type") != KINDS[rev-1]
                or not isinstance(p.get("operation_id"), str) or not p["operation_id"].strip()):
            raise ValueError("unknown operation")
        values = [p.get(k) for k in FIELDS]
        ordered, shipped, cancelled, remaining = values
        if (any(type(n) is not int or n < 0 for n in values) or ordered != self.ordered
                or not 0 < shipped < ordered or shipped + cancelled + remaining != ordered
                or (cancelled if rev == 1 else remaining) != 0):
            raise ValueError("inconsistent quantities")
        digest = fingerprint(p)
        return rev, digest, ordered, shipped

    def _record(self, db, record):
        rev, digest, ordered, shipped = record
        for old_rev, old_digest, total, sent in db.execute(
                "SELECT revision, fingerprint, ordered, shipped FROM inbox WHERE scope=?", (self.scope,)):
            if (total, sent) != (ordered, shipped) or (old_rev == rev and old_digest != digest):
                raise ValueError("conflicting delivery; reconcile")
            if old_rev == rev:
                return False
        db.execute("INSERT INTO inbox VALUES (?,?,?,?,?)", (self.scope, rev, digest, ordered, shipped))
        return True

    def receive(self, event):
        record = self._validate(event)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._record(db, record)

    def recover(self, get):
        """Check a known partial line against a complete, authenticated snapshot."""
        site, source, order, line = json.loads(self.scope)
        code, body = get("/api/v1/events/partial-history", {
            "warehouse_id": site, "source_system": source,
            "external_id": order, "external_line_id": line,
        })
        if code != 200 or not isinstance(body, dict):
            raise ValueError("history unavailable; reconcile")
        events = body.get("events")
        status = body.get("status")
        lengths = {"PARTIALLY_SHIPPED": 1, "CLOSED_PARTIAL": 2}
        count = lengths.get(status, 0) if isinstance(status, str) else 0
        if not count or not isinstance(events, list) or len(events) != count:
            raise ValueError("incomplete history; reconcile")
        records = []
        for revision, event in enumerate(events, 1):
            if not isinstance(event, dict) or "data" not in event:
                raise ValueError("expected polling envelope")
            record = self._validate(event)
            if record[0] != revision:
                raise ValueError("out of sequence; reconcile")
            records.append(record)
        # Fetch first. Recheck local evidence under the write lock in case
        # another delivery committed during the network call.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM inbox WHERE scope=? AND revision>?",
                          (self.scope, count)).fetchone():
                raise ValueError("warehouse behind inbox; reconcile")
            return sum(self._record(db, record) for record in records)

    def deliver(self, event, get):
        """Persist first so an interrupted lookup leaves a recoverable gap."""
        self.receive(event)
        if self.state().startswith("missing dispatch"):
            self.recover(get)
        return self.state()
