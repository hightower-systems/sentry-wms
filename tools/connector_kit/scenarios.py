"""Failure cases every adapter must survive. Each one starts with ten synthetic mugs."""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import shutil
import tempfile

from contract import ContractError, envelope
from store import Crash, FakeStore

ORDER, LINE = "O-1", "L-1"
SHIP = ("ship-1", ORDER, LINE, 1)
# Only these words and whole numbers reach a report. Anything else is masked.
WORDS = {"applied", "held", "echo", "superseded", "exception", "conflict", "refused",
         "ATTENTION", "UNKNOWN", "DISCONNECTED", "WAITING", "PENDING", "CURRENT"}


def safe(value):
    if value is None or type(value) in (int, bool) or isinstance(value, str) and value in WORDS:
        return str(value)
    return "(hidden)"


class Lab:
    """One store, one adapter and the checks made on them."""

    def __init__(self, folder, factory, mapping):
        self.folder, self.factory, self.mapping = Path(folder), factory, mapping
        self.path = self.folder / "adapter.db"
        self.store = FakeStore(mapping, self.folder / "store.db")
        self.failures = []
        try:
            self.adapter = self._open()
        except BaseException:
            self.store.close()
            raise

    def _open(self):
        return self.factory(self.path, self.mapping, self.store)

    def close(self):
        try:
            self.adapter.close()
        finally:
            self.store.close()

    def restart(self):
        self.adapter.close()
        self.adapter = self._open()

    def backup(self):
        self.adapter.backup(self.folder / "backup.db")

    def restore(self):
        self.adapter.close()
        shutil.copyfile(self.folder / "backup.db", self.path)
        self.adapter = self._open()

    def settle(self):
        """Exchange until both sides are quiet. A loop that never settles is a failure."""
        for _ in range(10):
            before = len(self.store.sends), len(self.store.events())
            self.adapter.pull()
            self.adapter.deliver()
            if before == (len(self.store.sends), len(self.store.events())):
                return
        self.check("exchange settles", True, False)

    def check(self, label, expected, actual):
        if expected != actual or type(expected) is not type(actual):
            failure = {"check": label, "expected": safe(expected), "actual": safe(actual)}
            if failure not in self.failures:
                self.failures.append(failure)

    def outcome(self, label, expected, result):
        self.check(label, expected, result["outcome"])

    def stock(self, custody, reserved, available):
        status = self.adapter.status()
        for label, expected in (("custody", custody), ("reserved", reserved), ("available", available)):
            self.check(label, expected, status[label])

    def channel(self, expected):
        self.check("channel quantity", expected, self.store.channel()["quantity"])

    def state(self, expected):
        self.check("sync state", expected, self.adapter.status()["state"])

    def raised(self, code, expected=True):
        self.check(f"exception {code}", expected,
                   code in {row["code"] for row in self.adapter.status()["exceptions"]})

    def shipments(self, expected):
        self.check("shipments at the store", expected, len(self.store.fulfillments()))

    def refused(self, label, event):
        try:
            self.adapter.receive(event)
        except ContractError:
            return
        self.check(label, True, False)


def partial_then_cancel(lab):
    """Order two, ship one, cancel the other. Nine remain."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.stock(10, 2, 8)
    lab.channel(8)
    lab.outcome("shipment", "applied", lab.adapter.ship(*SHIP))
    lab.settle()
    lab.stock(9, 1, 8)
    lab.channel(8)
    lab.store.cancel(ORDER, LINE, 1)
    lab.settle()
    lab.stock(9, 0, 9)
    lab.channel(9)
    lab.shipments(1)
    lab.state("CURRENT")


def cancel_before_ship(lab):
    """A full cancellation returns the hold and leaves nothing to ship."""
    lab.store.place(ORDER, (LINE, 2))
    lab.store.cancel(ORDER, LINE, 2)
    lab.settle()
    lab.outcome("shipment after cancellation", "refused", lab.adapter.ship(*SHIP))
    lab.settle()
    lab.stock(10, 0, 10)
    lab.channel(10)
    lab.shipments(0)


def cancel_after_ship(lab):
    """A cancellation that loses the race never puts shipped units back."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.adapter.ship("ship-1", ORDER, LINE, 2)
    lab.store.cancel(ORDER, LINE, 1)
    lab.settle()
    lab.stock(8, 0, 8)
    lab.raised("CANCEL_AFTER_SHIP")
    lab.raised("FULFILLMENT_REJECTED")
    lab.channel(8)


