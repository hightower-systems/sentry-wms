"""Compare one order line, its shipment inbox and its channel listing. Reads only what it is given."""
import uuid

SCOPE = ("channel_id", "warehouse_id", "source_system", "external_id", "external_line_id", "sku",
         "quantity_ordered")
NUMBERS = ("warehouse_id", "quantity_ordered")
ORDER = {*SCOPE, "canonical_id", "quantity_shipped", "quantity_cancelled", "quantity_remaining"}
SHIPMENT = {*SCOPE, "state", "quantity_shipped", "quantity_cancelled"}
LISTING = {"channel_id", "warehouse_id", "state", "rows", "guidance"}
ROW = {"sku", "live", "warehouse", "store", "issues"}
ITEM = {"sku", "available", "version", "operation_id"}

AWAITING, RESERVED, CLOSED = "awaiting dispatch", "remainder reserved", "closed partial"
MISSING = "missing dispatch; request backfill"  # the four strings Inbox.state() returns

# The same codes and wording as api/services/listing_readback.py. A test keeps them equal.
GUIDANCE = {
    "store_ahead": "Keep paused. Reconcile the restored warehouse with store history.",
    "store_behind": "Confirm the missing operation with the store before any exact replay.",
    "version_conflict": "Compare operation IDs and quantities. Do not overwrite either side.",
    "missing_at_store": "Verify snapshot coverage and investigate the missing SKU.",
    "outside_current_scope": "Review retired items and old listings before removing anything.",
    "not_materialized": "Investigate why the publisher has no row for this active SKU.",
    "stale_warehouse_quantity": "Reconcile reservations and pending sweeps before publishing.",
    "dead_letter": "Resolve the delivery failure and check the store before retrying.",
    "unconfirmed": "Look up the outstanding operation before retrying.",
    "invalid_cursor": "Investigate the restored delivery cursor.",
    "sequence_behind": "Keep paused. The next database version may reuse an existing revision.",
}


def _count(value, low=0):
    return type(value) is int and low <= value < 2**63


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _fields(value, names):
    return type(value) is dict and set(value) == set(names)


def _scoped(value):
    return all(_count(value[name], 1) if name in NUMBERS else
               type(value[name]) is str and bool(value[name].strip()) for name in SCOPE)


def _same_scope(value, scope):
    return all(value[name] == scope[name] for name in SCOPE)


def _matched(reason):
    return {"state": "matched", "reasons": [reason], "next_actions": []}


def _review(reason, action):
    return {"state": "review", "reasons": [reason], "next_actions": [action]}


def _order(order, scope):
    """Return the lane and the shipment (state, shipped, cancelled) it implies, or None."""
    if order is None:
        return _review("No warehouse reply. The order may or may not have been saved.",
                       "Look up the order by its original external ID before sending it again."), None
    if not (_fields(order, ORDER) and _scoped(order) and _uuid(order["canonical_id"]) and all(
            _count(order[name]) for name in ("quantity_shipped", "quantity_cancelled", "quantity_remaining"))):
        return _review("The warehouse record is malformed.",
                       "Read the order again. Do not act on this record."), None
    if not _same_scope(order, scope):
        return _review("The warehouse record is for another scope, line, SKU or ordered quantity.",
                       "Check the mapping and the accepted order. Do not ship against this record."), None
    ordered = order["quantity_ordered"]
    shipped, cancelled, remaining = (
        order["quantity_shipped"], order["quantity_cancelled"], order["quantity_remaining"])
    if shipped + cancelled + remaining != ordered:
        return _review("The warehouse quantities do not add up to the ordered quantity.",
                       "Investigate the warehouse record before shipping or cancelling."), None
    counts = f"{ordered} ordered, {shipped} shipped, {cancelled} cancelled, {remaining} remaining"
    if remaining == ordered:
        state, meaning = AWAITING, "Nothing has shipped."
    elif 0 < shipped < ordered and cancelled == 0:
        state, meaning = RESERVED, "The remainder is reserved. Keep the order open."
    elif 0 < shipped < ordered and remaining == 0:
        state, meaning = CLOSED, "The line is closed after a partial shipment."
    else:
        return _review(f"Warehouse: {counts}. This report covers one partial dispatch, then cancellation"
                       " of the remainder.", "Review the order and shipment history by hand."), None
    return _matched(f"Warehouse: {counts}. {meaning}"), (state, shipped, cancelled)


