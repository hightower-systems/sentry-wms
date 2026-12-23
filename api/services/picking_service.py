"""
Core picking business logic - batch creation, wave picking, pick confirmation,
short picks, batch completion.
"""

from datetime import datetime, timezone

from flask import g, has_request_context
from sqlalchemy import text

from services import reopen

from services.audit_service import write_audit_log
from services.connector_stub import enrich_order
from services.events_service import emit_event, get_user_external_id, resolve_source_external_id
from services.pick_stock import consume_reservation, lock_pick_stock, pending_sales_claims

from constants import (
    BATCH_OPEN, BATCH_IN_PROGRESS, BATCH_COMPLETED, BATCH_CANCELLED,
    SO_OPEN, SO_PICKED,
    TASK_PENDING, TASK_PICKED, TASK_SHORT, TASK_SKIPPED, TASK_RELEASED,
    ACTION_PICK, ACTION_SO_PICK_RELEASED, ACTION_SO_ALLOCATION_RELEASED,
    BIN_PICKABLE, BIN_PICKABLE_STAGING,
)


class InsufficientCoverageError(Exception):
    """Raised at batch creation when one or more SOs cannot be fully covered
    by pickable inventory in the target warehouse. Carries a structured list
    of unpickable SOs so the picker UI can surface a per-SKU shortfall modal
    and offer to drop those SOs from the batch.

    The historical bug this guards against: the inner allocation loop in
    create_pick_batch / wave_create would exit silently with remaining > 0
    when inventory was exhausted, creating fewer pick_tasks than the SO
    needed. complete_batch's pending-task count would then read zero, the
    SO would flip through PICKED -> PACKED -> SHIPPED, and the customer
    would receive a short shipment with no in-system trace.
    """
    def __init__(self, unpickable):
        self.unpickable = unpickable
        super().__init__(
            f"{len(unpickable)} sales order(s) cannot be fully picked from current inventory"
        )


def _plan_coverage(db, so_lines_by_item, warehouse_id):
    """Given a map of item_id -> list of {so_id, so_number, so_line_id, needed},
    lock the candidate inventory rows FOR UPDATE and walk contributors in
    FIFO order (by so_id then so_line_id) to decide which SOs can be fully
    covered. Returns (unpickable_by_so, inv_rows_by_item) where:

      unpickable_by_so: dict[so_id, {so_number, lines: [...]}]
      inv_rows_by_item: dict[item_id, fetched inventory rows] - returned so
                       callers reuse the same locked snapshot for the real
                       allocation pass without re-querying (which would
                       re-lock the same rows in the same transaction; cheap
                       but redundant).

    FIFO-by-so_id was chosen so two callers running back-to-back from the
    same input list make the same drop decisions. Any deterministic order
    works; so_id is stable and obvious in the audit trail.
    """
    unpickable_by_so = {}
    inv_rows_by_item = {}

    for item_id, contributions in so_lines_by_item.items():
        inv_rows = db.execute(
            text(
                """
                SELECT inv.inventory_id, inv.bin_id, inv.quantity_on_hand, inv.quantity_allocated,
                       (inv.quantity_on_hand - inv.quantity_allocated) AS available,
                       b.pick_sequence, b.bin_type, inv.lot_number, inv.updated_at
                FROM inventory inv
                JOIN bins b ON b.bin_id = inv.bin_id
                WHERE inv.item_id = :item_id
                  AND inv.warehouse_id = :wh
                  AND (inv.quantity_on_hand - inv.quantity_allocated) > 0
                  AND inv.lot_number IS NULL
                  AND NOT EXISTS (SELECT 1 FROM inventory other
                      WHERE other.item_id = inv.item_id AND other.bin_id = inv.bin_id
                        AND other.inventory_id <> inv.inventory_id)
                  AND b.bin_type IN (:bin_pickable, :bin_pickable_staging)
                ORDER BY
                  b.pick_sequence ASC,
                  inv.updated_at ASC
                FOR UPDATE OF inv
                """
            ),
            {"item_id": item_id, "wh": warehouse_id, "bin_pickable": BIN_PICKABLE, "bin_pickable_staging": BIN_PICKABLE_STAGING},
        ).fetchall()
        inv_rows_by_item[item_id] = inv_rows

        total_available = sum(r.available for r in inv_rows)

        item_info = db.execute(
            text("SELECT sku, item_name FROM items WHERE item_id = :iid"),
            {"iid": item_id},
        ).fetchone()

        sorted_contribs = sorted(contributions, key=lambda c: (c["so_id"], c["so_line_id"]))
        cumulative = 0
        for c in sorted_contribs:
            if cumulative + c["needed"] <= total_available:
                cumulative += c["needed"]
                continue
            so_id = c["so_id"]
            entry = unpickable_by_so.setdefault(
                so_id, {"so_id": so_id, "so_number": c["so_number"], "lines": []}
            )
            entry["lines"].append({
                "sku": item_info.sku if item_info else None,
                "item_name": item_info.item_name if item_info else None,
                "ordered": c["needed"],
                "available": max(0, total_available - cumulative),
            })

    return unpickable_by_so, inv_rows_by_item


def _normalize_so_reservations(db, so_id, warehouse_id):
    """Release each line's standing inventory reservation down to what has
    already been picked, so the allocation pass re-plans the line from a
    clean slate.

    A line can reach picking already reserved -- quantity_allocated up to
    quantity_ordered while quantity_picked is still short -- from POS
    phone-order checkout (reserve at checkout), admin reserve-at-creation
    (the oversell guard), or a stranded prior allocation. The coverage and
    allocation passes both key on `quantity_ordered > quantity_allocated`,
    so a fully-reserved line produced zero pick_tasks; complete_batch's
    silently-short guard then refused to finish the batch -- stranding the
    order OPEN ("already in active pick batch") and poisoning every order in
    the same batch.

    Releasing the standing reservation first (inventory + line) lets the
    unchanged allocation below reserve and task the line exactly like any
    fresh OPEN line. There is no double-book: we release before we
    re-reserve, all inside the caller's single transaction. The inventory
    decrement uses recorded inventory IDs. For older rows without IDs,
    only proceed when all unprotected units match the outstanding line.
    """
    lines = db.execute(
        text(
            "SELECT so_line_id, item_id, quantity_allocated, quantity_picked "
            "  FROM sales_order_lines "
            " WHERE so_id = :sid AND quantity_allocated > quantity_picked"
        ),
        {"sid": so_id},
    ).fetchall()
    for ln in lines:
        remaining = ln.quantity_allocated - ln.quantity_picked - reopen.release_line(db, ln.so_line_id)
        if remaining:
            rows = db.execute(text("""
                SELECT inventory_id, bin_id, lot_number,
                       quantity_allocated - quantity_count_hold - quantity_reopened AS units
                  FROM inventory WHERE item_id = :iid AND warehouse_id = :wh
                   AND quantity_allocated > quantity_count_hold + quantity_reopened
                 ORDER BY inventory_id FOR UPDATE
            """), {"iid": ln.item_id, "wh": warehouse_id}).all()
            pending = pending_sales_claims(db, ln.item_id, warehouse_id)
            releases = [(r, r.units - pending.get(r.bin_id, 0)) for r in rows]
            if (any(qty < 0 or row.lot_number is not None for row, qty in releases)
                    or sum(qty for _, qty in releases) != remaining):
                raise ValueError("Reconcile ambiguous legacy reservations before picking")
            for row, qty in releases:
                if qty:
                    db.execute(text("""
                        UPDATE inventory SET quantity_allocated = quantity_allocated - :qty,
                               updated_at = clock_timestamp() WHERE inventory_id = :iid
                    """), {"qty": qty, "iid": row.inventory_id})
        # Drop the line's standing reservation to its picked floor; the
        # allocation pass re-reserves quantity_ordered - quantity_picked.
        db.execute(
            text(
                "UPDATE sales_order_lines "
                "   SET quantity_allocated = quantity_picked "
                " WHERE so_line_id = :sid"
            ),
            {"sid": ln.so_line_id},
        )


def cancel_prior_user_batches(db, username, warehouse_id):
    """No-Resume rule: a new pick session implicitly invalidates any
    in-progress session for the same operator. Walks the user's
    OPEN / IN_PROGRESS batches in
    this warehouse and runs full_revert_batch on each so inventory
    and line state are restored before the new batch is created.
    Returns the list of cancelled batch_ids for logging / callers
    that want to surface "you abandoned N prior batches" in the UI.

    Scope choice: warehouse_id filter keeps the operator-walks-to-a-
    different-warehouse case clean (do not nuke a batch the user is
    actively running in warehouse A just because they scanned in
    warehouse B). Scanners are warehouse-pinned in practice, so this
    is conservative correctness."""
    prior = db.execute(
        text(
            "SELECT batch_id FROM pick_batches "
            " WHERE assigned_to = :user "
            "   AND warehouse_id = :wh "
            "   AND status IN (:s_open, :s_inprog) "
            "ORDER BY batch_id"
        ),
        {"user": username, "wh": warehouse_id,
         "s_open": BATCH_OPEN, "s_inprog": BATCH_IN_PROGRESS},
    ).fetchall()
    cancelled = []
    for row in prior:
        full_revert_batch(db, batch_id=row.batch_id, username=username)
        cancelled.append(row.batch_id)
    return cancelled