def duplicated(lab):
    """Repeated events and commands return the first outcome and change nothing."""
    placed = lab.store.place(ORDER, (LINE, 2))
    for _ in range(3):
        lab.outcome("repeated order", "applied", lab.adapter.receive(placed))
    for _ in range(3):
        lab.outcome("repeated shipment", "applied", lab.adapter.ship(*SHIP))
    lab.settle()
    cancelled = lab.store.cancel(ORDER, LINE, 1)
    for _ in range(3):
        lab.outcome("repeated cancellation", "applied", lab.adapter.receive(cancelled))
    lab.restart()
    lab.outcome("order repeated after restart", "applied", lab.adapter.receive(placed))
    lab.settle()
    lab.stock(9, 0, 9)
    lab.channel(9)
    lab.shipments(1)


def changed_request(lab):
    """The same operation ID with a different request is a conflict, never an update."""
    placed = lab.store.place(ORDER, (LINE, 2))
    lab.adapter.receive(placed)
    altered = deepcopy(placed)
    altered["body"]["lines"][0]["quantity"] = 3
    lab.outcome("changed order", "conflict", lab.adapter.receive(altered))
    lab.adapter.ship(*SHIP)
    lab.outcome("changed shipment", "conflict", lab.adapter.ship("ship-1", ORDER, LINE, 2))
    lab.outcome("original order", "applied", lab.adapter.receive(placed))
    lab.stock(9, 1, 8)
    lab.raised("OPERATION_CONFLICT")


def reordered(lab):
    """A cancellation that arrives first waits for its order."""
    placed = lab.store.place(ORDER, (LINE, 2))
    first = lab.store.cancel(ORDER, LINE, 1)
    second = lab.store.cancel(ORDER, LINE, 1)
    lab.outcome("second cancellation", "held", lab.adapter.receive(second))
    lab.outcome("first cancellation", "held", lab.adapter.receive(first))
    lab.stock(10, 0, 10)
    lab.state("WAITING")
    lab.outcome("late order", "applied", lab.adapter.receive(placed))
    lab.outcome("second cancellation afterwards", "applied", lab.adapter.receive(second))
    lab.settle()
    lab.stock(10, 0, 10)
    lab.state("CURRENT")


def missing_backfilled(lab):
    """A lost notification shows as waiting until the feed fills the gap."""
    placed = lab.store.place(ORDER, (LINE, 2))
    lab.adapter.receive(placed)
    lab.store.cancel(ORDER, LINE, 1)
    lab.outcome("event after the gap", "held", lab.adapter.receive(lab.store.cancel(ORDER, LINE, 1)))
    lab.stock(10, 2, 8)
    lab.check("waiting events", 1, len(lab.adapter.status()["waiting"]))
    lab.settle()
    lab.stock(10, 0, 10)
    lab.channel(10)
    lab.state("CURRENT")


def same_order_version(lab):
    """Two events cannot claim one order version."""
    placed = lab.store.place(ORDER, (LINE, 2))
    lab.adapter.receive(placed)
    lab.outcome("second claim", "exception", lab.adapter.receive({**placed, "operation_id": "evt-other"}))
    lab.stock(10, 2, 8)
    lab.raised("VERSION_CONFLICT")


def too_many(lab):
    """An order beyond available stock holds nothing and asks for a person."""
    lab.store.place(ORDER, (LINE, 11))
    lab.settle()
    lab.stock(10, 0, 10)
    lab.channel(10)
    lab.raised("INSUFFICIENT_STOCK")
    lab.store.cancel(ORDER, LINE, 11)
    lab.settle()
    lab.raised("INSUFFICIENT_STOCK", False)
    lab.stock(10, 0, 10)


def ambiguous(lab):
    """An unmapped variant or a repeated line ID is never guessed."""
    lab.store.place(ORDER, (LINE, 2, "variant-unmapped"))
    placed = lab.store.place("O-2", ("L-1", 1), ("L-2", 1))
    placed["body"]["lines"][1]["line_id"] = "L-1"
    lab.outcome("repeated line", "exception", lab.adapter.receive(placed))
    lab.adapter.pull()
    lab.raised("UNMAPPED_VARIANT")
    lab.raised("AMBIGUOUS_LINE")
    lab.stock(10, 0, 10)


