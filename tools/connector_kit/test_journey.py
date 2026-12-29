"""Compare independent committed reads to the five reference checkpoints."""
from contextlib import closing
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from adapter import Adapter
from contract import load_mapping
from reference import check
from scenarios import handovers, Lab, LINE, ORDER, SHIP


def snapshot(lab, step):
    lab.settle()
    lab.state("CURRENT")
    if lab.failures:
        raise AssertionError(lab.failures)
    with closing(sqlite3.connect(lab.path.as_uri() + "?mode=ro", uri=True)) as local:
        (line,) = local.execute(
            "SELECT order_id,line_id,ordered,shipped,cancelled,reserved FROM lines")
        ((custody,),) = local.execute("SELECT custody FROM stock")
    path = lab.folder / "store.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as remote:
        (store_line,) = remote.execute(
            "SELECT order_id,line_id,ordered,fulfilled,cancelled FROM lines")
        ((listed,),) = remote.execute("SELECT quantity FROM channel")
    if line[:5] != store_line:
        raise AssertionError(f"{step}: order lines disagree")
    return dict(step=step, order_id=line[0], line_id=line[1], ordered=line[2],
                shipped=line[3], cancelled=line[4], outstanding=line[5],
                custody=custody, available=lab.adapter.status()["available"], listed=listed)


class Journey(unittest.TestCase):
    def test_from_order_through_restore(self):
        mapping = load_mapping()
        with TemporaryDirectory() as folder, closing(Lab(folder, Adapter, mapping)) as lab:
            event = lab.store.place(ORDER, (LINE, 2))
            trace = [snapshot(lab, "accepted")]
            lab.restart()
            lab.adapter.receive(event)
            trace.append(snapshot(lab, "redelivered"))
            lab.backup()
            lab.adapter.ship(*SHIP)
            trace.append(snapshot(lab, "part_shipped"))
            lab.store.cancel(ORDER, LINE, 1)
            trace.append(snapshot(lab, "remainder_cancelled"))

            # The store is ahead of the restored adapter. Protect its listing.
            channel = lab.store.channel()
            lab.restore()
            lab.adapter.recover(handovers(lab))
            lab.settle()
            self.assertEqual(channel, lab.store.channel())
            self.assertTrue(lab.adapter.status()["quantity_held"])
            lab.adapter.ship(*SHIP)
            trace.append(snapshot(lab, "replayed"))
            self.assertEqual(1, len(lab.store.fulfillments()))
            check(mapping, trace)


if __name__ == "__main__":
    unittest.main()
