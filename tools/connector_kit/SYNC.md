# Operator sync report

Run `python3 -B tools/connector_kit/test_sync_report.py -v` from the
application root. The report compares three readings of one order line. It uses
the Python standard library only. It opens no connection and writes nothing.

```python
from tools.connector_kit.sync_report import report

result = report(scope=scope, order=order, shipment=shipment, listing=listing)
```

All four arguments are required. Each record has exactly the fields below. An
extra or missing field is malformed.

| Argument | Content |
| --- | --- |
| `scope` | `channel_id`, `warehouse_id`, `source_system`, `external_id`, `external_line_id`, `sku`, `quantity_ordered` from the accepted order. IDs are nonblank text. The warehouse and ordered quantity are integers from 1. |
| `order` | The scope fields plus `canonical_id` (lowercase UUID with hyphens), `quantity_shipped`, `quantity_cancelled` and `quantity_remaining` from a fresh warehouse read. None when the reply was lost. |
| `shipment` | The scope fields plus `state` from `Inbox.state()`, `quantity_shipped` and `quantity_cancelled`. A quantity is None when unknown. The record is None when disconnected. |
| `listing` | The unchanged result of `services.listing_readback.inspect_channel`. None when there is no readback. |

Counts are integers from 0. True, 1.0 and "1" are malformed. Copy the scope
fields in `order` and `shipment` from what each side recorded. Copying them
from `scope` would hide a mismatch.

The result has this shape. Every `state` is `matched` or `review`.

```json
{
  "state": "review",
  "lanes": {
    "order": {"state": "matched", "reasons": ["..."], "next_actions": []},
    "shipment": {"state": "review", "reasons": ["..."], "next_actions": ["..."]},
    "listing": {"state": "matched", "reasons": ["..."], "next_actions": []}
  }
}
```

The top state is `matched` only when all three lanes match. A bad record gives
`review` and does not raise. Text from the input is never repeated, so show the
order's identity beside the report. Reasons hold counts and fixed words.

## What matches

| Warehouse | Inbox state | Inbox shipped, cancelled |
| --- | --- | --- |
| Everything remaining | awaiting dispatch | 0, 0 |
| Part shipped, none cancelled | remainder reserved | Same as the warehouse |
| Part shipped, the rest cancelled | closed partial | Same as the warehouse |

`missing dispatch; request backfill` always needs review, and so does an
unknown quantity. Before dispatch, pass 0 and 0 only when the inbox was read
and holds no revision.

The listing lane matches when the readback is `matched`, contains this SKU and
its rows support that claim. An issue on another SKU also needs review because
the readback covers the whole paused channel. The reason says which it is.

## Limits

- The report compares the readings it receives. It cannot tell their age or
  who produced them. Take them together and authenticate each source.
- A full shipment, a full cancellation or a line with units both cancelled and
  remaining needs review. The partial inbox has no state for these.
- A matching listing shows that quantities agree. It does not prove which
  order caused them.
- Next actions are advice. Nothing is retried, published or corrected.

## Check a paused channel against a warehouse

**Compatibility** — This optional command requires the separate warehouse changes including `api/services/listing_readback.py`. Skip this section on a standalone kit checkout.

The optional command uses the API's Python dependencies. It reads one
PostgreSQL snapshot for the order, shipment history and listing projection.
It opens an existing kit inbox in read-only mode and reads a complete
version 2 listing snapshot from a JSON file. It makes no network calls
to a store. Only run this as a trusted operator with database access.

Stop the publisher and drain pending requests. Pause the channel. Collect
the inbox and a fresh authenticated listing export while the adapter is
quiet. Put the expected mapping and original order receipt in binding.json.
This example uses synthetic identifiers.

```json
{
  "scope": {
    "channel_id": "juniper", "warehouse_id": 1, "source_system": "juniper",
    "external_id": "O-1", "external_line_id": "L-1",
    "sku": "JS-MUG", "quantity_ordered": 2
  },
  "canonical_id": "318f5512-42f0-46ed-8ca7-d3b2957c657d"
}
```

Use the original mapping to bind the channel to the store. The two names
are independent in Monarch. The order mapping, warehouse, item, line,
ordered quantity and canonical ID must agree. The inbox records site,
store, order, line and quantity. Recorded revisions are compared with the
warehouse event fingerprints. The inbox does not independently identify a
channel or SKU. A missing receipt should be omitted until verified.

From the checkout root, set DATABASE_URL using your usual secret manager
for a read-only role with the listing read-back grants plus SELECT on
sales_orders, sales_order_lines, cross_system_mappings and integration_events.

```sh
PYTHONPATH=api python -m tools.connector_kit.sync_check binding.json inbox.db listing.json
```

Exit 0 means the three observations agree. Exit 1 means review the reasons
and next actions. Exit 2 means the command could not compare the inputs.
Never infer that an unavailable order was rejected or that a missing
dispatch did not happen. Use the source-bound partial-history endpoint to
backfill a known line. Check the original operation before replaying a
listing. Do not issue a second physical shipment.

The files and PostgreSQL do not share a transaction. A match cannot prove
the files are current or the chosen mapping is correct. Retained history is
required. An empty readable inbox before dispatch is consistent with no
shipment but cannot prove the subscriber is online. This command covers
one identified partial line and is not a warehouse-wide health check.

### Using the API image

The kit runs from the checkout. To use the matching API image for its Python
dependencies, mount the kit and the three input files read-only. Set
`API_IMAGE` to the candidate image, `DB_NETWORK` to a network that can reach
the warehouse database and `SYNC_INPUT` to an absolute directory containing
only the three readable inputs. Supply a read-only DATABASE_URL through the
environment. Keep sensitive files out of the checkout.

```sh
docker run --rm --read-only --network "$DB_NETWORK" -e DATABASE_URL \
  -e PYTHONPATH=/app -v "$PWD/tools/connector_kit:/app/tools/connector_kit:ro" \
  -v "$SYNC_INPUT:/input:ro" "$API_IMAGE" python -B -m tools.connector_kit.sync_check \
  /input/binding.json /input/inbox.db /input/listing.json
```
