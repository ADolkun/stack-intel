"""Run every fault the reports on real repositories named, on a release or on this checkout.

    uv run --locked python scripts/accept.py                    # this checkout
    uv run --locked python scripts/accept.py --release 0.3.0rc12
    uv run --locked python scripts/accept.py --list             # the faults, without running

Each case builds a made-up repository of the shape the fault was seen in and runs stack-intel on it as a user or a client
does. Exit status: 1 when a case is wrong, 2 when one could not be run, else 0.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from accept_case import CASES, OLDER, Case, Env
from accept_lib import Broken, Side, git, run

CHECKOUT = Path(__file__).resolve().parent.parent
CACHE = Path.home() / ".cache" / "stack-intel-accept"
# Importing a module registers its cases.
MODULES = ("accept_routes", "accept_docs", "accept_noise", "accept_hooks", "accept_mono", "accept_init", "accept_large")
WORKERS = 4


@dataclass
class Result:
    case: Case
    state: str
    seconds: float
    said: str


def released(version: str, work: Path, folder: str = "") -> Side:
    work = work / (folder or version)
    venv = work / "venv"
    for argv in (
        ["uv", "venv", "--quiet", "--python", "3.14", str(venv)],
        [
            "uv",
            "pip",
            "install",
            "--quiet",
            "--compile-bytecode",
            "--python",
            str(venv / "bin" / "python"),
            f"stack-intel[locked]=={version}",
        ],
    ):
        work.mkdir(parents=True, exist_ok=True)
        done = run(argv, work)
        if done.code:
            raise Broken(f"installing {version}: {done.err[-600:]}")
    return prepared(version, venv, work)


def checkout(path: Path, work: Path) -> Side:
    venv = work / "head" / "venv"
    env = {"UV_PROJECT_ENVIRONMENT": str(venv)}
    done = run(
        ["uv", "sync", "--quiet", "--locked", "--no-default-groups", "--compile-bytecode"], path, environment(env)
    )
    if done.code:
        raise Broken(f"installing {path}: {done.err[-600:]}")
    return prepared(described(path), venv, work / "head")


def described(path: Path) -> str:
    commit = git(path, "rev-parse", "--short", "HEAD").strip()
    tree = "dirty" if git(path, "status", "--porcelain").strip() else "clean"
    return f"{'this checkout' if path == CHECKOUT else path} at {commit}, {tree} tree"


def environment(extra: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"} | extra


def prepared(name: str, venv: Path, work: Path) -> Side:
    work.mkdir(parents=True, exist_ok=True)
    side = Side(name, venv, work)
    side.prepare()
    return side


def judged(case: Case, env: Env) -> Result:
    started = time.monotonic()
    try:
        said = case.check(env)
    except Broken as failure:
        return Result(case, "ERROR", time.monotonic() - started, str(failure))
    except Exception:  # noqa: BLE001 -- one broken case must not hide the rest of the table
        return Result(case, "ERROR", time.monotonic() - started, traceback.format_exc(limit=-3))
    seconds = env.took.get(case.id, time.monotonic() - started)
    return Result(case, "right" if said is None else "WRONG", seconds, said or "")


def table(results: list[Result], name: str) -> int:
    print(f"\nacceptance of {name}\n{'case':5}{'result':7}{'s':>6}  fault; what it did")
    for r in results:
        note = f" -- {' '.join(r.said.split())[:200]}" if r.said else ""
        issue = f" [{r.case.issue}]" if r.state == "WRONG" and r.case.issue else ""
        print(f"{r.case.id:5}{r.state:7}{r.seconds:6.1f}  {r.case.wrong}{issue}{note}")
    states = [r.state for r in results]
    print(f"{states.count('right')} right, {states.count('WRONG')} wrong, {states.count('ERROR')} not run")
    return 2 if "ERROR" in states else 1 if "WRONG" in states else 0


def chosen(only: list[str]) -> list[Case]:
    for module in MODULES:
        importlib.import_module(module)
    if unknown := sorted(set(only) - {c.id for c in CASES}):
        raise ValueError(f"no case {', '.join(unknown)}")
    return sorted(
        (c for c in CASES if not only or c.id in only),
        key=lambda c: (MODULES.index(c.check.__module__), c.id.rpartition(".")[2] if "." in c.id else "", c.id),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--release", help="a version on PyPI")
    which.add_argument("--head", type=Path, default=CHECKOUT, help="a checkout (default: this one)")
    parser.add_argument("--list", action="store_true", help="print the faults and what right looks like")
    parser.add_argument("--only", nargs="+", default=[], metavar="ID", help="these cases only")
    args = parser.parse_args(argv)
    try:
        cases = chosen(args.only)
    except ValueError as failure:
        parser.error(str(failure))
    if args.list:
        for c in cases:
            print(f"{c.id}\t{c.wrong}\tright: {c.right}\t{c.issue or '-'}")
        return 0
    CACHE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE, ignore_cleanup_errors=True) as made:
        work = Path(made)
        try:
            side = released(args.release, work) if args.release else checkout(args.head.resolve(), work)
        except Broken as failure:
            print(f"accept: {failure}", file=sys.stderr)
            return 2
        env = Env(side, lambda: released(OLDER, work, "older"))
        with ThreadPoolExecutor(WORKERS) as pool:
            results = list(pool.map(partial(judged, env=env), [c for c in cases if not c.alone]))
        results += [judged(c, env) for c in cases if c.alone]
        results.sort(key=lambda r: cases.index(r.case))
        return table(results, side.name)


if __name__ == "__main__":
    sys.exit(main())
