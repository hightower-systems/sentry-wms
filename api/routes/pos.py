"""v1.10.0 POS endpoint surface.

Endpoints (this commit):

    GET /api/v1/pos/availability      -- per-warehouse, per-bin stock
    POST /api/v1/pos/availability-batch -- total stock for up to 32 SKUs

The remaining three POST routes (validate-cart, checkout, refund)
arrive in subsequent commits and reuse this blueprint.

Per-request shape:
- @require_wms_token: validates X-WMS-Token, refuses cross-direction
  bridging, refuses tokens without pos.dispatch in endpoints. The
  decorator's V1100 dispatcher branch is what gates this surface.
- @limiter.limit per route, keyed on the token. Availability is the
  high-frequency path (one call per barcode scan); the 120/min budget
  reflects that.
- @with_db opens the request-scoped SQLAlchemy session.
- Every response (success and failure) carries
  X-Sentry-Canonical-Model: DRAFT-v1 so consumers can detect schema-
  stability stage on each response, including 4xx.
- Standard error body shape:
      {"error_kind": str, "message": str, "details": {}}

Path / query parameter validation:
- barcode and sku are matched against ^[A-Za-z0-9_\\-#.]+$ length 1..64
  before any DB query so a malformed value never reaches the
  parameterized binding. The regex is defense-in-depth on top of
  SQLAlchemy's bind parameter handling, mirroring the dockd
  _validate_so_number posture.
"""

import json
import re
import uuid as _uuid
from datetime import datetime, timezone
from decimal import Decimal

import os

from flask import Blueprint, g, jsonify, make_response, request
from psycopg2.errors import LockNotAvailable, QueryCanceled
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from constants import (
    ACTION_POS_CHECKOUT,
    ACTION_POS_REFERENCE_INGEST,
    ACTION_POS_REFUND,
    SO_WAITING_STOCK,
)
from middleware.auth_middleware import require_wms_token

# Warehouse a create-without-stock backorder is assigned to. The backorder
# lines carry no location of their own, so the SO needs a header warehouse:
# it must be the one that receives restock, because the receiving
# auto-fulfill hook matches on warehouse_id when it clears the backorder.
#
# Resolved by code rather than id so the same value works across
# environments. A single-warehouse deployment can leave this unset and the
# only warehouse is used; a multi-warehouse deployment must set it, since
# guessing which one receives restock would silently strand backorders.
def _backorder_warehouse_code():
    return os.getenv("BACKORDER_WAREHOUSE_CODE", "").strip()

from middleware.db import with_db
from schemas.pos import (
    AvailabilityBatchBody,
    CheckoutBody,
    ReferenceOrderBody,
    RefundBody,
    ValidateCartBody,
)
from services.audit_service import write_audit_log
from services.events_service import emit_event, get_user_external_id
from services.pos_service import get_max_body_kb, lock_timeouts_ms
from services.sales_order_service import create_rma, mint_child_so_number
from services.rate_limit import limiter
from services.dockd_service import canonical_body_sha256


pos_bp = Blueprint("pos", __name__)


# Lookup-key regex. Matches the dockd so_number shape with a tighter
# 64-char cap (UPCs and SKUs are short; barcodes scanned by the
# Honeywell readers cap at ~50 chars).
_LOOKUP_RE = re.compile(r"^[A-Za-z0-9_\-#.]+$")
_LOOKUP_MAX_LEN = 64


def _draft_response(body, status_code=200, extra_headers=None):
    """Build a Flask response carrying the POS canonical-model header
    on every response (success or failure). Mirrors the dockd helper."""
    response = make_response(jsonify(body), status_code)
    response.headers["X-Sentry-Canonical-Model"] = "DRAFT-v1"
    if extra_headers:
        for k, v in extra_headers.items():
            response.headers[k] = v
    return response


def _err(error_kind, message, status_code, details=None, extra_headers=None):
    return _draft_response(
        {
            "error_kind": error_kind,
            "message": message,
            "details": details or {},
        },
        status_code,
        extra_headers=extra_headers,
    )


def _lock_contention():
    """503 lock_contention with Retry-After: 1 so the POS Service's
    outbox-style retry replays cleanly. Returned from any branch where
    a SET LOCAL lock_timeout fires under SELECT FOR UPDATE / INSERT
    contention."""
    return _err(
        "lock_contention",
        "database is busy; retry shortly",
        503,
        extra_headers={"Retry-After": "1"},
    )


def _validate_lookup_value(value, field_name):
    """Returns None if valid, otherwise an error response."""
    if not value or len(value) > _LOOKUP_MAX_LEN:
        return _err(
            "invalid_query_param",
            f"{field_name} length out of range",
            422,
            {"field": field_name},
        )
    if not _LOOKUP_RE.match(value):
        return _err(
            "invalid_query_param",
            f"{field_name} contains disallowed characters",
            422,
            {"field": field_name},
        )
    return None


# ----------------------------------------------------------------------
# GET /api/v1/pos/availability
# ----------------------------------------------------------------------


@pos_bp.route("/availability", methods=["GET"])
@require_wms_token
@limiter.limit("120 per minute")
@with_db
def availability():
    """Per-warehouse, per-bin availability for one item.

    One of barcode or sku is required (XOR). The response groups
    inventory by warehouse, then by bin. Empty bins (qty <= 0) and
    empty warehouses (sum(qty) <= 0) are omitted entirely; the POS
    Service surfaces the empty case as "out of stock" via the
    `availability: []` shape rather than a 404.

    SKU truly missing OR only present in warehouses outside the token
    scope -> 404 item_not_found (conflated to prevent enumeration).
    """
    barcode = request.args.get("barcode")
    sku = request.args.get("sku")

    if (barcode and sku) or (not barcode and not sku):
        return _err(
            "invalid_query_param",
            "exactly one of barcode or sku is required",
            422,
            {"field": "barcode|sku"},
        )

    if barcode is not None:
        err = _validate_lookup_value(barcode, "barcode")
        if err is not None:
            return err
    if sku is not None:
        err = _validate_lookup_value(sku, "sku")
        if err is not None:
            return err

    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])

    # Look up the item. Both branches return the same canonical row so
    # the rest of the function does not branch on which key was used.
    if barcode is not None:
        item = g.db.execute(
            text(
                """
                SELECT item_id, sku, item_name, upc, is_active
                  FROM items
                 WHERE upc = :barcode
                 LIMIT 1
                """
            ),
            {"barcode": barcode},
        ).fetchone()
    else:
        item = g.db.execute(
            text(
                """
                SELECT item_id, sku, item_name, upc, is_active
                  FROM items
                 WHERE sku = :sku
                 LIMIT 1
                """
            ),
            {"sku": sku},
        ).fetchone()

    if item is None or not item.is_active:
        return _err("item_not_found", "no item matches the given identifier", 404)

    # No warehouses in token scope: same 404 conflation as dockd.
    if not token_warehouse_ids:
        return _err("item_not_found", "no item matches the given identifier", 404)

    # Pull every inventory row for this item that the token can see.
    # Collapse lots within a (warehouse, bin) so the response shows one
    # qty per bin, not per lot. The lot dimension is internal; the POS
    # surface presents bins.
    rows = g.db.execute(
        text(
            """
            SELECT w.warehouse_code,
                   w.warehouse_name,
                   b.bin_code,
                   SUM(inv.quantity_on_hand - inv.quantity_allocated) AS qty
              FROM inventory inv
              JOIN warehouses w ON w.warehouse_id = inv.warehouse_id
              JOIN bins b       ON b.bin_id       = inv.bin_id
             WHERE inv.item_id      = :item_id
               AND inv.warehouse_id = ANY(:wh_ids)
             GROUP BY w.warehouse_code, w.warehouse_name, b.bin_code
             HAVING SUM(inv.quantity_on_hand - inv.quantity_allocated) > 0
             ORDER BY w.warehouse_code, b.bin_code
            """
        ),
        {"item_id": item.item_id, "wh_ids": token_warehouse_ids},
    ).fetchall()

    # In-scope produced no available stock. Distinguish "genuinely out
    # of stock everywhere" (return 200 [] so the POS Service can show
    # 'out of stock') from "stock only in warehouses outside the token
    # scope" (return 404 to prevent the token from inferring sister-
    # warehouse membership). A single LIMIT 1 probe is enough; we just
    # need to know whether ANY out-of-scope row holds available qty.
    if not rows:
        leak = g.db.execute(
            text(
                """
                SELECT 1
                  FROM inventory inv
                 WHERE inv.item_id      = :item_id
                   AND inv.warehouse_id != ALL(:wh_ids)
                   AND (inv.quantity_on_hand - inv.quantity_allocated) > 0
                 LIMIT 1
                """
            ),
            {"item_id": item.item_id, "wh_ids": token_warehouse_ids},
        ).fetchone()
        if leak is not None:
            return _err("item_not_found", "no item matches the given identifier", 404)

    # Group by warehouse. Rows are pre-ordered by warehouse_code so a
    # single pass is enough.
    availability_by_warehouse = []
    current = None
    for r in rows:
        if current is None or current["warehouse_id"] != r.warehouse_code:
            if current is not None:
                availability_by_warehouse.append(current)
            current = {
                "warehouse_id":   r.warehouse_code,
                "warehouse_name": r.warehouse_name,
                "qty_available":  0,
                "bins":           [],
            }
        current["bins"].append({
            "bin_id":   r.bin_code,
            "bin_name": r.bin_code,
            "qty":      int(r.qty),
        })
        current["qty_available"] += int(r.qty)
    if current is not None:
        availability_by_warehouse.append(current)

    body = {
        "sku":          item.sku,
        "name":         item.item_name,
        "barcode":      item.upc,
        # is_taxable is hardcoded true. items has no is_taxable column
        # in v1.10; a follow-up adds the column when a deployment
        # needs tax-exempt SKUs. The POS Service treats every item as
        # taxable under the universal tax rate from its .env.
        "is_taxable":   True,
        "availability": availability_by_warehouse,
    }
    return _draft_response(body, 200)