def _active_batch_by_so(db, so_ids):
    """Map so_id -> batch_id for every SO in `so_ids` that currently sits in an
    OPEN / IN_PROGRESS pick batch. One set-based query over the whole list."""
    return {
        row.so_id: row.batch_id
        for row in db.execute(
            text(
                """
                SELECT pbo.so_id, pb.batch_id
                FROM pick_batch_orders pbo
                JOIN pick_batches pb ON pb.batch_id = pbo.batch_id
                WHERE pbo.so_id = ANY(:so_ids)
                  AND pb.status IN (:batch_open, :batch_in_progress)
                """
            ),
            {"so_ids": so_ids, "batch_open": BATCH_OPEN,
             "batch_in_progress": BATCH_IN_PROGRESS},
        ).fetchall()
    }


def cancel_stale_self_batch(db, batch_id, username):
    """Atomically cancel `batch_id` iff it is this picker's own OPEN batch with
    no picking progress, and report whether it did.

    Backs the wave-create auto-retry. An aborted prior wave-create (the phone
    gave up at its client timeout) still runs to its commit server-side and
    leaves an OPEN batch the picker never saw; the rescan then collides with
    it. That stranded batch is safe to revert and retry over -- but only if it
    is genuinely abandoned. Two guards make that safe:

      * a row lock (SELECT ... FOR UPDATE) so the check and the revert cannot
        be split by a concurrent pick on the same batch -- the TOCTOU a plain
        unlocked status read left open, and
      * a picking-progress check: any task past PENDING, or any physically
        picked units, means the same operator is walking this batch on another
        device. We refuse and let the caller surface the 409 rather than revert
        live work out from under them.

    A batch stays OPEN for its entire pick in this schema (nothing ever writes
    IN_PROGRESS), so status alone cannot tell an abandoned stub from an active
    walk -- the task state can. That is why the guard is progress-based, not
    status-based.

    Returns True when it cancelled (the caller may retry the create), False
    otherwise. Commits the revert (or rolls back) so the caller starts its
    retry in a clean transaction."""
    row = db.execute(
        text(
            "SELECT assigned_to, status FROM pick_batches "
            " WHERE batch_id = :bid FOR UPDATE"
        ),
        {"bid": batch_id},
    ).fetchone()
    if not row or row.assigned_to != username or row.status != BATCH_OPEN:
        db.rollback()
        return False

    progressed = db.execute(
        text(
            "SELECT 1 FROM pick_tasks "
            " WHERE batch_id = :bid "
            "   AND (status <> :pending OR COALESCE(quantity_picked, 0) > 0) "
            " LIMIT 1"
        ),
        {"bid": batch_id, "pending": TASK_PENDING},
    ).fetchone()
    if progressed:
        db.rollback()
        return False

    full_revert_batch(db, batch_id=batch_id, username=username)
    db.commit()
    return True


def create_pick_batch(db, so_identifiers, warehouse_id, username, exclude_so_ids=None):
    exclude_set = set(exclude_so_ids or [])

    # No-Resume rule: scrub any in-progress batches this user
    # abandoned before starting fresh. Runs first so the per-SO
    # active-batch guard below sees a clean slate -- otherwise a
    # user whose prior batch contained one of the re-scanned SOs
    # would hit "already in active pick batch" on what is now
    # effectively a fresh session.
    cancel_prior_user_batches(db, username=username, warehouse_id=warehouse_id)

    # 1. Resolve SOs (excluded identifiers are silently dropped here; the
    # picker UI already collected them in a prior 409 response, so we don't
    # re-error on them).
    sales_orders = []
    for ident in so_identifiers:
        so = db.execute(
            text(
                """
                SELECT so_id, so_number, so_barcode, status, warehouse_id
                FROM sales_orders
                WHERE (so_number = :ident OR so_barcode = :ident)
                  AND warehouse_id = :wh
                LIMIT 1
                """
            ),
            {"ident": ident, "wh": warehouse_id},
        ).fetchone()

        if not so:
            raise ValueError(f"Sales order '{ident}' not found")
        if so.so_id in exclude_set:
            continue
        if so.status != SO_OPEN:
            raise ValueError(f"Sales order '{ident}' status is {so.status}, must be OPEN")

        # PICKING was retired as a distinct status; an OPEN SO can still be
        # sitting inside an active batch, so guard the second batch attempt
        # against the pick_batches aggregate rather than the SO row.
        active = db.execute(
            text(
                """
                SELECT pb.batch_id FROM pick_batch_orders pbo
                JOIN pick_batches pb ON pb.batch_id = pbo.batch_id
                WHERE pbo.so_id = :so_id
                  AND pb.status IN (:batch_open, :batch_in_progress)
                LIMIT 1
                """
            ),
            {"so_id": so.so_id, "batch_open": BATCH_OPEN, "batch_in_progress": BATCH_IN_PROGRESS},
        ).fetchone()
        if active:
            raise ValueError(
                f"Sales order '{ident}' is already in active pick batch {active.batch_id}"
            )

        sales_orders.append(so)

    if not sales_orders:
        raise ValueError("No sales orders to pick (all excluded or empty input)")

    # Serialize against cancellation and status edits before changing reservations.
    ids = [so.so_id for so in sales_orders]
    locked = db.execute(text("""
        SELECT so_id FROM sales_orders WHERE so_id = ANY(:ids)
          AND warehouse_id = :wh AND status = :status ORDER BY so_id FOR UPDATE
    """), {"ids": ids, "wh": warehouse_id, "status": SO_OPEN}).all()
    if len(locked) != len(ids) or _active_batch_by_so(db, ids):
        raise ValueError("Duplicate or changed order. Refresh before creating a batch.")

    # Normalize standing reservations to the picked floor first, so a line
    # that arrived already reserved (phone-order checkout, reserve-at-creation,
    # or a stranded prior allocation) still gets pick_tasks instead of being
    # skipped by the quantity_ordered > quantity_allocated coverage test.
    for so in sales_orders:
        _normalize_so_reservations(db, so.so_id, warehouse_id)

    # 1.5 Coverage pre-flight. Build the item -> contributors map FIRST so
    # we can decide which SOs are unpickable BEFORE we insert any
    # pick_batches / pick_batch_orders / inventory allocation rows. The
    # FOR UPDATE locks acquired by _plan_coverage persist through the
    # rest of this transaction so the real allocation loop below sees
    # the same inventory snapshot.
    coverage_map = {}
    for so in sales_orders:
        lines = db.execute(
            text(
                """
                SELECT so_line_id, item_id, quantity_ordered, quantity_allocated
                FROM sales_order_lines
                WHERE so_id = :so_id AND quantity_ordered > quantity_allocated
                """
            ),
            {"so_id": so.so_id},
        ).fetchall()
        for line in lines:
            needed = line.quantity_ordered - line.quantity_allocated
            if needed <= 0:
                continue
            coverage_map.setdefault(line.item_id, []).append({
                "so_id": so.so_id,
                "so_number": so.so_number,
                "so_line_id": line.so_line_id,
                "needed": needed,
            })

    unpickable, _ = _plan_coverage(db, coverage_map, warehouse_id)
    if unpickable:
        # Drop any locks + partial state. The route layer translates the
        # raised exception into a 409 with the structured unpickable list.
        db.rollback()
        raise InsufficientCoverageError(list(unpickable.values()))

    # 2. Generate batch number
    now = datetime.now(timezone.utc)
    # Microsecond resolution guards against two batches in the same
    # second colliding on pick_batches.batch_number UNIQUE -- the
    # tighter suffix collapses the second-grain race that surfaced
    # when the test suite creates multiple batches in quick succession.
    batch_number = f"BATCH-{now.strftime('%Y%m%d-%H%M%S-%f')}"

    # 3. Create pick_batches record
    result = db.execute(
        text(
            """
            INSERT INTO pick_batches (batch_number, warehouse_id, assigned_to, status)
            VALUES (:batch_number, :warehouse_id, :assigned_to, :status)
            RETURNING batch_id
            """
        ),
        {"batch_number": batch_number, "warehouse_id": warehouse_id, "assigned_to": username, "status": BATCH_OPEN},
    )
    batch_id = result.fetchone()[0]

    # 4. Create pick_batch_orders and assign totes
    orders_info = []
    for idx, so in enumerate(sales_orders, 1):
        tote_number = f"TOTE-{idx}"
        db.execute(
            text(
                """
                INSERT INTO pick_batch_orders (batch_id, so_id, tote_number)
                VALUES (:batch_id, :so_id, :tote_number)
                """
            ),
            {"batch_id": batch_id, "so_id": so.so_id, "tote_number": tote_number},
        )
        orders_info.append({"so_id": so.so_id, "so_number": so.so_number, "tote_number": tote_number})

    # 5. For each SO, for each line, allocate inventory and create pick tasks
    total_items = 0
    for order in orders_info:
        so_id = order["so_id"]
        tote_number = order["tote_number"]

        lines = db.execute(
            text(
                """
                SELECT so_line_id, item_id, quantity_ordered, quantity_allocated
                FROM sales_order_lines
                WHERE so_id = :so_id AND quantity_ordered > quantity_allocated
                """
            ),
            {"so_id": so_id},
        ).fetchall()

        for line in lines:
            needed = line.quantity_ordered - line.quantity_allocated
            if needed <= 0:
                continue

            # Find available inventory sorted by bin type preference, then FIFO
            # V-030: lock every candidate inventory row before reading
            # quantity_allocated so two concurrent batch-creates cannot
            # both allocate the same stock. FOR UPDATE OF inv restricts
            # the lock to the inventory table (bins is read-only here).
            inv_rows = db.execute(
                text(
                    """
                    SELECT inv.inventory_id, inv.bin_id, inv.quantity_on_hand, inv.quantity_allocated,
                           (inv.quantity_on_hand - inv.quantity_allocated) AS available,
                           b.pick_sequence, b.bin_type, inv.lot_number
                    FROM inventory inv
                    JOIN bins b ON b.bin_id = inv.bin_id
                    WHERE inv.item_id = :item_id
                      AND inv.warehouse_id = :wh
                      AND (inv.quantity_on_hand - inv.quantity_allocated) > 0
                      AND inv.lot_number IS NULL
                      AND NOT EXISTS (SELECT 1 FROM inventory other
                          WHERE other.item_id = inv.item_id AND other.bin_id = inv.bin_id
                            AND other.inventory_id <> inv.inventory_id)
                      AND b.bin_type IN (:bin_pickable, :bin_pickable_staging)
                    ORDER BY
                      b.pick_sequence ASC,
                      inv.updated_at ASC
                    FOR UPDATE OF inv
                    """
                ),
                {"item_id": line.item_id, "wh": warehouse_id, "bin_pickable": BIN_PICKABLE, "bin_pickable_staging": BIN_PICKABLE_STAGING},
            ).fetchall()

            remaining = needed
            for inv in inv_rows:
                if remaining <= 0:
                    break

                take = min(remaining, inv.available)

                # Increment inventory.quantity_allocated
                db.execute(
                    text(
                        "UPDATE inventory SET quantity_allocated = quantity_allocated + :qty WHERE inventory_id = :inv_id"
                    ),
                    {"qty": take, "inv_id": inv.inventory_id},
                )

                # Increment sales_order_lines.quantity_allocated
                db.execute(
                    text(
                        "UPDATE sales_order_lines SET quantity_allocated = quantity_allocated + :qty WHERE so_line_id = :sol_id"
                    ),
                    {"qty": take, "sol_id": line.so_line_id},
                )

                # Create pick_tasks record
                db.execute(
                    text(
                        """
                        INSERT INTO pick_tasks (batch_id, so_id, so_line_id, item_id, bin_id,
                                                quantity_to_pick, pick_sequence, tote_number, status)
                        VALUES (:batch_id, :so_id, :so_line_id, :item_id, :bin_id,
                                :qty, :pick_seq, :tote, :task_status)
                        """
                    ),
                    {
                        "batch_id": batch_id,
                        "so_id": so_id,
                        "so_line_id": line.so_line_id,
                        "item_id": line.item_id,
                        "bin_id": inv.bin_id,
                        "qty": take,
                        "pick_seq": inv.pick_sequence,
                        "tote": tote_number,
                        "task_status": TASK_PENDING,
                    },
                )

                total_items += take
                remaining -= take

    # SOs remain in OPEN status while the batch is active. "Currently
    # being picked" is derived from pick_batch_orders + pick_batches.status
    # rather than an SO-level status, which avoids two-source drift between
    # the SO row and the batch aggregate.

    # 6. Update batch totals
    db.execute(
        text(
            "UPDATE pick_batches SET total_orders = :orders, total_items = :items WHERE batch_id = :bid"
        ),
        {"orders": len(sales_orders), "items": total_items, "bid": batch_id},
    )

    # 8. Get the full task list
    tasks = _get_tasks_for_batch(db, batch_id)

    db.commit()

    return {
        "batch_id": batch_id,
        "batch_number": batch_number,
        "status": BATCH_OPEN,
        "total_orders": len(sales_orders),
        "total_items": total_items,
        "orders": [{"so_number": o["so_number"], "tote_number": o["tote_number"]} for o in orders_info],
        "tasks": tasks,
    }


