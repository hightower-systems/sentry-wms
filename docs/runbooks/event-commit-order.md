# Event commit order (migration 086)

Before 086 an event took its `event_id` when it was inserted. If a long transaction committed after a shorter one, its lower id could land behind cursors that had already moved on. Polling, webhooks and snapshots then skipped it permanently.

From 086 the id is final at commit and ids follow commit order. A reader that sees an id can also see every lower id that will ever exist.

## Upgrade

1. Apply `db/migrations/086_event_commit_order.sql`. It waits up to five seconds for open event writers. On `lock_timeout` nothing has changed. Retry when long writes have finished. It is safe to run twice.
2. Deploy the API and webhook dispatcher with the updated reader queries. Restart the snapshot keeper after the migration. Confirm all workers have restarted before relying on clock correction protection.
3. Confirm consumers accept `receipt.cancelled` for handheld cancellations as well as admin reversals. The event uses the existing version 1 payload. A POS backorder that times out waiting for publication returns 503 with Retry-After. Retry with the original checkout key.

Cursors need no migration. `last_cursor`, `last_delivered_event_id` and any cursor stored by a client stay valid, because new ids are above every existing one. The wire format is unchanged. Existing consumers need no code change.

Do not raise `CACHE` on `integration_events_event_id_seq`. For a data-only restore use `--disable-triggers`, otherwise the restored rows are renumbered.

## Catch up on events skipped before the upgrade

The migration does not redeliver old events. This lists every event that became visible after a higher id, so a reader may have passed it. It over-reports: a reader that was behind still received the event. Nothing committed after the upgrade should appear.

```sql
SELECT event_id, event_type, warehouse_id, aggregate_external_id,
       visible_at, visible_at - higher_visible_at AS late_by
  FROM (SELECT *, MIN(visible_at) OVER (
                      ORDER BY event_id DESC
                      ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                  ) AS higher_visible_at
          FROM integration_events) e
 WHERE higher_visible_at < visible_at
 ORDER BY event_id;
```

For webhooks the delivery log narrows it to events with no delivery attempt. Attempts older than 90 days are pruned, and events outside a subscription's filter also appear, so review the list against both.

```sql
SELECT s.subscription_id, e.event_id, e.event_type, e.warehouse_id, e.visible_at
  FROM webhook_subscriptions s
  JOIN (SELECT *, MIN(visible_at) OVER (
                      ORDER BY event_id DESC
                      ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                  ) AS higher_visible_at
          FROM integration_events) e
    ON e.higher_visible_at < e.visible_at
   AND e.event_id <= s.last_delivered_event_id
 WHERE s.status <> 'revoked'
   AND NOT EXISTS (SELECT 1 FROM webhook_deliveries d
                    WHERE d.subscription_id = s.subscription_id
                      AND d.event_id = e.event_id)
 ORDER BY s.subscription_id, e.event_id;
```

Compare the listed ids with the consumer's own record of applied events. For each one it is missing:

- **Polling.** Fetch it with `GET /api/v1/events?after=<event_id - 1>&limit=1` and check the returned id. Leave the stored cursor alone.
- **Webhook.** Queue one delivery with the statement below. A consumer that only keeps a watermark answers 2xx and discards it, so it must accept that id explicitly.
- **Stock mirrors.** Prefer a fresh `GET /api/v1/snapshot/inventory` over replaying deltas. Before the upgrade a snapshot could also include events from the two seconds before it that were then delivered again. A fresh one corrects both.

```sql
INSERT INTO webhook_deliveries
    (subscription_id, event_id, attempt_number, status, scheduled_at, secret_generation)
VALUES (:'subscription_id', :event_id, 1, 'pending', NOW(), 1);
```

Never rewind a cursor to recover one event. That redelivers everything after it.

## Cost and monitoring

Commits that emit events queue on one advisory lock, held from the trigger until the commit completes. They already queued on the lock PostgreSQL takes for `NOTIFY`, and on the audit chain lock if they write `audit_log`. The new lock starts slightly earlier, so it also covers stamping the rows, which matters for transactions with hundreds of events and no audit row. Application code never runs while it is held. A blocked commit shows `wait_event_type = 'Lock'` and `wait_event = 'advisory'` in `pg_stat_activity`.

A session with `lock_timeout` or `statement_timeout` set can now fail at `COMMIT`. The transaction rolls back whole and the request can be retried with the same idempotency key.

After a backward clock step, a repeatable-read writer can miss a newer timestamp. Polling returns only the ready prefix of each filtered page. Webhooks check the delay on the first matching row. Neither advances past a delayed match. Snapshots instead take the highest committed ID in the same database snapshot as the inventory. Monitor clock skew and delivery lag. If timestamps are in the future, correct the clock first and re-run the migration to release those rows.

## Rollback

Restore the previous snapshot keeper first, then the API and webhook workers. Coordinate with receiving operators because older handheld cancellation paths omit the cancellation event. Then run this. Cursors and issued ids stay valid. The original gap returns, so late commits can be skipped again.

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
LOCK TABLE integration_events IN SHARE ROW EXCLUSIVE MODE;
CREATE OR REPLACE FUNCTION set_integration_event_visible_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    UPDATE integration_events
       SET visible_at = clock_timestamp()
     WHERE event_id = NEW.event_id;
    RETURN NULL;
END;
$$;
COMMIT;
```