# ----------------------------------------------------------------------
# POST /api/v1/pos/availability-batch
# ----------------------------------------------------------------------


@pos_bp.route("/availability-batch", methods=["POST"])
@require_wms_token
@limiter.limit("120 per minute")
@with_db
def availability_batch():
    """Total available quantity for up to 32 SKUs, in one read.

    Each SKU follows GET /availability: qty_available is the sum that
    endpoint reports across the token's warehouses, and every SKU it would
    answer with 404 (unknown, inactive, or stocked only outside the token
    scope) is left out of items with nothing to say which case applied. A
    visible SKU with no stock is returned with qty_available 0.

    Items come back in request order; a repeated SKU is answered once, at
    its first position. One malformed SKU rejects the whole request.
    """
    cap_kb = get_max_body_kb()
    if request.content_length is not None and request.content_length > cap_kb * 1024:
        return _err(
            "body_too_large",
            "request body exceeds SENTRY_POS_MAX_BODY_KB",
            413,
            {"max_body_kb": cap_kb},
        )

    try:
        body = AvailabilityBatchBody.model_validate(request.get_json(silent=False))
    except ValidationError as exc:
        return _pydantic_invalid_body(exc)
    except Exception:
        return _err("invalid_body", "body is not valid JSON", 422)

    skus = list(dict.fromkeys(body.skus))
    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])
    if not token_warehouse_ids:
        return _draft_response({"items": []}, 200)

    # per_bin nets lots within a bin, and only bins left above zero count,
    # so an over-allocated bin never reduces another bin's stock. The HAVING
    # is the single endpoint's leak probe: no stock in scope but some
    # outside it drops the row here, before it reaches the app.
    rows = g.db.execute(
        text(
            """
            WITH per_bin AS (
                SELECT i.item_id, i.sku, i.item_name,
                       inv.warehouse_id = ANY(:wh_ids) AS in_scope,
                       SUM(inv.quantity_on_hand - inv.quantity_allocated) AS qty,
                       BOOL_OR(inv.quantity_on_hand - inv.quantity_allocated > 0)
                           AS has_stock
                  FROM items i
                  LEFT JOIN inventory inv ON inv.item_id = i.item_id
                 WHERE i.sku = ANY(:skus)
                   AND i.is_active
                 GROUP BY i.item_id, i.sku, i.item_name,
                          inv.warehouse_id, inv.bin_id
            )
            SELECT sku, item_name,
                   COALESCE(SUM(qty) FILTER (WHERE in_scope AND qty > 0), 0) AS qty
              FROM per_bin
             GROUP BY item_id, sku, item_name
            HAVING COALESCE(BOOL_OR(in_scope AND qty > 0), FALSE)
                OR NOT COALESCE(BOOL_OR(NOT in_scope AND has_stock), FALSE)
            """
        ),
        {"skus": skus, "wh_ids": token_warehouse_ids},
    ).fetchall()

    by_sku = {r.sku: r for r in rows}
    return _draft_response(
        {
            "items": [
                {
                    "sku":           sku,
                    "name":          by_sku[sku].item_name,
                    "qty_available": int(by_sku[sku].qty),
                }
                for sku in skus
                if sku in by_sku
            ]
        },
        200,
    )


# ----------------------------------------------------------------------
# POST /api/v1/pos/validate-cart
# ----------------------------------------------------------------------


def _classify_line(row, token_warehouse_ids):
    """Map one bulk-query row to a conflict reason or None.

    Reason precedence (most informative first):
      sku_not_found ->
      item_inactive ->
      warehouse_not_found ->
      warehouse_not_in_scope ->
      bin_not_found ->
      insufficient_stock

    A line that has multiple problems surfaces under the first
    precedence-order reason that applies; the cashier sees the most
    actionable cause without enumerating sister failures.
    """
    if row.item_id is None:
        return "sku_not_found", None
    if not row.is_active:
        return "item_inactive", None
    if row.warehouse_id is None:
        return "warehouse_not_found", None
    if row.warehouse_id not in token_warehouse_ids:
        return "warehouse_not_in_scope", None
    if row.bin_id is None:
        return "bin_not_found", None
    available = int(row.available)
    if available < int(row.requested_qty):
        return "insufficient_stock", available
    return None, None


# ----------------------------------------------------------------------
# GET /api/v1/pos/sales-orders/<so_number>
# ----------------------------------------------------------------------


@pos_bp.route("/sales-orders/<so_number>", methods=["GET"])
@require_wms_token
@limiter.limit("120 per minute")
@with_db
def sales_order_lookup(so_number):
    """Look up one sales order by so_number for a POS attach-order flow
    (Replacement / Exchange / Refund). Returns the SO header plus its lines
    (sku, name, ordered + shipped qty) so the cashier can pick which items.

    Sentry is the operational source of truth for every order since go-live;
    the POS Service calls this first and falls back to its upstream order
    system only on a 404 (historical / marketplace orders that predate Sentry).

    Scoped to the token's warehouses: an SO outside scope conflates to 404,
    the same anti-enumeration posture as /availability.
    """
    err = _validate_lookup_value(so_number, "so_number")
    if err is not None:
        return err

    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])
    if not token_warehouse_ids:
        return _err("order_not_found", "no order matches the given number", 404)

    so = g.db.execute(
        text(
            """
            SELECT so.so_id, so.so_number, so.external_id, so.order_type,
                   so.status, so.order_source, so.customer_name,
                   so.customer_phone,
                   so.shipping_address_name, so.shipping_address_line1,
                   so.shipping_address_line2, so.shipping_address_city,
                   so.shipping_address_state, so.shipping_address_postal_code,
                   so.shipping_address_country, so.shipping_address_phone,
                   w.warehouse_code
              FROM sales_orders so
              JOIN warehouses w ON w.warehouse_id = so.warehouse_id
             WHERE so.so_number = :son
               AND so.warehouse_id = ANY(:wh_ids)
             LIMIT 1
            """
        ),
        {"son": so_number, "wh_ids": token_warehouse_ids},
    ).fetchone()
    if so is None:
        return _err("order_not_found", "no order matches the given number", 404)

    lines = g.db.execute(
        text(
            """
            SELECT sol.so_line_id, sol.item_id, i.sku, i.item_name,
                   sol.quantity_ordered, sol.quantity_shipped, sol.line_number
              FROM sales_order_lines sol
              JOIN items i ON i.item_id = sol.item_id
             WHERE sol.so_id = :so_id
             ORDER BY sol.line_number, sol.so_line_id
            """
        ),
        {"so_id": so.so_id},
    ).fetchall()

    # Structured ship-to (the original destination) for the POS
    # Replacement/Exchange auto-attach: the new SO inherits where the original
    # shipped instead of forcing the rep to re-enter it. Null when the order
    # carried no structured address (older / counter-origin orders).
    ship_addr = None
    if so.shipping_address_line1:
        ship_addr = {
            "name": so.shipping_address_name,
            "line1": so.shipping_address_line1,
            "line2": so.shipping_address_line2,
            "city": so.shipping_address_city,
            "state": so.shipping_address_state,
            "postal_code": so.shipping_address_postal_code,
            "country": so.shipping_address_country,
            "phone": so.shipping_address_phone,
        }

    return _draft_response(
        {
            "so_id": so.so_id,
            "so_number": so.so_number,
            "external_id": str(so.external_id),
            "order_type": so.order_type,
            "status": so.status,
            "order_source": so.order_source,
            "customer_name": so.customer_name,
            "customer_phone": so.customer_phone,
            "shipping_address": ship_addr,
            "warehouse_code": so.warehouse_code,
            "lines": [
                {
                    "so_line_id": ln.so_line_id,
                    "item_id": ln.item_id,
                    "sku": ln.sku,
                    "item_name": ln.item_name,
                    "quantity_ordered": ln.quantity_ordered,
                    "quantity_shipped": ln.quantity_shipped,
                    "line_number": ln.line_number,
                }
                for ln in lines
            ],
        }
    )


@pos_bp.route("/validate-cart", methods=["POST"])
@require_wms_token
@limiter.limit("60 per minute")
@with_db
def validate_cart():
    """Pre-flight cart validation called by the POS Service just before
    initiating a Windcave charge. Read-only. Returns 200 valid:true
    when every line passes; 409 valid:false with all conflicts in one
    response when any line fails.
    """
    cap_bytes = get_max_body_kb() * 1024
    if request.content_length is not None and request.content_length > cap_bytes:
        return _err(
            "body_too_large",
            "request body exceeds SENTRY_POS_MAX_BODY_KB",
            413,
            {"max_body_kb": get_max_body_kb()},
        )

    try:
        body = ValidateCartBody.model_validate(request.get_json(silent=False))
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first.get("loc", ()))
        return _err(
            "invalid_body",
            "body failed schema validation",
            422,
            {"field": field, "reason": first.get("type", "value_error")},
        )
    except Exception:
        return _err("invalid_body", "body is not valid JSON", 422)

    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])

    # Bulk classification query. unnest() turns the five parallel arrays
    # into one row per line, then LEFT JOINs resolve each lookup
    # independently so a missing item / warehouse / bin produces a NULL
    # column instead of dropping the row. The aggregate keeps only
    # in-scope inventory contributing to available qty (the warehouse-
    # scope conflation lives in the Python classifier, not the SQL).
    rows = g.db.execute(
        text(
            """
            SELECT i.idx,
                   i.sku, i.warehouse_code, i.bin_code, i.requested_qty,
                   itm.item_id, itm.is_active,
                   w.warehouse_id,
                   b.bin_id,
                   COALESCE(SUM(inv.quantity_on_hand - inv.quantity_allocated), 0) AS available
              FROM unnest(
                       CAST(:idxs       AS int[]),
                       CAST(:skus       AS text[]),
                       CAST(:wh_codes   AS text[]),
                       CAST(:bin_codes  AS text[]),
                       CAST(:qtys       AS int[])
                   ) AS i(idx, sku, warehouse_code, bin_code, requested_qty)
              LEFT JOIN items      itm ON itm.sku            = i.sku
              LEFT JOIN warehouses w   ON w.warehouse_code   = i.warehouse_code
              LEFT JOIN bins       b   ON b.bin_code         = i.bin_code
                                       AND b.warehouse_id    = w.warehouse_id
              LEFT JOIN inventory  inv ON inv.item_id        = itm.item_id
                                       AND inv.bin_id        = b.bin_id
                                       AND inv.warehouse_id  = w.warehouse_id
             GROUP BY i.idx, i.sku, i.warehouse_code, i.bin_code, i.requested_qty,
                      itm.item_id, itm.is_active, w.warehouse_id, b.bin_id
             ORDER BY i.idx
            """
        ),
        {
            "idxs":      list(range(len(body.lines))),
            "skus":      [ln.sku for ln in body.lines],
            "wh_codes":  [ln.warehouse_id for ln in body.lines],
            "bin_codes": [ln.bin_id for ln in body.lines],
            "qtys":      [ln.quantity for ln in body.lines],
        },
    ).fetchall()

    conflicts = []
    for row in rows:
        reason, available_qty = _classify_line(row, token_warehouse_ids)
        if reason is None:
            continue
        entry = {
            "line_index":    row.idx,
            "sku":           row.sku,
            "warehouse_id":  row.warehouse_code,
            "bin_id":        row.bin_code,
            "requested_qty": int(row.requested_qty),
            "reason":        reason,
        }
        if available_qty is not None:
            entry["available_qty"] = available_qty
        conflicts.append(entry)

    if not conflicts:
        return _draft_response({"valid": True}, 200)

    return _draft_response({"valid": False, "conflicts": conflicts}, 409)