def get_batch_tasks(db, batch_id):
    batch = db.execute(
        text(
            """
            SELECT batch_id, batch_number, status, assigned_to, total_orders, total_items,
                   created_at, started_at, completed_at, warehouse_id
            FROM pick_batches WHERE batch_id = :bid
            """
        ),
        {"bid": batch_id},
    ).fetchone()

    if not batch:
        return None

    orders = db.execute(
        text(
            """
            SELECT so.so_number, pbo.tote_number
            FROM pick_batch_orders pbo
            JOIN sales_orders so ON so.so_id = pbo.so_id
            WHERE pbo.batch_id = :bid
            """
        ),
        {"bid": batch_id},
    ).fetchall()

    tasks = _get_tasks_for_batch(db, batch_id)

    # v1.8.0 (#295): TO batch detection. pick_batch_orders is empty for
    # a TO batch (no SO joins); the TO header surfaces via pick_tasks
    # discriminator -> transfer_orders.
    to_row = db.execute(
        text(
            """
            SELECT DISTINCT pt.to_id, o.to_number
              FROM pick_tasks pt
              JOIN transfer_orders o ON o.to_id = pt.to_id
             WHERE pt.batch_id = :bid
             LIMIT 1
            """
        ),
        {"bid": batch_id},
    ).fetchone()
    kind = "TO" if to_row else "SO"

    return {
        "batch_id": batch.batch_id,
        "batch_number": batch.batch_number,
        "status": batch.status,
        "total_orders": batch.total_orders,
        "total_items": batch.total_items,
        "orders": [{"so_number": o.so_number, "tote_number": o.tote_number} for o in orders],
        "tasks": tasks,
        "kind": kind,
        "to_id": to_row.to_id if to_row else None,
        "to_number": to_row.to_number if to_row else None,
    }


def get_next_task(db, batch_id):
    # v1.8.0 (#295): LEFT JOIN sales_orders + transfer_orders so the
    # row resolves regardless of the pick_tasks discriminator. so_number
    # is NULL for TO tasks; to_number is NULL for SO tasks.
    row = db.execute(
        text(
            """
            SELECT pt.pick_task_id, pt.pick_sequence, pt.quantity_to_pick, pt.quantity_picked,
                   pt.tote_number, pt.status,
                   b.bin_code, b.bin_barcode, b.aisle, b.row_num, b.level_num,
                   i.sku, i.item_name, i.upc,
                   so.so_number,
                   tro.to_number,
                   z.zone_name
            FROM pick_tasks pt
            JOIN bins b ON b.bin_id = pt.bin_id
            LEFT JOIN zones z ON z.zone_id = b.zone_id
            JOIN items i ON i.item_id = pt.item_id
            LEFT JOIN sales_orders so ON so.so_id = pt.so_id
            LEFT JOIN transfer_orders tro ON tro.to_id = pt.to_id
            WHERE pt.batch_id = :bid AND pt.status = :task_pending
            ORDER BY pt.pick_sequence ASC
            LIMIT 1
            """
        ),
        {"bid": batch_id, "task_pending": TASK_PENDING},
    ).fetchone()

    if not row:
        return None

    result = _task_row_to_dict(row)

    # Add contributing_orders for wave picks
    result["contributing_orders"] = _get_contributing_orders(db, row.pick_task_id)

    # Add pick_number / total_picks
    pick_number = db.execute(
        text(
            """
            SELECT COUNT(*) FROM pick_tasks
            WHERE batch_id = :bid AND status != :task_pending
            """
        ),
        {"bid": batch_id, "task_pending": TASK_PENDING},
    ).scalar()
    total_picks = db.execute(
        text("SELECT COUNT(*) FROM pick_tasks WHERE batch_id = :bid"),
        {"bid": batch_id},
    ).scalar()
    result["pick_number"] = pick_number + 1
    result["total_picks"] = total_picks

    return result


def _lock_pick_orders(db, batch_id, task_id=None):
    # Individual cancellations lock an order before releasing its reservations.
    # Follow that order before taking task locks, including all wave siblings.
    db.execute(text("""
        SELECT so_id FROM sales_orders WHERE so_id IN (
            SELECT COALESCE(w.so_id, t.so_id)
              FROM pick_tasks t LEFT JOIN wave_pick_breakdown w ON w.pick_task_id = t.pick_task_id
             WHERE t.batch_id = :batch AND (:task IS NULL OR t.pick_task_id = :task)
        ) ORDER BY so_id FOR UPDATE
    """), {"batch": batch_id, "task": task_id}).fetchall()


