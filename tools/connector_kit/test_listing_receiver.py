from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import permutations
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from listing_receiver import ListingReceiver


def op(n):
    return str(uuid.UUID(int=n))


def item(version, available, sku="JS-MUG", **change):
    return dict(sku=sku, available=available, version=version, operation_id=op(version)) | change


def batch(*items, **change):
    return dict(schema_version=2, channel_id="juniper", warehouse_id=1, items=list(items)) | change


class TestListingReceiver(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "listing"

    def reopen(self, channel="juniper", warehouse=1):
        return ListingReceiver(self.path, channel, warehouse)

    def test_any_order_with_gaps_and_restarts(self):
        # Versions 2, 5 and 9 leave gaps. The newest quantity is neither the highest nor the lowest.
        updates = {2: 8, 5: 0, 9: 6}
        for order in sorted(set(permutations([2, 5, 9, 9, 2]))):
            with self.subTest(order=order):
                self.path.unlink(missing_ok=True)
                self.assertIsNone(self.reopen().quantity("JS-MUG"))
                seen = set()
                for version in order:
                    expected = ("duplicate" if version in seen else
                                "applied" if version > max(seen, default=0) else "superseded")
                    self.assertEqual(self.reopen().apply(batch(item(version, updates[version]))), {"JS-MUG": expected})
                    seen.add(version)
                    self.assertEqual(self.reopen().quantity("JS-MUG"), updates[max(seen)])

    def test_echo_after_newer_version(self):
        self.reopen().apply(batch(item(2, 8)))
        self.reopen().apply(batch(item(3, 5)))
        self.assertTrue(self.reopen().is_echo(op(2), "JS-MUG", 8))
        self.assertTrue(self.reopen().is_echo(op(3), "JS-MUG", 5))
        for miss in [(op(2), "JS-MUG", 5), (op(4), "JS-MUG", 5), (op(3), "JS-CUP", 5), (None, "JS-MUG", 5),
                     (op(3), None, 5), (op(3), "JS-MUG", 5.0), (op(3), "JS-MUG", 2**63)]:
            self.assertFalse(self.reopen().is_echo(*miss), miss)
        self.assertFalse(self.reopen(channel="other").is_echo(op(3), "JS-MUG", 5))
        self.assertEqual(self.reopen().quantity("JS-MUG"), 5)

    def test_conflicts_roll_back_the_batch(self):
        self.reopen().apply(batch(item(2, 8)))
        self.reopen().apply(batch(item(4, 6)))
        for bad in [item(4, 7), item(4, 6, operation_id=op(99)), item(2, 7),
                    item(5, 6, operation_id=op(4)), item(5, 6, operation_id=op(2))]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.reopen().apply(batch(item(7, 3, "JS-CUP"), bad))
                self.assertIsNone(self.reopen().quantity("JS-CUP"))
                self.assertFalse(self.reopen().is_echo(op(7), "JS-CUP", 3))
                self.assertEqual(self.reopen().quantity("JS-MUG"), 6)
        self.assertEqual(self.reopen().apply(batch(item(7, 3, "JS-CUP"), item(4, 6))),
                         {"JS-CUP": "applied", "JS-MUG": "duplicate"})

    def test_operation_may_cover_several_skus(self):
        self.reopen().apply(batch(item(2, 8), item(3, 4, "JS-CUP", operation_id=op(2))))
        self.assertTrue(self.reopen().is_echo(op(2), "JS-MUG", 8))
        self.assertTrue(self.reopen().is_echo(op(2), "JS-CUP", 4))

    def test_scopes_are_separate(self):
        self.reopen().apply(batch(item(2, 8)))
        for channel, warehouse in [("other", 1), ("juniper", 2)]:
            scoped = self.reopen(channel, warehouse)
            self.assertIsNone(scoped.quantity("JS-MUG"))
            with self.assertRaises(ValueError):
                scoped.apply(batch(item(3, 1)))
            scoped.apply(batch(item(2, 1), channel_id=channel, warehouse_id=warehouse))
            self.assertEqual(scoped.quantity("JS-MUG"), 1)
        self.assertEqual(self.reopen().quantity("JS-MUG"), 8)
        for channel, warehouse in [("", 1), (None, 1), ("juniper", 0), ("juniper", True), ("juniper", "1")]:
            with self.assertRaises(ValueError):
                self.reopen(channel, warehouse)

    def test_invalid_payloads(self):
        good = item(2, 8)
        short = {k: v for k, v in good.items() if k != "operation_id"}
        bad_items = [short, good | {"note": "x"}, None]
        for field, values in {
            "sku": ["", " ", 1, None],
            "available": [-1, True, 8.0, "8", None, 2**63],
            "version": [0, -1, True, 2.0, "2", None, 2**63],
            "operation_id": ["", "x", None, 2, "A" * 8 + op(2)[8:], op(2).replace("-", ""), "{%s}" % op(2)],
        }.items():
            bad_items += [good | {field: value} for value in values]
        payloads = [batch(item(3, 1, "JS-CUP"), bad) for bad in bad_items]
        payloads += [None, [], {}, batch(good, note="x"), batch(), batch(items={}), batch(good, item(3, 8))]
        payloads += [batch(good, schema_version=v) for v in (1, 3, True, 2.0, "2", None)]
        payloads += [batch(good, warehouse_id=v) for v in (2, True, 1.0, "1", None)]
        payloads += [batch(good, channel_id=v) for v in ("other", "Juniper", None, [])]
        for payload in payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.reopen().apply(payload)
        self.assertIsNone(self.reopen().quantity("JS-MUG"))
        self.assertIsNone(self.reopen().quantity("JS-CUP"))

    def test_concurrent_delivery(self):
        receiver = self.reopen()
        updates = [batch(item(version, 20 - version)) for version in range(1, 9)] * 3
        with ThreadPoolExecutor(4) as pool:
            outcomes = [outcome["JS-MUG"] for outcome in pool.map(receiver.apply, updates)]
        self.assertEqual(outcomes.count("duplicate"), 16)
        self.assertEqual(self.reopen().quantity("JS-MUG"), 12)

    def test_snapshot_latest_per_sku(self):
        self.path = self.path.with_name("listing #1?%20")
        self.assertEqual(self.reopen().snapshot(), batch())
        for update in [item(9, 6), item(2, 8), item(3, 0, "JS-CUP"), item(1, 4, "js-cup"), item(9, 6)]:
            self.reopen().apply(batch(update))
        self.reopen("other").apply(batch(item(12, 1), channel_id="other"))
        self.reopen(warehouse=2).apply(batch(item(12, 1), warehouse_id=2))
        receiver, before = self.reopen(), self.path.read_bytes()
        self.assertEqual(receiver.snapshot(), batch(item(3, 0, "JS-CUP"), item(9, 6), item(1, 4, "js-cup")))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_snapshot_refuses_missing_store(self):
        receiver = self.reopen()
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            receiver.snapshot()
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaises(sqlite3.OperationalError):
            receiver.snapshot()
        self.assertEqual(self.path.read_bytes(), b"")

    def test_snapshot_refuses_invalid_latest_row(self):
        good = ("JS-MUG", 3, 8, op(3))
        for column, values in enumerate([(None, "", " ", b"JS-MUG"), (None, 0, 3.5, "x", b"3"),
                                         (-1, 8.5, "x", b"8"), ("", "x", "A" * 8 + op(3)[8:], b"x")]):
            for value in values:
                row = (*good[:column], value, *good[column + 1:])
                with self.subTest(row=row):
                    self.path.unlink(missing_ok=True)
                    receiver = self.reopen()
                    receiver.apply(batch(item(1, 5, "JS-CUP")))
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("INSERT INTO listing VALUES ('juniper',1,?,?,?,?)", row)
                    with self.assertRaises(ValueError):
                        receiver.snapshot()

    def test_snapshot_never_splits_a_batch(self):
        receiver = self.reopen()
        receiver.apply(batch(item(1, 1), item(1, 1, "JS-CUP")))

        def write():
            for version in range(2, 60):
                receiver.apply(batch(item(version, version), item(version, version, "JS-CUP")))

        seen = set()
        with ThreadPoolExecutor(1) as pool:
            writer = pool.submit(write)
            while not writer.done():
                cup, mug = receiver.snapshot()["items"]
                self.assertEqual(cup, mug | {"sku": "JS-CUP"})
                seen.add(mug["version"])
            writer.result()
        self.assertGreater(len(seen), 1)
        self.assertEqual(receiver.snapshot(), batch(item(59, 59, "JS-CUP"), item(59, 59)))


if __name__ == "__main__":
    unittest.main()