# ----------------------------------------------------------------------
# POST /api/v1/pos/checkout
# ----------------------------------------------------------------------


def _replay_response(cached_body, headers=None):
    """Return the cached checkout response with X-Idempotent-Replay: true."""
    extra = {"X-Idempotent-Replay": "true"}
    if headers:
        extra.update(headers)
    return _draft_response(cached_body, 200, extra_headers=extra)


def _pydantic_invalid_body(exc):
    """Translate a Pydantic ValidationError into the POS error envelope."""
    first = exc.errors()[0]
    field = ".".join(str(p) for p in first.get("loc", ()))
    return _err(
        "invalid_body",
        "body failed schema validation",
        422,
        {"field": field, "reason": first.get("type", "value_error")},
    )


def _set_lock_timeouts(db):
    """Apply SENTRY_POS_LOCK_TIMEOUT_MS / STATEMENT_TIMEOUT_MS to the
    current transaction. SQLite or any non-Postgres engine in tests
    rejects SET LOCAL; swallow so unit tests against an in-memory
    engine still work. Production is Postgres."""
    lock_ms, stmt_ms = lock_timeouts_ms()
    try:
        db.execute(text(f"SET LOCAL lock_timeout = '{int(lock_ms)}ms'"))
        db.execute(text(f"SET LOCAL statement_timeout = '{int(stmt_ms)}ms'"))
    except OperationalError:
        pass