def _lock_scan(db, task_id):
    # All batch mutations serialize on the header before touching any task.
    # Lock a second time here for service callers outside the HTTP routes.
    batch = db.execute(text("""
        SELECT b.batch_id, b.status, b.warehouse_id FROM pick_batches b
        JOIN pick_tasks t ON t.batch_id = b.batch_id
        WHERE t.pick_task_id = :tid FOR UPDATE OF b
    """), {"tid": task_id}).fetchone()
    if not batch:
        raise ValueError("Pick task not found")
    _lock_pick_orders(db, batch.batch_id, task_id)
    task = db.execute(text("""
        SELECT t.*, i.sku, i.upc, i.barcode_aliases, b.bin_code FROM pick_tasks t
        JOIN items i ON i.item_id = t.item_id JOIN bins b ON b.bin_id = t.bin_id
        WHERE t.pick_task_id = :tid AND t.batch_id = :batch AND b.warehouse_id = :wh
        FOR UPDATE OF t
    """), {"tid": task_id, "batch": batch.batch_id, "wh": batch.warehouse_id}).fetchone()
    if not task:
        raise ValueError("Pick task not found in batch warehouse")
    if batch.status not in (BATCH_OPEN, BATCH_IN_PROGRESS, BATCH_COMPLETED):
        raise ValueError("Pick batch is no longer active")
    if task.status == TASK_PENDING and batch.status == BATCH_COMPLETED:
        raise ValueError("Pick batch is already complete")
    return batch, task


def _is_retry(task, status, qty, username):
    if task.status == TASK_PENDING:
        return False
    if task.status == status and task.picked_by == username and task.quantity_picked == qty:
        return True
    raise ValueError(f"Pick task is already {task.status}")


def _pick_response(db, task, qty, status):
    data = {"pick_task_id": task.pick_task_id, "sku": task.sku, "status": status,
            "quantity_picked": qty, "bin_code": task.bin_code}
    if status == TASK_SHORT:
        data.update(quantity_to_pick=task.quantity_to_pick, shortage=task.quantity_to_pick - qty,
                    held_for_count=task.quantity_to_pick - qty, bin_id=task.bin_id, item_id=task.item_id)
        return {"task": data}
    data["tote_number"] = task.tote_number
    remaining = db.execute(
        text("SELECT COUNT(*) FROM pick_tasks WHERE batch_id = :bid AND status = :pending"),
        {"bid": task.batch_id, "pending": TASK_PENDING},
    ).scalar()
    return {"task": data, "remaining_tasks": remaining}


def _sales_shares(db, task, batch):
    shares = db.execute(text("""
        SELECT id, so_id, so_line_id, quantity, quantity_picked
          FROM wave_pick_breakdown WHERE pick_task_id = :tid ORDER BY so_id, id FOR UPDATE
    """), {"tid": task.pick_task_id}).fetchall()
    if shares and sum(row.quantity for row in shares) != task.quantity_to_pick:
        raise ValueError("Wave shares do not match the pick task")
    parts = shares or [task]
    ids = [part.so_line_id for part in parts]
    lines = db.execute(text("""
        SELECT l.so_id, l.so_line_id FROM sales_order_lines l
        JOIN sales_orders s ON s.so_id = l.so_id
        WHERE l.so_line_id = ANY(:ids) AND l.item_id = :item
          AND s.warehouse_id = :wh AND s.status = :open
        ORDER BY s.so_id, l.so_line_id FOR UPDATE OF s, l
    """), {"ids": ids, "item": task.item_id, "wh": batch.warehouse_id, "open": SO_OPEN}).fetchall()
    if {(p.so_id, p.so_line_id) for p in parts} != {(r.so_id, r.so_line_id) for r in lines}:
        raise ValueError("Pick order or line is no longer open in this warehouse")
    return shares


def _record_sale_pick(db, task, batch, qty):
    shares = _sales_shares(db, task, batch)
    consume_reservation(db, task, batch.warehouse_id, qty)
    remaining = qty
    for part in shares or [task]:
        given = min(remaining, part.quantity) if shares else qty
        if shares:
            db.execute(text("""
                UPDATE wave_pick_breakdown SET quantity_picked = :qty, short_quantity = quantity - :qty
                WHERE id = :id
            """), {"id": part.id, "qty": given})
        db.execute(text("""
            UPDATE sales_order_lines SET quantity_picked = quantity_picked + :qty
            WHERE so_line_id = :line
        """), {"line": part.so_line_id, "qty": given})
        remaining -= given


def confirm_pick(db, pick_task_id, scanned_barcode, quantity_picked, username):
    batch, task = _lock_scan(db, pick_task_id)
    if not _barcode_matches(scanned_barcode, task.upc, task.barcode_aliases):
        raise BarcodeError(f"Wrong item scanned. Expected SKU: {task.sku}")
    if _is_retry(task, TASK_PICKED, quantity_picked, username):
        return _pick_response(db, task, quantity_picked, TASK_PICKED)
    if quantity_picked <= 0 or quantity_picked > task.quantity_to_pick:
        raise ValueError(f"Cannot pick {quantity_picked} - task only requires {task.quantity_to_pick}")
    if task.to_id is None:
        if quantity_picked != task.quantity_to_pick:
            raise ValueError("Confirm the full task or report the available units as a short pick")
        _record_sale_pick(db, task, batch, quantity_picked)

    # 3. Update pick task
    db.execute(
        text(
            """
            UPDATE pick_tasks
            SET status = :task_status, quantity_picked = :qty, picked_by = :user,
                picked_at = NOW(), scan_confirmed = TRUE
            WHERE pick_task_id = :tid
            """
        ),
        {"qty": quantity_picked, "user": username, "tid": pick_task_id, "task_status": TASK_PICKED},
    )

    # 4. Branch on the pick_tasks discriminator (mig 049 #281). SO
    # picks update sales_order_lines as before; TO picks update
    # transfer_order_lines via the picked-state-machine helper. The
    # XOR CHECK on pick_tasks guarantees exactly one of so_id / to_id
    # is non-NULL so the branches are mutually exclusive.
    if task.to_id is not None:
        # v1.8.0 (#292): TO line picked-qty + status update via the
        # WHERE-clause guard helper. Raises OverPickAttempt when a
        # concurrent picker has already filled the line; the route
        # surfaces 409.
        from services.transfer_order_service import (
            maybe_promote_header_to_partially_picked,
            update_transfer_order_line_picked,
        )
        update_transfer_order_line_picked(
            db, task.to_line_id, quantity_picked,
        )
        maybe_promote_header_to_partially_picked(db, task.to_id)

        # v1.8.0 (#292): TO picks log against TO_LINE entity so
        # investigators trace back through the TO lifecycle audit
        # chain rather than mixing with SO picks.
        from constants import ACTION_TO_LINE_PICKED
        write_audit_log(
            db,
            action_type=ACTION_TO_LINE_PICKED,
            entity_type="TO_LINE",
            entity_id=task.to_line_id,
            user_id=username,
            warehouse_id=batch.warehouse_id,
            details={
                "sku": task.sku,
                "quantity_to_pick": task.quantity_to_pick,
                "quantity_picked": quantity_picked,
                "pick_task_id": pick_task_id,
                "to_id": task.to_id,
                "item_id": task.item_id,
                "bin_id": task.bin_id,
                "batch_id": task.batch_id,
            },
        )
    else:
        write_audit_log(
            db,
            action_type=ACTION_PICK,
            entity_type="SO",
            entity_id=task.so_id,
            user_id=username,
            warehouse_id=batch.warehouse_id,
            details={
                "sku": task.sku,
                "quantity_to_pick": task.quantity_to_pick,
                "quantity_picked": quantity_picked,
                "pick_task_id": pick_task_id,
                "item_id": task.item_id,
                "bin_id": task.bin_id,
                "batch_id": task.batch_id,
            },
        )

    result = _pick_response(db, task, quantity_picked, TASK_PICKED)
    db.commit()
    return result


