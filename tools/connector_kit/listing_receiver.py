"""Offline reference store for versioned listing quantities, schema version 2."""
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

FIELDS = {"schema_version", "channel_id", "warehouse_id", "items"}
ITEM_FIELDS = {"sku", "available", "version", "operation_id"}
MAX_INT = 2**63 - 1  # SQLite's largest integer


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _integer(value, low):
    return type(value) is int and low <= value <= MAX_INT


class ListingReceiver:
    def __init__(self, path, channel_id, warehouse_id):
        if not _text(channel_id) or not _integer(warehouse_id, 1):
            raise ValueError("invalid scope")
        self.path = path
        self.scope = (channel_id, warehouse_id)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS listing(
                channel_id TEXT, warehouse_id INTEGER, sku TEXT, version INTEGER,
                available INTEGER NOT NULL, operation_id TEXT NOT NULL,
                PRIMARY KEY(channel_id, warehouse_id, sku, version),
                UNIQUE(channel_id, warehouse_id, sku, operation_id))""")

    def _validate(self, payload):
        if not isinstance(payload, dict) or set(payload) != FIELDS:
            raise ValueError("invalid envelope")
        if type(payload["schema_version"]) is not int or payload["schema_version"] != 2:
            raise ValueError("unsupported schema version")
        if type(payload["warehouse_id"]) is not int or (payload["channel_id"], payload["warehouse_id"]) != self.scope:
            raise ValueError("outside channel or warehouse")
        if not isinstance(payload["items"], list) or not payload["items"]:
            raise ValueError("invalid items")
        rows = {}
        for item in payload["items"]:
            if not isinstance(item, dict) or set(item) != ITEM_FIELDS:
                raise ValueError("invalid item")
            sku, operation = item["sku"], item["operation_id"]
            if not _text(sku) or not _integer(item["available"], 0) or not _integer(item["version"], 1):
                raise ValueError("invalid item")
            if not isinstance(operation, str) or str(uuid.UUID(operation)) != operation:
                raise ValueError("invalid operation ID")
            if sku in rows:
                raise ValueError("repeated SKU")
            rows[sku] = (item["version"], item["available"], operation)
        return rows

    def apply(self, payload):
        """Save the whole batch or none of it. Return the outcome for each SKU."""
        rows = self._validate(payload)
        outcomes = {}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for sku, row in rows.items():
                version, _, operation = row
                key = (*self.scope, sku)
                known = db.execute("""SELECT version, available, operation_id FROM listing
                    WHERE channel_id=? AND warehouse_id=? AND sku=? AND (version=? OR operation_id=?)""",
                                   (*key, version, operation)).fetchall()
                if any(old != row for old in known):
                    raise ValueError("conflicting version or operation; reconcile")
                if known:
                    outcomes[sku] = "duplicate"
                    continue
                newest = db.execute("""SELECT max(version) FROM listing
                    WHERE channel_id=? AND warehouse_id=? AND sku=?""", key).fetchone()[0]
                db.execute("INSERT INTO listing VALUES (?,?,?,?,?,?)", (*key, *row))
                outcomes[sku] = "applied" if newest is None or version > newest else "superseded"
        return outcomes

    def quantity(self, sku):
        """Return the newest quantity, or None for a SKU never received."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT available FROM listing WHERE channel_id=? AND warehouse_id=? AND sku=?
                ORDER BY version DESC LIMIT 1""", (*self.scope, sku)).fetchone()
        return row[0] if row else None

    def snapshot(self):
        """Return the newest saved row for every SKU. Raise if the store is missing or one is invalid."""
        # Read-only mode never creates the file. One statement reads one committed state.
        uri = Path(self.path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            # SQLite takes the other columns from the row holding max(version).
            rows = db.execute("""SELECT sku, available, max(version), operation_id FROM listing
                WHERE channel_id=? AND warehouse_id=? GROUP BY sku ORDER BY sku""", self.scope).fetchall()
        channel_id, warehouse_id = self.scope
        payload = {"schema_version": 2, "channel_id": channel_id, "warehouse_id": warehouse_id,
                   "items": [dict(zip(("sku", "available", "version", "operation_id"), row)) for row in rows]}
        if rows:
            self._validate(payload)
        return payload

    def is_echo(self, operation_id, sku, available):
        """Match a callback to any saved write, including one since replaced."""
        if not isinstance(operation_id, str) or not isinstance(sku, str) or not _integer(available, 0):
            return False
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT 1 FROM listing WHERE channel_id=? AND warehouse_id=? AND sku=?
                AND operation_id=? AND available=?""",
                              (*self.scope, sku, operation_id, available)).fetchone() is not None
