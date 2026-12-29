"""Reference adapter. One SQLite file holds Monarch's side and every original outcome."""
from contextlib import contextmanager
import json
import sqlite3

from contract import (SCOPE, ContractError, NotSent, OutcomeUnknown, canonical, envelope,
                      fingerprint, validate)

SCHEMA = """
CREATE TABLE IF NOT EXISTS binding (
    one INTEGER PRIMARY KEY CHECK (one = 1), mapping TEXT NOT NULL, cursor INTEGER NOT NULL,
    connected INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS stock (
    one INTEGER PRIMARY KEY CHECK (one = 1), custody INTEGER NOT NULL CHECK (custody >= 0),
    version INTEGER NOT NULL, published INTEGER);
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS lines (
    order_id TEXT, line_id TEXT, ordered INTEGER NOT NULL, reserved INTEGER NOT NULL,
    shipped INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (order_id, line_id),
    CHECK (reserved >= 0 AND reserved + shipped + cancelled <= ordered));
CREATE TABLE IF NOT EXISTS operations (
    connector TEXT, store TEXT, location TEXT, direction TEXT, operation_id TEXT,
    fingerprint TEXT NOT NULL, request TEXT NOT NULL, kind TEXT NOT NULL,
    order_id TEXT, sequence INTEGER, outcome TEXT NOT NULL, code TEXT, delivery TEXT,
    PRIMARY KEY (connector, store, location, direction, operation_id));
CREATE TABLE IF NOT EXISTS exceptions (
    code TEXT, subject TEXT, order_id TEXT, fingerprint TEXT, is_open INTEGER NOT NULL,
    PRIMARY KEY (code, subject));
"""

ACTIONS = {
    "AMBIGUOUS_LINE": "The order repeats a line ID. Ask the store for a corrected event.",
    "CANCEL_AFTER_SHIP": "Some cancelled units already left. Treat them as a possible return.",
    "CANCEL_INVALID": "The cancellation does not fit the order. Compare both order records.",
    "FOREIGN_FULFILLMENT": "The store was marked fulfilled by hand. Check whether anything left.",
    "FULFILLMENT_REJECTED": "The store refused a shipment that left. Compare both order records.",
    "INSUFFICIENT_STOCK": "Nothing is reserved for this order. Restock, or cancel at the store.",
    "HANDOVER_REQUIRED": "Check the independent handover log before resuming. Do not ship again.",
    "MISSING_FULFILLMENT": "A recorded shipment is absent from this database. Replay it from the "
                           "handover record with the same operation ID.",
    "OPERATION_CONFLICT": "One operation ID carries two requests. The first was kept.",
    "RECOVERY_REQUIRED": "The store is ahead of this database. Run recovery before publishing.",
    "REFUSED_EVENT": "A feed event did not fit the contract. Inspect it at the store.",
    "STOCK_DISAGREEMENT": "The listing was changed at the store. Review it, then reassert.",
    "UNKNOWN_LINE": "The event names a line this order does not have.",
    "UNMAPPED_VARIANT": "The variant has no mapped SKU. Fix the mapping, then request a new event.",
    "VERSION_CONFLICT": "Two events claim the same order version. Compare both order records.",
}
HOLDS_QUANTITY = ("MISSING_FULFILLMENT", "RECOVERY_REQUIRED", "HANDOVER_REQUIRED")
NEEDS_REPAIR = (*HOLDS_QUANTITY, "STOCK_DISAGREEMENT")


