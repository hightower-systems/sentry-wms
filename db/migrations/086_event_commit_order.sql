-- ============================================================
-- Migration 086: publish integration_events in commit order
-- ============================================================
-- event_id was drawn at INSERT, so a transaction that committed late
-- published an id below cursors that had already moved past it. Polling,
-- webhooks and snapshots then skipped it for good.
--
-- The deferred trigger now takes a transaction advisory lock, held until
-- the commit is visible, and gives the row a new id if any later id was
-- allocated since its INSERT. A reader that can see an id can therefore
-- see every lower id that will ever be published. Until COMMIT an id is
-- provisional. The timestamp floor is best effort under
-- snapshot isolation. Readers stop at the first delayed matching event.
--
-- Cursors and wire format are unchanged: new ids stay above
-- every existing one. Past skips are not repaired. See
-- docs/runbooks/event-commit-order.md for catch-up and rollback.
--
-- The table lock drains writers that inserted under the old function. On
-- lock_timeout nothing changes; retry when long writes have finished.
-- ============================================================

BEGIN;
SET LOCAL lock_timeout = '5s';

LOCK TABLE integration_events IN SHARE ROW EXCLUSIVE MODE;

CREATE OR REPLACE FUNCTION set_integration_event_visible_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    final_id BIGINT := NEW.event_id;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('integration_events.commit_order', 0));
    IF final_id <> (SELECT last_value FROM integration_events_event_id_seq) THEN
        final_id := nextval('integration_events_event_id_seq');
    END IF;
    UPDATE integration_events
       SET event_id = final_id,
           visible_at = GREATEST(clock_timestamp(),
                                 (SELECT MAX(visible_at) FROM integration_events))
     WHERE event_id = NEW.event_id;
    RETURN NULL;
END;
$$;

-- A stamp left in the future by an old clock fault would hold back every
-- later event. These rows are committed, so release them now.
UPDATE integration_events
   SET visible_at = (SELECT clock_timestamp())
 WHERE visible_at > (SELECT clock_timestamp());

COMMIT;