def short_pick(db, pick_task_id, quantity_available, username):
    batch, task = _lock_scan(db, pick_task_id)
    if task.to_id is not None:
        raise ValueError("Use the transfer order short-close workflow")
    if _is_retry(task, TASK_SHORT, quantity_available, username):
        return _pick_response(db, task, quantity_available, TASK_SHORT)
    if not 0 <= quantity_available < task.quantity_to_pick:
        raise ValueError("Short quantity must be below the task requirement - use confirm instead")
    shortage = task.quantity_to_pick - quantity_available
    _record_sale_pick(db, task, batch, quantity_available)

    # 2. Update pick task
    db.execute(
        text(
            """
            UPDATE pick_tasks
            SET status = :task_status, quantity_picked = :qty, picked_by = :user, picked_at = NOW()
            WHERE pick_task_id = :tid
            """
        ),
        {"qty": quantity_available, "user": username, "tid": pick_task_id, "task_status": TASK_SHORT},
    )

    write_audit_log(
        db,
        action_type=ACTION_PICK,
        entity_type="SO",
        entity_id=task.so_id,
        user_id=username,
        warehouse_id=batch.warehouse_id,
        details={
            "pick_task_id": pick_task_id,
            "item_id": task.item_id,
            "sku": task.sku,
            "quantity_to_pick": task.quantity_to_pick,
            "quantity_picked": quantity_available,
            "shortage": shortage,
            "held_for_count": shortage,
            "bin_id": task.bin_id,
            "batch_id": task.batch_id,
            "type": "SHORT_PICK",
        },
    )

    result = _pick_response(db, task, quantity_available, TASK_SHORT)
    db.commit()
    return result


def complete_batch(db, batch_id, username):
    # 1. Load batch
    batch = db.execute(
        text("SELECT batch_id, batch_number, status, warehouse_id FROM pick_batches WHERE batch_id = :bid FOR UPDATE"),
        {"bid": batch_id},
    ).fetchone()

    if not batch:
        raise ValueError("Batch not found")

    if batch.status not in (BATCH_OPEN, BATCH_IN_PROGRESS):
        raise ValueError(f"Cannot complete a {batch.status} batch")

    so_rows = db.execute(
        text(
            """
            SELECT pbo.so_id, so.so_number, so.external_id, so.warehouse_id, so.status
            FROM pick_batch_orders pbo
            JOIN sales_orders so ON so.so_id = pbo.so_id
            WHERE pbo.batch_id = :bid
            ORDER BY so.so_id FOR UPDATE OF so
            """
        ),
        {"bid": batch_id},
    ).fetchall()

    if any(so.status != SO_OPEN or so.warehouse_id != batch.warehouse_id for so in so_rows):
        raise ValueError("Batch contains an order no longer open in this warehouse")

    # Check all tasks are in terminal state
    pending_count = db.execute(
        text("SELECT COUNT(*) FROM pick_tasks WHERE batch_id = :bid AND status = :task_status"),
        {"bid": batch_id, "task_status": TASK_PENDING},
    ).scalar()

    if pending_count > 0:
        raise ValueError(f"Cannot complete batch - {pending_count} tasks still pending")

    # Layer 2A: line-level fulfillment guard. The pending-task count above
    # only checks that pick_tasks reached a terminal state; it does NOT
    # check that every SO line was actually covered. Under-allocation at
    # batch creation (now blocked by InsufficientCoverageError pre-flight,
    # but historically silent) leaves lines with no pick_task at all -
    # zero PENDING tasks for them, zero PICKED tasks, and quantity_picked
    # never moves off 0. Without this guard, those lines silently advance
    # through PICKED -> PACKED -> SHIPPED.
    #
    # A short only covers the actual missing quantity on this line in this
    # batch. Never use a prior batch or the entire pooled shortage as proof.
    silently_short = db.execute(
        text(
            """
            SELECT sol.so_id, sol.so_line_id, i.sku,
                   sol.quantity_ordered, sol.quantity_picked
              FROM sales_order_lines sol
              JOIN pick_batch_orders pbo ON pbo.so_id = sol.so_id
              JOIN items i ON i.item_id = sol.item_id
             WHERE pbo.batch_id = :bid
               AND sol.quantity_picked < sol.quantity_ordered
               AND sol.quantity_ordered - sol.quantity_picked > (
                   SELECT COALESCE(SUM(CASE WHEN wb.id IS NOT NULL THEN wb.short_quantity
                        ELSE pt.quantity_to_pick - pt.quantity_picked END), 0)
                     FROM pick_tasks pt
                     LEFT JOIN wave_pick_breakdown wb ON wb.pick_task_id = pt.pick_task_id
                    WHERE pt.batch_id = :bid AND pt.status = :short
                      AND (CASE WHEN wb.id IS NULL THEN pt.so_line_id ELSE wb.so_line_id END)
                          = sol.so_line_id
               )
             ORDER BY sol.so_id, sol.so_line_id
            """
        ),
        {"bid": batch_id, "short": TASK_SHORT},
    ).fetchall()

    if silently_short:
        offenders = [
            f"so_id={r.so_id} sku={r.sku} ordered={r.quantity_ordered} picked={r.quantity_picked}"
            for r in silently_short[:5]
        ]
        more = "" if len(silently_short) <= 5 else f" (+{len(silently_short) - 5} more)"
        raise ValueError(
            "Cannot complete batch - lines under-picked with no short-close marker: "
            + "; ".join(offenders) + more
        )

    # A completed short belongs to the physical count, not the order.
    # Retain only picked units on the line so a later retry needs fresh stock.
    db.execute(text("""
        UPDATE sales_order_lines l SET quantity_allocated = l.quantity_picked
         WHERE l.so_line_id IN (
            SELECT COALESCE(w.so_line_id, t.so_line_id)
              FROM pick_tasks t LEFT JOIN wave_pick_breakdown w USING (pick_task_id)
             WHERE t.batch_id = :bid AND t.status = :short
         ) AND l.quantity_allocated > l.quantity_picked
    """), {"bid": batch_id, "short": TASK_SHORT})

    # 2. Update batch
    db.execute(
        text(
            "UPDATE pick_batches SET status = :batch_status, completed_at = NOW() WHERE batch_id = :bid"
        ),
        {"bid": batch_id, "batch_status": BATCH_COMPLETED},
    )

    # v1.5.0 #116: one pick.confirmed emit per SO that flips to PICKED.
    # All events share g.source_txn_id (the same request), but each has
    # a distinct aggregate_id (so_id) so the integration_events
    # idempotency constraint treats them as separate rows. Outside a
    # Flask request context (unit tests that call complete_batch
    # directly) emission is skipped; the HTTP-driven path is the only
    # supported v1.5.0 emit trigger.
    in_request = has_request_context()
    source_txn_id = g.source_txn_id if in_request else None
    user_ext_id = get_user_external_id(db, username) if in_request else None
    completed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    for so in so_rows:
        db.execute(
            text("UPDATE sales_orders SET status = :status, picked_at = NOW() WHERE so_id = :so_id"),
            {"so_id": so.so_id, "status": SO_PICKED},
        )

        if not in_request:
            continue

        # Fetch the SO's lines -- resolve item canonical UUIDs to source-system
        # external_ids via cross_system_mappings; canonical UUID fallback when
        # no upstream mapping exists. See resolve_source_external_id docstring.
        line_rows = db.execute(
            text(
                """
                SELECT
                    COALESCE(csm.source_id, CAST(i.external_id AS TEXT)) AS item_external_id,
                    sol.quantity_picked
                  FROM sales_order_lines sol
                  JOIN items i ON i.item_id = sol.item_id
                  LEFT JOIN cross_system_mappings csm
                    ON csm.canonical_id = i.external_id
                    AND csm.source_type = 'item'
                 WHERE sol.so_id = :sid
                 ORDER BY sol.line_number
                """
            ),
            {"sid": so.so_id},
        ).fetchall()
        so_source_external_id = (
            resolve_source_external_id(db, "sales_order", so.external_id)
            or str(so.external_id)
        )
        emit_event(
            db,
            event_type="pick.confirmed",
            event_version=1,
            aggregate_type="sales_order",
            aggregate_id=so.so_id,
            aggregate_external_id=so.external_id,
            warehouse_id=so.warehouse_id,
            source_txn_id=source_txn_id,
            payload={
                "sales_order_external_id": so_source_external_id,
                "lines": [
                    {
                        "item_external_id": str(line.item_external_id),
                        "quantity_picked": line.quantity_picked,
                        # sales_order_lines has no lot/serial columns in
                        # v1.5.0; the wire contract keeps the fields
                        # nullable for a future schema bump.
                        "lot_number": None,
                        "serial_number": None,
                    }
                    for line in line_rows
                ],
                "completed_by_user_external_id": user_ext_id,
                "completed_at": completed_at,
            },
        )

    # TO branch: a completed batch must submit each transfer
    # order it picked. complete_batch historically only flipped sales
    # orders, so a fully-picked TO was left stranded at
    # PARTIALLY_PICKED with no approval row and the handheld deadlocked.
    # submit_picks snapshots the picks and advances the header
    # (AWAITING_APPROVAL once every line is fully picked, otherwise it
    # stays PARTIALLY_PICKED). It no-ops when there is nothing new to
    # submit. Note there is no silently_short equivalent for TO lines:
    # unlike a sales order, an under-picked TO line ships nothing, so a
    # partial completion is legitimate and the operator short-closes any
    # remainder downstream.
    from services.transfer_order_service import submit_picks

    to_id_rows = db.execute(
        text(
            "SELECT DISTINCT to_id FROM pick_tasks "
            " WHERE batch_id = :bid AND to_id IS NOT NULL"
        ),
        {"bid": batch_id},
    ).fetchall()
    for to_row in to_id_rows:
        submit_picks(db, to_row.to_id, username)

    # 4. Audit log
    write_audit_log(
        db,
        action_type=ACTION_PICK,
        entity_type="BATCH",
        entity_id=batch_id,
        user_id=username,
        warehouse_id=batch.warehouse_id,
        details={"batch_number": batch.batch_number, "so_count": len(so_rows)},
    )

    # 5. Summary
    task_stats = db.execute(
        text(
            """
            SELECT COALESCE(SUM(quantity_picked), 0) AS total_picked,
                   COUNT(*) FILTER (WHERE status = :task_short) AS total_shorts
            FROM pick_tasks WHERE batch_id = :bid
            """
        ),
        {"bid": batch_id, "task_short": TASK_SHORT},
    ).fetchone()

    db.commit()

    return {
        "batch_id": batch_id,
        "batch_number": batch.batch_number,
        "summary": {
            "total_orders": len(so_rows),
            "total_items_picked": task_stats.total_picked,
            "total_shorts": task_stats.total_shorts,
            "orders": [{"so_number": so.so_number, "status": SO_PICKED} for so in so_rows],
        },
    }


