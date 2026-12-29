"""Read-only reconciliation for a single order line and its paused listing channel."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

try:
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError
    from services.listing_readback import inspect_in_transaction, unique_object
except ImportError:
    if __name__ != "__main__":
        raise
    print("Sync unavailable. Use the API dependencies and PYTHONPATH=api.", file=sys.stderr)
    sys.exit(2)

from .partial_inbox import KINDS, fingerprint
from .sync_report import report


class UnsupportedOrder(Exception):
    """A saved order is outside the partial-line model."""


def order_readback(db, scope, receipt):
    if not receipt:
        return None
    rows = db.execute(text("""
        SELECT s.external_id::text AS canonical_id, s.status, l.quantity_shipped,
               l.quantity_cancelled, l.quantity_ordered
          FROM cross_system_mappings m
          JOIN sales_orders s ON s.external_id=m.canonical_id
          JOIN sales_order_lines l USING (so_id)
          JOIN items i ON i.item_id=l.item_id
         WHERE m.source_system=:source_system AND m.source_id=:external_id
           AND m.canonical_type='sales_order' AND m.source_type='sales_order'
           AND s.warehouse_id=:warehouse_id AND l.external_line_id=:external_line_id
           AND i.sku=:sku AND l.quantity_ordered=:quantity_ordered
           AND NOT EXISTS (SELECT 1 FROM cross_system_mappings other
                            WHERE other.canonical_id=m.canonical_id
                              AND other.canonical_type='sales_order'
                              AND other.mapping_id <> m.mapping_id)
    """), scope).all()
    if len(rows) != 1 or rows[0].canonical_id != receipt:
        return None
    row = rows[0]
    shipped, cancelled = row.quantity_shipped, row.quantity_cancelled
    remaining = row.quantity_ordered - shipped - cancelled
    if row.status != ("OPEN" if not shipped else "PARTIALLY_SHIPPED" if remaining else "CLOSED_PARTIAL"):
        raise UnsupportedOrder
    return dict(scope, canonical_id=receipt, quantity_shipped=shipped,
                quantity_cancelled=cancelled, quantity_remaining=remaining)


def inbox_readback(path, scope):
    # Opening an Inbox would create a missing file and lose the distinction
    # between a disconnected subscriber and one with no recorded shipment.
    key = json.dumps([scope[k] for k in ("warehouse_id", "source_system", "external_id", "external_line_id")])
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT revision, ordered, shipped, fingerprint FROM inbox WHERE scope=? ORDER BY revision",
                              (key,)).fetchall()
    except sqlite3.Error:
        return None
    versions = tuple(r[0] for r in rows)
    states = {(): "awaiting dispatch", (1,): "remainder reserved",
              (2,): "missing dispatch; request backfill", (1, 2): "closed partial"}
    total = scope["quantity_ordered"]
    if versions not in states or any(ordered != total or type(sent) is not int or not 0 < sent < total
                                     for _, ordered, sent, _ in rows) or len({r[2] for r in rows}) > 1:
        return None
    sent = rows[0][2] if rows else 0
    shipment = dict(scope, state=states[versions], quantity_shipped=sent,
                    quantity_cancelled=total - sent if 2 in versions else 0)
    return shipment, {r[0]: r[3] for r in rows}


def history_matches(db, order, digests):
    rows = db.execute(text("""
        SELECT e.event_type, e.event_version, e.payload FROM integration_events e
        JOIN sales_orders s ON e.aggregate_id=s.so_id AND e.aggregate_external_id=s.external_id
        WHERE e.aggregate_type='sales_order' AND s.external_id=:canonical_id
          AND e.warehouse_id=:warehouse_id AND e.event_type IN ('ship.partial','ship.remainder_cancelled')
    """), order).all()
    expected = int(order["quantity_shipped"] > 0) + int(order["quantity_cancelled"] > 0)
    if len(rows) != expected:
        return False
    history = {}
    for kind, version, payload in rows:
        rev = KINDS.index(kind) + 1
        if (version != 1 or rev in history or not isinstance(payload, dict)
                or payload.get("revision") != rev
                or payload.get("source_system") != order["source_system"]
                or payload.get("sales_order_external_id") != order["external_id"]
                or payload.get("external_line_id") != order["external_line_id"]):
            return False
        history[rev] = fingerprint(payload)
    return sorted(history) == list(range(1, expected + 1)) and all(
        history.get(rev) == digest for rev, digest in digests.items())


def check(engine, scope, receipt, inbox, snapshot):
    inbox_result = inbox_readback(inbox, scope)
    shipment, digests = inbox_result or (None, {})
    with engine.begin() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        unsupported = False
        try:
            order = order_readback(db, scope, receipt)
        except UnsupportedOrder:
            unsupported = True
            order = None
        listing = inspect_in_transaction(db, scope["channel_id"], snapshot) if snapshot is not None else None
        consistent = order is None or history_matches(db, order, digests)
    result = report(scope=scope, order=order, shipment=shipment, listing=listing)
    if receipt and order is None:
        reason = ("The order is saved. Its status or quantities fall outside this partial shipment check."
                  if unsupported else "The receipt could not be matched to exactly one warehouse line.")
        result["lanes"]["order"] = {
            "state": "review", "reasons": [reason],
            "next_actions": ["Check the original order and fulfillment history before acting."],
        }
    if not consistent:
        result["state"] = "review"
        result["lanes"]["shipment"] = {
            "state": "review",
            "reasons": ["Shipment history is missing or conflicts with the inbox."],
            "next_actions": ["Compare original dispatch and cancellation records. Do not ship again."],
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binding", type=Path)
    parser.add_argument("inbox", type=Path)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    try:
        binding = json.loads(args.binding.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
        result = check(create_engine(os.environ["DATABASE_URL"]), binding["scope"],
                       binding.get("canonical_id"), args.inbox, snapshot)
    except (KeyError, ValueError, TypeError, OSError, SQLAlchemyError, RecursionError):
        print("Sync unknown. Keep paused and check the binding, snapshot and warehouse connection.", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result["state"] == "matched" else 1


if __name__ == "__main__":
    sys.exit(main())
