"""Run the route analysis over request wrappers combined at random, judged by the JavaScript runtime.

    uv run python scripts/combine-wrappers.py --seed 1 --count 3000 --base origin/main

Each program of ``tests/combinations.py`` fails as ``CRASH``, ``FALSE`` or, with ``--base``, ``LOST``. ``--base`` and
``--source`` (the tree under test, by default this checkout) each take a revision of this checkout or a directory
with its sources. The report counts each class and prints each failing program shrunk to the fewest statements that
still fail. It runs in the project's environment, after ``uv run stack-intel setup``.

Exit status: 1 when a program fails, other than as the accepted limit of ``LOST``, 2 when the run itself could not be
made, 0 otherwise.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import combinations as combined  # noqa: E402 - tests/ is put on the path above

from stack_intel import ts_bridge  # noqa: E402 - follows the import above, which needs the path


def sources(value: str, work: Path) -> Path:
    """The ``src`` directory ``value`` names: a directory, or a revision extracted into ``work``."""
    for directory in (Path(value), Path(value) / "src"):
        if (directory / "stack_intel").is_dir():
            return directory.resolve()
    archive = subprocess.run(["git", "archive", value, "src"], cwd=ROOT, capture_output=True, check=False)
    if archive.returncode:
        raise SystemExit(f"{value}: neither a source directory nor a revision: {archive.stderr.decode().strip()}")
    out = Path(tempfile.mkdtemp(dir=work))
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(out, filter="data")
    return out / "src"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--count", type=int, default=3000)
    parser.add_argument("--base", help="revision or source directory that LOST is measured against")
    parser.add_argument("--source", default=str(ROOT), help="revision or source directory under test")
    parser.add_argument("--no-shrink", action="store_true", help="only count")
    args = parser.parse_args()

    toolchain = ts_bridge.find_toolchain(ROOT)
    if not toolchain.available:
        print(ts_bridge.incomplete_toolchain_problem(toolchain).message, file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="stack-intel-combinations-") as directory:
        work = Path(directory)
        source = sources(args.source, work)
        base = sources(args.base, work) if args.base else None
        programs = combined.generate(args.seed, args.count)
        verdicts, together = combined.evaluate(programs, toolchain, source, base, work=work)
        failing = [(p, v) for p, v in zip(programs, verdicts, strict=True) if v.failed]
        stopped = sum(not v.runs for v in verdicts)
        print(f"seed {args.seed}: {len(programs)} programs, {stopped} that the runtime does not finish")
        counts = Counter(kind for _, v in failing for kind in v.failed)
        ways = Counter(way for _, v in failing for way in v.failed.items())
        for kind in combined.CLASSES:
            if kind == combined.LOST and base is None:
                print(f"{kind}: not measured without --base")
                continue
            detail = ", ".join(f"{d}: {n}" for (k, d), n in sorted(ways.items()) if k == kind)
            print(f"{kind}: {counts[kind]}" + (f" ({detail})" if detail else ""))
        as_given = sum(v.read_as_given for v in verdicts)
        print(f"{as_given} programs are read as given, since no base_path is right for them")
        for group in together:
            print(f"fails a scan only together: {group}")

        if failing and not args.no_shrink:
            for failure in combined.shrink(failing, toolchain, source, base, work=work):
                plural = "s" if failure.count != 1 else ""
                print(f"\n== {failure.kind} ({failure.detail}), {failure.count} program{plural}: {failure.program}")
                print(failure.shown)
    refused = any(way != (combined.LOST, combined.ACCEPTED) for _, v in failing for way in v.failed.items())
    return 1 if refused or together else 0


if __name__ == "__main__":
    sys.exit(main())
