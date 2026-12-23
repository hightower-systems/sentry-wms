"""Stock operations for sales picks. Transfer picks book stock at approval."""
from sqlalchemy import text


def in_active_pick_batch(db, so_id):
    """Call with the order locked, as batch creation locks the same row."""
    return db.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM pick_batch_orders o JOIN pick_batches b USING (batch_id)
            WHERE o.so_id = :sid AND b.status IN ('OPEN', 'IN_PROGRESS')
        )
    """), {"sid": so_id}).scalar()


def pending_sales_claims(db, item_id, warehouse_id):
    """Read after locking inventory so any competing planner has committed."""
    rows = db.execute(text("""
        SELECT t.bin_id, SUM(t.quantity_to_pick) AS units
          FROM pick_tasks t JOIN pick_batches b USING (batch_id)
         WHERE t.item_id = :item AND b.warehouse_id = :wh AND t.so_id IS NOT NULL
           AND t.status = 'PENDING' AND b.status IN ('OPEN', 'IN_PROGRESS')
         GROUP BY t.bin_id
    """), {"item": item_id, "wh": warehouse_id})
    return {r.bin_id: r.units for r in rows}


def lock_pick_stock(db, item_id, bin_id, warehouse_id):
    """Until tasks carry inventory identity, never guess which lot to touch."""
    params = {"iid": item_id, "bid": bin_id}
    db.execute(text("SELECT pg_advisory_xact_lock(:iid, :bid)"), params)
    rows = db.execute(text("""
        SELECT inventory_id, warehouse_id, lot_number, quantity_on_hand,
               quantity_allocated, quantity_count_hold, quantity_reopened
          FROM inventory WHERE item_id = :iid AND bin_id = :bid
         ORDER BY inventory_id FOR UPDATE
    """), params).fetchall()
    if len(rows) > 1 or (rows and rows[0].lot_number is not None):
        raise ValueError("Lot or ambiguous stock cannot be picked or released without lot identity")
    if not rows or rows[0].warehouse_id != warehouse_id:
        raise ValueError("Pick stock not found in this warehouse")
    return rows[0]


def consume_reservation(db, task, warehouse_id, picked, *, cancel=False):
    """Consume only the task's reservation. A short stays unavailable until counted."""
    stock = lock_pick_stock(db, task.item_id, task.bin_id, warehouse_id)
    required = task.quantity_to_pick
    if stock.quantity_allocated - stock.quantity_count_hold - stock.quantity_reopened < required:
        raise ValueError("Insufficient reserved stock for this pick")
    if not cancel and stock.quantity_on_hand < picked:
        raise ValueError("Insufficient on-hand stock for this pick")
    hold = 0 if cancel else required - picked
    db.execute(text("""
        UPDATE inventory SET quantity_on_hand = quantity_on_hand - :picked,
               quantity_allocated = quantity_allocated - :required + :hold,
               quantity_count_hold = quantity_count_hold + :hold,
               updated_at = clock_timestamp()
         WHERE inventory_id = :id
    """), {"id": stock.inventory_id, "picked": picked, "required": required, "hold": hold})


def release_count_hold(db, count_id, item_id, bin_id, warehouse_id, *, adjustment=None):
    """Only a fresh, explicit count can clear a short. Variances require approval."""
    stock = db.execute(text("""
        SELECT inventory_id, quantity_count_hold, quantity_on_hand, quantity_allocated,
               updated_at, lot_number
        FROM inventory WHERE item_id = :item AND bin_id = :bin AND warehouse_id = :wh
        ORDER BY inventory_id FOR UPDATE
    """), {"item": item_id, "bin": bin_id, "wh": warehouse_id}).fetchall()
    if not any(row.quantity_count_hold for row in stock):
        return
    if len(stock) != 1 or stock[0].lot_number is not None:
        raise ValueError("Count hold requires an unambiguous source bin")
    row = stock[0]
    count = db.execute(text("""
        SELECT cc.created_at, cl.expected_quantity, cl.counted_quantity
          FROM cycle_counts cc JOIN cycle_count_lines cl USING (count_id)
         WHERE cc.count_id = :count AND cc.bin_id = :bin AND cc.warehouse_id = :wh
           AND cl.item_id = :item AND cl.scanned
    """), {"count": count_id, "bin": bin_id, "wh": warehouse_id, "item": item_id}).fetchone()
    if (not count or count.created_at < row.updated_at or count.counted_quantity is None
            or count.expected_quantity != row.quantity_on_hand
            or count.counted_quantity - count.expected_quantity != (adjustment or 0)
            or count.counted_quantity < row.quantity_allocated - row.quantity_count_hold):
        raise ValueError("Stock changed or is reserved. Recount before releasing the short pick hold")
    db.execute(text("""
        UPDATE inventory SET quantity_allocated = quantity_allocated - quantity_count_hold,
               quantity_count_hold = 0, updated_at = clock_timestamp()
         WHERE inventory_id = :id
    """), {"id": row.inventory_id})
