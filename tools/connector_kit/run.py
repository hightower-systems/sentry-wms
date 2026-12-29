"""Run the connector scenarios and print a report that is safe to share."""
import argparse
import importlib
import json
import sys

from adapter import Adapter, describe
from broken import BROKEN
from contract import load_mapping
from scenarios import SCENARIOS, run


def report(factory, mapping):
    results = [{"scenario": name, "failures": run(name, factory, mapping)} for name in SCENARIOS]
    failed = sum(bool(result["failures"]) for result in results)
    return {"mapping_version": mapping["mapping_version"], "event_version": mapping["event_version"],
            "passed": len(results) - failed, "failed": failed, "results": results}


def render(result):
    lines = ["Connector conformance",
             f"Mapping {result['mapping_version']}, events {result['event_version']}", ""]
    for item in result["results"]:
        lines.append(f"{'FAIL' if item['failures'] else 'PASS'} {item['scenario']}")
        if item["failures"]:
            lines.append(f"     {SCENARIOS[item['scenario']].__doc__}")
        lines += [f"     {failure['check']}: expected {failure['expected']}, got {failure['actual']}"
                  for failure in item["failures"]]
    return "\n".join([*lines, "", f"{result['passed']} passed, {result['failed']} failed"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--adapter", metavar="MODULE:CLASS", help="adapter to check, importable from here")
    choice.add_argument("--broken", choices=BROKEN, help="show the report for a deliberate fault")
    choice.add_argument("--state", choices=SCENARIOS, help="show the operator view a scenario ends with")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--mapping", help="defaults to mapping.json beside this file")
    args = parser.parse_args()
    mapping = load_mapping(args.mapping)
    if args.state:
        run(args.state, Adapter, mapping, lambda lab: print(describe(mapping, lab.adapter.status())))
        return 0
    factory = BROKEN[args.broken] if args.broken else Adapter
    if args.adapter:
        sys.path.append(".")
        module, _, name = args.adapter.partition(":")
        factory = getattr(importlib.import_module(module), name)
    result = report(factory, mapping)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else render(result))
    return bool(result["failed"])


if __name__ == "__main__":
    raise SystemExit(main())
