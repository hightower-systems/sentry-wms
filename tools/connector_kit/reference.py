"""Independent v1 acceptance check for a synthetic store's observed balances."""

import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
MAPPING = dict(mapping_version=1, event_version=1, connector="fake", store="juniper",
               location="loc-1", warehouse="JS", variant="variant-1",
               sku="JS-MUG", unit="each", opening=10)


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)


def require_record(actual, expected, label):
    if not isinstance(actual, dict) or actual.keys() != expected.keys():
        raise ValueError(f"{label}: wrong fields")
    for key, value in expected.items():
        if type(actual[key]) is not type(value) or actual[key] != value:
            raise ValueError(f"{label}: check {key}")


def resolve(rows):
    # This fixture permits exactly one binding. Never pick the first match.
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("mapping: expected one binding")
    require_record(rows[0], MAPPING, "mapping")
    return rows[0]


def check(mapping, observations):
    opening = resolve([mapping])["opening"]
    # Each checkpoint follows successful read-back at both ends.
    steps = [("accepted", 0, 0), ("redelivered", 0, 0),
             ("part_shipped", 1, 0), ("remainder_cancelled", 1, 1),
             ("replayed", 1, 1)]
    if not isinstance(observations, list) or len(observations) != len(steps):
        raise ValueError("expected five observations")
    for record, (step, shipped, cancelled) in zip(observations, steps):
        custody = opening - shipped
        outstanding = 2 - shipped - cancelled
        require_record(record, dict(step=step, order_id="O-1", line_id="L-1",
                                    ordered=2, shipped=shipped, cancelled=cancelled,
                                    custody=custody, outstanding=outstanding,
                                    available=custody - outstanding,
                                    listed=custody - outstanding), step)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError("usage: reference.py observations.json")
        check(read(HERE / "mapping.json"), read(sys.argv[1]))
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
    print("Five checkpoints match. Nine units remain available and listed.")
