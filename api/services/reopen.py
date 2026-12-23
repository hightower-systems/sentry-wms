"""Explicit reopen of an audited, settled sale. Caller owns the transaction."""
from sqlalchemy import text

from services.audit_service import write_audit_log


def cancellation_id(db, order):
    if (order.status != 'CANCELLED' or order.order_type != 'sale' or order.backorder_opened_at
            or order.order_source != 'web' or order.refunded_at or order.shipped_at):
        return None
    last = db.execute(text("""
        SELECT log_id, action_type, details->>'pre_status' AS previous,
               details->>'physical_review' AS reviewed
        FROM audit_log WHERE entity_type='SO' AND entity_id=:sid
          AND action_type IN ('CANCEL','REOPEN') ORDER BY log_id DESC LIMIT 1
    """), {"sid": order.so_id}).first()
    if (last and last.action_type == 'CANCEL' and last.reviewed == 'true'
            and last.previous in ('OPEN', 'PICKED', 'PACKED')):
        return last.log_id
    return None


def has_reservations(db, sid):
    return db.execute(text("""
        SELECT 1 FROM reopen_reservations JOIN sales_order_lines USING (so_line_id)
        WHERE so_id=:sid LIMIT 1
    """), {"sid": sid}).scalar() is not None


def reserve_line(db, line_id, inventory_id, quantity):
    """Record a standing claim against a locked inventory row.

    Both creation and reopening use migration 084's ownership records.
    The historical column name quantity_reopened denotes their protected sum.
    """
    params = {"iid": inventory_id, "lid": line_id, "qty": quantity}
    db.execute(text("""
        UPDATE inventory SET quantity_allocated=quantity_allocated+:qty,
            quantity_reopened=quantity_reopened+:qty, updated_at=clock_timestamp()
        WHERE inventory_id=:iid
    """), params)
    db.execute(text("""
        INSERT INTO reopen_reservations(so_line_id,inventory_id,quantity) VALUES (:lid,:iid,:qty)
        ON CONFLICT (so_line_id, inventory_id) DO UPDATE
            SET quantity = reopen_reservations.quantity + EXCLUDED.quantity
    """), params)


def release_line(db, lid, *, limit=None):
    """Release exactly this line's standing reservations before normal picking."""
    rows = db.execute(text("""
        SELECT inventory_id, quantity FROM reopen_reservations
        WHERE so_line_id=:lid ORDER BY inventory_id FOR UPDATE
    """), {"lid": lid}).all()
    released = 0
    for row in rows:
        qty = row.quantity if limit is None else min(row.quantity, limit - released)
        if qty <= 0:
            break
        params = {"lid": lid, "iid": row.inventory_id, "qty": qty}
        db.execute(text("""
            UPDATE inventory SET quantity_allocated=quantity_allocated-:qty,
                quantity_reopened=quantity_reopened-:qty WHERE inventory_id=:iid
        """), params)
        if qty == row.quantity:
            db.execute(text("DELETE FROM reopen_reservations WHERE so_line_id=:lid AND inventory_id=:iid"), params)
        else:
            db.execute(text("UPDATE reopen_reservations SET quantity=quantity-:qty "
                            "WHERE so_line_id=:lid AND inventory_id=:iid"), params)
        released += qty
    return released


