SELECT
 (SELECT quantity_on_hand FROM inventory WHERE item_id=1 AND bin_id=3),
 (SELECT quantity_allocated FROM inventory WHERE item_id=1 AND bin_id=3),
 (SELECT sum(quantity_to_pick) FROM pick_tasks WHERE status='PENDING' AND item_id=1),
 (SELECT count(*) FROM cycle_count_lines WHERE expected_quantity=50 AND counted_quantity=48),
 (SELECT count(*) FROM dockd_idempotency WHERE idempotency_key='unknown-outcome' AND response_body IS NULL),
 (SELECT count(*) FROM integration_events WHERE event_id <= c.last_cursor),
 (SELECT count(*) FROM integration_events WHERE event_id > c.last_cursor),
 (SELECT count(*) FROM webhook_deliveries WHERE status='in_flight' AND event_id > c.last_cursor)
FROM consumer_groups c WHERE consumer_group_id='restore-reader';
