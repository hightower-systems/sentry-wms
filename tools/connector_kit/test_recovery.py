from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest

from partial_inbox import Inbox
from test_inbox import message


def poll(rev, **kw):
    event = message(rev, **kw)
    event["data"] = event.pop("payload")
    return event


def history(*events, status="CLOSED_PARTIAL"):
    return 200, dict(status=status, events=list(events))


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "inbox"
        self.calls = []

    def open(self):
        return Inbox(self.path, 1, "juniper", "O-1", "L-1", 3)

    def get(self, path, params):
        self.assertEqual(path, "/api/v1/events/partial-history")
        self.assertEqual(params, dict(warehouse_id=1, source_system="juniper",
                                      external_id="O-1", external_line_id="L-1"))
        self.calls.append(path)
        return history(poll(1), poll(2))

    def test_gap_triggers_one_read(self):
        for rev in (2, 2, 1):
            self.assertEqual(self.open().deliver(message(rev), self.get), "closed partial")
        self.assertEqual(len(self.calls), 1)

    def test_disconnect_after_cancellation(self):
        def offline(*args):
            raise TimeoutError
        with self.assertRaises(TimeoutError):
            self.open().deliver(message(2), offline)
        self.assertTrue(self.open().state().startswith("missing dispatch"))
        self.assertEqual(self.open().recover(self.get), 1)
        self.assertEqual(self.open().recover(self.get), 0)

    def test_restore_subscriber_backup(self):
        inbox = self.open()
        backup = self.path.with_suffix(".bak")
        self.assertEqual(inbox.recover(lambda *_: history(poll(1), status="PARTIALLY_SHIPPED")), 1)
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as src, closing(sqlite3.connect(backup)) as dst:
            src.backup(dst)
        inbox.receive(message(2))
        backup.replace(self.path)
        self.assertEqual(self.open().state(), "remainder reserved")
        self.assertEqual(self.open().recover(self.get), 1)
        self.assertEqual(self.open().state(), "closed partial")

    def test_warehouse_behind_during_read(self):
        def stale(*args):
            self.open().receive(message(2))
            return history(poll(1), status="PARTIALLY_SHIPPED")
        with self.assertRaisesRegex(ValueError, "warehouse behind"):
            self.open().recover(stale)
        self.assertTrue(self.open().state().startswith("missing dispatch"))

    def test_bad_history_never_partially_commits(self):
        for result in [(code, {}) for code in (403, 404, 409, 503)] + [
                history(), history(poll(2)), history(poll(2), poll(1)), history(poll(1), poll(1)),
                history(poll(1), poll(2, external_line_id="other")),
                history(poll(1), poll(2, quantity_shipped=2, quantity_cancelled=1)),
                history(poll(1), poll(2), status="SHIPPED")]:
            with self.assertRaises(ValueError):
                self.open().recover(lambda *_: result)
            self.assertEqual(self.open().state(), "awaiting dispatch")

    def test_conflict_on_second_record_rolls_back_first(self):
        self.open().receive(message(2, operation_id="other"))
        with self.assertRaises(ValueError):
            self.open().recover(self.get)
        self.assertTrue(self.open().state().startswith("missing dispatch"))

    def test_all_missing_and_competing_reads(self):
        inbox = self.open()
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(inbox.recover, [self.get] * 8)), 2)
        self.assertEqual(self.open().state(), "closed partial")


if __name__ == "__main__":
    unittest.main()
