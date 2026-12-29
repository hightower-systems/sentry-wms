from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from pathlib import Path
import tempfile
import unittest
from partial_inbox import Inbox, KINDS


def message(rev, **change):
    payload = dict(source_system="juniper", sales_order_external_id="O-1", external_line_id="L-1",
                   operation_id=str(rev), revision=rev, quantity_ordered=3, quantity_shipped=1,
                   quantity_remaining=2 if rev == 1 else 0, quantity_cancelled=0 if rev == 1 else 2)
    payload.update(change)
    return dict(event_type=KINDS[rev-1], event_version=1, warehouse_id=1,
                aggregate_type="sales_order", payload=payload)


class TestInbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "inbox"

    def reopen(self):
        return Inbox(self.path, 1, "juniper", "O-1", "L-1", 3)

    def test_permutations(self):
        for order in sorted(set(permutations([1, 1, 2, 2]))):
            with self.subTest(order=order):
                self.path.unlink(missing_ok=True)
                seen = set()
                for rev in order:
                    self.assertEqual(self.reopen().receive(message(rev)), rev not in seen)
                    seen.add(rev)
                    self.assertEqual(self.reopen().state(), "closed partial" if len(seen) == 2 else
                                     "remainder reserved" if rev == 1 else "missing dispatch; request backfill")

    def test_rejections(self):
        self.reopen().receive(message(1))
        for bad in [message(2, quantity_shipped=True), message(2, quantity_remaining=1),
                    message(2, quantity_shipped=2, quantity_cancelled=1), message(1, operation_id="other"),
                    message(1, tracking="changed"), message(2, revision=1), message(2, operation_id=""),
                    message(2, source_system="other"), message(2, external_line_id="L-2"),
                    message(2, sales_order_external_id="O-2"), message(2) | {"warehouse_id": 2},
                    message(1) | {"event_type": "ship.confirmed"}, message(2) | {"event_version": 2}]:
            with self.assertRaises(ValueError):
                self.reopen().receive(bad)
            self.assertEqual(self.reopen().state(), "remainder reserved")

    def test_concurrent_duplicates(self):
        inbox = self.reopen()
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(inbox.receive, [message(2), message(1)] * 8)), 2)
        self.assertEqual(self.reopen().state(), "closed partial")


if __name__ == "__main__":
    unittest.main()
