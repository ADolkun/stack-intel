# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Fail a CI gate unless the shards of a variant together ran every test an unsplit run collects.

    uv run --no-project scripts/check_shards.py RECORDS [--without slow]

RECORDS holds what `pytest --record-tests` wrote: from shard 1, the ids an unsplit run collects, and from every shard,
one record for each pytest step. `--without` names an opt-in marker whose tests the variant runs in no step.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SHOWN = 20


def problems(records: list[dict[str, Any]], without: set[str]) -> list[str]:
    collected: dict[str, str | None] = {}
    steps: list[dict[str, Any]] = []
    for record in records:
        if "collected" in record:
            collected |= record["collected"]
        else:
            steps.append(record)
    if not collected:
        return ["No record of what an unsplit run collects: shard 1 of the suite job must upload one."]
    if not steps:
        return ["No record from any shard: each pytest step needs --record-tests."]
    if any(not step["shard"] for step in steps):
        return ["A step's tests were not split: give it --shard."]
    totals = {step["shard"][1] for step in steps}
    if len(totals) != 1:
        return [f"The shards were split {sorted(totals)} ways, not one: give every step the job's SHARD."]
    found: list[str] = []
    if absent := set(range(1, max(totals) + 1)) - {step["shard"][0] for step in steps}:
        found.append(f"No record from shard {sorted(absent)} of {max(totals)}: re-run the suite job.")
    ran = {node for step in steps for node in step["ran"]}
    required = {node for node, marker in collected.items() if marker not in without}
    for nodes, title, fix in (
        (required - ran, "No shard ran", "compare the pytest steps of ci.yml with what they select"),
        (ran - collected.keys(), "Not in an unsplit run", "collect the unsplit list with nothing that narrows it"),
    ):
        if nodes:
            found.append(f"{title} {len(nodes)} tests: {' '.join(sorted(nodes)[:SHOWN])}; {fix}.")
    return found


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("records", type=Path)
    parser.add_argument("--without", action="append", default=[])
    args = parser.parse_args()
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(args.records.rglob("*.json"))]
    # `budget` tests measure wall clock, and no CI job runs them.
    found = problems(records, {"budget", *args.without})
    for line in found:
        print(f"::error::{line}")
    if found:
        return 1
    print(f"{len({node for record in records for node in record.get('ran', ())})} tests ran between the shards.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