@pos_bp.route("/checkout", methods=["POST"])
@require_wms_token
@limiter.limit(
    "30 per minute",
    exempt_when=lambda: getattr(g, "_pos_replay_hit", False),
)
@with_db
def checkout():
    """Atomically create a counter-sale SO and decrement inventory.

    Idempotent on idempotency_key. The first call commits the SO and
    caches the response body in sales_orders.cached_response_body; a
    retry with the same key + same body short-circuits to that cached
    response with X-Idempotent-Replay: true. Same key + different body
    returns 409 idempotency_key_reused_with_different_body so the POS
    Service detects a tampered retry instead of silently overwriting.
    """
    # Step 0: body cap.
    cap_bytes = get_max_body_kb() * 1024
    if request.content_length is not None and request.content_length > cap_bytes:
        return _err(
            "body_too_large",
            "request body exceeds SENTRY_POS_MAX_BODY_KB",
            413,
            {"max_body_kb": get_max_body_kb()},
        )

    # Step 0a: parse.
    try:
        body = CheckoutBody.model_validate(request.get_json(silent=False))
    except ValidationError as exc:
        return _pydantic_invalid_body(exc)
    except Exception:
        return _err("invalid_body", "body is not valid JSON", 422)

    body_dict = body.model_dump(mode="json")

    # Step 0b: canonical body hash (idempotency_key excluded).
    body_hash = canonical_body_sha256(body_dict)
    idempotency_key_str = body_dict["idempotency_key"]

    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])

    # Step 0c: warm-cache replay short-circuit. cached_response_body is
    # written in the same transaction as the SO insert and stays
    # immutable thereafter, so read-committed semantics are sound.
    cached = g.db.execute(
        text(
            """
            SELECT so_id, so_number, idempotency_body_hash, cached_response_body
              FROM sales_orders
             WHERE idempotency_key = :key
             LIMIT 1
            """
        ),
        {"key": idempotency_key_str},
    ).fetchone()
    if cached is not None:
        if cached.idempotency_body_hash != body_hash:
            return _err(
                "idempotency_key_reused_with_different_body",
                "idempotency_key matches an existing SO but body differs",
                409,
                {"existing_so_id": cached.so_number},
            )
        if cached.cached_response_body is not None:
            g._pos_replay_hit = True
            return _replay_response(cached.cached_response_body)
        # cached_response_body NULL: a peer is still in-flight under
        # the same key. Fall through; the ON CONFLICT path on our
        # INSERT will block on the unique constraint until the peer
        # commits or aborts.

    # Step 1: per-line warehouse scope check. Wire-level warehouse_id
    # is warehouses.warehouse_code; resolve to integer id for the scope
    # comparison. Out-of-scope warehouses surface as 403 immediately
    # (before any locks) so the cashier sees a fast reject.
    wh_codes = sorted({ln.warehouse_id for ln in body.lines})
    wh_rows = g.db.execute(
        text(
            "SELECT warehouse_id, warehouse_code FROM warehouses "
            " WHERE warehouse_code = ANY(:codes)"
        ),
        {"codes": wh_codes},
    ).fetchall()
    wh_code_to_id = {r.warehouse_code: r.warehouse_id for r in wh_rows}
    for idx, ln in enumerate(body.lines):
        wh_id = wh_code_to_id.get(ln.warehouse_id)
        if wh_id is None:
            # Falls into fulfillment_failed below; classified at step 3.
            continue
        if wh_id not in token_warehouse_ids:
            return _err(
                "warehouse_not_in_scope",
                "token cannot fulfill from this warehouse",
                403,
                {"line_index": idx, "warehouse_id": ln.warehouse_id},
            )

    # Step 2: per-transaction timeouts.
    _set_lock_timeouts(g.db)

    # Step 3: bulk key resolve. unnest() one row per line; LEFT JOIN
    # items / warehouses / bins. Any unresolved row -> 422
    # fulfillment_failed with the offending line_index. The check uses
    # the same b.warehouse_id = w.warehouse_id constraint as validate-
    # cart so a bin in a sister warehouse does not match.
    try:
        resolved = g.db.execute(
            text(
                """
                SELECT i.idx,
                       i.sku, i.warehouse_code, i.bin_code, i.requested_qty,
                       itm.item_id, itm.is_active,
                       itm.external_id AS item_external_id, itm.item_name,
                       w.warehouse_id,
                       b.bin_id
                  FROM unnest(
                           CAST(:idxs       AS int[]),
                           CAST(:skus       AS text[]),
                           CAST(:wh_codes   AS text[]),
                           CAST(:bin_codes  AS text[]),
                           CAST(:qtys       AS int[])
                       ) AS i(idx, sku, warehouse_code, bin_code, requested_qty)
                  LEFT JOIN items      itm ON itm.sku           = i.sku
                  LEFT JOIN warehouses w   ON w.warehouse_code  = i.warehouse_code
                  LEFT JOIN bins       b   ON b.bin_code        = i.bin_code
                                           AND b.warehouse_id   = w.warehouse_id
                 ORDER BY i.idx
                """
            ),
            {
                "idxs":      list(range(len(body.lines))),
                "skus":      [ln.sku for ln in body.lines],
                "wh_codes":  [ln.warehouse_id for ln in body.lines],
                "bin_codes": [ln.bin_id for ln in body.lines],
                "qtys":      [ln.quantity for ln in body.lines],
            },
        ).fetchall()
    except OperationalError as exc:
        if isinstance(exc.orig, (LockNotAvailable, QueryCanceled)):
            g.db.rollback()
            return _lock_contention()
        raise

    # Backorder (create-without-stock): the line has no stock location, so the
    # POS sends empty warehouse_id / bin_id and the SO is assigned to the
    # header. Only the sku (-> a live item) must resolve; warehouse/bin are not
    # required. A normal order still requires all four so a bad location fails
    # here exactly as before.
    is_backorder = bool(body.backorder)
    for row in resolved:
        unresolved = row.item_id is None or not row.is_active
        if not is_backorder:
            unresolved = unresolved or row.warehouse_id is None or row.bin_id is None
        if unresolved:
            g.db.rollback()
            return _err(
                "fulfillment_failed",
                "could not resolve sku for line" if is_backorder
                else "could not resolve sku / warehouse / bin for line",
                422,
                {
                    "failed_line_index": row.idx,
                    "sku":              row.sku,
                    "warehouse_id":     row.warehouse_code,
                    "bin_id":           row.bin_code,
                },
            )

    # Step 4: pre-fetch so_id; build so_number. For a replacement / exchange
    # the SO is a child of the original order: look up the parent (in token
    # scope), mint <parent>-REPLACEMENT / -EXCHANGE, and link parent_so_id.
    # Everything else is a fresh POS-{so_id} sale.
    so_id = g.db.execute(
        text("SELECT nextval('sales_orders_so_id_seq')")
    ).scalar()
    order_type = body.order_type or "sale"
    parent_so_id = None
    if order_type in ("replacement", "exchange"):
        if not body.parent_so_number:
            return _err(
                "parent_so_required",
                "replacement / exchange requires parent_so_number",
                422,
                {"field": "parent_so_number"},
            )
        token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])
        parent = g.db.execute(
            text(
                """
                SELECT so_id, so_number FROM sales_orders
                 WHERE so_number = :pn AND warehouse_id = ANY(:wh)
                 LIMIT 1
                """
            ),
            {"pn": body.parent_so_number, "wh": token_warehouse_ids},
        ).fetchone()
        if parent is None:
            return _err(
                "parent_so_not_found",
                "no order matches parent_so_number",
                404,
            )
        parent_so_id = parent.so_id
        so_number = mint_child_so_number(
            g.db,
            parent_so_id=parent.so_id,
            parent_so_number=parent.so_number,
            order_type=order_type,
        )
    else:
        so_number = f"POS-{so_id}"

    # Header warehouse_id: the SO row carries one warehouse_id (NOT
    # NULL); per-line allocations capture the cross-warehouse truth.
    # Pick the first line's resolved warehouse for the header label.
    #
    # Backorder: the lines carry no warehouse, so the SO is assigned to the
    # backorder warehouse, which must be where restock is received (the
    # receiving auto-fulfill hook matches on warehouse_id when it clears
    # the backorder). See BACKORDER_WAREHOUSE_CODE above; 422 when it
    # cannot be resolved.
    if is_backorder:
        bo_code = _backorder_warehouse_code()
        if bo_code:
            bo_wh = g.db.execute(
                text(
                    "SELECT warehouse_id, warehouse_code FROM warehouses "
                    " WHERE warehouse_code = :code LIMIT 1"
                ),
                {"code": bo_code},
            ).fetchone()
        else:
            # Unset: fall back to the only warehouse, if there is exactly one.
            # LIMIT 2 so a second row is detectable rather than silently
            # picking whichever sorts first.
            rows = g.db.execute(
                text(
                    "SELECT warehouse_id, warehouse_code FROM warehouses "
                    " ORDER BY warehouse_id LIMIT 2"
                )
            ).fetchall()
            bo_wh = rows[0] if len(rows) == 1 else None
        if bo_wh is None:
            g.db.rollback()
            return _err(
                "backorder_warehouse_unavailable",
                (
                    f"no warehouse with code '{bo_code}' "
                    "for backorder fulfillment"
                    if bo_code
                    else "set BACKORDER_WAREHOUSE_CODE to the warehouse that "
                         "receives restock; it cannot be inferred when the "
                         "deployment has more than one warehouse"
                ),
                422,
            )
        header_wh_id = bo_wh.warehouse_id
        header_wh_code = bo_wh.warehouse_code
    else:
        header_wh_id = resolved[0].warehouse_id
        header_wh_code = resolved[0].warehouse_code

    # Step 5: INSERT sales_orders ON CONFLICT (idempotency_key) DO
    # NOTHING. The unique constraint is the cross-request sentinel;
    # two concurrent retries with the same key cannot both create an
    # SO. ON CONFLICT returning zero rows means a peer committed
    # during step 0c -> re-read for the cached body and replay or 409.
    #
    # Phone-order mode flips two header fields: status -> OPEN (the SO
    # enters the existing pick queue instead of bypassing it) and
    # shipped_at -> NULL (the order hasn't shipped; the picker sets it
    # later).
    # Backorder overrides the status to WAITING_STOCK: the SO carries its
    # payment normally but has no allocatable stock, so it lands on the
    # backorder screen and clears through the receiving hook when stock arrives.
    # shipped_at stays NULL (nothing shipped) and backorder_opened_at is stamped
    # so the dashboard's ready-to-ship tab and the waiting-age sort work.
    if is_backorder:
        header_status = SO_WAITING_STOCK
        header_shipped_at = None
    else:
        header_status = "OPEN" if body.is_phone_order else "SHIPPED"
        header_shipped_at = None if body.is_phone_order else body.completed_at
    header_backorder_opened_at = (
        datetime.now(timezone.utc) if is_backorder else None
    )
    # order_origin is wire-driven: POS sends the literal label ("POS" /
    # "Phone Order") and Sentry stores it as-is. Older POS clients that
    # do not send the field still land as NULL which is the pre-feature
    # behaviour.
    header_order_origin = body.order_origin
    # ship_address is a phone-order concept: the warehouse picker needs to know
    # where to send the parcel. A counter sale has no shipping leg (the
    # customer leaves the store with the goods) so the column is forced to
    # NULL even if the wire body carried a value. customer_name / phone /
    # email stay regardless -- those are receipt/loyalty capture that
    # apply to both flows.
    header_ship_address = body.ship_address if body.is_phone_order else None
    # Structured ship-to (phone-order Phase 3): populate the sales_orders
    # shipping_address_* columns the picking ticket reads. Gated on phone
    # order exactly like ship_address -- a counter sale leaves them NULL.
    header_ship = body.shipping_address if body.is_phone_order else None
    # Money columns (NUMERIC(12,2) dollars). The POS owns the arithmetic and
    # sends integer cents; convert at the boundary. order_total is now persisted
    # on every POS SO (previously left NULL, with totals only in audit_log);
    # customer_shipping_paid carries the rep-entered freight charge (0 on a
    # counter sale, since the POS only sends shipping on phone orders). Decimal
    # avoids the float artefact that 995/100 would otherwise introduce.
    header_shipping_paid = Decimal(body.payment_summary.shipping_cents) / 100
    header_order_total = Decimal(body.payment_summary.total_cents) / 100
    # Ship method is a phone-order fulfillment field (the pick ticket reads it);
    # a counter sale has no shipping leg, so force NULL like ship_address.
    header_ship_method = body.ship_method if body.is_phone_order else None
    # Customer-service memo -> sales_orders.memo (TEXT, mig 055), the same
    # column the admin SO page and the floor screens already read, so no
    # display-side change is needed. Whitespace-only trims to NULL, matching
    # the admin memo PATCH. Deliberately NOT gated on is_phone_order: the
    # memo is order-type-agnostic.
    header_memo = (body.memo or "").strip() or None
    # Mint the SO external_id up front (rather than inline in the INSERT
    # params) so the backorder.opened emit below can reference the same UUID
    # it stamps on the row.
    so_external_id = str(_uuid.uuid4())
    try:
        inserted = g.db.execute(
            text(
                """
                INSERT INTO sales_orders (
                    so_id, so_number, so_barcode, status, warehouse_id,
                    created_by, created_at, shipped_at, external_id,
                    order_source, order_type, parent_so_id, order_origin,
                    customer_name, customer_phone, customer_email, ship_address,
                    shipping_address_name, shipping_address_line1,
                    shipping_address_line2, shipping_address_city,
                    shipping_address_state, shipping_address_postal_code,
                    shipping_address_country, shipping_address_phone,
                    order_total, customer_shipping_paid, ship_method, memo,
                    backorder_opened_at,
                    external_txn_ref, idempotency_key, idempotency_body_hash
                ) VALUES (
                    :so_id, :so_number, :so_number, :status, :wh_id,
                    'pos', NOW(), :shipped_at, :ext_id,
                    'pos', :order_type, :parent_so_id, :order_origin,
                    :customer_name, :customer_phone, :customer_email, :ship_address,
                    :ship_name, :ship_line1, :ship_line2, :ship_city,
                    :ship_state, :ship_postal, :ship_country, :ship_phone,
                    :order_total, :shipping_paid, :ship_method, :memo,
                    :backorder_opened_at,
                    :external_txn_ref, :idempotency_key, :body_hash
                )
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING so_id
                """
            ),
            {
                "so_id":            so_id,
                "so_number":        so_number,
                "status":           header_status,
                "wh_id":            header_wh_id,
                "shipped_at":       header_shipped_at,
                "ext_id":           so_external_id,
                "order_origin":     header_order_origin,
                "order_type":       order_type,
                "parent_so_id":     parent_so_id,
                "customer_name":    body.customer_name,
                "customer_phone":   body.customer_phone,
                "customer_email":   body.customer_email,
                "ship_address":     header_ship_address,
                "ship_name":        header_ship.name if header_ship else None,
                "ship_line1":       header_ship.line1 if header_ship else None,
                "ship_line2":       header_ship.line2 if header_ship else None,
                "ship_city":        header_ship.city if header_ship else None,
                "ship_state":       header_ship.state if header_ship else None,
                "ship_postal":      header_ship.postal_code if header_ship else None,
                "ship_country":     header_ship.country if header_ship else None,
                "ship_phone":       header_ship.phone if header_ship else None,
                "order_total":      header_order_total,
                "shipping_paid":    header_shipping_paid,
                "ship_method":      header_ship_method,
                "memo":             header_memo,
                "backorder_opened_at": header_backorder_opened_at,
                "external_txn_ref": body.external_txn_ref,
                "idempotency_key":  idempotency_key_str,
                "body_hash":        body_hash,
            },
        ).fetchone()
    except OperationalError as exc:
        if isinstance(exc.orig, (LockNotAvailable, QueryCanceled)):
            g.db.rollback()
            return _lock_contention()
        raise

    if inserted is None:
        # Peer committed under the same key while we were preparing
        # this transaction. Re-read for the cached body.
        peer = g.db.execute(
            text(
                """
                SELECT so_number, idempotency_body_hash, cached_response_body
                  FROM sales_orders
                 WHERE idempotency_key = :key
                """
            ),
            {"key": idempotency_key_str},
        ).fetchone()
        g.db.rollback()
        if peer is None:
            return _lock_contention()
        if peer.idempotency_body_hash != body_hash:
            return _err(
                "idempotency_key_reused_with_different_body",
                "idempotency_key matches an existing SO but body differs",
                409,
                {"existing_so_id": peer.so_number},
            )
        if peer.cached_response_body is None:
            return _lock_contention()
        g._pos_replay_hit = True
        return _replay_response(peer.cached_response_body)

    # Step 6: apply the lines. Backorder skips the stock gate entirely -- there
    # is nothing to reserve or decrement -- and inserts each line PENDING with
    # quantity_ordered only; the receiving auto-fulfill hook flips the SO to
    # OPEN when that warehouse receives the item. A normal order runs the stock
    # gate below (unchanged).
    if is_backorder:
        for r in resolved:
            ln = body.lines[r.idx]
            g.db.execute(
                text(
                    """
                    INSERT INTO sales_order_lines (
                        so_id, item_id, quantity_ordered, quantity_allocated,
                        quantity_picked, quantity_packed, quantity_shipped,
                        line_number, status
                    ) VALUES (
                        :so_id, :item_id, :qty, 0,
                        0, 0, 0,
                        :line_number, 'PENDING'
                    )
                    """
                ),
                {
                    "so_id":       so_id,
                    "item_id":     r.item_id,
                    "qty":         ln.quantity,
                    "line_number": r.idx + 1,
                },
            )
        # Emit backorder.opened so a POS create-without-stock backorder reaches
        # the notification path at parity with the admin partial-fulfill BO.
        # This SO has no parent (it IS the backorder, not a -BO child), so
        # parent_so_* are null. The cashier is a real Sentry user via SSO, so
        # opened_by resolves from cashier_id the same way the admin flow
        # resolves its actor. Inside the checkout transaction; idempotent on
        # source_txn_id so a replay never double-emits. Teams delivery rides
        # the (separate) event-drain worker.
        emit_event(
            g.db,
            event_type="backorder.opened",
            event_version=1,
            aggregate_type="sales_order",
            aggregate_id=so_id,
            aggregate_external_id=so_external_id,
            warehouse_id=header_wh_id,
            source_txn_id=idempotency_key_str,
            payload={
                "backorder_so_external_id": so_external_id,
                "backorder_so_number": so_number,
                "parent_so_external_id": None,
                "parent_so_number": None,
                "warehouse_id": header_wh_id,
                "customer_name": body.customer_name,
                "items": [
                    {
                        "item_external_id": str(r.item_external_id),
                        "sku": r.sku,
                        "item_name": r.item_name,
                        "qty": r.requested_qty,
                    }
                    for r in resolved
                ],
                "opened_by_user_external_id": get_user_external_id(
                    g.db, body.cashier_id
                ),
                "opened_at": header_backorder_opened_at.isoformat().replace(
                    "+00:00", "Z"
                ),
            },
        )
    else:
        # Step 6: per-line FOR UPDATE + decrement, ORDER BY (item_id, bin_id)
        # deterministic to prevent deadlock between concurrent checkouts
        # touching overlapping inventory.
        sorted_resolved = sorted(
            resolved,
            key=lambda r: (r.item_id, r.bin_id),
        )
        try:
            for r in sorted_resolved:
                ln = body.lines[r.idx]
                inv = g.db.execute(
                    text(
                        """
                        SELECT inventory_id, quantity_on_hand, quantity_allocated
                          FROM inventory
                         WHERE item_id = :item_id
                           AND warehouse_id = :wh_id
                           AND bin_id = :bin_id
                         ORDER BY inventory_id
                         LIMIT 1
                         FOR UPDATE
                        """
                    ),
                    {
                        "item_id": r.item_id,
                        "wh_id":   r.warehouse_id,
                        "bin_id":  r.bin_id,
                    },
                ).fetchone()
                available = 0 if inv is None else (
                    int(inv.quantity_on_hand) - int(inv.quantity_allocated)
                )
                if inv is None or available < ln.quantity:
                    g.db.rollback()
                    return _err(
                        "fulfillment_failed",
                        f"could not decrement inventory for line {r.idx}",
                        422,
                        {
                            "failed_line_index": r.idx,
                            "sku":               r.sku,
                            "warehouse_id":      r.warehouse_code,
                            "bin_id":            r.bin_code,
                            "available_qty":     available,
                        },
                    )
                if body.is_phone_order:
                    # Phone-order path: SO line lands at status=OPEN with
                    # quantity_allocated=qty (the unit is reserved for this
                    # order). picked/packed/shipped stay 0 -- the picker
                    # advances them when fulfilling.
                    g.db.execute(
                        text(
                            """
                            INSERT INTO sales_order_lines (
                                so_id, item_id, quantity_ordered, quantity_allocated,
                                quantity_picked, quantity_packed, quantity_shipped,
                                line_number, status
                            ) VALUES (
                                :so_id, :item_id, :qty, :qty,
                                0, 0, 0,
                                :line_number, 'OPEN'
                            )
                            """
                        ),
                        {
                            "so_id":       so_id,
                            "item_id":     r.item_id,
                            "qty":         ln.quantity,
                            "line_number": r.idx + 1,
                        },
                    )
                    # Reserve instead of decrement: bump quantity_allocated
                    # so the available calculation (on_hand - allocated)
                    # drops, but the physical stock stays in its bin
                    # until the picker removes it.
                    g.db.execute(
                        text(
                            """
                            UPDATE inventory
                               SET quantity_allocated = quantity_allocated + :qty,
                                   updated_at         = NOW()
                             WHERE inventory_id = :inventory_id
                            """
                        ),
                        {"qty": ln.quantity, "inventory_id": inv.inventory_id},
                    )
                else:
                    # Counter-sale path: SO line skips the OPEN -> PICKED ->
                    # PACKED -> SHIPPED lifecycle. All per-line quantity
                    # columns equal the line quantity and the line status
                    # is SHIPPED.
                    g.db.execute(
                        text(
                            """
                            INSERT INTO sales_order_lines (
                                so_id, item_id, quantity_ordered, quantity_allocated,
                                quantity_picked, quantity_packed, quantity_shipped,
                                line_number, status
                            ) VALUES (
                                :so_id, :item_id, :qty, 0,
                                :qty, :qty, :qty,
                                :line_number, 'SHIPPED'
                            )
                            """
                        ),
                        {
                            "so_id":       so_id,
                            "item_id":     r.item_id,
                            "qty":         ln.quantity,
                            "line_number": r.idx + 1,
                        },
                    )
                    # Decrement on_hand by the line quantity. POS skips the
                    # allocation reservation step so quantity_allocated stays
                    # 0 on the inventory row; the available calculation
                    # (on_hand - allocated) drops by the line quantity.
                    g.db.execute(
                        text(
                            """
                            UPDATE inventory
                               SET quantity_on_hand = quantity_on_hand - :qty,
                                   updated_at       = NOW()
                             WHERE inventory_id = :inventory_id
                            """
                        ),
                        {"qty": ln.quantity, "inventory_id": inv.inventory_id},
                    )
        except OperationalError as exc:
            if isinstance(exc.orig, (LockNotAvailable, QueryCanceled)):
                g.db.rollback()
                return _lock_contention()
            raise

    # Exchange: auto-create the <orig>-RMA so the returned items can come back.
    # The new items shipped on the exchange SO above; the returned items are
    # received later against this RMA (operational only, no event). Same
    # transaction, so the SO and its RMA commit together.
    if order_type == "exchange" and parent_so_id is not None and body.returned_items:
        rma_lines = []
        for ri in body.returned_items:
            item_row = g.db.execute(
                text("SELECT item_id FROM items WHERE sku = :sku"),
                {"sku": ri.sku},
            ).fetchone()
            if item_row is None:
                # A returned item must be a real SKU. A typo would otherwise be
                # silently dropped from the RMA, so the customer gets credited
                # for an exchange whose return never gets booked. Fail closed.
                g.db.rollback()
                return _err(
                    "returned_item_unknown_sku",
                    f"returned item SKU '{ri.sku}' does not exist",
                    422,
                    {"sku": ri.sku},
                )
            orig_line = g.db.execute(
                text(
                    """
                    SELECT so_line_id FROM sales_order_lines
                     WHERE so_id = :pid AND item_id = :iid
                     ORDER BY so_line_id
                     LIMIT 1
                    """
                ),
                {"pid": parent_so_id, "iid": item_row.item_id},
            ).fetchone()
            if orig_line is None:
                # You can only return what was on the original order. An item not
                # on the parent would create an orphaned RMA line (a return for
                # something never bought), so reject the exchange.
                g.db.rollback()
                return _err(
                    "returned_item_not_on_parent",
                    f"returned item SKU '{ri.sku}' is not on order "
                    f"{body.parent_so_number}",
                    422,
                    {"sku": ri.sku, "parent_so_number": body.parent_so_number},
                )
            rma_lines.append(
                {
                    "item_id": item_row.item_id,
                    "quantity": ri.quantity,
                    "original_so_line_id": orig_line.so_line_id,
                }
            )
        if rma_lines:
            create_rma(
                g.db,
                original_so_id=parent_so_id,
                lines=rma_lines,
                created_by="pos",
            )

    # Step 7: audit_log. Pricing fields ride in details; mig 056 did
    # not add per-line price columns, and the audit log is the
    # archival venue. The hash chain trigger anchors the entry so a
    # post-incident reconstruction is tamper-evident.
    audit_lines = [
        {
            "sku":              ln.sku,
            "warehouse_id":     ln.warehouse_id,
            "bin_id":           ln.bin_id,
            "quantity":         ln.quantity,
            "unit_price_cents": ln.unit_price_cents,
            "tax_cents":        ln.tax_cents,
            "line_total_cents": ln.line_total_cents,
        }
        for ln in body.lines
    ]
    write_audit_log(
        g.db,
        action_type=ACTION_POS_CHECKOUT,
        entity_type="SO",
        entity_id=so_id,
        user_id=body.cashier_id,
        warehouse_id=header_wh_id,
        details={
            "idempotency_key":  idempotency_key_str,
            "external_txn_ref": body.external_txn_ref,
            "terminal_id":      body.terminal_id,
            "so_number":        so_number,
            "shipping_cents":   body.payment_summary.shipping_cents,
            "total_cents":      body.payment_summary.total_cents,
            "payment_method":   body.payment_summary.method,
            "header_warehouse": header_wh_code,
            "is_phone_order":   body.is_phone_order,
            "customer_name":    body.customer_name,
            "customer_phone":   body.customer_phone,
            "customer_email":   body.customer_email,
            "ship_address":     body.ship_address,
            "ship_method":      header_ship_method,
            "memo":             header_memo,
            "lines":            audit_lines,
        },
    )

    # Step 8 + 9: build the response and cache it on the SO row.
    response_body_dict = {
        "so_id":     so_number,
        "so_number": so_number,
        "replayed":  False,
    }
    g.db.execute(
        text(
            """
            UPDATE sales_orders
               SET cached_response_body = CAST(:body AS jsonb)
             WHERE so_id = :so_id
            """
        ),
        {
            "so_id": so_id,
            "body":  json.dumps(response_body_dict),
        },
    )

    g.db.commit()

    return _draft_response(response_body_dict, 200)


