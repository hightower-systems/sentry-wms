# Connector kit

A local fake store and a set of failure cases for checking a store adapter before it meets a real shop. It needs Python 3.11 or later and nothing else. It opens no network connection and uses synthetic data only.

The offline exercises run on this branch. The optional database command in [SYNC.md](SYNC.md) requires a matching API with listing readback and partial shipment support. This standalone kit does not add those features to the warehouse.

```sh
python3 tools/connector_kit/test_kit.py                      # the kit's own tests
python3 tools/connector_kit/run.py                           # check the reference adapter
python3 tools/connector_kit/run.py --broken trust-backup     # see a failure report
python3 tools/connector_kit/run.py --state cancel-after-ship # see the operator view
```

`run.py` exits with 1 when a scenario fails. Add `--json` for a machine-readable report.

## Who decides what

| Fact | Owner |
| --- | --- |
| Orders and cancellations | Store |
| The one reservation, custody, fulfillment and channel quantity | Monarch |

The store asks and Monarch answers. A cancellation releases units that are still reserved. It never returns a unit that has left. The store cannot change custody by editing a listing or marking an order fulfilled.

Start with ten mugs. Order two, ship one and cancel the other. Nine are in custody and nine are available. This is the `partial-then-cancel` scenario.

## Events, version 1

[mapping.json](mapping.json) binds one connector, store, location, variant and SKU. A database keeps the mapping it was created with and refuses another. `opening` is the starting stock for the scenarios, which need ten.

Every request in either direction has exactly these fields:

```json
{
  "event_version": 1,
  "mapping_version": 1,
  "connector": "fake",
  "store": "juniper",
  "location": "loc-1",
  "direction": "inbound",
  "operation_id": "evt-1",
  "kind": "order.placed",
  "body": {
    "order_id": "O-1",
    "order_version": 1,
    "lines": [{"line_id": "L-1", "variant": "variant-1", "quantity": 2}]
  }
}
```

| Direction | Kind | Body |
| --- | --- | --- |
| inbound | `order.placed` | `order_id`, `order_version` of 1, `lines` of `line_id`, `variant`, `quantity` |
| inbound | `order.cancelled` | `order_id`, `order_version` from 2, `lines` of `line_id`, `cancelled` |
| inbound | `fulfillment.changed` | `order_id`, `line_id`, `quantity`, cause |
| inbound | `quantity.changed` | `variant`, `quantity`, `quantity_version`, cause |
| outbound | `fulfillment.record` | `order_id`, `line_id`, `quantity` |
| outbound | `quantity.set` | `variant`, `quantity`, `quantity_version` |

- **Identity.** An operation is scoped by connector, store, location, direction and operation ID. Its fingerprint is the SHA-256 of the whole request as JSON with sorted keys and no spaces. A repeat returns the recorded outcome. The same ID with another fingerprint is a conflict and the first request stands.
- **Order.** `order_id` and `line_id` never change. `order_version` rises by one for each change, so a gap is visible. Later events are held until it closes. `cancelled` is the running total for the line.
- **Quantity.** A channel quantity is absolute. The store ignores a version at or below the one it has.
- **Cause.** `cause_operation_id` and `cause_fingerprint` name the Monarch write behind a store change. Both are null when someone acted at the store. A matching cause is an echo and has no effect.
- **Privacy.** An unlisted field is refused before anything is saved. Strip buyer details before building an event.

An inbound outcome is `applied`, `held`, `echo`, `superseded`, `exception` or `conflict`. Only `held` can change later. After an `exception` that applied nothing, such as an unmapped variant, the store must send a corrected event under a new operation ID.

`ship` can also return `refused` when the units are not reserved. That is not recorded, so the same operation ID can be used once they are.

For the application's versioned listing payload, see the separate [listing receiver](LISTINGS.md).

To compare an order line, its shipment inbox and its listing in one view, see the [sync report](SYNC.md).

## When the outcome is unknown

A write is saved as unknown before it is sent. After a timeout or a crash the adapter asks the store about that operation ID.

| Answer | Action |
| --- | --- |
| Found | Record the original outcome |
| Absent | Send the same request with the same ID |
| Unknown | Leave it and show it to the operator |

## After a restore

1. Stop writers and deliveries before restoring. The adapter cannot detect a restore.
2. Collect the complete independent handover log since the backup. Pass a list of original scoped outbound `fulfillment.record` envelopes to `recover(handovers)` before accepting work. A store cannot report a parcel handed over during a disconnect. Use `[]` only after independently confirming there were no handovers. Missing or conflicting evidence keeps recovery on hold. An incomplete list cannot be detected reliably.
3. Recovery checks store history and the supplied log. For each missing shipment, replay `ship()` locally with the original operation ID, order, line and quantity. Do not hand over another parcel. The listing stays held until every missing shipment is accounted for.
4. Review late cancellations and refused fulfillments manually. A return requires physical receipt.

## Operator view

`describe(mapping, status)` prints the state, the counts and what to do next. States, most urgent first, are `ATTENTION`, `UNKNOWN`, `DISCONNECTED`, `WAITING`, `PENDING` and `CURRENT`.

```text
fake / juniper / loc-1: ATTENTION
JS-MUG: 8 in custody, 0 reserved, 8 available
CANCEL_AFTER_SHIP O-1: Some cancelled units already left. Treat them as a possible return.
FULFILLMENT_REJECTED ship-1: The store refused a shipment that left. Compare both order records.
```

## Check your own adapter

```sh
PYTHONPATH=tools/connector_kit:path/to/yours python3 tools/connector_kit/run.py --adapter my_adapter:MyAdapter
```

The class takes `(path, mapping, store)` and keeps its durable state in `path`. It needs `receive`, `pull`, `ship`, `deliver`, `reassert_quantity`, `acknowledge`, `recover`, `backup`, `status` and `close`, as in [adapter.py](adapter.py). It talks to the store through `events`, `channel`, `fulfillments`, `lookup` and `send`, and must handle `NotSent` and `OutcomeUnknown` from [contract.py](contract.py).

[failure-report.txt](failure-report.txt) is the report for an adapter that ignores shipments lost in a restore. Reports contain scenario names, whole numbers and a fixed list of words. Any other value prints as `(hidden)`, and error text is left out.

## Limits

- This is a model beside the application. It does not call the Monarch API, use `BaseConnector` or read its database. Passing says nothing about how the app behaves today.
- One location, one variant and one SKU in single units. No bins, lots, bundles, returns, refunds, restocking or physical counts.
- The fake store offers a full feed, a lookup by operation ID, idempotent writes and versioned quantities. A real store may lack some of these. Check each one, and do not resend an unknown write to a store without the last three.
- The store does not lower its own listing when an order is placed. Many real stores do.
- The adapter cannot know that a database was restored. A quantity request still in flight from before the restore could take the next version number. Let the old process stop first.
- Field checks cannot tell a name typed into an ID from a real ID.
- SQLite with full sync covers a killed process. Power loss and disk faults were not tested.