# --- Wave Picking ---


def wave_validate(db, barcode, warehouse_id, username=None):
    """Validate a scanned barcode for the pick screen. Lightweight check,
    no allocation. Recognizes both sales-order numbers/barcodes and
    transfer-order numbers; the response carries a `kind` discriminator
    ('SO' or 'TO') so the caller can route appropriately.

    `username` is required to resolve the TO assignment check; SO paths
    ignore it. Returns `{valid, ...}` on success and
    `{valid: False, error, status_code}` on failure (the route honors
    `status_code` for the HTTP response).
    """
    so = db.execute(
        text(
            """
            SELECT so_id, so_number, status, warehouse_id
            FROM sales_orders
            WHERE (so_number = :barcode OR so_barcode = :barcode)
              AND warehouse_id = :wh
            LIMIT 1
            """
        ),
        {"barcode": barcode, "wh": warehouse_id},
    ).fetchone()

    if so:
        return _validate_so(db, so)

    to_result = _validate_to(db, barcode, warehouse_id, username)
    if to_result is not None:
        return to_result

    # --- FUTURE: ERP Connector Hook ---
    # If a connector is configured, attempt to pull the SO:
    #   result = enrich_order(barcode, warehouse_id)
    #   if result: re-query DB and continue
    # For now, return "Order not found" immediately.
    # --- END FUTURE HOOK ---
    return {"valid": False, "error": "Order not found", "status_code": 404}


def _validate_so(db, so):
    if so.status != SO_OPEN:
        active_batch = db.execute(
            text(
                """
                SELECT pb.batch_id
                FROM pick_batch_orders pbo
                JOIN pick_batches pb ON pb.batch_id = pbo.batch_id
                WHERE pbo.so_id = :so_id AND pb.status IN (:batch_open, :batch_in_progress)
                LIMIT 1
                """
            ),
            {"so_id": so.so_id, "batch_open": BATCH_OPEN, "batch_in_progress": BATCH_IN_PROGRESS},
        ).fetchone()
        if active_batch:
            return {
                "valid": False,
                "error": "Order already in active pick batch",
                "batch_id": active_batch.batch_id,
                "status_code": 409,
            }
        return {
            "valid": False,
            "error": f"Order status is {so.status}, must be OPEN",
            "status_code": 400,
        }

    active_batch = db.execute(
        text(
            """
            SELECT pb.batch_id
            FROM pick_batch_orders pbo
            JOIN pick_batches pb ON pb.batch_id = pbo.batch_id
            WHERE pbo.so_id = :so_id AND pb.status IN (:batch_open, :batch_in_progress)
            LIMIT 1
            """
        ),
        {"so_id": so.so_id, "batch_open": BATCH_OPEN, "batch_in_progress": BATCH_IN_PROGRESS},
    ).fetchone()
    if active_batch:
        return {
            "valid": False,
            "error": "Order already in active pick batch",
            "batch_id": active_batch.batch_id,
            "status_code": 409,
        }

    line_stats = db.execute(
        text(
            """
            SELECT COUNT(*) AS line_count, COALESCE(SUM(quantity_ordered), 0) AS total_units
            FROM sales_order_lines WHERE so_id = :so_id
            """
        ),
        {"so_id": so.so_id},
    ).fetchone()

    if line_stats.line_count == 0:
        return {"valid": False, "error": "Order has no items", "status_code": 400}

    return {
        "valid": True,
        "kind": "SO",
        "so_id": so.so_id,
        "so_number": so.so_number,
        "line_count": line_stats.line_count,
        "total_units": line_stats.total_units,
    }


def _validate_to(db, barcode, warehouse_id, username):
    """Resolve a scanned barcode against transfer_orders. Returns None
    when the barcode is not a known TO at this warehouse so the caller
    can fall through to "not found". Returns a result dict otherwise.

    A TO is scannable from the pick screen only when:
      - status is OPEN or PARTIALLY_PICKED (other statuses are explicit)
      - a pick_batch has been provisioned via start-picking
      - the batch is assigned to the caller (username), so two pickers
        cannot stomp on the same batch
    """
    to = db.execute(
        text(
            """
            SELECT to_id, to_number, status, source_warehouse_id
              FROM transfer_orders
             WHERE to_number = :barcode
               AND source_warehouse_id = :wh
             LIMIT 1
            """
        ),
        {"barcode": barcode, "wh": warehouse_id},
    ).fetchone()
    if not to:
        return None

    if to.status not in ("OPEN", "PARTIALLY_PICKED"):
        return {
            "valid": False,
            "error": f"Transfer order status is {to.status}",
            "to_number": to.to_number,
            "to_status": to.status,
            "status_code": 409,
        }

    batch = db.execute(
        text(
            """
            SELECT DISTINCT pb.batch_id, pb.batch_number, pb.assigned_to,
                            pb.status AS batch_status
              FROM pick_tasks pt
              JOIN pick_batches pb ON pb.batch_id = pt.batch_id
             WHERE pt.to_id = :tid
               AND pb.status IN (:b_open, :b_inprog)
             ORDER BY pb.batch_id DESC
             LIMIT 1
            """
        ),
        {"tid": to.to_id, "b_open": BATCH_OPEN, "b_inprog": BATCH_IN_PROGRESS},
    ).fetchone()
    if not batch:
        return {
            "valid": False,
            "error": "Transfer order not started -- ask admin to start picking",
            "to_number": to.to_number,
            "status_code": 409,
        }

    if username is not None and batch.assigned_to != username:
        return {
            "valid": False,
            "error": f"Transfer order is assigned to {batch.assigned_to}",
            "to_number": to.to_number,
            "batch_id": batch.batch_id,
            "assigned_to": batch.assigned_to,
            "status_code": 409,
        }

    line_stats = db.execute(
        text(
            """
            SELECT COUNT(*) AS line_count,
                   COALESCE(SUM(committed_qty), 0) AS total_units
              FROM transfer_order_lines
             WHERE to_id = :tid
               AND status IN ('PENDING', 'PARTIALLY_PICKED')
            """
        ),
        {"tid": to.to_id},
    ).fetchone()

    return {
        "valid": True,
        "kind": "TO",
        "to_id": to.to_id,
        "to_number": to.to_number,
        "batch_id": batch.batch_id,
        "batch_number": batch.batch_number,
        "line_count": line_stats.line_count,
        "total_units": line_stats.total_units,
    }


