# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Rewrite tests/shard_times.json from a CI run's records, so that `--shard` balances by what tests took there.

    uv run --no-project scripts/shard_times.py RUN_ID

It reads the run's artifacts of the default variant with `gh`. Run it when the shards of a variant drift apart: a test
the file lacks still runs, in the shard its id's checksum picks.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

TIMES = Path(__file__).resolve().parent.parent / "tests" / "shard_times.json"
# Shorter tests even out by their number. At 1.0 the longest shard ran 13% past the mean, at 0.1 it runs 4% past.
LONG_SECONDS = 0.1


def main() -> int:
    seconds: dict[str, float] = {}
    with tempfile.TemporaryDirectory() as records:
        command = ["gh", "run", "download", sys.argv[1], "--pattern", "tests-py314-*", "--dir", records]
        subprocess.run(command, check=True)
        for path in Path(records).rglob("*.json"):
            for node, took in json.loads(path.read_text(encoding="utf-8")).get("ran", {}).items():
                seconds[node] = seconds.get(node, 0.0) + took
    long = {node: round(took, 1) for node, took in sorted(seconds.items()) if took >= LONG_SECONDS}
    if not long:
        sys.exit("The run's records hold no test that long; tests/shard_times.json is unchanged.")
    TIMES.write_text(json.dumps(long, indent=0) + "\n", encoding="utf-8")
    print(f"{len(long)} tests of {LONG_SECONDS} s or more.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
