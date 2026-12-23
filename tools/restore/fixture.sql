BEGIN;
UPDATE inventory SET quantity_allocated=2 WHERE item_id=1 AND bin_id=3;
INSERT INTO pick_batches(batch_number,warehouse_id,status) VALUES ('restore-pick',1,'IN_PROGRESS');
INSERT INTO pick_tasks(batch_id,so_id,so_line_id,item_id,bin_id,quantity_to_pick,pick_sequence)
SELECT b.batch_id,l.so_id,l.so_line_id,l.item_id,3,2,1
FROM sales_order_lines l CROSS JOIN pick_batches b
WHERE b.batch_number='restore-pick' AND l.so_id=1 AND l.item_id=1;
WITH active AS (
 INSERT INTO cycle_counts(warehouse_id,bin_id,status,external_id)
 VALUES(1,4,'VARIANCE',gen_random_uuid()) RETURNING count_id
)
INSERT INTO cycle_count_lines(count_id,item_id,expected_quantity,counted_quantity,scanned)
SELECT count_id,2,50,48,true FROM active;
INSERT INTO connectors(connector_id,display_name) VALUES('restore','Synthetic');
WITH tok AS (
 INSERT INTO wms_tokens(token_name,token_hash,connector_id,revoked_at,status)
 VALUES('fixture',repeat('0',64),'restore',now(),'revoked') RETURNING token_id
)
INSERT INTO dockd_idempotency(token_id,idempotency_key,endpoint,so_number,request_body_sha256)
SELECT token_id,'unknown-outcome','ship',so_number,repeat('1',64) FROM tok CROSS JOIN sales_orders WHERE so_id=1;
INSERT INTO integration_events(event_type,aggregate_type,aggregate_id,aggregate_external_id,warehouse_id,source_txn_id,payload)
SELECT 'fixture','order',so_id,external_id,1,gen_random_uuid(),'{}' FROM sales_orders WHERE so_id IN (1,2);
COMMIT;
INSERT INTO consumer_groups(consumer_group_id,connector_id,last_cursor)
SELECT 'restore-reader','restore',MIN(event_id) FROM integration_events;
WITH subscription AS (
 INSERT INTO webhook_subscriptions(connector_id,display_name,delivery_url)
 VALUES ('restore','Synthetic only','https://restore.invalid/events')
 RETURNING subscription_id
)
INSERT INTO webhook_deliveries(subscription_id,event_id,attempt_number,status,scheduled_at,secret_generation)
SELECT subscription_id,(SELECT max(event_id) FROM integration_events),1,'in_flight',now(),1 FROM subscription;