# ----------------------------------------------------------------------
# POST /api/v1/pos/refund
# ----------------------------------------------------------------------


# 90-day refund window from the doc. The original SO must have been
# created within this window for a refund to be accepted.
_REFUND_WINDOW_DAYS = 90


def _bulk_resolve_locations(db, lines_locations):
    """Resolve a list of (sku, warehouse_code, bin_code) tuples to the
    matching (item_id, warehouse_id, bin_id) integer triples via a
    single unnest()-LEFT JOIN query.

    Used by the refund route to translate the audit_log-captured
    line locations of the original sale into internal IDs for the
    SELECT FOR UPDATE + re-increment step. Returns one result row
    per input tuple, in input order; any unresolved row carries
    NULL columns and the caller treats that as a data-integrity
    surprise (the original sale created these inventory rows; they
    should not have been deleted between sale and refund).
    """
    return db.execute(
        text(
            """
            SELECT i.idx, i.sku, i.warehouse_code, i.bin_code, i.qty,
                   itm.item_id,
                   w.warehouse_id,
                   b.bin_id
              FROM unnest(
                       CAST(:idxs       AS int[]),
                       CAST(:skus       AS text[]),
                       CAST(:wh_codes   AS text[]),
                       CAST(:bin_codes  AS text[]),
                       CAST(:qtys       AS int[])
                   ) AS i(idx, sku, warehouse_code, bin_code, qty)
              LEFT JOIN items      itm ON itm.sku           = i.sku
              LEFT JOIN warehouses w   ON w.warehouse_code  = i.warehouse_code
              LEFT JOIN bins       b   ON b.bin_code        = i.bin_code
                                       AND b.warehouse_id   = w.warehouse_id
             ORDER BY i.idx
            """
        ),
        {
            "idxs":      list(range(len(lines_locations))),
            "skus":      [ln["sku"] for ln in lines_locations],
            "wh_codes":  [ln["warehouse_id"] for ln in lines_locations],
            "bin_codes": [ln["bin_id"] for ln in lines_locations],
            "qtys":      [ln["quantity"] for ln in lines_locations],
        },
    ).fetchall()


