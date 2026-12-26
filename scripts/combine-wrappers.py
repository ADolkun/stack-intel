"""Run the route analysis over request wrappers combined at random, or over a whole matrix, judged by the JavaScript
runtime.

    uv run python scripts/combine-wrappers.py --seed 1 --count 3000 --base origin/main
    uv run python scripts/combine-wrappers.py --matrix held --base origin/main --jobs 3

``--matrix`` runs the full product of ``tests/caller_matrix.py`` or ``tests/held_matrix.py``, which CI samples, and
names every program with a row that is no request, a request left without a row (in the caller matrix, without a
diagnostic either), a failed scan, a program the runtime does not run as meant or, with ``--base``, a right row
``--base`` gives and the tree under test does not; beside each name is what ``--base`` gives. It takes tens of
minutes.

Each program of ``tests/combinations.py`` fails as ``CRASH``, ``FALSE`` or, with ``--base``, ``LOST``. ``--base`` and
``--source`` (the tree under test, by default this checkout) each take a revision of this checkout or a directory
with its sources. The report counts each class and prints each failing program shrunk to the fewest statements that
still fail. It runs in the project's environment, after ``uv run stack-intel setup``.

Exit status: 1 when a program fails, other than as the accepted limit of ``LOST`` (with ``--matrix``, when it names a
program), 2 when the run itself could not be
made, ``--only`` matches no program or ``--base`` fails to scan one (what is lost there is not measured), 0 otherwise.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import caller_matrix  # noqa: E402 - tests/ is put on the path above
import combinations as combined  # noqa: E402 - as above
import held_matrix  # noqa: E402 - as above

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


# What a matrix's judge says of a request that no program may get.
FAILING = {"wrong", "extra", "silent", "missing", "crash", "invalid"}
# Programs shown in full for each way of failing; every one is named.
SHOWN = 2


# Judges the programs of a slice of a matrix against a source tree.
Judge = Callable[[slice, Path], list[tuple[tuple[str, ...], str]]]


def matrix(name: str, only: str, toolchain: ts_bridge.Toolchain, *, work: Path) -> tuple[list[str], Judge]:
    """The names of the matrix's programs that hold ``only``, and their judge: of each, the status of each of its
    requests and what to show of it.
    """
    if name == "caller":
        callers = [cell for cell in caller_matrix.product() if only in str(cell)]

        def judge_callers(part: slice, source: Path) -> list[tuple[tuple[str, ...], str]]:
            outcomes = caller_matrix.judged(callers[part], toolchain, source, work=work)
            return [((one.status,), one.shown) for one in outcomes]

        return [str(cell) for cell in callers], judge_callers
    held = [cell for cell in held_matrix.cells() if only in str(cell)]

    def judge_held(part: slice, source: Path) -> list[tuple[tuple[str, ...], str]]:
        programs = [partial(held_matrix.render, cell) for cell in held[part]]
        outcomes = held_matrix.judged(programs, toolchain, source, work=work)
        return [(one.statuses, one.shown) for one in outcomes]

    return [str(cell) for cell in held], judge_held


def failures(now: tuple[str, ...], before: tuple[str, ...], *, based: bool) -> set[str]:
    """The ways a program fails, of its requests' statuses under test and at the base."""
    ways: set[str] = set()
    for one, old in zip(now, before, strict=True):
        if one in FAILING:
            ways.add(f"{one} (base: {old})" if based else one)
        elif old == "right" and one != "right":
            ways.add(f"lost, right to {one}")
    return ways


def whole_matrix(name: str, names: list[str], judged: Judge, source: Path, base: Path | None, *, jobs: int) -> int:
    if not names:
        print(f"{name} matrix: no program holds that", file=sys.stderr)
        return 2
    parts = [slice(start, start + combined.CHUNK) for start in range(0, len(names), combined.CHUNK)]
    print(f"{name} matrix: {len(names)} programs", flush=True)

    def judge(part: slice) -> list[tuple[str, str, str]]:
        head = judged(part, source)
        prior = judged(part, base) if base else head
        found: list[tuple[str, str, str]] = []
        for cell, (now, shown), (before, _) in zip(names[part], head, prior, strict=True):
            found += [(way, cell, shown) for way in sorted(failures(now, before, based=base is not None))]
            tally.update(now)
            if base:
                priors.update(before)
        return found

    tally: Counter[str] = Counter()
    priors: Counter[str] = Counter()
    failed: list[tuple[str, str, str]] = []
    with ThreadPoolExecutor(jobs) as pool:
        for number, found in enumerate(pool.map(judge, parts), start=1):
            failed += found
            if number % 20 == 0:
                print(f"{number} of {len(parts)} chunks, {len(failed)} failures", file=sys.stderr, flush=True)
    for side, counts in (("requests", tally), ("base", priors)):
        if counts:
            print(f"{side}: " + ", ".join(f"{one}: {count}" for one, count in sorted(counts.items())))
    if base is None:
        print("lost: not measured without --base")
    ways = Counter(way for way, _, _ in failed)
    for way, cell, _ in sorted(failed):
        print(f"{way}: {cell}")
    for way, count in sorted(ways.items()):
        print(f"\n== {way}: {count}")
        for _, cell, shown in [one for one in failed if one[0] == way][:SHOWN]:
            print(f"-- {cell}\n{shown}")
    if priors["crash"]:
        print(f"--base fails to scan {priors['crash']} requests: what is lost there is not measured", file=sys.stderr)
        return 2
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--count", type=int, default=3000)
    parser.add_argument("--base", help="revision or source directory that LOST is measured against")
    parser.add_argument("--source", default=str(ROOT), help="revision or source directory under test")
    parser.add_argument("--no-shrink", action="store_true", help="only count")
    parser.add_argument("--matrix", choices=("caller", "held"), help="run a whole matrix instead of random programs")
    parser.add_argument("--only", default="", help="with --matrix, the programs whose name holds this")
    parser.add_argument("--jobs", type=int, default=1, help="with --matrix, chunks judged at once")
    args = parser.parse_args()
    if not args.matrix and (args.only or args.jobs != 1):
        parser.error("--only and --jobs need --matrix")

    toolchain = ts_bridge.find_toolchain(ROOT)
    if not toolchain.available:
        print(ts_bridge.incomplete_toolchain_problem(toolchain).message, file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="stack-intel-combinations-") as directory:
        work = Path(directory)
        source = sources(args.source, work)
        base = sources(args.base, work) if args.base else None
        if args.matrix:
            names, judged = matrix(args.matrix, args.only, toolchain, work=work)
            return whole_matrix(args.matrix, names, judged, source, base, jobs=args.jobs)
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
