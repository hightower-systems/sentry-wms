"""Local checks with the standard library only. Nothing here may open a socket."""
import contextlib
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from adapter import ACTIONS, Adapter, describe
from broken import BROKEN
from contract import ContractError, canonical, envelope, fingerprint, load_mapping, validate
import run
from scenarios import handovers, SCENARIOS, Lab
from store import FakeStore

HERE = Path(__file__).parent
CAUGHT_BY = {"blind-retry": "lost-response", "echo-loop": "echoes",
             "ignore-gaps": "reordered", "trust-backup": "restored"}


class KitTests(unittest.TestCase):
    def setUp(self):
        blocked = patch.object(socket, "socket", side_effect=AssertionError("network used"))
        blocked.start()
        self.addCleanup(blocked.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.mapping = load_mapping()

    def lab(self):
        lab = Lab(self.folder, Adapter, self.mapping)
        self.addCleanup(lab.close)
        return lab

    def test_reference_adapter(self):
        for name in SCENARIOS:
            with self.subTest(name):
                self.assertEqual(run.run(name, Adapter, self.mapping), [])

    def test_each_fault_is_caught(self):
        self.assertEqual(set(CAUGHT_BY), set(BROKEN))
        for fault, name in CAUGHT_BY.items():
            with self.subTest(fault):
                self.assertTrue(run.run(name, BROKEN[fault], self.mapping))

    def test_failure_report_is_stable(self):
        expected = (HERE / "failure-report.txt").read_text()
        for _ in range(2):
            result = run.report(BROKEN["trust-backup"], self.mapping)
            self.assertEqual(run.render(result) + "\n", expected)

    def test_report_hides_adapter_text(self):
        def fail(*_):
            raise RuntimeError("SYNTHETIC-PRIVATE")

        def fail_to_close(adapter):
            adapter.db.close()
            fail()

        def leak(adapter):
            return {**Adapter.status(adapter), "custody": "SYNTHETIC-PRIVATE"}

        for method, fault, shown in (("status", leak, "custody: expected 9, got (hidden)"),
                                     ("receive", fail, "got error"), ("__init__", fail, "got error"),
                                     ("close", fail_to_close, "got error")):
            with self.subTest(method):
                leaky = type("Leaky", (Adapter,), {method: fault})
                result = run.report(leaky, self.mapping)
                self.assertGreater(result["failed"], 0)
                self.assertNotIn("SYNTHETIC-PRIVATE", run.render(result) + json.dumps(result))
                self.assertIn(shown, run.render(result))

    def test_command_exit_codes(self):
        for options, code in (([], 0), (["--json"], 0), (["--broken", "trust-backup"], 1),
                              (["--adapter", "adapter:Adapter"], 0)):
            with self.subTest(options):
                done = subprocess.run([sys.executable, HERE / "run.py", *options],
                                      capture_output=True, text=True, cwd=self.folder)
                self.assertEqual((done.returncode, done.stderr), (code, ""))

    def test_fingerprint_ignores_key_order_only(self):
        first = envelope(self.mapping, "outbound", "ship-1", "fulfillment.record",
                         {"order_id": "O-1", "line_id": "L-1", "quantity": 1})
        shuffled = dict(reversed(first.items()))
        shuffled["body"] = dict(reversed(first["body"].items()))
        self.assertEqual(canonical({"b": 1, "a": 2}), '{"a":2,"b":1}')
        self.assertEqual(fingerprint(first), fingerprint(shuffled))
        self.assertNotEqual(fingerprint(first), fingerprint({**first, "operation_id": "ship-2"}))

    def test_invalid_values_are_refused(self):
        good = {"order_id": "O-1", "line_id": "L-1", "quantity": 1}
        for change in ({"quantity": True}, {"quantity": 0}, {"quantity": 1.0}, {"quantity": "1"},
                       {"order_id": "buyer@example.test"}, {"order_id": ""}, {"line_id": None}):
            with self.subTest(change), self.assertRaises(ContractError):
                validate(envelope(self.mapping, "outbound", "ship-1", "fulfillment.record",
                                  {**good, **change}), self.mapping, "outbound")

    def test_mapping_is_checked_and_bound(self):
        path = self.folder / "mapping.json"
        for change in ({"mapping_version": 2}, {"event_version": True}, {"opening": -1},
                       {"sku": "two words"}, {"note": "extra"}):
            with self.subTest(change), self.assertRaises(ContractError):
                path.write_text(json.dumps({**self.mapping, **change}))
                load_mapping(path)
        lab = self.lab()
        with self.assertRaisesRegex(ContractError, "MAPPING_CHANGED"):
            Adapter(lab.path, {**self.mapping, "sku": "JS-CUP"}, lab.store)

    def test_scope_includes_direction(self):
        lab = self.lab()
        lab.store.place("O-1", ("L-1", 2))
        lab.adapter.pull()
        self.assertEqual(lab.adapter.ship("evt-1", "O-1", "L-1", 1)["outcome"], "applied")
        self.assertEqual(lab.adapter.status()["exceptions"], [])

    def test_refused_shipment_can_be_retried(self):
        lab = self.lab()
        self.assertEqual(lab.adapter.ship("ship-1", "O-1", "L-1", 1)["outcome"], "refused")
        lab.store.place("O-1", ("L-1", 2))
        lab.adapter.pull()
        self.assertEqual(lab.adapter.ship("ship-1", "O-1", "L-1", 1)["outcome"], "applied")

    def test_corrected_event_releases_the_order(self):
        lab = self.lab()
        placed = lab.store.place("O-1", ("L-1", 2, "variant-unmapped"))
        lab.store.cancel("O-1", "L-1", 1)
        lab.adapter.pull()
        self.assertEqual(len(lab.adapter.status()["waiting"]), 1)
        placed["operation_id"] = "evt-corrected"
        placed["body"]["lines"][0]["variant"] = self.mapping["variant"]
        lab.adapter.receive(placed)
        status = lab.adapter.status()
        self.assertEqual((status["reserved"], status["waiting"], status["exceptions"]), (1, [], []))

    def test_cancellation_waits_for_a_lost_shipment(self):
        """Replay order after a restore must not turn shipped units into free ones."""
        lab = self.lab()
        lab.store.place("O-1", ("L-1", 2))
        lab.settle()
        lab.backup()
        lab.adapter.ship("ship-1", "O-1", "L-1", 1)
        lab.settle()
        lab.store.cancel("O-1", "L-1", 1)
        lab.restore()
        lab.adapter.recover(handovers(lab))
        self.assertEqual(lab.adapter.status()["reserved"], 2)
        self.assertEqual(len(lab.adapter.status()["waiting"]), 1)
        lab.adapter.ship("ship-1", "O-1", "L-1", 1)
        lab.settle()
        status = lab.adapter.status()
        self.assertEqual((status["custody"], status["available"], status["state"]), (9, 9, "CURRENT"))

    def test_interrupted_recovery_can_be_repeated(self):
        lab = self.lab()
        lab.backup()
        lab.store.place("O-1", ("L-1", 2))
        lab.settle()
        lab.restore()
        with patch.object(Adapter, "_ingest", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                lab.adapter.recover([])
        lab.restart()
        self.assertTrue(lab.adapter.status()["quantity_held"])
        lab.store.connected = False
        self.assertFalse(lab.adapter.recover([]))
        lab.store.connected = True
        self.assertTrue(lab.adapter.recover([]))
        lab.settle()
        self.assertEqual(lab.adapter.status()["state"], "CURRENT")
        self.assertEqual(lab.store.channel()["quantity"], 8)

    def test_recovery_needs_consistent_external_evidence(self):
        lab = self.lab()
        lab.store.place("O-1", ("L-1", 2))
        lab.settle()
        lab.backup()
        lab.restore()
        self.assertFalse(lab.adapter.recover())
        lab.restart()
        self.assertFalse(lab.adapter.pull())
        self.assertFalse(lab.adapter.deliver())
        self.assertEqual(lab.adapter.ship("ship-1", "O-1", "L-1", 1)["code"], "HANDOVER_REQUIRED")
        with self.assertRaisesRegex(ContractError, "REPAIR_REQUIRED"):
            lab.adapter.acknowledge("HANDOVER_REQUIRED", self.mapping["variant"])
        original, = handovers(lab)
        changed = dict(original, body=dict(original["body"], quantity=2))
        with self.assertRaisesRegex(ContractError, "OPERATION_CONFLICT"):
            lab.adapter.recover([original, changed])
        with self.assertRaisesRegex(ContractError, "OUT_OF_SCOPE"):
            lab.adapter.recover([dict(original, location="other")])
        self.assertTrue(lab.adapter.status()["quantity_held"])
        self.assertTrue(lab.adapter.recover([original, original]))
        self.assertTrue(lab.adapter.status()["quantity_held"])
        self.assertEqual(lab.adapter.ship("ship-1", "O-1", "L-1", 1)["outcome"], "applied")
        lab.settle()
        self.assertEqual(lab.adapter.status()["custody"], 9)
        self.assertEqual(len(lab.store.fulfillments()), 1)

    def test_repairs_cannot_be_acknowledged_away(self):
        lab = self.lab()
        for code in ("MISSING_FULFILLMENT", "RECOVERY_REQUIRED", "STOCK_DISAGREEMENT"):
            with self.assertRaisesRegex(ContractError, "REPAIR_REQUIRED"):
                lab.adapter.acknowledge(code, "any")

    def test_bad_feed_event_does_not_block_later_ones(self):
        lab = self.lab()
        bad = lab.store.place("O-1", ("L-1", 1))
        bad["body"]["buyer"] = "SYNTHETIC-PRIVATE"
        with lab.store.db:
            lab.store.db.execute("UPDATE events SET event = ? WHERE position = 1", (json.dumps(bad),))
        lab.store.place("O-2", ("L-1", 1))
        lab.adapter.pull()
        status = lab.adapter.status()
        self.assertEqual(status["exceptions"], [{"code": "REFUSED_EVENT", "subject": "position-1"}])
        self.assertEqual(status["reserved"], 1)
        self.assertNotIn(b"SYNTHETIC-PRIVATE", lab.path.read_bytes())

    def test_killed_process_leaves_no_partial_shipment(self):
        lab = self.lab()
        lab.store.place("O-1", ("L-1", 2))
        lab.settle()
        lab.adapter.close()
        code = (
            "import os, sys; sys.path.insert(0, sys.argv[1])\n"
            "from adapter import Adapter; from contract import load_mapping\n"
            "Adapter._publish = lambda self: os._exit(9)\n"
            "Adapter(sys.argv[2], load_mapping(), None).ship('ship-1', 'O-1', 'L-1', 1)\n")
        done = subprocess.run([sys.executable, "-c", code, HERE, lab.path])
        self.assertEqual(done.returncode, 9)
        lab.adapter = lab._open()
        status = lab.adapter.status()
        self.assertEqual((status["custody"], status["reserved"], status["pending"]), (10, 2, []))
        self.assertEqual(lab.adapter.ship("ship-1", "O-1", "L-1", 1)["outcome"], "applied")

    def test_concurrent_workers_apply_once(self):
        lab = self.lab()
        placed = lab.store.place("O-1", ("L-1", 2))
        start, results, errors = threading.Barrier(6), [], []

        def work():
            store = FakeStore(self.mapping, self.folder / "store.db")
            adapter = Adapter(lab.path, self.mapping, store)
            try:
                start.wait()
                results.append(adapter.receive(placed)["outcome"])
                results.append(adapter.ship("ship-1", "O-1", "L-1", 1)["outcome"])
                adapter.deliver()
            except Exception as error:
                errors.append(error)
            finally:
                adapter.close()
                store.close()

        threads = [threading.Thread(target=work) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((errors, results), ([], ["applied"] * 12))
        lab.settle()
        status = lab.adapter.status()
        self.assertEqual((status["custody"], status["reserved"], status["state"]), (9, 1, "CURRENT"))
        self.assertEqual(len(lab.store.fulfillments()), 1)

    def test_operator_view(self):
        lab = self.lab()
        lab.store.place("O-1", ("L-1", 2))
        lab.settle()
        lab.backup()
        lab.adapter.ship("ship-1", "O-1", "L-1", 1)
        lab.settle()
        lab.restore()
        lab.adapter.recover(handovers(lab))
        text = describe(self.mapping, lab.adapter.status())
        self.assertIn("ATTENTION", text)
        self.assertIn("Channel quantity is on hold", text)
        self.assertIn(f"MISSING_FULFILLMENT ship-1: {ACTIONS['MISSING_FULFILLMENT']}", text)
        with contextlib.redirect_stdout(io.StringIO()) as shown, patch("sys.argv", [
                "run", "--state", "cancel-after-ship"]):
            self.assertEqual(run.main(), 0)
        self.assertIn(shown.getvalue(), (HERE / "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
