# Versioned listing receiver

Run `python3 -B tools/connector_kit/test_listing_receiver.py -v` from the
application root. This is a local fake store for one channel and warehouse. It
uses Python and SQLite only, opens no network connection, and is not part of
the adapter scenarios in `run.py`.

```python
from tools.connector_kit.listing_receiver import ListingReceiver

store = ListingReceiver("listing.sqlite", "juniper", 1)
store.apply(payload)       # {"JS-MUG": "applied"}
store.quantity("JS-MUG")   # 8, or None for a SKU never received
store.is_echo("6f1c2a52-0d3e-4b7a-9c55-1f2e3d4c5b6a", "JS-MUG", 8)   # True
```

Schema version 2 has exactly these fields:

```json
{
  "schema_version": 2,
  "channel_id": "juniper",
  "warehouse_id": 1,
  "items": [
    {
      "sku": "JS-MUG",
      "available": 8,
      "version": 2,
      "operation_id": "6f1c2a52-0d3e-4b7a-9c55-1f2e3d4c5b6a"
    }
  ]
}
```

- **Quantity.** `available` is absolute and zero or more. Never add updates
  together. A SKU appears once in a batch.
- **Version.** `version` is a positive integer that rises for each change to
  a SKU. Gaps are allowed because the newest quantity is complete by itself.
- **Operation.** `operation_id` is a lowercase UUID with hyphens. A retry
  keeps its version, quantity and ID. One ID may cover several SKUs, but it
  names only one version of each.

| Outcome | Meaning |
| --- | --- |
| applied | The newest version so far. The listing shows this quantity. |
| duplicate | Already saved. Nothing changed. |
| superseded | A late version, saved for matching. The listing did not change. |

A malformed payload, another channel or warehouse, or a reused version or
operation with different content raises ValueError. None of that batch is
saved. Stop and reconcile a conflict. Do not retry it with a new version.

`is_echo` is true when the operation, SKU and quantity all match a saved
write, even after a newer version replaced it. Ignore a matching callback.
A false result means the change was not one of these writes. Send it for
review. It never authorizes a stock adjustment.

## Limits

- The receiver does not authenticate the sender. Check the signature and the
  channel's credentials before calling `apply`.
- Someone who edits the store and copies a known operation ID and quantity
  looks like an echo. A matching ID does not prove who sent it.
- Every accepted version is kept so that late echoes still match. There is no
  pruning.
- A lost newest update goes unnoticed until the next one arrives. Gaps are
  accepted, not reported. Compare the full listing after an outage or restore.
- Restoring an older receiver file loses later versions. Restoring an older
  publisher can reuse versions, which raises a conflict here if the content
  differs. A lower version with a new ID is recorded as superseded.
- SQLite covers a restart between batches and several local writers. Power
  loss, disk faults and real store APIs were not tested.
