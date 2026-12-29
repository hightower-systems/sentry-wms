"""Version 1 envelope, scope and fingerprint shared by the fake store and an adapter."""
import hashlib
import json
from pathlib import Path
import re

VERSION = 1
SCOPE = ("connector", "store", "location")
ENVELOPE = {"event_version", "mapping_version", *SCOPE, "direction", "operation_id", "kind", "body"}
MAPPING = {"mapping_version", "event_version", *SCOPE, "warehouse", "variant", "sku", "unit", "opening"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")


class ContractError(ValueError):
    """A refused request. The message is a fixed code and never repeats the input."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class NotSent(Exception):
    """The request certainly never reached the store."""


class OutcomeUnknown(Exception):
    """The request may or may not have taken effect."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def _count(value):
    return type(value) is int and value >= 0


def _positive(value):
    return _count(value) and value > 0


def _cause(value):
    return value is None or _identifier(value)


def _mark(value):
    return value is None or isinstance(value, str) and FINGERPRINT.fullmatch(value) is not None


def _matches(value, fields):
    return isinstance(value, dict) and set(value) == set(fields) and all(
        check(value[name]) for name, check in fields.items())


def _lines(**fields):
    return lambda value: isinstance(value, list) and bool(value) and all(
        _matches(line, fields) for line in value)


CAUSE = {"cause_operation_id": _cause, "cause_fingerprint": _mark}
FULFILLMENT = {"order_id": _identifier, "line_id": _identifier, "quantity": _positive}
QUANTITY = {"variant": _identifier, "quantity": _count, "quantity_version": _count}
KINDS = {
    "inbound": {
        "order.placed": {
            "order_id": _identifier, "order_version": lambda value: type(value) is int and value == 1,
            "lines": _lines(line_id=_identifier, variant=_identifier, quantity=_positive)},
        "order.cancelled": {
            "order_id": _identifier, "order_version": lambda value: _count(value) and value > 1,
            "lines": _lines(line_id=_identifier, cancelled=_positive)},
        "fulfillment.changed": {**FULFILLMENT, **CAUSE},
        "quantity.changed": {**QUANTITY, **CAUSE},
    },
    "outbound": {"fulfillment.record": FULFILLMENT, "quantity.set": QUANTITY},
}


def load_mapping(path=None):
    path = Path(path) if path else Path(__file__).with_name("mapping.json")
    mapping = json.loads(path.read_text())
    if not isinstance(mapping, dict) or set(mapping) != MAPPING:
        raise ContractError("MAPPING_FIELDS")
    if any(type(mapping[name]) is not int or mapping[name] != VERSION
           for name in ("mapping_version", "event_version")):
        raise ContractError("MAPPING_VERSION")
    names = MAPPING - {"mapping_version", "event_version", "opening"}
    if not all(_identifier(mapping[name]) for name in names) or not _count(mapping["opening"]):
        raise ContractError("MAPPING_VALUE")
    return mapping


def envelope(mapping, direction, operation_id, kind, body):
    return {"event_version": mapping["event_version"], "mapping_version": mapping["mapping_version"],
            **{name: mapping[name] for name in SCOPE},
            "direction": direction, "operation_id": operation_id, "kind": kind, "body": body}


def validate(request, mapping, direction):
    """Refuse anything outside the exact field list, so personal data cannot ride along."""
    if not isinstance(request, dict) or set(request) != ENVELOPE:
        raise ContractError("ENVELOPE_FIELDS")
    for name in ("event_version", "mapping_version"):
        if type(request[name]) is not int or request[name] != mapping[name]:
            raise ContractError("UNSUPPORTED_VERSION")
    if any(request[name] != mapping[name] for name in SCOPE) or request["direction"] != direction:
        raise ContractError("OUT_OF_SCOPE")
    if not _identifier(request["operation_id"]):
        raise ContractError("OPERATION_ID")
    fields = KINDS[direction].get(request["kind"]) if isinstance(request["kind"], str) else None
    if fields is None:
        raise ContractError("UNSUPPORTED_KIND")
    body = request["body"]
    if not _matches(body, fields):
        raise ContractError("BODY_FIELDS")
    if "cause_operation_id" in fields and (
            (body["cause_operation_id"] is None) != (body["cause_fingerprint"] is None)):
        raise ContractError("BODY_FIELDS")
