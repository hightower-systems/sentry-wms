"""A local store that owns order and cancellation intent. It never opens a socket."""
import json
import sqlite3

from contract import NotSent, OutcomeUnknown, canonical, envelope, fingerprint, validate

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (position INTEGER PRIMARY KEY, event TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS lines (
    order_id TEXT, line_id TEXT, ordered INTEGER NOT NULL,
    cancelled INTEGER NOT NULL DEFAULT 0, fulfilled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (order_id, line_id));
CREATE TABLE IF NOT EXISTS writes (
    connector TEXT, store TEXT, location TEXT, direction TEXT, operation_id TEXT,
    fingerprint TEXT NOT NULL, request TEXT NOT NULL, outcome TEXT NOT NULL,
    PRIMARY KEY (connector, store, location, direction, operation_id));
CREATE TABLE IF NOT EXISTS channel (
    variant TEXT PRIMARY KEY, quantity INTEGER, version INTEGER NOT NULL);
"""


class Crash(BaseException):
    """Stands in for the adapter process dying during a request."""


class FakeStore:
    def __init__(self, mapping, path=":memory:"):
        self.mapping = mapping
        self.connected = True
        self.faults = []  # next sends: lose_request, lose_response, crash_before, crash_after
        self.lookup_unknown = False
        self.sends = []
        self.db = sqlite3.connect(path)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA synchronous = OFF")  # a test double; the adapter keeps full sync
            self.db.executescript(SCHEMA)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO channel VALUES (?, NULL, 0)", (mapping["variant"],))
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    # Merchant actions

    def place(self, order_id, *lines):
        """Each line is (line_id, quantity) or (line_id, quantity, variant)."""
        lines = [(*line, self.mapping["variant"])[:3] for line in lines]
        with self.db:
            self.db.execute("INSERT INTO orders VALUES (?, 1)", (order_id,))
            self.db.executemany("INSERT INTO lines (order_id, line_id, ordered) VALUES (?, ?, ?)",
                                [(order_id, line_id, quantity) for line_id, quantity, _ in lines])
            return self._emit("order.placed", {"order_id": order_id, "order_version": 1, "lines": [
                {"line_id": line_id, "variant": variant, "quantity": quantity}
                for line_id, quantity, variant in lines]})

    def cancel(self, order_id, line_id, quantity):
        with self.db:
            changed = self.db.execute(
                "UPDATE lines SET cancelled = cancelled + ? WHERE order_id = ? AND line_id = ?"
                " AND ordered - fulfilled - cancelled >= ?",
                (quantity, order_id, line_id, quantity)).rowcount
            if not changed:
                raise ValueError("Nothing left to cancel")
            self.db.execute("UPDATE orders SET version = version + 1 WHERE order_id = ?", (order_id,))
            row = self.db.execute(
                "SELECT version, cancelled FROM orders JOIN lines USING (order_id)"
                " WHERE order_id = ? AND line_id = ?", (order_id, line_id)).fetchone()
            return self._emit("order.cancelled", {
                "order_id": order_id, "order_version": row["version"],
                "lines": [{"line_id": line_id, "cancelled": row["cancelled"]}]})

    def edit_quantity(self, quantity):
        """A merchant types over the listing. Monarch's version stays where it was."""
        with self.db:
            self.db.execute("UPDATE channel SET quantity = ?", (quantity,))
            return self._emit("quantity.changed", {
                "variant": self.mapping["variant"], **self._channel(),
                "cause_operation_id": None, "cause_fingerprint": None})

    def fulfill_by_hand(self, order_id, line_id, quantity):
        with self.db:
            self.db.execute("UPDATE lines SET fulfilled = fulfilled + ? WHERE order_id = ? AND line_id = ?",
                            (quantity, order_id, line_id))
            return self._emit("fulfillment.changed", {
                "order_id": order_id, "line_id": line_id, "quantity": quantity,
                "cause_operation_id": None, "cause_fingerprint": None})

    # Adapter API

    def events(self, after=0):
        self._reach()
        return [(row["position"], json.loads(row["event"])) for row in self.db.execute(
            "SELECT * FROM events WHERE position > ? ORDER BY position", (after,))]

    def channel(self):
        self._reach()
        return self._channel()

    def fulfillments(self):
        """Fulfillments recorded for Monarch, with the fingerprint of the original request."""
        self._reach()
        found = []
        for row in self.db.execute("SELECT * FROM writes WHERE outcome = 'applied' ORDER BY operation_id"):
            request = json.loads(row["request"])
            if request["kind"] == "fulfillment.record":
                found.append({"operation_id": row["operation_id"], "fingerprint": row["fingerprint"],
                              "order_id": request["body"]["order_id"]})
        return found

    def lookup(self, operation_id):
        """Return found, absent or unknown. Absent is a definite answer, unknown is not."""
        self._reach()
        if self.lookup_unknown:
            return {"status": "unknown"}
        row = self._write(operation_id)
        if row is None:
            return {"status": "absent"}
        return {"status": "found", "outcome": row["outcome"], "fingerprint": row["fingerprint"]}

    def send(self, request):
        self._reach()
        validate(request, self.mapping, "outbound")
        self.sends.append(request["operation_id"])
        fault = self.faults.pop(0) if self.faults else None
        if fault == "crash_before":
            raise Crash
        if fault == "lose_request":
            raise OutcomeUnknown
        reply = self._accept(request)
        if fault == "crash_after":
            raise Crash
        if fault == "lose_response":
            raise OutcomeUnknown
        return reply

    # Internals

    def _reach(self):
        if not self.connected:
            raise NotSent

    def _channel(self):
        row = self.db.execute("SELECT * FROM channel").fetchone()
        return {"quantity": row["quantity"], "quantity_version": row["version"]}

    def _write(self, operation_id):
        return self.db.execute(
            "SELECT * FROM writes WHERE connector = ? AND store = ? AND location = ?"
            " AND direction = 'outbound' AND operation_id = ?",
            (self.mapping["connector"], self.mapping["store"], self.mapping["location"], operation_id)).fetchone()

    def _accept(self, request):
        mark = fingerprint(request)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            known = self._write(request["operation_id"])
            if known:
                outcome = known["outcome"] if known["fingerprint"] == mark else "conflict"
                return {"outcome": outcome, "fingerprint": known["fingerprint"]}
            body = request["body"]
            if request["kind"] == "fulfillment.record":
                kind, refused = "fulfillment.changed", "rejected"
                changed = self.db.execute(
                    "UPDATE lines SET fulfilled = fulfilled + ? WHERE order_id = ? AND line_id = ?"
                    " AND ordered - cancelled - fulfilled >= ?",
                    (body["quantity"], body["order_id"], body["line_id"], body["quantity"])).rowcount
            else:
                kind, refused = "quantity.changed", "stale"
                changed = self.db.execute(
                    "UPDATE channel SET quantity = ?, version = ? WHERE variant = ? AND version < ?",
                    (body["quantity"], body["quantity_version"], body["variant"],
                     body["quantity_version"])).rowcount
            outcome = "applied" if changed else refused
            self.db.execute("INSERT INTO writes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                request["connector"], request["store"], request["location"], request["direction"],
                request["operation_id"], mark, canonical(request), outcome))
            if changed:
                self._emit(kind, {**body, "cause_operation_id": request["operation_id"],
                                  "cause_fingerprint": mark})
            return {"outcome": outcome, "fingerprint": mark}

    def _emit(self, kind, body):
        position = self.db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM events").fetchone()[0]
        event = envelope(self.mapping, "inbound", f"evt-{position}", kind, body)
        self.db.execute("INSERT INTO events VALUES (?, ?)", (position, canonical(event)))
        return event
