"""Adapters with one deliberate fault each, to prove the scenarios can fail."""
import json

from adapter import Adapter
from contract import OutcomeUnknown


class BlindRetry(Adapter):
    """Sends an unknown shipment again under a new operation ID."""

    def _inquire(self, row):
        request = json.loads(row["request"])
        if row["kind"] != "fulfillment.record":
            return super()._inquire(row)
        request["operation_id"] += "-retry"
        try:
            reply = self.store.send(request)
        except OutcomeUnknown:
            return False
        self._settle(row, {**reply, "fingerprint": row["fingerprint"]})
        return False


class EchoLoop(Adapter):
    """Treats its own quantity echo as a store change and publishes again."""

    def _apply_quantity(self, event):
        self.db.execute("UPDATE stock SET published = NULL")
        return {"outcome": "applied", "code": None}


class IgnoreGaps(Adapter):
    """Applies whichever order version arrives."""

    def _gap(self, version, current):
        return False


class TrustBackup(Adapter):
    """Skips the shipments that a restored database has lost."""

    def _match_fulfillment(self, operation_id, mark, order_id):
        return {"outcome": "echo", "code": None}


BROKEN = {"blind-retry": BlindRetry, "echo-loop": EchoLoop,
          "ignore-gaps": IgnoreGaps, "trust-backup": TrustBackup}
