import ast
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from partial_inbox import Inbox
from sync_report import GUIDANCE, report
from test_inbox import message

ROOT = Path(__file__).resolve().parents[2]
SCOPE = dict(channel_id="juniper", warehouse_id=1, source_system="juniper", external_id="O-1",
             external_line_id="L-1", sku="JS-MUG", quantity_ordered=2)
SECRET = "SYNTHETIC-PRIVATE"
WRONG = (None, True, -1, 1.0, "1", SECRET, [], {}, 2**63, 10**5000)


def order(shipped=0, cancelled=0, **change):
    return {**SCOPE, "canonical_id": str(uuid.UUID(int=1)), "quantity_shipped": shipped,
            "quantity_cancelled": cancelled, "quantity_remaining": 2 - shipped - cancelled, **change}


def shipment(state="awaiting dispatch", shipped=0, cancelled=0, **change):
    return {**SCOPE, "state": state, "quantity_shipped": shipped, "quantity_cancelled": cancelled, **change}


def row(sku="JS-MUG", issues=(), **change):
    item = dict(sku=sku, available=8, version=3, operation_id=str(uuid.UUID(int=2)))
    return {"sku": sku, "live": 8, "warehouse": item, "store": dict(item), "issues": list(issues), **change}


def listing(*rows, **change):
    rows = list(rows or [row()])
    codes = {code for item in rows for code in item["issues"]}
    return {"channel_id": "juniper", "warehouse_id": 1, "state": "review" if codes else "matched",
            "rows": rows, "guidance": {code: GUIDANCE[code] for code in codes}, **change}


def run(**change):
    return report(**{"scope": SCOPE, "order": order(1), "shipment": shipment("remainder reserved", 1),
                     "listing": listing(), **change})