class Adapter:
    def __init__(self, path, mapping, store):
        self.mapping, self.store = mapping, store
        self.db = sqlite3.connect(path, isolation_level=None)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA synchronous = FULL")
            self.db.executescript(SCHEMA)
            with self._transaction():
                bound = self._one("SELECT mapping FROM binding")
                if bound is None:
                    self.db.execute("INSERT INTO binding VALUES (1, ?, 0, 1)", (canonical(mapping),))
                    self.db.execute("INSERT INTO stock VALUES (1, ?, 0, NULL)", (mapping["opening"],))
                    self._publish()
                elif bound["mapping"] != canonical(mapping):
                    raise ContractError("MAPPING_CHANGED")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def backup(self, path):
        target = sqlite3.connect(path)
        try:
            self.db.backup(target)
        finally:
            target.close()

    # Store to Monarch

    def receive(self, event):
        """Apply one event once. A repeat returns the recorded outcome."""
        validate(event, self.mapping, "inbound")
        with self._transaction():
            if self._needs_handovers():
                raise ContractError("HANDOVER_REQUIRED")
            known = self._operation("inbound", event["operation_id"])
            if known:
                return self._repeat(known, fingerprint(event))
            self._record(event, "held")
            result = self._apply(event)
            self._finish(event["operation_id"], result)
            self._drain(event["body"].get("order_id"))
            self._publish()
            return result

    def pull(self):
        """Read the feed from the saved position. Return False when the store is away."""
        if self._needs_handovers():
            return False
        try:
            found = self.store.events(self._one("SELECT cursor FROM binding")["cursor"])
        except (NotSent, OutcomeUnknown):
            return self._contact(False)
        self._contact(True)
        self._ingest(found)
        return True

    # Monarch to store

    def ship(self, operation_id, order_id, line_id, quantity):
        """Record a physical handover and queue it. A refusal is not recorded."""
        request = envelope(self.mapping, "outbound", operation_id, "fulfillment.record",
                           {"order_id": order_id, "line_id": line_id, "quantity": quantity})
        validate(request, self.mapping, "outbound")
        mark = fingerprint(request)
        with self._transaction():
            if self._needs_handovers():
                return {"outcome": "refused", "code": "HANDOVER_REQUIRED"}
            known = self._operation("outbound", operation_id)
            if known:
                return self._repeat(known, mark)
            missing = self._one("SELECT * FROM exceptions WHERE code = 'MISSING_FULFILLMENT'"
                                " AND subject = ? AND is_open", (operation_id,))
            if missing and missing["fingerprint"] != mark:
                return self._exception("OPERATION_CONFLICT", operation_id, outcome="conflict")
            changed = self.db.execute(
                "UPDATE lines SET reserved = reserved - ?, shipped = shipped + ?"
                " WHERE order_id = ? AND line_id = ? AND reserved >= ?",
                (quantity, quantity, order_id, line_id, quantity)).rowcount
            if not changed:
                return {"outcome": "refused", "code": "NOT_RESERVED"}
            self.db.execute("UPDATE stock SET custody = custody - ?", (quantity,))
            self._record(request, "applied", "pending")
            self._close("MISSING_FULFILLMENT", operation_id)
            self._drain(order_id)
            self._publish()
            return {"outcome": "applied", "code": None}

    def deliver(self):
        """Send queued writes. An unknown outcome is looked up before any resend."""
        if self._needs_handovers():
            return False
        rows = self.db.execute("SELECT * FROM operations WHERE delivery IN ('pending', 'unknown')"
                               " ORDER BY kind, sequence, rowid").fetchall()
        try:
            for row in rows:
                if row["delivery"] == "unknown" and not self._inquire(row):
                    continue
                self._send(row)
        except NotSent:
            return self._contact(False)
        return True

    def reassert_quantity(self):
        """An operator has reviewed a changed listing and wants Monarch's number back."""
        with self._transaction():
            if not self._close("STOCK_DISAGREEMENT", self.mapping["variant"]):
                return False
            self.db.execute("UPDATE stock SET published = NULL")
            self._publish()
            return True

    def acknowledge(self, code, subject):
        """Close an exception a person has handled. Repairable ones close only by repair."""
        if code in NEEDS_REPAIR:
            raise ContractError("REPAIR_REQUIRED")
        with self._transaction():
            return self._close(code, subject)

    def _needs_handovers(self):
        return self._one("SELECT 1 FROM exceptions WHERE code='HANDOVER_REQUIRED' AND is_open") is not None

    def recover(self, handovers=None):
        """Require an independent list of all physical handovers since the backup."""
        with self._transaction():
            self._exception("HANDOVER_REQUIRED", self.mapping["variant"])
        if handovers is None:
            return False
        if not isinstance(handovers, list):
            raise ContractError("HANDOVER_REQUIRED")
        records = {}
        for request in handovers:
            validate(request, self.mapping, "outbound")
            if request["kind"] != "fulfillment.record":
                raise ContractError("HANDOVER_REQUIRED")
            key = request["operation_id"]
            value = fingerprint(request), request["body"]["order_id"]
            if records.setdefault(key, value) != value:
                raise ContractError("OPERATION_CONFLICT")
        try:
            channel, fulfillments, events = (
                self.store.channel(), self.store.fulfillments(), self.store.events())
        except (NotSent, OutcomeUnknown):
            return self._contact(False)
        self._contact(True)
        with self._transaction():
            self._exception("RECOVERY_REQUIRED", self.mapping["variant"])
            self.db.execute("UPDATE stock SET version = MAX(version, ?), published = NULL",
                            (channel["quantity_version"],))
            self.db.execute("UPDATE operations SET delivery = 'superseded'"
                            " WHERE kind = 'quantity.set' AND delivery IN ('pending', 'unknown')")
            for item in fulfillments:
                key = item["operation_id"]
                value = item["fingerprint"], item["order_id"]
                if records.setdefault(key, value) != value:
                    raise ContractError("OPERATION_CONFLICT")
            for key, (mark, order_id) in records.items():
                missing = self._one("SELECT fingerprint FROM exceptions WHERE code='MISSING_FULFILLMENT'"
                                    " AND subject=? AND is_open", (key,))
                if missing and missing[0] != mark:
                    raise ContractError("OPERATION_CONFLICT")
                if self._match_fulfillment(key, mark, order_id).get("code") == "OPERATION_CONFLICT":
                    raise ContractError("OPERATION_CONFLICT")
            self._close("HANDOVER_REQUIRED", self.mapping["variant"])
        self._ingest(events)
        with self._transaction():
            self._close("RECOVERY_REQUIRED", self.mapping["variant"])
            self._publish()
        return True

    def status(self):
        stock = self._one("SELECT * FROM stock")
        rows = lambda sql: [dict(row) for row in self.db.execute(sql)]
        exceptions = rows("SELECT code, subject FROM exceptions WHERE is_open ORDER BY code, subject")
        waiting = rows("SELECT operation_id, order_id, sequence AS order_version FROM operations"
                       " WHERE outcome = 'held' ORDER BY order_id, sequence, operation_id")
        unsettled = rows("SELECT operation_id, delivery FROM operations"
                         " WHERE delivery IN ('pending', 'unknown') ORDER BY kind, sequence, rowid")
        unknown = [row["operation_id"] for row in unsettled if row["delivery"] == "unknown"]
        pending = [row["operation_id"] for row in unsettled if row["delivery"] == "pending"]
        connected = bool(self._one("SELECT connected FROM binding")["connected"])
        state = ("ATTENTION" if exceptions else "UNKNOWN" if unknown else
                 "DISCONNECTED" if not connected else "WAITING" if waiting else
                 "PENDING" if pending else "CURRENT")
        reserved = self._reserved()
        return {"state": state, "connected": connected, "custody": stock["custody"],
                "reserved": reserved, "available": stock["custody"] - reserved,
                "quantity_version": stock["version"], "quantity_held": self._quantity_held(),
                "lines": rows("SELECT * FROM lines ORDER BY order_id, line_id"),
                "waiting": waiting, "unknown": unknown, "pending": pending, "exceptions": exceptions}

    # Events

    def _apply(self, event):
        body = event["body"]
        if event["kind"] in ("order.placed", "order.cancelled"):
            return self._apply_order(event)
        if event["kind"] == "fulfillment.changed":
            if body["cause_operation_id"] is None:
                return self._exception("FOREIGN_FULFILLMENT", event["operation_id"], body["order_id"])
            return self._match_fulfillment(
                body["cause_operation_id"], body["cause_fingerprint"], body["order_id"])
        return self._apply_quantity(event)

    def _apply_order(self, event):
        body, operation_id = event["body"], event["operation_id"]
        order_id, version = body["order_id"], body["order_version"]
        current = self._order_version(order_id)
        if version <= current:
            return self._exception("VERSION_CONFLICT", operation_id, order_id)
        cancelling = event["kind"] == "order.cancelled"
        if self._gap(version, current) or cancelling and self._one(
                "SELECT 1 FROM exceptions WHERE code = 'MISSING_FULFILLMENT' AND order_id = ?"
                " AND is_open", (order_id,)):
            return {"outcome": "held", "code": None}
        ids = [line["line_id"] for line in body["lines"]]
        if len(set(ids)) != len(ids):
            return self._exception("AMBIGUOUS_LINE", order_id, order_id)
        result = (self._cancel if cancelling else self._place)(order_id, body["lines"])
        if result["outcome"] == "applied" or result["code"] in ("INSUFFICIENT_STOCK", "CANCEL_AFTER_SHIP"):
            self.db.execute("INSERT INTO orders VALUES (?, ?) ON CONFLICT (order_id)"
                            " DO UPDATE SET version = excluded.version", (order_id, version))
            for code in ("AMBIGUOUS_LINE", "UNMAPPED_VARIANT", "UNKNOWN_LINE", "CANCEL_INVALID"):
                self._close(code, order_id)
        return result

    def _place(self, order_id, lines):
        if any(line["variant"] != self.mapping["variant"] for line in lines):
            return self._exception("UNMAPPED_VARIANT", order_id, order_id)
        available = self._one("SELECT custody FROM stock")["custody"] - self._reserved()
        enough = sum(line["quantity"] for line in lines) <= available
        self.db.executemany(
            "INSERT INTO lines (order_id, line_id, ordered, reserved) VALUES (?, ?, ?, ?)",
            [(order_id, line["line_id"], line["quantity"], line["quantity"] if enough else 0)
             for line in lines])
        return {"outcome": "applied", "code": None} if enough else self._exception(
            "INSUFFICIENT_STOCK", order_id, order_id)

    def _cancel(self, order_id, lines):
        held = {row["line_id"]: row for row in self.db.execute(
            "SELECT * FROM lines WHERE order_id = ?", (order_id,))}
        if any(line["line_id"] not in held for line in lines):
            return self._exception("UNKNOWN_LINE", order_id, order_id)
        if any(not held[line["line_id"]]["cancelled"] <= line["cancelled"] <= held[line["line_id"]]["ordered"]
               for line in lines):
            return self._exception("CANCEL_INVALID", order_id, order_id)
        too_late = False
        for line in lines:
            row = held[line["line_id"]]
            wanted = line["cancelled"] - row["cancelled"]
            taken = min(wanted, row["ordered"] - row["shipped"] - row["cancelled"])
            too_late |= taken < wanted
            self.db.execute(
                "UPDATE lines SET cancelled = cancelled + ?, reserved = reserved - ?"
                " WHERE order_id = ? AND line_id = ?",
                (taken, min(taken, row["reserved"]), order_id, line["line_id"]))
        if not self._one("SELECT 1 FROM lines WHERE order_id = ?"
                         " AND ordered > reserved + shipped + cancelled", (order_id,)):
            self._close("INSUFFICIENT_STOCK", order_id)
        return self._exception("CANCEL_AFTER_SHIP", order_id, order_id) if too_late else {
            "outcome": "applied", "code": None}

    def _match_fulfillment(self, operation_id, mark, order_id):
        known = self._operation("outbound", operation_id)
        if known is None:
            return self._exception("MISSING_FULFILLMENT", operation_id, order_id, mark)
        if known["fingerprint"] != mark:
            return self._exception("OPERATION_CONFLICT", operation_id, order_id)
        return {"outcome": "echo", "code": None}

    def _apply_quantity(self, event):
        body, stock = event["body"], self._one("SELECT * FROM stock")
        if body["variant"] != self.mapping["variant"]:
            return self._exception("UNMAPPED_VARIANT", event["operation_id"])
        cause = body["cause_operation_id"]
        known = self._operation("outbound", cause) if cause else None
        if body["quantity_version"] > stock["version"] or known and (
                known["fingerprint"] != body["cause_fingerprint"]):
            return self._exception("RECOVERY_REQUIRED", body["variant"])
        if cause:
            return {"outcome": "echo", "code": None}
        if body["quantity_version"] < stock["version"]:
            return {"outcome": "superseded", "code": None}
        if body["quantity"] == stock["published"]:
            return {"outcome": "applied", "code": None}
        return self._exception("STOCK_DISAGREEMENT", body["variant"])

    def _gap(self, version, current):
        return version > current + 1

    def _drain(self, order_id):
        while order_id:
            row = self._one("SELECT * FROM operations WHERE outcome = 'held' AND order_id = ?"
                            " AND sequence <= ? ORDER BY sequence, operation_id",
                            (order_id, self._order_version(order_id) + 1))
            result = self._apply(json.loads(row["request"])) if row else {"outcome": "held"}
            if result["outcome"] == "held":
                return
            self._finish(row["operation_id"], result)

    def _ingest(self, found):
        for position, event in found:
            try:
                self.receive(event)
            except ContractError:
                with self._transaction():
                    self._exception("REFUSED_EVENT", f"position-{position}")
            self.db.execute("UPDATE binding SET cursor = MAX(cursor, ?)", (position,))

    # Delivery

    def _publish(self):
        stock = self._one("SELECT * FROM stock")
        available = stock["custody"] - self._reserved()
        if self._quantity_held() or available == stock["published"]:
            return
        version = stock["version"] + 1
        self.db.execute("UPDATE stock SET version = ?, published = ?", (version, available))
        self.db.execute("UPDATE operations SET delivery = 'superseded'"
                        " WHERE kind = 'quantity.set' AND delivery = 'pending'")
        self._record(envelope(self.mapping, "outbound", f"quantity-{version}", "quantity.set", {
            "variant": self.mapping["variant"], "quantity": available, "quantity_version": version}),
            "applied", "pending")

    def _inquire(self, row):
        """Return True only when the store answers that it never saw the request."""
        try:
            answer = self.store.lookup(row["operation_id"])
        except OutcomeUnknown:
            return False
        if answer["status"] == "found":
            self._settle(row, answer)
        if answer["status"] != "absent":
            return False
        with self._transaction():
            newest = row["kind"] != "quantity.set" or (
                row["sequence"] == self._one("SELECT version FROM stock")["version"])
            self._deliver_as(row, "pending" if newest else "superseded", "unknown")
        return newest

    def _send(self, row):
        # Saved as unknown first, so a crash during the call leads to a lookup.
        with self._transaction():
            if not self._deliver_as(row, "unknown", "pending"):
                return
        try:
            reply = self.store.send(json.loads(row["request"]))
        except NotSent:
            with self._transaction():
                self._deliver_as(row, "pending", "unknown")
            raise
        except OutcomeUnknown:
            return
        self._settle(row, reply)

    def _settle(self, row, reply):
        quantity = row["kind"] == "quantity.set"
        outcome = reply["outcome"] if reply["fingerprint"] == row["fingerprint"] else "conflict"
        with self._transaction():
            self._set_contact(True)
            if not self._deliver_as(row, "confirmed" if outcome == "applied" else outcome, "unknown"):
                return
            if outcome == "applied":
                return
            if not quantity:
                code = "OPERATION_CONFLICT" if outcome == "conflict" else "FULFILLMENT_REJECTED"
                self._exception(code, row["operation_id"], row["order_id"])
            elif outcome == "conflict" or row["sequence"] == self._one("SELECT version FROM stock")["version"]:
                self._exception("RECOVERY_REQUIRED", self.mapping["variant"])

    def _deliver_as(self, row, new, old):
        return self.db.execute("UPDATE operations SET delivery = ? WHERE direction = 'outbound'"
                               " AND operation_id = ? AND delivery = ?",
                               (new, row["operation_id"], old)).rowcount

    # Rows

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _one(self, sql, values=()):
        return self.db.execute(sql, values).fetchone()

    def _operation(self, direction, operation_id):
        return self._one("SELECT * FROM operations WHERE connector = ? AND store = ? AND location = ?"
                         " AND direction = ? AND operation_id = ?",
                         (*(self.mapping[name] for name in SCOPE), direction, operation_id))

    def _record(self, request, outcome, delivery=None):
        body = request["body"]
        self.db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)", (
            *(request[name] for name in SCOPE), request["direction"], request["operation_id"],
            fingerprint(request), canonical(request), request["kind"], body.get("order_id"),
            body.get("order_version", body.get("quantity_version")), outcome, delivery))

    def _finish(self, operation_id, result):
        self.db.execute("UPDATE operations SET outcome = ?, code = ? WHERE direction = 'inbound'"
                        " AND operation_id = ?", (result["outcome"], result["code"], operation_id))

    def _repeat(self, known, mark):
        if known["fingerprint"] != mark:
            return self._exception("OPERATION_CONFLICT", known["operation_id"], outcome="conflict")
        return {"outcome": known["outcome"], "code": known["code"]}

    def _exception(self, code, subject, order_id=None, mark=None, outcome="exception"):
        self.db.execute("INSERT INTO exceptions VALUES (?, ?, ?, ?, 1) ON CONFLICT (code, subject)"
                        " DO UPDATE SET is_open = 1", (code, subject, order_id, mark))
        return {"outcome": outcome, "code": code}

    def _close(self, code, subject):
        return bool(self.db.execute("UPDATE exceptions SET is_open = 0 WHERE code = ? AND subject = ?"
                                    " AND is_open", (code, subject)).rowcount)

    def _order_version(self, order_id):
        row = self._one("SELECT version FROM orders WHERE order_id = ?", (order_id,))
        return row["version"] if row else 0

    def _reserved(self):
        return self._one("SELECT COALESCE(SUM(reserved), 0) FROM lines")[0]

    def _quantity_held(self):
        return self._one("SELECT 1 FROM exceptions WHERE code IN (?, ?, ?) AND is_open",
                         HOLDS_QUANTITY) is not None

    def _set_contact(self, connected):
        self.db.execute("UPDATE binding SET connected = ?", (connected,))

    def _contact(self, connected):
        with self._transaction():
            self._set_contact(connected)
        return connected


def describe(mapping, status):
    """Render the sync state for an operator. Identifiers and counts only."""
    lines = [f"{mapping['connector']} / {mapping['store']} / {mapping['location']}: {status['state']}",
             f"{mapping['sku']}: {status['custody']} in custody, {status['reserved']} reserved, "
             f"{status['available']} available"]
    if status["quantity_held"]:
        lines.append("Channel quantity is on hold until the store and this database agree.")
    if not status["connected"]:
        lines.append("Store unreachable. Queued work is kept.")
    lines += [f"Waiting: {row['order_id']} version {row['order_version']} arrived before earlier work is settled."
              for row in status["waiting"]]
    lines += [f"Unknown: {name} may have reached the store. It will be looked up before any resend."
              for name in status["unknown"]]
    lines += [f"Queued: {name}" for name in status["pending"]]
    lines += [f"{row['code']} {row['subject']}: {ACTIONS[row['code']]}" for row in status["exceptions"]]
    return "\n".join(lines)