@pos_bp.route("/refund", methods=["POST"])
@require_wms_token
@limiter.limit(
    "10 per minute",
    exempt_when=lambda: getattr(g, "_pos_replay_hit", False),
)
@with_db
def refund():
    """Atomically reverse a previously-completed POS sale.

    Creates a credit-memo SO (negative-quantity sibling of the
    original) and re-increments inventory back to the original
    warehouse + bin. Idempotent on the refund's idempotency_key
    (separate from the original sale's key). Marks the original SO
    with refunded_at + refund_so_id so a second refund attempt
    surfaces as 422 already_refunded.

    Server-side rules:
    - 90-day window from the original sale's created_at.
    - Tender lock: card sales refund to card, cash sales refund to
      cash. Comparison reads the original payment_method from the
      POS_CHECKOUT audit_log row.
    - Once refunded, never again.
    - Original SO must be POS-source + sale (not refund) + SHIPPED;
      missing / out-of-scope / wrong-source / wrong-state all
      conflate to 404 original_so_not_found to prevent enumeration.
    """
    cap_bytes = get_max_body_kb() * 1024
    if request.content_length is not None and request.content_length > cap_bytes:
        return _err(
            "body_too_large",
            "request body exceeds SENTRY_POS_MAX_BODY_KB",
            413,
            {"max_body_kb": get_max_body_kb()},
        )

    try:
        body = RefundBody.model_validate(request.get_json(silent=False))
    except ValidationError as exc:
        return _pydantic_invalid_body(exc)
    except Exception:
        return _err("invalid_body", "body is not valid JSON", 422)

    body_dict = body.model_dump(mode="json")
    body_hash = canonical_body_sha256(body_dict)
    idempotency_key_str = body_dict["idempotency_key"]

    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])

    # Warm-cache replay short-circuit on the REFUND idempotency_key.
    # The credit-memo SO row carries the key; the original sale's row
    # carries its own (different) key.
    cached = g.db.execute(
        text(
            """
            SELECT so_id, so_number, idempotency_body_hash, cached_response_body
              FROM sales_orders
             WHERE idempotency_key = :key
             LIMIT 1
            """
        ),
        {"key": idempotency_key_str},
    ).fetchone()
    if cached is not None:
        if cached.idempotency_body_hash != body_hash:
            return _err(
                "idempotency_key_reused_with_different_body",
                "idempotency_key matches an existing refund but body differs",
                409,
                {"existing_refund_so_id": cached.so_number},
            )
        if cached.cached_response_body is not None:
            g._pos_replay_hit = True
            return _replay_response(cached.cached_response_body)
        # cached_response_body NULL: in-flight peer; fall through.

    _set_lock_timeouts(g.db)

    # Lock the original SO. Conflate every "you can't refund this"
    # cause to 404 original_so_not_found (missing, out-of-scope,
    # wrong source, wrong state) so the token cannot enumerate
    # sister-warehouse SOs or distinguish a non-POS SO from a missing
    # one. The 422 conditions (90-day window, tender mismatch,
    # already refunded) are intentional informational responses
    # because the token already knows the SO exists -- they are
    # operator-actionable errors, not enumeration vectors.
    if not token_warehouse_ids:
        return _err("original_so_not_found", "no POS SO found with the given id", 404)

    try:
        original = g.db.execute(
            text(
                """
                SELECT so_id, so_number, status, warehouse_id, created_at,
                       order_source, order_type,
                       refunded_at, refund_so_id
                  FROM sales_orders
                 WHERE so_number      = :osn
                   AND order_source   = 'pos'
                   AND order_type     = 'sale'
                   AND warehouse_id   = ANY(:wh_ids)
                 FOR UPDATE
                """
            ),
            {
                "osn":     body.original_so_id,
                "wh_ids":  token_warehouse_ids,
            },
        ).fetchone()
    except OperationalError as exc:
        if isinstance(exc.orig, (LockNotAvailable, QueryCanceled)):
            g.db.rollback()
            return _lock_contention()
        raise

    if original is None:
        g.db.rollback()
        return _err("original_so_not_found", "no POS SO found with the given id", 404)

    # already_refunded is checked BEFORE the status gate below: a full refund
    # now flips the original to CANCELLED, so a second refund attempt would
    # otherwise trip the "must be SHIPPED" gate and 404 instead of surfacing
    # the intended 422 already_refunded.
    if original.refunded_at is not None or original.refund_so_id is not None:
        existing_refund_so_number = None
        if original.refund_so_id is not None:
            row = g.db.execute(
                text("SELECT so_number FROM sales_orders WHERE so_id = :id"),
                {"id": original.refund_so_id},
            ).fetchone()
            if row is not None:
                existing_refund_so_number = row.so_number
        g.db.rollback()
        return _err(
            "already_refunded",
            "original SO has already been refunded",
            422,
            {"existing_refund_so_id": existing_refund_so_number},
        )

    if original.status != "SHIPPED":
        # Wrong state (an OPEN phone order, an SO cancelled for some other
        # reason, etc.). Conflate to 404 so a token cannot probe SO state.
        g.db.rollback()
        return _err("original_so_not_found", "no POS SO found with the given id", 404)

    # 90-day window. Comparing the original sale's created_at against
    # NOW(). Postgres handles the interval math.
    window_check = g.db.execute(
        text(
            "SELECT (:created_at >= NOW() - INTERVAL '90 days') AS within_window"
        ),
        {"created_at": original.created_at},
    ).fetchone()
    if not window_check.within_window:
        g.db.rollback()
        return _err(
            "refund_window_expired",
            f"original sale is older than {_REFUND_WINDOW_DAYS} days",
            422,
            {"original_created_at": original.created_at.isoformat()},
        )

    # Tender mismatch + line-location lookup both come from the
    # POS_CHECKOUT audit_log row for the original SO. The audit_log
    # is the canonical archival venue for POS sale details (no
    # per-line price columns on sales_order_lines in v1.10).
    audit_row = g.db.execute(
        text(
            """
            SELECT details
              FROM audit_log
             WHERE entity_type = 'SO'
               AND entity_id   = :so_id
               AND action_type = :action
             ORDER BY log_id ASC
             LIMIT 1
            """
        ),
        {"so_id": original.so_id, "action": ACTION_POS_CHECKOUT},
    ).fetchone()
    if audit_row is None:
        # Data-integrity surprise: every POS checkout writes one
        # POS_CHECKOUT audit row in the same transaction as the SO
        # insert. A missing audit row means audit_log was tampered
        # with or the original SO was created via a different path
        # that bypassed checkout(). Fail closed; no refund without
        # the canonical line-location data.
        g.db.rollback()
        return _err(
            "original_so_not_found",
            "audit details missing for original SO",
            404,
        )

    audit_details = audit_row.details or {}
    original_payment_method = audit_details.get("payment_method")
    refund_method = body.refund_summary.method
    if original_payment_method != refund_method:
        g.db.rollback()
        return _err(
            "tender_mismatch",
            f"{original_payment_method} sale cannot be refunded as {refund_method}",
            422,
            {
                "original_method": original_payment_method,
                "refund_method":   refund_method,
            },
        )

    original_lines_locations = audit_details.get("lines") or []
    if not original_lines_locations:
        g.db.rollback()
        return _err(
            "original_so_not_found",
            "audit details carry no line locations",
            404,
        )

    # Resolve original-line (sku, warehouse_code, bin_code) to internal
    # IDs. Any unresolved row is a data-integrity surprise.
    resolved = _bulk_resolve_locations(g.db, original_lines_locations)
    for r in resolved:
        if r.item_id is None or r.warehouse_id is None or r.bin_id is None:
            g.db.rollback()
            return _err(
                "original_so_not_found",
                "could not resolve original line locations",
                404,
            )

    # What the original sold, indexed two ways: by location (sku, wh, bin) for
    # the "is this a real line on the order" check, and by item for the
    # cumulative over-refund guard (the credit-memo lines record item + qty,
    # not location, so refunded totals accrue per item).
    original_by_loc: dict = {}
    original_by_item: dict = {}
    item_to_sku: dict = {}
    for r in resolved:
        loc = (r.sku, r.warehouse_code, r.bin_code)
        original_by_loc[loc] = original_by_loc.get(loc, 0) + int(r.qty)
        original_by_item[r.item_id] = original_by_item.get(r.item_id, 0) + int(r.qty)
        item_to_sku[r.item_id] = r.sku

    # Partial refund: resolve + validate the requested lines against the
    # original. A full-order refund (lines omitted) refunds every original line.
    if body.lines is not None:
        requested_locations = [
            {
                "sku":          ln.sku,
                "warehouse_id": ln.warehouse_id,
                "bin_id":       ln.bin_id,
                "quantity":     ln.quantity,
            }
            for ln in body.lines
        ]
        lines_to_refund = _bulk_resolve_locations(g.db, requested_locations)
        for r in lines_to_refund:
            if r.item_id is None or r.warehouse_id is None or r.bin_id is None:
                g.db.rollback()
                return _err(
                    "refund_line_not_in_order",
                    "refund line does not match an original sale line",
                    422,
                    {"sku": r.sku, "warehouse_id": r.warehouse_code, "bin_id": r.bin_code},
                )
        # Each requested (sku, wh, bin), summed, must exist on the original and
        # not exceed what that location sold.
        requested_by_loc: dict = {}
        requested_by_item: dict = {}
        for r in lines_to_refund:
            loc = (r.sku, r.warehouse_code, r.bin_code)
            requested_by_loc[loc] = requested_by_loc.get(loc, 0) + int(r.qty)
            requested_by_item[r.item_id] = requested_by_item.get(r.item_id, 0) + int(r.qty)
        for loc, q in requested_by_loc.items():
            if loc not in original_by_loc or q > original_by_loc[loc]:
                g.db.rollback()
                return _err(
                    "refund_line_not_in_order",
                    "refund line quantity exceeds the original sale line",
                    422,
                    {"sku": loc[0], "warehouse_id": loc[1], "bin_id": loc[2]},
                )
    else:
        lines_to_refund = resolved
        requested_by_item = dict(original_by_item)

    # Cumulative over-refund guard. The credit-memo SOs already linked to this
    # original (parent_so_id, order_type='refund') are the refund ledger; their
    # negative line quantities sum to how much of each item has been refunded so
    # far. This refund's requested quantity, added to that, must not exceed what
    # shipped. The original SO is locked FOR UPDATE above, so concurrent refunds
    # on the same sale serialize and this aggregate is race-safe.
    ar_rows = g.db.execute(
        text(
            """
            SELECT sol.item_id AS item_id,
                   COALESCE(SUM(-sol.quantity_shipped), 0) AS refunded
              FROM sales_orders      rso
              JOIN sales_order_lines sol ON sol.so_id = rso.so_id
             WHERE rso.parent_so_id = :oid
               AND rso.order_type   = 'refund'
             GROUP BY sol.item_id
            """
        ),
        {"oid": original.so_id},
    ).fetchall()
    already_refunded_by_item = {row.item_id: int(row.refunded) for row in ar_rows}
    for item_id, req in requested_by_item.items():
        shipped = original_by_item.get(item_id, 0)
        prior = already_refunded_by_item.get(item_id, 0)
        if prior + req > shipped:
            g.db.rollback()
            return _err(
                "refund_exceeds_remaining",
                "refund quantity exceeds the unrefunded remainder for an item",
                422,
                {
                    "sku":             item_to_sku.get(item_id),
                    "shipped":         shipped,
                    "already_refunded": prior,
                    "requested":       req,
                },
            )

    # The original sale is fully refunded once every item it sold has been
    # refunded in full (counting this refund). Only then does it become a
    # cancelled sale; a partial leaves it SHIPPED so the next partial can run.
    fully_refunded = all(
        already_refunded_by_item.get(item_id, 0) + requested_by_item.get(item_id, 0)
        == shipped
        for item_id, shipped in original_by_item.items()
    )

    # Pre-fetch credit-memo so_id; mint the readable child number off the
    # original. The first refund of a sale is "<orig>-REFUND"; repeated partial
    # refunds accrue "<orig>-REFUND-2", "-3", grouping the case under the
    # original's number like the other post-fulfillment children.
    refund_so_id = g.db.execute(
        text("SELECT nextval('sales_orders_so_id_seq')")
    ).scalar()
    refund_so_number = mint_child_so_number(
        g.db,
        parent_so_id=original.so_id,
        parent_so_number=original.so_number,
        order_type="refund",
    )

    # Credit-memo money columns (NUMERIC(12,2) dollars), stored NEGATIVE to
    # mirror the negative-quantity credit lines below: a refund SO is a credit,
    # so its order_total and refunded shipping reconcile as negatives in dockd
    # and downstream consumers. The POS sends positive magnitudes in
    # refund_summary; v1 refunds
    # are full-order, so shipping is credited back in full with the order.
    refund_order_total = -Decimal(body.refund_summary.total_cents) / 100
    refund_shipping_paid = -Decimal(body.refund_summary.shipping_cents) / 100

    # INSERT the credit-memo SO. ON CONFLICT (idempotency_key) DO
    # NOTHING handles the concurrent-retry case; a peer that
    # committed during the warm-cache step gets re-read for replay.
    try:
        inserted = g.db.execute(
            text(
                """
                INSERT INTO sales_orders (
                    so_id, so_number, so_barcode, status, warehouse_id,
                    created_by, created_at, shipped_at, external_id,
                    order_source, order_type, parent_so_id,
                    order_total, customer_shipping_paid,
                    external_txn_ref, idempotency_key, idempotency_body_hash
                ) VALUES (
                    :so_id, :so_number, :so_number, 'SHIPPED', :wh_id,
                    'pos', NOW(), :shipped_at, :ext_id,
                    'pos', 'refund', :parent_so_id,
                    :order_total, :shipping_paid,
                    :external_txn_ref, :idempotency_key, :body_hash
                )
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING so_id
                """
            ),
            {
                "so_id":            refund_so_id,
                "so_number":        refund_so_number,
                "wh_id":            original.warehouse_id,
                "shipped_at":       body.completed_at,
                "ext_id":           str(_uuid.uuid4()),
                "parent_so_id":     original.so_id,
                "order_total":      refund_order_total,
                "shipping_paid":    refund_shipping_paid,
                "external_txn_ref": body.external_refund_ref,
                "idempotency_key":  idempotency_key_str,
                "body_hash":        body_hash,
            },
        ).fetchone()
    except OperationalError as exc:
        if isinstance(exc.orig, (LockNotAvailable, QueryCanceled)):
            g.db.rollback()
            return _lock_contention()
        raise

    if inserted is None:
        # Peer committed a refund under the same key while we were
        # preparing this transaction. Re-read for the cached body.
        peer = g.db.execute(
            text(
                """
                SELECT so_number, idempotency_body_hash, cached_response_body
                  FROM sales_orders
                 WHERE idempotency_key = :key
                """
            ),
            {"key": idempotency_key_str},
        ).fetchone()
        g.db.rollback()
        if peer is None:
            return _lock_contention()
        if peer.idempotency_body_hash != body_hash:
            return _err(
                "idempotency_key_reused_with_different_body",
                "idempotency_key matches an existing refund but body differs",
                409,
                {"existing_refund_so_id": peer.so_number},
            )
        if peer.cached_response_body is None:
            return _lock_contention()
        g._pos_replay_hit = True
        return _replay_response(peer.cached_response_body)

    # Per-line: SELECT FOR UPDATE inventory, INSERT credit-memo
    # sales_order_lines with NEGATIVE quantities, UPDATE inventory
    # SET on_hand = on_hand + original_qty (re-increment). lines_to_refund is
    # the requested subset on a partial refund, every original line on a full
    # one. Deterministic ordering by (item_id, bin_id) prevents deadlock
    # between concurrent refunds touching overlapping inventory.
    sorted_resolved = sorted(lines_to_refund, key=lambda r: (r.item_id, r.bin_id))
    try:
        for r in sorted_resolved:
            qty = int(r.qty)
            inv = g.db.execute(
                text(
                    """
                    SELECT inventory_id, quantity_on_hand
                      FROM inventory
                     WHERE item_id      = :item_id
                       AND warehouse_id = :wh_id
                       AND bin_id       = :bin_id
                     ORDER BY inventory_id
                     LIMIT 1
                     FOR UPDATE
                    """
                ),
                {
                    "item_id": r.item_id,
                    "wh_id":   r.warehouse_id,
                    "bin_id":  r.bin_id,
                },
            ).fetchone()
            if inv is None:
                # The original sale created this inventory row.
                # Missing means operator-run SQL (or a deletion bug)
                # has wiped it; refusing to silently fail.
                g.db.rollback()
                return _err(
                    "original_so_not_found",
                    "could not relocate original inventory row",
                    404,
                )
            g.db.execute(
                text(
                    """
                    INSERT INTO sales_order_lines (
                        so_id, item_id, quantity_ordered, quantity_allocated,
                        quantity_picked, quantity_packed, quantity_shipped,
                        line_number, status
                    ) VALUES (
                        :so_id, :item_id, :neg_qty, 0,
                        :neg_qty, :neg_qty, :neg_qty,
                        :line_number, 'SHIPPED'
                    )
                    """
                ),
                {
                    "so_id":       refund_so_id,
                    "item_id":     r.item_id,
                    "neg_qty":     -qty,
                    "line_number": r.idx + 1,
                },
            )
            g.db.execute(
                text(
                    """
                    UPDATE inventory
                       SET quantity_on_hand = quantity_on_hand + :qty,
                           updated_at       = NOW()
                     WHERE inventory_id = :inventory_id
                    """
                ),
                {"qty": qty, "inventory_id": inv.inventory_id},
            )
    except OperationalError as exc:
        if isinstance(exc.orig, (LockNotAvailable, QueryCanceled)):
            g.db.rollback()
            return _lock_contention()
        raise

    # Mark the original SO refunded + cancelled, but only once it is fully
    # refunded. A fully-refunded sale flips to REFUNDED (distinct from CANCELLED) so
    # the admin/picker views stop showing it as SHIPPED, refunds read apart from
    # plain cancellations, and refunded_at +
    # refund_so_id record the completing credit-memo SO. A partial refund leaves
    # the original SHIPPED with refunded_at NULL so the order-level
    # already_refunded gate stays open for the next partial; the credit-memo SOs
    # (parent_so_id) remain the full refund ledger. refund_so_id holds the
    # completing memo; earlier partials are reachable via parent_so_id.
    if fully_refunded:
        g.db.execute(
            text(
                """
                UPDATE sales_orders
                   SET refunded_at  = NOW(),
                       refund_so_id = :refund_so_id,
                       status       = 'REFUNDED'
                 WHERE so_id = :original_so_id
                """
            ),
            {
                "refund_so_id":   refund_so_id,
                "original_so_id": original.so_id,
            },
        )

    # The lines this credit-memo SO actually reversed (the requested subset on a
    # partial, every original line on a full refund), in the same shape as the
    # POS_CHECKOUT details.lines.
    refunded_lines = [
        {
            "sku":          r.sku,
            "warehouse_id": r.warehouse_code,
            "bin_id":       r.bin_code,
            "quantity":     int(r.qty),
        }
        for r in lines_to_refund
    ]

    # Audit log on the credit-memo SO. Mirrors POS_CHECKOUT details
    # shape so the refund row reads cleanly alongside the sale row
    # in any forensic timeline query.
    write_audit_log(
        g.db,
        action_type=ACTION_POS_REFUND,
        entity_type="SO",
        entity_id=refund_so_id,
        user_id=body.cashier_id,
        warehouse_id=original.warehouse_id,
        details={
            "idempotency_key":           idempotency_key_str,
            "external_refund_ref":       body.external_refund_ref,
            "original_external_txn_ref": body.original_external_txn_ref,
            "original_so_id":            body.original_so_id,
            "refund_so_number":          refund_so_number,
            "terminal_id":               body.terminal_id,
            "shipping_cents":            body.refund_summary.shipping_cents,
            "total_cents":               body.refund_summary.total_cents,
            "payment_method":            refund_method,
            "partial":                   body.lines is not None,
            "fully_refunded":            fully_refunded,
            "lines":                     refunded_lines,
        },
    )

    response_body_dict = {
        "refund_so_id":   refund_so_number,
        "original_so_id": original.so_number,
        "fully_refunded": fully_refunded,
        "replayed":       False,
    }
    g.db.execute(
        text(
            """
            UPDATE sales_orders
               SET cached_response_body = CAST(:body AS jsonb)
             WHERE so_id = :so_id
            """
        ),
        {
            "so_id": refund_so_id,
            "body":  json.dumps(response_body_dict),
        },
    )

    g.db.commit()

    return _draft_response(response_body_dict, 200)