def wave_create(db, so_ids, warehouse_id, username, exclude_so_ids=None):
    """Create a wave pick batch from multiple SOs with combined item picks.

    `exclude_so_ids` is populated by the picker UI on the second call after
    a 409 InsufficientCoverageError - SOs the picker chose to drop are
    filtered out before validation + coverage checks. SOs in the input list
    that appear in exclude_so_ids are silently skipped (no error).
    """
    if len(so_ids) != len(set(so_ids)):
        raise ValueError("Duplicate SO IDs in request")

    exclude_set = set(exclude_so_ids or [])
    so_ids = [s for s in so_ids if s not in exclude_set]
    if not so_ids:
        raise ValueError("No sales orders to pick (all excluded or empty input)")

    # No-Resume rule: scrub any in-progress batches this user
    # abandoned before starting fresh. Same rationale as
    # create_pick_batch -- wave picks share the picker session, so
    # the same auto-cancel discipline applies.
    cancel_prior_user_batches(db, username=username, warehouse_id=warehouse_id)

    # 1. Validate all SOs. Three set-based queries over the whole so_ids list
    # (was three SELECTs per SO -- the N+1 that pushed the wave past the 10s
    # handheld timeout around 20 orders). Errors are still raised in input
    # order, so the picker sees the same first-offender message as before.
    so_by_id = {
        row.so_id: row
        for row in db.execute(
            text(
                "SELECT so_id, so_number, status, warehouse_id "
                "FROM sales_orders WHERE so_id = ANY(:so_ids) ORDER BY so_id FOR UPDATE"
            ),
            {"so_ids": so_ids},
        ).fetchall()
    }

    # so_id -> batch_id for any SO already in an OPEN / IN_PROGRESS batch.
    active_batch_by_so = _active_batch_by_so(db, so_ids)

    line_count_by_so = {
        row.so_id: row.n
        for row in db.execute(
            text(
                "SELECT so_id, COUNT(*) AS n FROM sales_order_lines "
                "WHERE so_id = ANY(:so_ids) GROUP BY so_id"
            ),
            {"so_ids": so_ids},
        ).fetchall()
    }

    sales_orders = []
    for so_id in so_ids:
        so = so_by_id.get(so_id)
        if not so:
            raise ValueError(f"SO not found: {so_id}")
        if so.warehouse_id != warehouse_id:
            raise ValueError(f"SO {so.so_number} is in a different warehouse")
        if so.status != SO_OPEN:
            raise ValueError(f"SO {so.so_number} status is {so.status}, must be OPEN")
        active_batch_id = active_batch_by_so.get(so_id)
        if active_batch_id is not None:
            raise AlreadyInBatchError(so.so_number, active_batch_id)
        if line_count_by_so.get(so_id, 0) == 0:
            raise ValueError(f"SO {so.so_number} has no items")
        sales_orders.append(so)

    # Normalize standing reservations to the picked floor before planning, so
    # already-reserved lines get pick_tasks instead of being skipped. See
    # _normalize_so_reservations and create_pick_batch for the rationale.
    for so in sales_orders:
        _normalize_so_reservations(db, so.so_id, warehouse_id)

    # 1.5 Coverage pre-flight. Build line_map BEFORE creating the batch row
    # so an InsufficientCoverageError leaves no half-written batch behind.
    # See create_pick_batch for the same pattern + rationale.
    line_map = {}
    for so in sales_orders:
        lines = db.execute(
            text(
                """
                SELECT so_line_id, item_id, quantity_ordered, quantity_allocated
                FROM sales_order_lines
                WHERE so_id = :so_id AND quantity_ordered > quantity_allocated
                """
            ),
            {"so_id": so.so_id},
        ).fetchall()
        for line in lines:
            needed = line.quantity_ordered - line.quantity_allocated
            if needed <= 0:
                continue
            line_map.setdefault(line.item_id, []).append({
                "so_id": so.so_id,
                "so_number": so.so_number,
                "so_line_id": line.so_line_id,
                "needed": needed,
            })

    # Keep the locked inventory snapshot _plan_coverage already fetched; the
    # allocation pass below reuses it instead of re-running the identical
    # FOR UPDATE scan (the rows are locked for the whole transaction and
    # nothing writes them between here and allocation).
    unpickable, inv_rows_by_item = _plan_coverage(db, line_map, warehouse_id)
    if unpickable:
        db.rollback()
        raise InsufficientCoverageError(list(unpickable.values()))

    # Re-check the active-batch guard now that _plan_coverage holds the
    # inventory FOR UPDATE locks. A concurrent wave-create over any of these
    # SOs was invisible to the guard above if it had not yet committed (READ
    # COMMITTED); but it contends for these same inventory rows, so it is
    # serialized behind these locks -- by the time we get here it has either
    # committed (and is now visible) or rolled back. Without this second look
    # the loser would go on to create a second OPEN batch over the same SOs:
    # double-allocated stock and two pick walks for the same units. Raising
    # AlreadyInBatchError routes it back through the same auto-cancel-or-409
    # path as the first-pass guard.
    active_now = _active_batch_by_so(db, so_ids)
    if active_now:
        for so in sales_orders:
            batch_id = active_now.get(so.so_id)
            if batch_id is not None:
                raise AlreadyInBatchError(so.so_number, batch_id)

    # 2. Generate batch
    now = datetime.now(timezone.utc)
    batch_number = f"WAVE-{now.strftime('%Y%m%d-%H%M%S-%f')}"

    result = db.execute(
        text(
            """
            INSERT INTO pick_batches (batch_number, warehouse_id, assigned_to, status)
            VALUES (:bn, :wh, :user, :status)
            RETURNING batch_id
            """
        ),
        {"bn": batch_number, "wh": warehouse_id, "user": username, "status": BATCH_OPEN},
    )
    batch_id = result.fetchone()[0]

    # 3. Create wave_pick_orders and pick_batch_orders
    for idx, so in enumerate(sales_orders, 1):
        tote = f"TOTE-{idx}"
        db.execute(
            text("INSERT INTO pick_batch_orders (batch_id, so_id, tote_number) VALUES (:bid, :sid, :tote)"),
            {"bid": batch_id, "sid": so.so_id, "tote": tote},
        )
        db.execute(
            text("INSERT INTO wave_pick_orders (batch_id, so_id) VALUES (:bid, :sid)"),
            {"bid": batch_id, "sid": so.so_id},
        )

    # 4. Reuse the line_map built for coverage above (same query, and nothing
    # has changed quantity_ordered/quantity_allocated on those lines since --
    # the batch/order inserts don't touch sales_order_lines). It carries an
    # extra so_number per contribution, which the allocation pass ignores.

    # 5. For each item, allocate inventory and create combined pick tasks
    total_units = 0
    warnings = []

    for item_id, contributions in line_map.items():
        combined_needed = sum(c["needed"] for c in contributions)

        # V-030: the candidate inventory rows were already locked FOR UPDATE by
        # the coverage pre-flight (_plan_coverage) in this same transaction, in
        # the same pick_sequence order. Reuse that snapshot rather than
        # re-running the identical scan -- the lock still holds and nothing has
        # written these rows since, so `available` is still accurate.
        inv_rows = inv_rows_by_item.get(item_id, [])

        total_available = sum(r.available for r in inv_rows)
        if total_available < combined_needed:
            item_info = db.execute(
                text("SELECT sku FROM items WHERE item_id = :iid"),
                {"iid": item_id},
            ).fetchone()
            warnings.append({
                "sku": item_info.sku,
                "needed": combined_needed,
                "available": total_available,
            })

        # Allocate from bins in order, creating one pick task per bin
        remaining = combined_needed
        for inv in inv_rows:
            if remaining <= 0:
                break

            take = min(remaining, inv.available)

            # Allocate inventory
            db.execute(
                text("UPDATE inventory SET quantity_allocated = quantity_allocated + :qty WHERE inventory_id = :inv_id"),
                {"qty": take, "inv_id": inv.inventory_id},
            )

            # Create combined pick task - use first contributing SO as reference
            first_contrib = contributions[0]
            task_result = db.execute(
                text(
                    """
                    INSERT INTO pick_tasks (batch_id, so_id, so_line_id, item_id, bin_id,
                                            quantity_to_pick, pick_sequence, tote_number, status)
                    VALUES (:bid, :so_id, :so_line_id, :item_id, :bin_id,
                            :qty, :pick_seq, 'WAVE', :task_status)
                    RETURNING pick_task_id
                    """
                ),
                {
                    "bid": batch_id,
                    "so_id": first_contrib["so_id"],
                    "so_line_id": first_contrib["so_line_id"],
                    "item_id": item_id,
                    "bin_id": inv.bin_id,
                    "qty": take,
                    "pick_seq": inv.pick_sequence,
                    "task_status": TASK_PENDING,
                },
            )
            pick_task_id = task_result.fetchone()[0]

            # Create wave_pick_breakdown records - distribute this pick across SOs
            pick_remaining = take
            for contrib in contributions:
                if pick_remaining <= 0:
                    break
                alloc = min(pick_remaining, contrib["needed"])
                if alloc <= 0:
                    continue

                db.execute(
                    text(
                        """
                        INSERT INTO wave_pick_breakdown (pick_task_id, so_id, so_line_id, quantity)
                        VALUES (:tid, :so_id, :sol_id, :qty)
                        """
                    ),
                    {"tid": pick_task_id, "so_id": contrib["so_id"], "sol_id": contrib["so_line_id"], "qty": alloc},
                )

                # Update SO line allocation
                db.execute(
                    text(
                        "UPDATE sales_order_lines SET quantity_allocated = quantity_allocated + :qty WHERE so_line_id = :sol_id"
                    ),
                    {"qty": alloc, "sol_id": contrib["so_line_id"]},
                )

                contrib["needed"] -= alloc
                pick_remaining -= alloc

            total_units += take
            remaining -= take

    # SOs stay OPEN while the wave is active; activity is tracked via the
    # batch aggregate (see create_pick_batch for the same rationale).

    # 6. Update batch totals
    total_picks = db.execute(
        text("SELECT COUNT(*) FROM pick_tasks WHERE batch_id = :bid"),
        {"bid": batch_id},
    ).scalar()

    db.execute(
        text("UPDATE pick_batches SET total_orders = :orders, total_items = :items WHERE batch_id = :bid"),
        {"orders": len(sales_orders), "items": total_units, "bid": batch_id},
    )

    # 8. Audit log
    write_audit_log(
        db,
        action_type=ACTION_PICK,
        entity_type="BATCH",
        entity_id=batch_id,
        user_id=username,
        warehouse_id=warehouse_id,
        details={
            "batch_number": batch_number,
            "type": "WAVE_CREATE",
            "so_count": len(sales_orders),
            "total_picks": total_picks,
            "total_units": total_units,
        },
    )

    # 9. Get first pick for response
    first_pick = get_next_task(db, batch_id)

    db.commit()

    response = {
        "batch_id": batch_id,
        "batch_number": batch_number,
        "total_orders": len(sales_orders),
        "total_picks": total_picks,
        "total_units": total_units,
        "orders": [
            {"so_id": so.so_id, "so_number": so.so_number, "line_count": sum(1 for c in line_map.values() for item in c if item["so_id"] == so.so_id)}
            for so in sales_orders
        ],
    }

    if first_pick:
        response["first_pick"] = first_pick

    if warnings:
        response["warnings"] = warnings

    return response


