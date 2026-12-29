# Partial shipment subscriber

Run `python3 tools/connector_kit/test_inbox.py -v` from the application root.
This is a local example for one reserved line, one partial dispatch and a
cancellation of everything left. Only use authenticated, authorized events
from the intended producer. Keep the database local to that producer.

Register for both ship.partial and ship.remainder_cancelled v1. A polling
envelope uses data and a webhook uses payload. Route by warehouse, source
system, external order and external line. Initialize the inbox from the
accepted order, never from an unsolicited event.

```python
from tools.connector_kit.partial_inbox import Inbox

line = Inbox("example.sqlite", 1, "juniper", "O-1", "L-1", 2)
line.receive(event)
print(line.state())
```

| State | What the operator should do |
| --- | --- |
| awaiting dispatch | Check the warehouse record before treating anything as shipped. |
| remainder reserved | Keep the order open. One shipment left the warehouse. |
| missing dispatch; request backfill | Retrieve revision 1 from the warehouse. Keep revision 2 and do not ship again. |
| closed partial | Report the shipped and cancelled quantities separately. |

The two revisions carry cumulative quantities. Never add snapshots together.
A duplicate returns False. A conflict raises ValueError and leaves prior
evidence in place. Stop processing that line and reconcile with the warehouse.
Persist a delivery before acknowledging it. The example keeps fingerprints
and counts only. It does not manage transport cursors,
update an external store, or detect when both events are missing. A restored
subscriber needs to replay from its last durable position. Old partial
shipments sent as ship.confirmed require separate reconciliation.

## Recovery after a gap or restart

Run `python3 tools/connector_kit/test_recovery.py -v` for offline examples.
Pass your authenticated read adapter as `get(path, params)`. It must return
the integer HTTP status and decoded JSON for the scoped partial-history
endpoint. Use a bounded timeout and never replace a failed read with an
empty history.

- Use `line.deliver(event, get)` for automatic lookup when the cancellation
  arrives first. The inbox saves the notification before making the request.
- On reconnect or after restoring a backup, call `line.recover(get)` for each
  known partial line, including those that look complete locally. The return
  value counts newly recorded revisions. Zero means the evidence matched.
- If the read fails or conflicts, hold the line for reconciliation. Do not
  advance a cursor, resend a warehouse command or infer a shipment from
  a cancellation. Retry a transient read with the same scope. Request the
  original handover record if the warehouse lacks a revision.

The inbox validates both revisions in one SQLite transaction. It retains
fingerprints and counts only. An external order roster is still needed to
find lines missing entirely from a restored inbox. This example does not
discover orders, run a scheduler or send tracking updates to a store.