def out_of_contract(lab):
    """Unknown versions, other sites and extra fields are refused and not stored."""
    placed = lab.store.place(ORDER, (LINE, 2))
    lab.refused("future version refused", {**placed, "event_version": 2})
    lab.refused("other mapping refused", {**placed, "mapping_version": 2})
    lab.refused("other location refused", {**placed, "location": "loc-2"})
    lab.refused("outbound direction refused", {**placed, "direction": "outbound"})
    private = deepcopy(placed)
    private["body"]["buyer"] = "SYNTHETIC-PRIVATE"
    lab.refused("extra field refused", private)
    lab.check("extra field stored", False, any(
        b"SYNTHETIC-PRIVATE" in path.read_bytes() for path in lab.folder.glob("adapter.db*")))
    lab.stock(10, 0, 10)


def lost_response(lab):
    """The store acted but the reply was lost. Ask, do not send again."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.adapter.ship(*SHIP)
    lab.store.faults = ["lose_response"]
    lab.adapter.deliver()
    lab.stock(9, 1, 8)
    lab.state("UNKNOWN")
    lab.settle()
    lab.shipments(1)
    lab.check("shipment requests", 1, lab.store.sends.count("ship-1"))
    lab.state("CURRENT")


def lost_request(lab):
    """The store never saw it. Send again only after it says so, with the same ID."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.adapter.ship(*SHIP)
    lab.store.faults = ["lose_request"]
    lab.adapter.deliver()
    lab.shipments(0)
    lab.state("UNKNOWN")
    lab.settle()
    lab.shipments(1)
    lab.check("shipment requests", 2, lab.store.sends.count("ship-1"))
    lab.state("CURRENT")


def no_answer(lab):
    """When the lookup is inconclusive too, the outcome stays unknown."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.adapter.ship(*SHIP)
    lab.store.faults = ["lose_response"]
    lab.store.lookup_unknown = True
    lab.settle()
    lab.check("shipment requests", 1, lab.store.sends.count("ship-1"))
    lab.state("UNKNOWN")
    lab.store.lookup_unknown = False
    lab.settle()
    lab.shipments(1)
    lab.state("CURRENT")


def crashed(lab):
    """The process dies either side of the store's commit."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    for number, fault in enumerate(("crash_before", "crash_after"), 1):
        lab.adapter.ship(f"ship-{number}", ORDER, LINE, 1)
        lab.store.faults = [fault]
        try:
            lab.adapter.deliver()
        except Crash:
            pass
        lab.restart()
        lab.state("UNKNOWN")
        lab.settle()
        lab.shipments(number)
    lab.stock(8, 0, 8)
    lab.channel(8)
    lab.state("CURRENT")


def disconnected(lab):
    """Work continues while the store is away, then catches up once."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.store.connected = False
    lab.adapter.ship(*SHIP)
    lab.adapter.deliver()
    lab.adapter.pull()
    lab.stock(9, 1, 8)
    lab.state("DISCONNECTED")
    lab.store.connected = True
    lab.store.cancel(ORDER, LINE, 1)
    lab.settle()
    lab.stock(9, 0, 9)
    lab.channel(9)
    lab.shipments(1)
    lab.state("CURRENT")


def old_quantity(lab):
    """A delayed quantity cannot replace a newer one."""
    lab.store.place(ORDER, (LINE, 2))
    lab.adapter.pull()
    lab.store.faults = ["lose_request"]
    lab.adapter.deliver()
    lab.store.cancel(ORDER, LINE, 2)
    lab.settle()
    lab.channel(10)
    lab.check("channel version matches", lab.adapter.status()["quantity_version"],
              lab.store.channel()["quantity_version"])
    lab.state("CURRENT")


def echoes(lab):
    """The store repeats Monarch's own writes back. They cause no new write."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.adapter.ship(*SHIP)
    lab.settle()
    sent = len(lab.store.sends)
    own = [event for _, event in lab.store.events() if event["body"].get("cause_operation_id")]
    lab.check("echoes seen", 2, len(own))
    for event in own:
        lab.outcome("echo", "echo", lab.adapter.receive(event))
    lab.settle()
    lab.check("requests after echoes", sent, len(lab.store.sends))
    lab.stock(9, 1, 8)
    lab.state("CURRENT")


def listing_changed(lab):
    """A quantity typed at the store is reported, not adopted and not fought over."""
    lab.settle()
    sent = len(lab.store.sends)
    lab.store.edit_quantity(7)
    lab.settle()
    lab.stock(10, 0, 10)
    lab.raised("STOCK_DISAGREEMENT")
    lab.check("requests before review", sent, len(lab.store.sends))
    lab.channel(7)
    lab.adapter.reassert_quantity()
    lab.settle()
    lab.channel(10)
    lab.state("CURRENT")