class AlreadyInBatchError(Exception):
    """Raised when an SO is already in an active pick batch."""
    def __init__(self, so_number, batch_id):
        self.so_number = so_number
        self.batch_id = batch_id
        super().__init__(f"SO {so_number} already in active pick batch {batch_id}")


# --- Helpers ---

def _get_contributing_orders(db, pick_task_id):
    """Get contributing orders for a wave pick task."""
    rows = db.execute(
        text(
            """
            SELECT wpb.so_id, so.so_number, wpb.quantity
            FROM wave_pick_breakdown wpb
            JOIN sales_orders so ON so.so_id = wpb.so_id
            WHERE wpb.pick_task_id = :tid
            ORDER BY wpb.so_id
            """
        ),
        {"tid": pick_task_id},
    ).fetchall()
    return [{"so_number": r.so_number, "quantity": r.quantity} for r in rows]


def full_revert_batch(db, batch_id, username):
    """Release active sales picks once. The operator physically returns picked units.

    Reverse each pooled line separately and restore the bin once per task.
    A discrepancy survives cancellation until an actual count resolves it.
    """
    batch = db.execute(
        text(
            "SELECT batch_id, status, warehouse_id "
            "  FROM pick_batches WHERE batch_id = :bid FOR UPDATE"
        ),
        {"bid": batch_id},
    ).fetchone()
    if not batch:
        raise ValueError(f"Batch {batch_id} not found")
    if batch.status in (BATCH_COMPLETED, BATCH_CANCELLED):
        # Already terminal -- nothing to unwind. Caller should not
        # rely on this returning a result; the explicit shape lets
        # callers distinguish "noop" from "did work."
        return {"batch_id": batch_id, "released_tasks": 0, "noop": True}

    _lock_pick_orders(db, batch_id)
    tasks = db.execute(
        text(
            "SELECT pick_task_id, so_id, so_line_id, item_id, bin_id, "
            "       quantity_to_pick, quantity_picked, status "
            "  FROM pick_tasks "
            " WHERE batch_id = :bid "
            " ORDER BY pick_task_id FOR UPDATE"
        ),
        {"bid": batch_id},
    ).fetchall()

    released_count = 0
    for t in tasks:
        # Skip TO lanes (so_id is NULL on TO tasks): the SO-side unwind
        # below would no-op anyway, but the explicit guard is clearer
        # than relying on the WHERE so_line_id = NULL match producing
        # zero rows.
        if t.so_id is None:
            continue
        if t.status not in (TASK_PENDING, TASK_PICKED, TASK_SHORT):
            continue
        shares = _sales_shares(db, t, batch)
        if shares and sum(part.quantity_picked for part in shares) != t.quantity_picked:
            raise ValueError("Cannot return inconsistent pooled picks")
        if t.status == TASK_PENDING:
            consume_reservation(db, t, batch.warehouse_id, 0, cancel=True)
        elif t.quantity_picked:
            stock = lock_pick_stock(db, t.item_id, t.bin_id, batch.warehouse_id)
            db.execute(text("""
                UPDATE inventory SET quantity_on_hand = quantity_on_hand + :qty, updated_at = NOW()
                WHERE inventory_id = :id
            """), {"id": stock.inventory_id, "qty": t.quantity_picked})

        for part in shares or [t]:
            allocated = part.quantity if shares else t.quantity_to_pick
            changed = db.execute(text("""
                UPDATE sales_order_lines SET quantity_picked = quantity_picked - :picked,
                    quantity_allocated = quantity_allocated - :allocated
                WHERE so_line_id = :line AND quantity_picked >= :picked
                  AND quantity_allocated >= :allocated
            """), {"picked": part.quantity_picked, "allocated": allocated, "line": part.so_line_id})
            if changed.rowcount != 1:
                raise ValueError("Cannot return a pick whose line has already changed")
            details = {"pick_task_id": t.pick_task_id, "so_line_id": part.so_line_id,
                       "item_id": t.item_id, "bin_id": t.bin_id, "reason": "batch_cancel"}
            if part.quantity_picked:
                write_audit_log(
                    db, action_type=ACTION_SO_PICK_RELEASED, entity_type="SO",
                    entity_id=part.so_id, user_id=username, warehouse_id=batch.warehouse_id,
                    details={**details, "quantity": part.quantity_picked},
                )
            write_audit_log(
                db, action_type=ACTION_SO_ALLOCATION_RELEASED, entity_type="SO",
                entity_id=part.so_id, user_id=username, warehouse_id=batch.warehouse_id,
                details={**details, "released_quantity": allocated},
            )
        if shares:
            db.execute(text("UPDATE wave_pick_breakdown SET quantity_picked = 0 "
                            "WHERE pick_task_id = :tid"), {"tid": t.pick_task_id})
        new_status = TASK_RELEASED if t.status == TASK_PICKED else TASK_SKIPPED

        db.execute(
            text(
                "UPDATE pick_tasks SET status = :new_status "
                " WHERE pick_task_id = :ptid"
            ),
            {"new_status": new_status, "ptid": t.pick_task_id},
        )
        released_count += 1

    db.execute(
        text(
            "UPDATE pick_batches SET status = :batch_status "
            " WHERE batch_id = :bid"
        ),
        {"bid": batch_id, "batch_status": BATCH_CANCELLED},
    )

    return {"batch_id": batch_id, "released_tasks": released_count, "noop": False}


def _get_tasks_for_batch(db, batch_id):
    # v1.8.0 (#295): LEFT JOIN sales_orders + transfer_orders so TO
    # tasks resolve too; so_number is NULL for TO rows and to_number
    # is NULL for SO rows.
    rows = db.execute(
        text(
            """
            SELECT pt.pick_task_id, pt.pick_sequence, pt.quantity_to_pick, pt.quantity_picked,
                   pt.tote_number, pt.status,
                   b.bin_code, b.bin_barcode, b.aisle, b.row_num, b.level_num,
                   i.sku, i.item_name, i.upc,
                   so.so_number,
                   tro.to_number,
                   z.zone_name
            FROM pick_tasks pt
            JOIN bins b ON b.bin_id = pt.bin_id
            LEFT JOIN zones z ON z.zone_id = b.zone_id
            JOIN items i ON i.item_id = pt.item_id
            LEFT JOIN sales_orders so ON so.so_id = pt.so_id
            LEFT JOIN transfer_orders tro ON tro.to_id = pt.to_id
            WHERE pt.batch_id = :bid
            ORDER BY pt.pick_sequence ASC, b.bin_code ASC
            """
        ),
        {"bid": batch_id},
    ).fetchall()

    return [_task_row_to_dict(r) for r in rows]


def _task_row_to_dict(row):
    return {
        "pick_task_id": row.pick_task_id,
        "pick_sequence": row.pick_sequence,
        "bin_code": row.bin_code,
        "bin_barcode": row.bin_barcode,
        "zone": row.zone_name or None,
        "aisle": row.aisle or None,
        "row_num": row.row_num,
        "level_num": row.level_num,
        "sku": row.sku,
        "item_name": row.item_name,
        "upc": row.upc,
        "quantity_to_pick": row.quantity_to_pick,
        "tote_number": row.tote_number,
        "so_number": row.so_number,
        # v1.8.0 (#295): TO discriminator. NULL when this row is a
        # SO pick (so_number set instead). Mobile renders the
        # appropriate header based on whichever is non-null.
        "to_number": getattr(row, "to_number", None),
        "status": row.status,
    }


def _barcode_matches(scanned, upc, barcode_aliases):
    if scanned == upc:
        return True
    if barcode_aliases and isinstance(barcode_aliases, list):
        return scanned in barcode_aliases
    return False


class BarcodeError(Exception):
    """Raised when a scanned barcode doesn't match the expected item."""
    pass