def _shipment(shipment, scope, expected):
    if shipment is None:
        return _review("The shipment inbox is disconnected.",
                       "Restore the connection, then recover the inbox from warehouse history. Do not ship again.")
    if not (_fields(shipment, SHIPMENT) and _scoped(shipment)
            and type(shipment["state"]) is str and shipment["state"] in (AWAITING, RESERVED, MISSING, CLOSED)
            and all(shipment[name] is None or _count(shipment[name])
                    for name in ("quantity_shipped", "quantity_cancelled"))):
        return _review("The shipment record is malformed.",
                       "Read the inbox again. Do not act on this record.")
    if not _same_scope(shipment, scope):
        return _review("The shipment record is for another scope, line, SKU or ordered quantity.",
                       "Check the inbox binding against the accepted order.")
    if shipment["state"] == MISSING:
        return _review("The inbox has the cancellation but not the dispatch before it.",
                       "Request the missing dispatch from warehouse history. Do not ship again.")
    seen = shipment["state"], shipment["quantity_shipped"], shipment["quantity_cancelled"]
    if None in seen:
        return _review("The inbox does not know the shipped or cancelled quantity.",
                       "Recover the inbox from warehouse history. Do not assume zero.")
    if expected is None:
        return _review("There is no usable warehouse record to compare with the inbox.",
                       "Resolve the order lane first.")
    counts = f"Inbox: {seen[0]}, {seen[1]} shipped, {seen[2]} cancelled."
    if seen != expected:
        return _review(f"{counts} Warehouse: {expected[0]}, {expected[1]} shipped, {expected[2]} cancelled.",
                       "Recover the inbox from warehouse history. If they still differ, reconcile by hand."
                       " Do not ship again.")
    return _matched(f"{counts} This agrees with the warehouse.")


def _item(value, sku):
    return (_fields(value, ITEM) and type(value["sku"]) is str and value["sku"] == sku
            and _count(value["available"]) and _count(value["version"], 1) and _uuid(value["operation_id"]))


def _row(row):
    """A row without issues must carry the evidence for that."""
    if not (_fields(row, ROW) and type(row["sku"]) is str and row["sku"].strip() and type(row["issues"]) is list
            and all(type(issue) is str and issue in GUIDANCE for issue in row["issues"])):
        return False
    return bool(row["issues"]) or (
        _item(row["warehouse"], row["sku"]) and _item(row["store"], row["sku"])
        and row["warehouse"] == row["store"]
        and _count(row["live"]) and row["live"] == row["store"]["available"])


def _listing(listing, scope):
    if listing is None:
        return _review("There is no listing readback.",
                       "Keep the channel paused, export a complete store snapshot and run the readback.")
    malformed = _review("The listing readback is malformed or contradicts itself.",
                        "Keep the channel paused and run the readback again.")
    if not (_fields(listing, LISTING) and type(listing["channel_id"]) is str and _count(listing["warehouse_id"], 1)
            and type(listing["rows"]) is list and type(listing["guidance"]) is dict
            and all(_row(row) for row in listing["rows"])):
        return malformed
    rows = {row["sku"]: row for row in listing["rows"]}
    issues = {issue for row in rows.values() for issue in row["issues"]}
    codes = set(listing["guidance"])
    # Only the sequence check adds guidance without a row issue.
    if len(rows) != len(listing["rows"]) or codes - {"sequence_behind"} != issues:
        return malformed
    state = "review" if codes else "matched" if rows else "empty"
    if type(listing["state"]) is not str or listing["state"] != state:
        return malformed
    if (listing["channel_id"], listing["warehouse_id"]) != (scope["channel_id"], scope["warehouse_id"]):
        return _review("The listing readback is for another channel or warehouse.",
                       "Run the readback for this channel. Do not publish from this one.")
    row = rows.get(scope["sku"])
    reasons, actions = [], []
    if row is None:
        reasons.append("This SKU is not in the listing readback.")
        actions.append("Check the channel's SKU scope and the snapshot coverage.")
    for code in GUIDANCE:
        if code in codes:
            where = ("The channel" if code not in issues else
                     "This SKU" if row and code in row["issues"] else "Another SKU on this channel")
            reasons.append(f"{where} has {code}.")
            actions.append(GUIDANCE[code])
    if reasons:
        return {"state": "review", "reasons": reasons, "next_actions": actions}
    return _matched(f"The warehouse and the store both list {row['live']} available.")


def report(*, scope, order, shipment, listing):
    """Return one JSON-safe view. Input text is never repeated, only counts and fixed words."""
    if not (_fields(scope, SCOPE) and _scoped(scope)):
        bad = "The requested scope is malformed.", "Correct the scope, then run the report again."
        lanes = {name: _review(*bad) for name in ("order", "shipment", "listing")}
    else:
        order_lane, expected = _order(order, scope)
        lanes = {"order": order_lane, "shipment": _shipment(shipment, scope, expected),
                 "listing": _listing(listing, scope)}
    matched = all(lane["state"] == "matched" for lane in lanes.values())
    return {"state": "matched" if matched else "review", "lanes": lanes}