# ----------------------------------------------------------------------
# POST /api/v1/pos/reference-orders
# ----------------------------------------------------------------------


@pos_bp.route("/reference-orders", methods=["POST"])
@require_wms_token
@limiter.limit(
    "30 per minute",
    exempt_when=lambda: getattr(g, "_pos_replay_hit", False),
)
@with_db
def reference_orders():
    """Ingest a minimal historical reference SO from a source-system-only
    original so a post-fulfillment child (replacement / exchange / standalone
    RMA) can link parent_so_id.

    The reference SO is operational scaffolding, not a real order: its lines are
    recorded fully shipped (picked = packed = shipped = ordered) so the original
    reads as a completed sale, but inventory is NOT touched (the goods are
    historical, not on hand) and no event is emitted (the real sale is already
    booked in the external source system). order_source = 'reference' marks it.

    Idempotent on so_number: a second call returns the existing SO with
    created=False. SKUs not present in Sentry's items are skipped (returned in
    skipped_skus) -- a discontinued original line still lets the child link.
    """
    cap_bytes = get_max_body_kb() * 1024
    if request.content_length is not None and request.content_length > cap_bytes:
        return _err(
            "body_too_large",
            "request body exceeds SENTRY_POS_MAX_BODY_KB",
            413,
            {"max_body_kb": get_max_body_kb()},
        )

    try:
        body = ReferenceOrderBody.model_validate(request.get_json(silent=False))
    except ValidationError as exc:
        return _pydantic_invalid_body(exc)
    except Exception:
        return _err("invalid_body", "body is not valid JSON", 422)

    # The reference SO lands in the token's warehouse so the warehouse-scoped
    # parent lookup at checkout (same token) finds it. The external source
    # carries no warehouse, mirroring the inbound ingest's token-warehouse
    # fallback.
    token_warehouse_ids = list(g.current_token.get("warehouse_ids") or [])
    if not token_warehouse_ids:
        return _err("no_warehouse_scope", "token has no warehouse scope", 403)
    warehouse_id = token_warehouse_ids[0]

    # Idempotent: a reference SO (or any SO) already on this number is returned
    # as-is. so_number UNIQUE is the backstop for the concurrent-create race.
    existing = g.db.execute(
        text("SELECT so_id, so_number FROM sales_orders WHERE so_number = :sn LIMIT 1"),
        {"sn": body.so_number},
    ).fetchone()
    if existing is not None:
        return _draft_response(
            {"so_id": existing.so_id, "so_number": existing.so_number, "created": False},
            200,
        )

    # Resolve SKUs -> item_id; skip any the catalog doesn't know.
    skus = [ln.sku for ln in body.lines]
    item_rows = g.db.execute(
        text("SELECT sku, item_id FROM items WHERE sku = ANY(:skus)"),
        {"skus": skus},
    ).fetchall()
    item_by_sku = {r.sku: r.item_id for r in item_rows}

    so_id = g.db.execute(
        text("SELECT nextval('sales_orders_so_id_seq')")
    ).scalar()
    inserted = g.db.execute(
        text(
            """
            INSERT INTO sales_orders (
                so_id, so_number, so_barcode, status, warehouse_id,
                created_by, created_at, shipped_at, external_id,
                order_source, order_type, order_origin,
                customer_name
            ) VALUES (
                :so_id, :so_number, :so_number, 'SHIPPED', :wh_id,
                'pos', NOW(), NOW(), :ext_id,
                'reference', 'sale', 'Reference',
                :customer_name
            )
            ON CONFLICT (so_number) DO NOTHING
            RETURNING so_id
            """
        ),
        {
            "so_id":         so_id,
            "so_number":     body.so_number,
            "wh_id":         warehouse_id,
            "ext_id":        str(_uuid.uuid4()),
            "customer_name": body.customer_name,
        },
    ).fetchone()
    if inserted is None:
        # A concurrent peer created it between the SELECT and the INSERT.
        peer = g.db.execute(
            text("SELECT so_id, so_number FROM sales_orders WHERE so_number = :sn"),
            {"sn": body.so_number},
        ).fetchone()
        g.db.rollback()
        if peer is None:
            return _err("reference_ingest_conflict", "could not ingest reference SO", 409)
        return _draft_response(
            {"so_id": peer.so_id, "so_number": peer.so_number, "created": False}, 200
        )

    skipped_skus = []
    line_number = 1
    for ln in body.lines:
        item_id = item_by_sku.get(ln.sku)
        if item_id is None:
            skipped_skus.append(ln.sku)
            continue
        # Fully-shipped historical line. NO inventory UPDATE: the reference SO
        # records a past sale, not goods leaving an on-hand bin today.
        g.db.execute(
            text(
                """
                INSERT INTO sales_order_lines (
                    so_id, item_id, quantity_ordered, quantity_allocated,
                    quantity_picked, quantity_packed, quantity_shipped,
                    line_number, status
                ) VALUES (
                    :so_id, :item_id, :qty, 0,
                    :qty, :qty, :qty,
                    :line_number, 'SHIPPED'
                )
                """
            ),
            {
                "so_id":       so_id,
                "item_id":     item_id,
                "qty":         ln.quantity,
                "line_number": line_number,
            },
        )
        line_number += 1

    write_audit_log(
        g.db,
        action_type=ACTION_POS_REFERENCE_INGEST,
        entity_type="SO",
        entity_id=so_id,
        user_id="pos",
        warehouse_id=warehouse_id,
        details={
            "so_number":    body.so_number,
            "source":       "reference",
            "skipped_skus": skipped_skus,
        },
    )

    g.db.commit()
    return _draft_response(
        {
            "so_id":        so_id,
            "so_number":    body.so_number,
            "created":      True,
            "skipped_skus": skipped_skus,
        },
        201,
    )