class SyncReport(unittest.TestCase):
    def review(self, lane, **change):
        result = run(**change)
        self.assertEqual((result["state"], result["lanes"][lane]["state"]), ("review", "review"))
        self.assertTrue(result["lanes"][lane]["reasons"] and result["lanes"][lane]["next_actions"])
        self.assertNotIn(SECRET, json.dumps(result, allow_nan=False))
        return " ".join(result["lanes"][lane]["reasons"])

    def test_each_stage_matches_only_itself(self):
        stages = [("awaiting dispatch", 0, 0), ("remainder reserved", 1, 0), ("closed partial", 1, 1)]
        for held in stages:
            for seen in stages:
                with self.subTest(held=held, seen=seen):
                    change = dict(order=order(*held[1:]), shipment=shipment(*seen))
                    if held == seen:
                        result = run(**change)
                        self.assertEqual(result["state"], "matched")
                        self.assertEqual({lane["state"] for lane in result["lanes"].values()}, {"matched"})
                        json.dumps(result, allow_nan=False)
                    else:
                        self.review("shipment", **change)

    def test_real_inbox_states(self):
        for revisions, stage, state in (((), (0, 0), "matched"), ((1,), (1, 0), "matched"),
                                        ((2,), (1, 1), "review"), ((2, 1), (1, 1), "matched")):
            with self.subTest(revisions), tempfile.TemporaryDirectory() as folder:
                inbox = Inbox(Path(folder) / "inbox", 1, "juniper", "O-1", "L-1", 2)
                for revision in revisions:
                    inbox.receive(message(revision, quantity_ordered=2, quantity_remaining=2 - revision,
                                          quantity_cancelled=revision - 1))
                result = run(order=order(*stage), shipment=shipment(inbox.state(), *stage))
                self.assertEqual(result["state"], state)

    def test_missing_sources(self):
        self.assertIn("may or may not", self.review("order", order=None))
        self.assertIn("no usable warehouse record", self.review("shipment", order=None))
        self.assertIn("disconnected", self.review("shipment", shipment=None))
        self.assertIn("no listing readback", self.review("listing", listing=None))
        self.assertEqual(run(order=None)["lanes"]["listing"]["state"], "matched")

    def test_quantities(self):
        for shipped, cancelled in ((2, 0), (0, 2), (0, 1)):
            self.review("order", order=order(shipped, cancelled))
        self.assertIn("add up", self.review("order", order=order(1, quantity_remaining=2)))
        self.review("shipment", shipment=shipment("remainder reserved", 1, 1))
        self.review("shipment", shipment=shipment("closed partial", 1, 0))
        for name in ("quantity_shipped", "quantity_cancelled"):
            self.assertIn("does not know", self.review(
                "shipment", shipment=shipment("remainder reserved", 1, **{name: None})))
        self.assertIn("not the dispatch", self.review("shipment", shipment=shipment(
            "missing dispatch; request backfill", None, None)))

    def test_scope(self):
        for name, value in SCOPE.items():
            other = value + 1 if type(value) is int else SECRET
            with self.subTest(name):
                self.review("order", order=order(1, **{name: other}))
                self.review("shipment", shipment=shipment("remainder reserved", 1, **{name: other}))
        for change in (dict(channel_id=SECRET), dict(warehouse_id=2)):
            self.assertIn("another channel", self.review("listing", listing=listing(**change)))

    def test_malformed_records(self):
        good = dict(order=order(1), shipment=shipment("remainder reserved", 1), listing=listing(), scope=SCOPE)
        for lane, record in good.items():
            shown = "order" if lane == "scope" else lane
            for bad in (SECRET, [], {}, {**record, SECRET: SECRET}, [record], 1, True):
                self.review(shown, **{lane: bad})
            for name in record:
                self.review(shown, **{lane: {key: value for key, value in record.items() if key != name}})
                for value in WRONG:
                    if value == record[name] and type(value) is type(record[name]):
                        continue  # empty guidance is the good value
                    with self.subTest(lane=lane, name=name, kind=type(value).__name__):
                        self.review(shown, **{lane: {**record, name: value}})

    def test_listing_issues(self):
        text = self.review("listing", listing=listing(row(issues=["store_behind"]), row("JS-CUP", ["dead_letter"])))
        self.assertIn("This SKU has store_behind.", text)
        self.assertIn("Another SKU on this channel has dead_letter.", text)
        self.assertIn("The channel has sequence_behind.", self.review("listing", listing=listing(
            state="review", guidance={"sequence_behind": SECRET})))
        self.assertIn("not in the listing", self.review("listing", listing=listing(row("JS-CUP"))))
        self.review("listing", listing=listing(state="empty", rows=[]))
        self.assertEqual(run(listing=listing(row(), row("JS-CUP")))["state"], "matched")

    def test_listing_claims_need_evidence(self):
        item = row()["store"]
        rows = [row(live=7), row(live=None), row(store=None), row(warehouse=None), row(sku="JS-CUP", store=item),
                row(store={**item, "version": 4}), row(store={**item, "available": 7}), row(issues=[SECRET]),
                row(issues=[[]]), row(live=8.0), row(warehouse={**item, "available": 8.0}), None, {},
                {**row(), SECRET: 1}]
        for bad in rows:
            with self.subTest(bad=bad):
                self.review("listing", listing=listing(rows=[bad]))
        for bad in (listing(row(), row()), listing(state="review"), listing(row(issues=["unconfirmed"]), state="matched"),
                    listing(row(issues=["unconfirmed"]), state="matched", guidance={}),
                    listing(guidance={SECRET: SECRET}), listing(guidance={"unconfirmed": SECRET})):
            self.assertIn("malformed", self.review("listing", listing=bad))

    def test_inputs_are_not_changed(self):
        given = dict(scope=dict(SCOPE), order=order(1), shipment=shipment("remainder reserved", 1), listing=listing())
        before = deepcopy(given)
        report(**given)
        self.assertEqual(given, before)

    @unittest.skipUnless((ROOT / "api/services/listing_readback.py").is_file(), "checkout only")
    def test_guidance_matches_the_application(self):
        tree = ast.parse((ROOT / "api/services/listing_readback.py").read_text(encoding="utf-8"))
        (found,) = [ast.literal_eval(node.value) for node in tree.body
                    if isinstance(node, ast.Assign) and node.targets[0].id == "GUIDANCE"]
        self.assertEqual(found, GUIDANCE)

    @unittest.skipUnless((ROOT / "tools/connector_kit/sync_report.py").is_file(), "checkout only")
    def test_import_from_the_application_root(self):
        code = "from tools.connector_kit.sync_report import report"
        self.assertEqual(subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT).returncode, 0)


if __name__ == "__main__":
    unittest.main()