def reopen(db, order, cancel_id, username):
    sid = order.so_id
    params = {"sid": sid}
    if type(cancel_id) is not int or cancel_id != cancellation_id(db, order):
        raise ValueError("Order is not eligible or its cancellation changed. Refresh the order.")
    lines = db.execute(text("""
        SELECT * FROM sales_order_lines WHERE so_id=:sid ORDER BY item_id, so_line_id FOR UPDATE
    """), params).all()
    if not lines or any(l.quantity_unconfirmed or l.quantity_allocated or l.quantity_picked
                        or l.quantity_packed or l.quantity_shipped or l.quantity_ordered <= 0
                        for l in lines):
        raise ValueError("Resolve all picks, reservations and physical returns before reopening.")

    # Retire only this sale's historical claims. Leaving them PICKED would
    # allow a later status revert to credit the same physical return again.
    tasks = db.execute(text("""
        SELECT t.pick_task_id, t.status, b.status AS batch_status
          FROM pick_tasks t JOIN pick_batches b USING (batch_id)
         WHERE t.so_id=:sid OR EXISTS (SELECT 1 FROM wave_pick_breakdown w
            WHERE w.pick_task_id=t.pick_task_id AND w.so_id=:sid)
         ORDER BY t.pick_task_id FOR UPDATE OF t
    """), params).all()
    if any(t.status == 'PENDING' or t.batch_status in ('OPEN', 'IN_PROGRESS') for t in tasks):
        raise ValueError("Resolve active pick work before reopening.")
    db.execute(text("""
        UPDATE wave_pick_breakdown SET quantity_picked=0 WHERE so_id=:sid AND quantity_picked>0
    """), params)
    if tasks:
        db.execute(text("""
            UPDATE pick_tasks t SET status='RELEASED'
             WHERE pick_task_id=ANY(:ids) AND status='PICKED'
               AND NOT EXISTS (SELECT 1 FROM wave_pick_breakdown w
                  WHERE w.pick_task_id=t.pick_task_id AND w.quantity_picked>0)
        """), {"ids": [t.pick_task_id for t in tasks]})

    stock = db.execute(text("""
        SELECT v.inventory_id, v.item_id, v.quantity_on_hand-v.quantity_allocated AS free
          FROM inventory v JOIN bins b USING (bin_id) JOIN items i ON i.item_id=v.item_id
         WHERE v.warehouse_id=:wh AND b.warehouse_id=:wh AND b.is_active
           AND b.bin_type IN ('Pickable','PickableStaging') AND NOT i.is_lot_tracked
           AND v.item_id=ANY(:items) AND v.lot_number IS NULL
           AND v.quantity_on_hand>v.quantity_allocated
           AND NOT EXISTS (SELECT 1 FROM inventory x WHERE x.item_id=v.item_id
               AND x.bin_id=v.bin_id AND x.inventory_id<>v.inventory_id)
         ORDER BY v.item_id,v.inventory_id FOR UPDATE OF v
    """), {"wh": order.warehouse_id, "items": [l.item_id for l in lines]}).all()
    free = {r.inventory_id: r.free for r in stock}
    allocations = []
    for line in lines:
        needed = line.quantity_ordered
        for row in sorted((r for r in stock if r.item_id == line.item_id),
                          key=lambda r: -free[r.inventory_id]):
            take = min(needed, free[row.inventory_id])
            if not take:
                break
            args = {"iid": row.inventory_id, "lid": line.so_line_id, "qty": take}
            reserve_line(db, line.so_line_id, row.inventory_id, take)
            free[row.inventory_id] -= take
            needed -= take
            allocations.append(args)
        db.execute(text("""
            UPDATE sales_order_lines SET status='PENDING', quantity_cancel_returned=NULL,
                   quantity_allocated=:qty WHERE so_line_id=:lid
        """), {"qty": line.quantity_ordered-needed, "lid": line.so_line_id})
    db.execute(text("""
        UPDATE sales_orders SET status='OPEN', picked_at=NULL, packed_at=NULL, printed_at=NULL,
            cancellation_reason=NULL WHERE so_id=:sid
    """), params)
    log_id = write_audit_log(db, action_type='REOPEN', entity_type='SO', entity_id=sid,
                    user_id=username, warehouse_id=order.warehouse_id,
                    details={"previous_status": "CANCELLED", "status": "OPEN",
                             "cancel_log_id": cancel_id, "reservations": allocations})
    db.execute(text("UPDATE sales_orders SET reopen_log_id=:log WHERE so_id=:sid"),
               {"sid": sid, "log": log_id})
    return sum(a["qty"] for a in allocations)