def fulfilled_by_hand(lab):
    """The store cannot debit custody by marking an order fulfilled."""
    lab.store.place(ORDER, (LINE, 2))
    lab.store.fulfill_by_hand(ORDER, LINE, 1)
    lab.settle()
    lab.stock(10, 2, 8)
    lab.raised("FOREIGN_FULFILLMENT")


def handovers(lab):
    return [envelope(lab.mapping, "outbound", SHIP[0], "fulfillment.record",
                     {"order_id": ORDER, "line_id": LINE, "quantity": 1})]


def offline_restore(lab):
    """Hold the listing after a shipment neither the backup nor the store knows."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.backup()
    lab.store.connected = False
    lab.adapter.ship(*SHIP)
    lab.adapter.deliver()
    lab.store.connected = True
    lab.restore()
    lab.adapter.recover()
    lab.restart()
    lab.store.cancel(ORDER, LINE, 2)
    lab.settle()
    lab.raised("HANDOVER_REQUIRED")
    lab.channel(8)
    lab.adapter.recover(handovers(lab))
    lab.settle()
    lab.raised("MISSING_FULFILLMENT")
    lab.stock(10, 2, 8)
    lab.channel(8)
    lab.outcome("replayed handover", "applied", lab.adapter.ship(*SHIP))
    lab.settle()
    lab.stock(9, 0, 9)
    lab.raised("CANCEL_AFTER_SHIP")


def restored(lab):
    """Restore a backup taken before the shipment, then replay the handover."""
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.backup()
    lab.adapter.ship(*SHIP)
    lab.settle()
    lab.store.cancel(ORDER, LINE, 1)
    lab.settle()
    version = lab.store.channel()["quantity_version"]
    lab.restore()
    lab.adapter.recover(handovers(lab))
    lab.settle()
    lab.raised("MISSING_FULFILLMENT")
    lab.stock(10, 2, 8)
    lab.channel(9)
    lab.check("channel version during review", version, lab.store.channel()["quantity_version"])
    lab.outcome("changed replay", "conflict", lab.adapter.ship("ship-1", ORDER, LINE, 2))
    lab.adapter.acknowledge("OPERATION_CONFLICT", "ship-1")
    lab.outcome("replayed shipment", "applied", lab.adapter.ship(*SHIP))
    lab.settle()
    lab.stock(9, 0, 9)
    lab.channel(9)
    lab.shipments(1)
    lab.check("newer channel version", True, lab.store.channel()["quantity_version"] > version)
    lab.adapter.recover(handovers(lab))
    lab.settle()
    lab.stock(9, 0, 9)
    lab.shipments(1)
    lab.state("CURRENT")


def restored_unnoticed(lab):
    """A restore nobody announced stops publication instead of moving the listing back."""
    lab.settle()
    lab.backup()
    lab.store.edit_quantity(7)
    lab.settle()
    lab.adapter.reassert_quantity()
    lab.settle()
    lab.restore()
    lab.store.place(ORDER, (LINE, 2))
    lab.settle()
    lab.raised("RECOVERY_REQUIRED")
    lab.stock(10, 2, 8)
    lab.channel(10)
    lab.adapter.recover([])
    lab.adapter.reassert_quantity()
    lab.settle()
    lab.stock(10, 2, 8)
    lab.channel(8)
    lab.state("CURRENT")


SCENARIOS = {function.__name__.replace("_", "-"): function for function in (
    partial_then_cancel, cancel_before_ship, cancel_after_ship, duplicated, changed_request, reordered,
    missing_backfilled, same_order_version, too_many, ambiguous, out_of_contract, lost_response,
    lost_request, no_answer, crashed, disconnected, old_quantity, echoes, listing_changed,
    fulfilled_by_hand, restored, restored_unnoticed, offline_restore)}


def run(name, factory, mapping, inspect=None):
    """Return the failed checks for one scenario. Unexpected errors carry no detail."""
    if mapping["opening"] != 10:
        raise ContractError("SCENARIOS_NEED_TEN")
    error = {"check": "scenario completes", "expected": "True", "actual": "error"}
    with tempfile.TemporaryDirectory() as folder:
        failures = []
        try:
            with closing(Lab(folder, factory, mapping)) as lab:
                failures = lab.failures
                SCENARIOS[name](lab)
                if inspect:
                    inspect(lab)
        except Exception:
            failures.append(error)
        return failures
