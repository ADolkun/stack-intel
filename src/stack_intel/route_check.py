"""``stack-intel route-check``: a change that leaves a frontend call with no backend route.

The change is the work tree against the commit its branch forked from
(``--base REV``, ``HEAD`` by default), or, with ``--pushed``, what ``HEAD`` holds against the newest
commit a remote already has. A merge has one per merged side: a call broken against any of them
fails, unless a side broke it itself, which its merge base shows. A call is the method and path it requests,
parameters aside, so moving it or renaming a variable changes nothing. It fails
the check when

- it had a route at the base and has none now (``lost``), or
- it is new with the change and has no route, while neither side holds
  something the analysis could not read that would explain it (``new``).

A route that served a call exactly and is gone leaves the call without one, even
where another route might take some of its requests: a sibling with a literal
segment, or a catch-all the base already had.

Everything else is named and does not fail: a method or URL the analysis does
not know, a request it could not read, a route a gap may hide, a route now
mounted only under a condition, a route that another one replaced, a path the
frontend may serve itself, and anything a base that could not be read whole
leaves open. A call that had no route at the base already is silent.
``[[route_check.ignore]]`` accepts a call on purpose, with a reason.

The base is analysed only when the change could matter and a call at the work
tree may have lost its route. Its files are written to a scratch repository;
installed packages are the work tree's, and so is a linked package git ignores; of a submodule it holds the
JSON configs alone. For a project in a subfolder of its git
repository, the copy is of the whole repository where the change touched a JSON file or moved a submodule, and a
call about to be ``new`` is otherwise judged again against such a copy.

Exit codes: 0 nothing proven, or nothing to check; 1 a proven call; 2 the
``--base`` revision cannot be read, the analysis failed, or the app or the frontend
at the work tree was not analyzed (with ``--pushed``, a frontend not analyzed is 0).
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from stack_intel import fact_store, git_history, problems, route_judgement, route_map
from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.cli import Context
    from stack_intel.config import Config
    from stack_intel.result_types import RoutesResult
    from stack_intel.route_map import FrontendScan

PROG = "route-check"
CONFIG_OPTIONAL = True
EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_USAGE = 2
SCHEMA_VERSION = 1
_CONFIGS = (".json", ".jsonc")
_READ_AT_BASE = (*TS_SUFFIXES, *_CONFIGS)
_BATCH = 5000
_INSTALLED = ("node_modules", ".venv", "venv")
_UNREAD_CALLS = frozenset({"unparsed_frontend_callsite", "unresolved_frontend_path"})
_CONDITIONAL = ("conditional", "deferred")
_FILE_ROUTE_DIRS = frozenset({"app", "pages", "routes", "server"})
_HANDLER_NAMES = frozenset({"route", "index", "+server"})
_SCRIPT = re.compile(r"\.[cm]?[jt]sx?$")
# What git exports to a hook names this repository, so a git command meant for another would write into it.
_HOOK_REPOSITORY = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_WORK_TREE",
)

Key = tuple[str, str]  # method, path with its parameters unnamed
Result = Mapping[str, Any]


class Blind(Exception):
    """A side of the app at the work tree was not analyzed, so there is nothing to compare."""


class _NoFrontend(Blind):
    """The frontend side, which a machine without its toolchain cannot analyze."""


@dataclass(frozen=True)
class Call:
    """``cls`` is ``lost``, ``new`` or ``unproven``; ``detail`` says what served it, or why it is not proven."""

    cls: str
    method: str
    path: str
    file: str
    line: int
    function: str | None
    detail: str


@dataclass(frozen=True)
class _Base:
    """The routes and calls of the base, and what its backend could not read."""

    routes: Result
    gaps: frozenset[tuple[object, ...]]
    # A checked out submodule some of which the copy lacks, as the clone does.
    unread: str | None = None


@dataclass(frozen=True)
class _Change:
    """``frontend``: whether the change touched what the frontend is read from. ``added`` are the
    paths it creates, ``touched`` the base's paths it changes, ``submodules`` the ones it moves.
    ``folder`` is where the project is in its git repository, empty at the top; ``around``, whether
    the change touched a config there, outside the folder or one that may name a config outside it.
    """

    frontend: bool
    backend: bool
    added: tuple[str, ...] = ()
    touched: frozenset[str] = frozenset()
    submodules: tuple[str, ...] = ()
    folder: str = ""
    around: bool = False


@dataclass(frozen=True)
class Report:
    base: str
    calls: tuple[Call, ...] = ()
    notes: tuple[str, ...] = ()
    # The calls the base holds and proves it had no route for, whether it reads as the work tree does,
    # and whether it was read at all.
    unrouted: frozenset[Key] = frozenset()
    identical: bool = False
    whole: bool = True
    # The frontend calls held against the base; None where the change needed no analysis.
    compared: int | None = None
    # Calls without a route that this check does not count: accepted, or broken before a merge.
    set_aside: int = 0
    # The other merged sides the calls were held against.
    others: tuple[str, ...] = ()

    @property
    def broken(self) -> tuple[Call, ...]:
        return tuple(call for call in self.calls if call.cls != "unproven")

    def proves_unrouted(self, call: Call) -> bool:
        return self.identical or (call.method, route_judgement.shape(call.path)) in self.unrouted


def add_arguments(parser: argparse.ArgumentParser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--base",
        metavar="REV",
        help="compare the work tree with where this branch forked from REV (default: HEAD)",
    )
    scope.add_argument(
        "--pushed",
        action="store_true",
        help="compare with the newest commit of this branch that a remote already has (for a pre-push hook)",
    )
    parser.add_argument("--json", action="store_true", help="print the result as one JSON document")


def run(args: argparse.Namespace, context: Context) -> int:
    return _run(args, context.repo_root, context.config, context.repo_root, args.config)


def reads_repository(config: Config) -> bool:
    """False where the check is off and answers so."""
    return not (config.backend is None or config.frontend is None or not config.frontend.clients)


def run_pushed(args: argparse.Namespace, repo_root: Path) -> int:
    """``--pushed``: ``HEAD``'s config and code. Raises ``ConfigError`` as a plain run does."""
    from stack_intel import pushed_copy
    from stack_intel.config import load_config

    def at(root: Path, config: Path | None) -> int:
        loaded = load_config(root, config)
        pushed_copy.link_interpreter(repo_root, root, loaded)
        if args.config is not None:
            # The advice names a file to edit, which the copy's is not.
            loaded = replace(loaded, display=str(args.config))
        return _run(args, root, loaded, repo_root, config)

    return pushed_copy.run_on_head(repo_root, args.config, PROG, at)


def _run(args: argparse.Namespace, repo_root: Path, config: Config, source: Path, config_arg: Path | None) -> int:
    """Check ``repo_root``; ``source`` is the repository that knows what its remotes hold, which a copy does not."""
    if not reads_repository(config):
        what = "[backend]" if config.backend is None else "[[frontend.clients]] entry"
        print(f"{PROG}: off: {config.display} has no {what}")
        return EXIT_OK
    if args.base is not None and args.base.startswith("-"):
        print(f"{PROG}: --base {args.base!r} is not a revision", file=sys.stderr)
        return EXIT_USAGE
    if args.pushed:
        bases = _pushed_bases(source)
    else:
        bases = [at] if (at := git_history.resolve_base(repo_root, args.base or "HEAD")) is not None else []
    if not bases:
        if args.base is None:
            why = "no remote branch to compare the push with" if args.pushed else "the repository has no commit yet"
            print(f"{PROG}: not checked: {why}", file=sys.stderr)
            return EXIT_OK
        print(
            printable(f"{PROG}: no common commit of {args.base!r} and HEAD; in CI, check out with fetch-depth: 0"),
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        report = _compare(repo_root, config, bases, config_arg)
    except Blind as exc:
        # A push is not held up for a tool this machine lacks: CI compares with --base and fails there.
        if args.pushed and isinstance(exc, _NoFrontend):
            print(printable(f"{PROG}: not checked: {exc}"), file=sys.stderr)
            return EXIT_OK
        print(printable(f"{PROG}: could not run: {exc}"), file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        document = {
            "schema_version": SCHEMA_VERSION,
            "base": report.base,
            "compared": report.compared,
            "calls": [asdict(call) for call in report.calls],
            "notes": list(report.notes),
        }
        print(json.dumps(document, indent=2))
    else:
        for line in text_lines(report, config.display):
            print(printable(line))
    return EXIT_BROKEN if report.broken else EXIT_OK


def _compare(repo_root: Path, config: Config, bases: Sequence[str], config_arg: Path | None) -> Report:
    reports = [analyze(repo_root, config, base, config_arg) for base in bases]
    if len(reports) == 1:
        return reports[0]
    found = {(c.method, c.path, c.file) for report in reports for c in report.broken}
    broken = {(c.method, c.path, c.file): c for report in reversed(reports) for c in report.broken}
    if broken:
        joined = (git_history.run_git(repo_root, "merge-base", "--octopus", *bases) or "").strip()
        before = analyze(repo_root, config, joined, config_arg) if joined else Report(bases[0], whole=False)
        # A side that lost the route, or added the call without one, broke it before this merge.
        broken = {
            key: call
            for key, call in broken.items()
            if not (before.whole and not before.proves_unrouted(call) and any(r.proves_unrouted(call) for r in reports))
        }
    # What the first side cannot prove, and what another side cannot that no side proves broken.
    unproven = {
        (c.method, c.path, c.file): c
        for at, report in enumerate(reports)
        for c in report.calls
        if c.cls == "unproven" and (c.method, c.path, c.file) not in (found if at else broken)
    }
    calls = sorted([*broken.values(), *unproven.values()], key=lambda call: (call.cls, call.file, call.line, call.path))
    unread = [note for report in reports[1:] for note in report.notes if note.startswith("not checked")]
    counted = [report.compared for report in reports if report.compared is not None]
    return replace(
        reports[0],
        calls=tuple(calls),
        notes=tuple(dict.fromkeys((*reports[0].notes, *unread))),
        compared=max(counted, default=None),
        set_aside=max(report.set_aside for report in reports) + len(found - broken.keys()),
        others=tuple(report.base for report in reports[1:]),
        whole=all(report.whole for report in reports),
    )


def _pushed_bases(repo_root: Path) -> list[str]:
    """The newest commits under ``HEAD`` that a remote branch holds, one per merged side, the nearest first."""
    if not git_history.run_git(repo_root, "for-each-ref", "--count=1", "refs/remotes"):
        return []
    listed = git_history.run_git(repo_root, "rev-list", "--boundary", "HEAD", "--not", "--remotes")
    if listed is None:
        return []
    if not listed:
        head = git_history.head_commit(repo_root)
        return [head] if head is not None else []
    edges = [line[1:] for line in listed.split() if line.startswith("-")]
    if len(edges) > 1:
        # A side that another one contains, such as an old fork point, says nothing the newer one does not.
        edges = (git_history.run_git(repo_root, "merge-base", "--independent", *edges) or "").split() or edges

    def behind(commit: str) -> int:
        return int(git_history.run_git(repo_root, "rev-list", "--count", f"{commit}..HEAD") or 0)

    return sorted(edges, key=behind)


def analyze(
    repo_root: Path, config: Config, base: str, config_arg: Path | None, runtime: AnalysisRuntime | None = None
) -> Report:
    change = _changed(repo_root, config, base)
    if change is None:
        return Report(base, identical=True)
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.config import ConfigFile

    runtime = runtime or AnalysisRuntime(repo_root, ConfigFile.locate(repo_root, config_arg), [])
    head, scan = runtime.route_matches()
    if unresolved := problems.why_no_app(head["diagnostics"]):
        raise Blind(unresolved)
    for row in head["diagnostics"]:
        if row["kind"] == "frontend_unavailable":
            message = problems.strip_fix(row["message"], row.get("fix"))
            raise _NoFrontend(f"the frontend was not analyzed: {message}. Fix: {row.get('fix')}")
    # Without a scan the diagnostics say so, above.
    assert isinstance(scan, route_map.FrontendScan)
    accepted = {(entry.method, route_judgement.shape(entry.path)) for entry in config.route_ignore}
    served = _served(head, config)
    rows = list(head["frontend_only"])
    # A call only a catch-all takes is not in `frontend_only`.
    caught = [row for row in head["frontend_calls"] if served.get(_key(row)) == ()]
    # Only a backend change takes a route away from a call another route still takes.
    mounts = _mounts(head)
    doubtful = [
        row for row in head["frontend_calls"] if change.backend and _doubtful(mounts, served.get(_key(row)), row)
    ]
    found = {_key(row) for row in (*rows, *caught, *doubtful)}
    notes = [
        f"[[route_check.ignore]] {entry.method} {entry.path} accepts no call without a route; remove it"
        for entry in config.route_ignore
        if (entry.method, route_judgement.shape(entry.path)) not in found
    ]
    if unread := _unread(head):
        where = "place" if len(unread) == 1 else "places"
        notes.append(f"not checked: the frontend requests in {len(unread)} {where} that could not be read")
    if clients := config.require_frontend().unread:
        named = ", ".join(f"{u.client} in {u.file}" for u in clients)
        notes.append(f"not checked: the calls of {named}, which [[frontend.unread]] lists")
    unaccepted = [[row for row in group if _key(row) not in accepted] for group in (rows, caught, doubtful)]
    set_aside = len(rows) + len(caught) + len(doubtful) - sum(map(len, unaccepted))
    rows, caught, doubtful = unaccepted
    compared = len(head["frontend_calls"])
    if not rows and not caught and not doubtful:
        return Report(base, notes=tuple(notes), compared=compared, set_aside=set_aside)
    # After a change that touched nothing a call is read from, the calls of the base are the work tree's.
    shared = None if change.frontend or config.require_backend().source == "capture" else scan
    # A config outside the project's folder is read as the base had it only from a copy of the whole repository.
    before = _base_of(runtime, config, base, change, shared, change.folder if change.around else "")
    if isinstance(before, str):
        calls = tuple(_call("unproven", row, f"the base could not be read: {before}") for row in (*rows, *caught))
        if not rows and not caught:
            notes.append(f"not checked: the base could not be read: {before}")
        return Report(base, calls, tuple(notes), whole=False)
    judge = _Judge(repo_root, head, before, base, config, change)
    unrouted = frozenset(_key(row) for row in (*rows, *caught, *doubtful) if judge.was_unrouted(_key(row)))
    calls = [judge.without_route(row, caught=False) for row in rows]
    calls += [judge.without_route(row, caught=True) for row in caught]
    calls += [judge.replaced(row) for row in doubtful]
    found_calls = {call for call in calls if call is not None}
    if shared is not None:
        candidates = (*rows, *caught, *doubtful)
        found_calls = _proven(runtime, config, base, change, shared, judge, candidates, found_calls)
    if change.folder and not change.around and any(call.cls == "new" for call in found_calls):
        found_calls = _confirmed(runtime, config, base, change, head, rows, caught, found_calls)
    ordered = sorted(found_calls, key=lambda call: (call.cls, call.file, call.line, call.path))
    return Report(base, tuple(ordered), tuple(notes), unrouted, compared=compared, set_aside=set_aside)


def _confirmed(
    runtime: AnalysisRuntime,
    config: Config,
    base: str,
    change: _Change,
    head: Result,
    rows: Sequence[Mapping[str, Any]],
    caught: Sequence[Mapping[str, Any]],
    calls: set[Call],
) -> set[Call]:
    """``calls``, those reported as new judged again against the whole repository at ``base``, for a project in a
    subfolder of it whose first copy held its folder alone. The project may read an extended config or a workspace
    package from outside its folder, which that copy lacks, and a call ``base`` had can read as another there. Only
    a ``new`` call is judged again, so this fails nothing that the first reading passed.
    """

    def place(call: Call) -> tuple[str, int, str, str]:
        return call.file, call.line, call.method, call.path

    new = {place(call) for call in calls if call.cls == "new"}
    before = _base_of(runtime, config, base, change, None, change.folder)
    if isinstance(before, str):
        why = f"the base could not be read: {before}"
        return {replace(call, cls="unproven", detail=why) if place(call) in new else call for call in calls}
    judge = _Judge(runtime.repo_root, head, before, base, config, change)
    again = [judge.without_route(row, caught=False) for row in rows]
    again += [judge.without_route(row, caught=True) for row in caught]
    return {call for call in calls if place(call) not in new} | {
        call for call in again if call is not None and place(call) in new
    }


def _proven(
    runtime: AnalysisRuntime,
    config: Config,
    base: str,
    change: _Change,
    scan: FrontendScan,
    judge: _Judge,
    candidates: Sequence[Mapping[str, Any]],
    calls: set[Call],
) -> set[Call]:
    """``calls``, judged with the work tree's reading standing for the base's. A file git does not show is as
    the work tree has it there, such as a client generated from the API, which a change to the routes leaves
    out of date until it is generated again. So where such a file may hold what a call without a route requests,
    the base is read without it: a call that reading has keeps its verdict, the rest is not proven. A call the
    file only passes on is lost.
    """
    if not (unlisted := _unlisted_program(runtime.repo_root, scan, judge.files)):
        return calls
    lost = {(call.file, call.line, call.method, call.path) for call in calls if call.cls == "lost"}
    doubted = []
    for row in candidates:
        place = (row["file"], row["line"], row["method"], row["path"])
        # A call with no route then and now is said nowhere, unless the then is not known.
        key = _key(row)
        silent = key in judge.seen and not judge.served.get(key) and not judge.served_now.get(key)
        if (place in lost or silent) and (file := _may_be_written_in(row, unlisted)):
            doubted.append((place, row, file))
    # A second base read starts the compiler, which a Stop has no time for.
    if not doubted:
        return calls
    without = _base_of(runtime, config, base, change, None)
    if isinstance(without, str):
        read = frozenset()
    else:
        read = frozenset((row["file"], row["line"], _key(row)) for row in without.routes["frontend_calls"])
    unread = {place: (row, file) for place, row, file in doubted if (place[0], place[1], _key(row)) not in read}
    judged = {
        call for call in calls if call.cls != "lost" or (call.file, call.line, call.method, call.path) not in unread
    }
    for row, file in unread.values():
        why = f"what it requests may be written in {file}, which git does not track and may be out of date: generate it again"
        judged.add(_call("unproven", row, why))
    return judged


def _unlisted_program(repo_root: Path, scan: FrontendScan, visible: Sequence[str]) -> list[tuple[str, str]]:
    """The files of the frontend's program that git does not show, with their text."""
    if scan.program_reads is None:
        return []
    root, shown = repo_root.resolve(), set(visible)
    found = []
    for path, _ in scan.program_reads.files:
        real = path.resolve()
        if not real.is_relative_to(root):
            continue
        rel = real.relative_to(root)
        # Next's build output, which every build writes and nothing imports a value from.
        if rel.as_posix() not in shown and ".next" not in rel.parts:
            found.append((rel.as_posix(), route_judgement.text(real)))
    return found


def _may_be_written_in(row: Mapping[str, Any], unlisted: Sequence[tuple[str, str]]) -> str | None:
    """The file of ``unlisted`` that holds the call's method, or a part of its path which the call does not
    write itself. It may hold either for another reason: the base read without it decides.
    """
    parts = route_judgement.shape(row["path"]).split("/")
    held = [
        rf"""[/"'`]{re.escape(part)}(?![\w.-])"""
        for part in parts
        if part and part != "{}" and f"/{part}" not in row["raw_path"]
    ]
    # `post` is as much a method as `POST`.
    held.append(rf"""(?i:["'`]{re.escape(row["method"])}["'`])""")
    pattern = re.compile("|".join(held))
    return next((file for file, text in unlisted if pattern.search(text)), None)


def _overlapping(paths: Iterable[str], roots: Sequence[str]) -> tuple[str, ...]:
    return tuple(
        path
        for path in sorted(paths)
        if any(route_judgement.within(path, root) or route_judgement.within(root, path) for root in roots)
    )


def _frontend_roots(config: Config) -> list[str]:
    assert config.frontend is not None
    modules = [client.module for client in config.frontend.clients if client.module]
    return [posixpath.normpath(path) for path in (config.frontend.root, *modules)]


def _gitlinks(repo_root: Path, base: str, mode: str = "160000") -> set[str]:
    """The submodules, or what else has ``mode``, that the base or the index holds."""
    listings = (("ls-tree", "-r", "-z", base), ("ls-files", "-s", "-z"))
    return {
        entry.partition("\t")[2]
        for argv in listings
        for entry in (git_history.run_git(repo_root, *argv) or "").split("\0")
        if entry.startswith(f"{mode} ")
    }


def _changed(repo_root: Path, config: Config, base: str) -> _Change | None:
    """What the change touches that a route or a call is read from; None for nothing."""
    changes = git_history.changed_files(repo_root, git_history.Scope("base", base))
    # A config file above ``repo_root`` is read too (a tsconfig's ``extends``).
    argv = ("diff", "--name-status", "--no-renames", "--no-relative", "--no-ext-diff", "-z", base)
    everywhere = git_history.run_git(repo_root, *argv)
    if changes is None or everywhere is None:
        return _Change(frontend=True, backend=True)
    backend = config.backend
    assert backend is not None
    capture = backend.capture.file if backend.capture is not None else None
    extras = {posixpath.normpath(p) for p in (backend.lock, backend.python_version_file, capture) if p}
    fields = everywhere.split("\0")[:-1]
    paths = [*(change.path for change in changes), *fields[1::2]]
    folder = (git_history.run_git(repo_root, "rev-parse", "--show-prefix") or "").strip().rstrip("/")
    # The frontend imports no source outside its root, so what is outside matters through JSON configs alone.
    top = repo_root.resolve().parents[len(PurePosixPath(folder).parts) - 1] if folder else repo_root
    # A submodule that moved, wherever it is: the frontend may extend a config of it.
    mounted = {path for path in fields[1::2] if (top / path).is_dir() and not (top / path).is_symlink()}
    around = bool(folder) and (bool(mounted) or any(path.endswith(_CONFIGS) for path in fields[1::2]))
    touched = frozenset(change.old_path or change.path for change in changes)
    added = tuple(c.path for c in changes if c.status in ("A", "R"))
    roots = [posixpath.normpath(backend.source_dir), *_frontend_roots(config)]
    submodules = _overlapping(_gitlinks(repo_root, base) & {*(c.path for c in changes), *touched}, roots)
    moved = "D" in fields[::2] or any(change.status in ("D", "R") for change in changes)
    links = _gitlinks(repo_root, base, "120000") & {*(c.path for c in changes), *touched}
    frontend = moved or bool(links or mounted) or any(path.endswith((*_READ_AT_BASE, ".toml")) for path in paths)
    python = moved or any(path.endswith((*PY_SUFFIXES, ".toml")) or path in extras for path in paths)
    if not (frontend or python or submodules):
        return None
    return _Change(frontend, python or bool(submodules), added, touched, submodules, folder, around)


def _unread(result: Result) -> set[tuple[str | None, int | None]]:
    return {(d.get("file"), d.get("line")) for d in result["diagnostics"] if d["kind"] in _UNREAD_CALLS}


def _route_key(method: str, path: str) -> Key:
    return method, route_judgement.shape(path).rstrip("/")


def _mounts(result: Result) -> dict[Key, set[str]]:
    """Each route the app has, with how it is mounted."""
    mounts: dict[Key, set[str]] = {}
    for route in (*result["backend_routes"], *result["library_routes"]):
        mounts.setdefault(_route_key(route["method"], route["path"]), set()).add(route["mount"])
    return mounts


def _doubtful(
    mounts: Mapping[Key, set[str]], served: Sequence[Mapping[str, Any]] | None, row: Mapping[str, Any]
) -> bool:
    """Whether a route takes the call now in a way that may hide that its own route is gone."""
    if not served:
        return False
    routes = [match["backend"] for match in served]
    if all(match["confidence"] != "exact" for match in served):
        return True
    if any(":path}" in route["path"] for route in routes):
        return True
    if all(mounts.get(_route_key(r["method"], r["path"]), set()) <= set(_CONDITIONAL) for r in routes):
        return True
    call = route_judgement.shape(row["path"]).split("/")
    return any(
        ours != "{}" and theirs == "{}"
        for route in routes
        for ours, theirs in zip(call, route_judgement.shape(route["path"]).split("/"), strict=False)
    )


class _Judge:
    """What the base proves about a call of the work tree."""

    def __init__(
        self,
        repo_root: Path,
        head: Result,
        before: _Base,
        base: str,
        config: Config,
        change: _Change,
    ) -> None:
        self.head, self.change = head, change
        self.served_now, self.served = _served(head, config), _served(before.routes, config)
        self.seen = {_key(row) for row in before.routes["frontend_calls"]}
        self.now_mounted, self.was_mounted = _mounts(head), _mounts(before.routes)
        self.gaps = _gaps(head)
        self.new_gaps = [gap for gap in self.gaps if route_judgement.gap_identity(repo_root, gap) not in before.gaps]
        self.base_gaps = _gaps(before.routes)
        self.base_broken = any(
            d.get("stage") not in route_judgement.FRONTEND_STAGES for d in before.routes["diagnostics"]
        )
        backend = config.backend
        assert backend is not None
        # Read only where an old gap makes them matter: a large merge adds many files.
        self.added_text = cache(lambda: route_judgement.added_text(repo_root, base, change.added, backend))
        self.added_sources = cache(lambda: [route_judgement.text(repo_root / path) for path in change.added])
        modified = change.touched.difference(change.added)
        self.declared = cache(lambda: route_judgement.declared_since(repo_root, base, modified, backend))
        self.mounted_handlers = {(r["file"], r["handler"]) for r in head["backend_routes"]}
        self.broken_backend = [d for d in head["diagnostics"] if d.get("stage") not in route_judgement.FRONTEND_STAGES]
        self.guessed = {_key(row) for row in head["frontend_calls"] if row["confidence"] != "exact"}
        self.base_unread = Counter(file for file, _ in _unread(before.routes))
        now_unread = Counter(file for file, _ in _unread(head))
        # Requests the base could not read, gone from a file the change touched, may have moved anywhere.
        self.read_since = any(f in change.touched and n > now_unread[f] for f, n in self.base_unread.items())
        self.lacking = _overlapping(_gitlinks(repo_root, base), _frontend_roots(config))
        self.unread = before.unread
        self.base_lacks_module = any(
            d["kind"] == "frontend_client_module_missing" for d in before.routes["diagnostics"]
        )
        listed = git_history.run_git(repo_root, "ls-files", "-z", "-co", "--exclude-standard") or ""
        self.files = [path for path in listed.split("\0") if path]

    def was_unrouted(self, key: Key) -> bool:
        """Whether the base holds the call and proves no route of its own served it."""
        # As for a lost call, a gap at no known path says nothing about this one.
        hidden = any(
            route_judgement.covers(gap, *key) and problems.hidden_under(gap) is not None for gap in self.base_gaps
        )
        if key not in self.seen or self.base_broken or hidden:
            return False
        return all(match["confidence"] != "exact" for match in self.served.get(key, ()))

    def _within_reach(self, had: Sequence[Mapping[str, Any]]) -> bool:
        served = (match["backend"] for match in had)
        handlers = ((route["file"], route["handler"], route["method"], route["path"]) for route in served)
        return route_judgement.within_reach(
            handlers, self.mounted_handlers, self.added_text, self.added_sources, self.declared
        )

    def _doubt(self, row: Mapping[str, Any], *, had: bool) -> str | None:
        """Why the analysis cannot say the call has no route now."""
        key = _key(row)
        if row["method"] == "UNKNOWN":
            return "its method is not known"
        if key in self.guessed:
            return "its URL is one of several it may request"
        # A gap the base already had, at no known path, did not stop the base from serving the call.
        covering = [gap for gap in self.gaps if route_judgement.covers(gap, *key)]
        gaps = [gap for gap in covering if not had or gap in self.new_gaps or problems.hidden_under(gap) is not None]
        if had and not gaps and covering and self._within_reach(self.served[key]):
            gaps = covering
        if gaps:
            return f"a route the analysis could not read may serve it: {problems.gap_text(gaps)}"
        if had and all(match["confidence"] != "exact" for match in self.served[key]):
            return "the base only possibly served it"
        # A proxy the frontend already had passes the call on, so for a route the base had only a
        # handler the change adds can take its place.
        if own := _served_by_frontend(self.change.added if had else self.files, row["path"]):
            return f"the frontend may serve it itself: {own}"
        return None

    def _why_not_new(self, row: Mapping[str, Any], *, caught: bool) -> str | None:
        if self.broken_backend:
            return f"the backend analysis is incomplete: {problems.gap_text(self.broken_backend)}"
        if caught:
            return "only a catch-all route takes it"
        if not self.change.frontend:
            return "no frontend file changed, so the two readings of the frontend differ for another reason"
        if row["file"] in self.base_unread:
            return "the base could not read every request in its file, so it may not be new"
        if self.read_since:
            return "the base could not read a request in a file the change touched, so it may not be new"
        if self.lacking:
            return f"the base copy lacks the submodule {self.lacking[0]}, so it may not be new"
        if self.unread:
            return f"the clone lacks some of what the base held in the submodule {self.unread}, so it may not be new"
        if self.base_lacks_module:
            return "the base lacks a configured client module, so it may not be new"
        return None

    def without_route(self, row: Mapping[str, Any], *, caught: bool) -> Call | None:
        key = _key(row)
        had = self.served.get(key)
        if not had and key in self.seen:
            return None
        why = self._doubt(row, had=bool(had))
        if not had:
            why = why or self._why_not_new(row, caught=caught)
        elif why is None and caught and not self._stood(key):
            why = "only a catch-all route this change added takes it now"
        if why is not None:
            return _call("unproven", row, why)
        if not had:
            return _call("new", row, f"no backend route{_other(self.head, key)}")
        now = "; only a catch-all route takes it now" if caught else _other(self.head, key)
        return _call("lost", row, f"was served by {_where(had[0])}{now}{self._moved_to(had[0]['backend'])}")

    def _moved_to(self, route: Mapping[str, Any]) -> str:
        """Where the route's handler is served now, or else the one route the change added beside it."""
        added = [
            r
            for r in self.head["backend_routes"]
            if r["method"] == route["method"] and _route_key(r["method"], r["path"]) not in self.was_mounted
        ]
        same = [r for r in added if (r["file"], r["handler"]) == (route["file"], route["handler"])]
        same = same or [r for r in added if r["file"] == route["file"]]
        return f"; likely now {same[0]['method']} {same[0]['path']}" if len(same) == 1 else ""

    def _stood(self, key: Key) -> bool:
        """Whether the base had every route that takes the call now."""
        return all(
            _route_key(match["backend"]["method"], match["backend"]["path"]) in self.was_mounted
            for match in self.head["matches"]
            if _key(match["frontend"]) == key
        )

    def replaced(self, row: Mapping[str, Any]) -> Call | None:
        """A call some route still takes: whether the one that served it is gone or only conditional."""
        key = _key(row)
        exact = [match for match in self.served.get(key, ()) if match["confidence"] == "exact"]
        if not exact:
            return None
        routes = [_route_key(m["backend"]["method"], m["backend"]["path"]) for m in exact]
        now = self.served_now[key]
        takers = [_route_key(m["backend"]["method"], m["backend"]["path"]) for m in now]
        if all(route not in self.now_mounted for route in routes):
            broader = all(":path}" in m["backend"]["path"] for m in now)
            # A route the change added in its place may take every request the frontend makes.
            if self._stood(key) and (broader or all(match["confidence"] != "exact" for match in now)):
                why = self._doubt(row, had=True)
                if why is not None:
                    return _call("unproven", row, why)
                took = f"{now[0]['backend']['method']} {now[0]['backend']['path']}"
                return _call("lost", row, f"was served by {_where(exact[0])}; {took} takes only some of it now")
            backend = now[0]["backend"]
            return _call(
                "unproven",
                row,
                f"the route that served it, {_where(exact[0])}, is gone; {backend['path']} takes it now",
            )
        static = any("static" in self.was_mounted[route] for route in routes)
        if static and all(self.now_mounted.get(route, set()) <= set(_CONDITIONAL) for route in takers):
            return _call("unproven", row, "only a route mounted under a condition serves it now")
        return None


def _where(match: Mapping[str, Any]) -> str:
    return f"{match['backend']['file']}:{match['backend']['line']}"


def _served_by_frontend(files: Iterable[str], path: str) -> str | None:
    """A file a frontend framework may answer ``path`` with: a file-system route or a public file."""
    call = [segment for segment in route_judgement.shape(path).split("/") if segment]
    if not call:
        return None
    public = f"public/{'/'.join(call)}"
    for file in files:
        if file == public or file.endswith(f"/{public}"):
            return file
        if _SCRIPT.search(file) and any(_takes(route, call) for route in _file_routes(file)):
            return file
    return None


def _file_routes(file: str) -> Iterator[list[str]]:
    parts = _SCRIPT.sub("", file).split("/")
    for at, part in enumerate(parts[:-1]):
        # `src/app` holds any code in many projects; Next serves only the `route` files under `app`.
        if part in _FILE_ROUTE_DIRS and (part != "app" or parts[-1] == "route"):
            route = [s for s in parts[at + 1 :] if not (s.startswith("(") and s.endswith(")"))]
            yield route[:-1] if route and route[-1] in _HANDLER_NAMES else route


def _takes(route: Sequence[str], call: Sequence[str]) -> bool:
    # A route of parameters alone is a page that takes any path.
    if all(segment.startswith("[") for segment in route):
        return False
    for at, segment in enumerate(route):
        if "[..." in segment:
            return at == len(route) - 1 and len(call) >= at + (0 if segment.startswith("[[") else 1)
        if at >= len(call) or not (segment.startswith("[") or segment == call[at]):
            return False
    return len(route) == len(call)


def _call(cls: str, row: Mapping[str, Any], detail: str) -> Call:
    return Call(cls, row["method"], row["path"], row["file"], row["line"], row.get("function"), detail)


def _key(row: Mapping[str, Any]) -> Key:
    return row["method"], route_judgement.shape(row["path"])


def _served(result: Result, config: Config) -> dict[Key, tuple[Mapping[str, Any], ...]]:
    """Each call with a route, and its matches less those of root catch-alls, which take any path."""
    from stack_intel.doc_rules import backend_route_segments, is_root_catch_all

    assert config.frontend is not None
    prefixes = list(config.docs.route_prefixes) if config.docs is not None else []
    prefixes += [p.rstrip("/") for client in config.frontend.clients if (p := client.base_path or "").strip("/")]
    found: dict[Key, list[Mapping[str, Any]]] = {}
    for match in result["matches"]:
        real = found.setdefault(_key(match["frontend"]), [])
        if not is_root_catch_all(backend_route_segments(match["backend"]["path"]), prefixes):
            real.append(match)
    return {key: tuple(matches) for key, matches in found.items()}


def _gaps(result: Result) -> list[Mapping[str, Any]]:
    """What the backend analysis could not read that may hide a route."""
    return [
        row
        for row in (*result["analysis_limitations"], *result["diagnostics"])
        if row.get("stage") not in route_judgement.FRONTEND_STAGES
        and (problems.may_hide_routes(row) or row.get("static_files") is True)
    ]


def _other(head: Result, key: Key) -> str:
    """The methods the app does serve the path with, for a call whose method no route has."""
    methods = sorted(
        {
            r["method"]
            for r in (*head["backend_routes"], *head["library_routes"])
            if route_judgement.shape(r["path"]) == key[1]
        }
        - {key[0]}
    )
    return f"; the path is served for {', '.join(methods)}" if methods else ""


@contextmanager
def outside_the_hook() -> Generator[None]:
    held = {name: os.environ.pop(name) for name in _HOOK_REPOSITORY if name in os.environ}
    try:
        with git_history.no_environment():
            yield
    finally:
        os.environ.update(held)


def _base_of(
    runtime: AnalysisRuntime, config: Config, base: str, change: _Change, scan: FrontendScan | None, prefix: str = ""
) -> _Base | str:
    """The routes and calls of ``base``, or why they could not be read whole. With a ``scan`` the calls are
    taken from it, and only the backend of ``base`` is built. With the ``prefix`` of a project in a subfolder of its
    git repository, the whole repository is copied, with the project at that place in it.
    """
    from stack_intel.doc_impact_facts import write_inside

    backend = config.backend
    assert backend is not None
    if change.submodules:
        return f"the change moves the submodule {change.submodules[0]}, whose files the base copy lacks"
    repo_root = runtime.repo_root
    source = posixpath.normpath(backend.source_dir)
    captured = backend.source == "capture"
    capture = backend.capture.file if backend.capture is not None else None
    extras = {posixpath.normpath(p) for p in (backend.lock, backend.python_version_file, capture) if p}

    def reads(path: str) -> bool:
        return (
            captured
            or (scan is None and path.endswith(_READ_AT_BASE))
            or path in extras
            or (path.endswith(PY_SUFFIXES) and (source == "." or path.startswith(f"{source}/")))
        )

    listed = git_history.tree_files(repo_root, base, needed=reads)
    if listed is None:
        return "git could not list its files"
    wanted = [path for path in listed if reads(path)]
    contents = git_history.blob_contents(repo_root, base, wanted)
    if len(contents) != len(wanted):
        return f"this clone lacks {len(wanted) - len(contents)} of its files"
    repo_top = repo_root.resolve().parents[len(PurePosixPath(prefix).parts) - 1] if prefix else repo_root
    # Read here, as the files are: a hook's base is in objects that only its own git settings reach.
    interpreter = backend.capture.python if captured and backend.capture is not None else None
    links = _tracked_links(repo_top, base, _environment(prefix, interpreter))
    if isinstance(links, str):
        return links
    submodules = git_history.tree_entries(repo_top, base, "160000")
    if submodules is None:
        return "git could not list its submodules"
    with tempfile.TemporaryDirectory(prefix="stack-intel-base-") as scratch, outside_the_hook():
        top = Path(scratch).resolve()
        root = top / prefix
        root.mkdir(parents=True, exist_ok=True)
        written = [path for path, data in contents.items() if write_inside(root, path, data) is not None]
        # Before any package is linked, as a link into a submodule leads to what is written here.
        mounted, unread = _write_submodule_configs(repo_top, submodules, top, links) if scan is None else ([], None)
        if prefix:
            frontend = config.frontend
            assert frontend is not None
            folders = ["", frontend.root, *(posixpath.dirname(path) for path in written)]
            directories = [posixpath.normpath(f"{prefix}/{folder}") for folder in folders]
            if lacking := _write_around(repo_top, base, prefix, top, directories):
                return lacking
        # After every file, so that none is written through a link.
        _write_links(links, top)
        if mounted:
            link_packages(repo_top, top, mounted, base=True)
        if scan is None:
            # A kept scan of the whole repository's copy may be another work tree's, with other packages installed.
            store = fact_store.NO_STORE if prefix else fact_store.shared(repo_root)
            made = _whole_copy(runtime, config, root, written, store)
            if isinstance(made, str):
                return made
            result = made
        else:
            model = runtime.build_backend_at(backend, root, set(written))
            result = route_map.build_routes(model, scan)
        gaps = frozenset(route_judgement.gap_identity(root, gap) for gap in _gaps(result))
    if any(d["kind"] == "frontend_unavailable" for d in result["diagnostics"]):
        return "its frontend could not be analyzed"
    if not result["frontend_calls"] or not result["backend_routes"]:
        return "it holds no frontend call or no backend route where the config looks"
    return _Base(result, gaps, unread)


def _write_around(repo_top: Path, base: str, prefix: str, top: Path, directories: Sequence[str]) -> str | None:
    """Write what ``base`` held outside the folder ``prefix`` to the copy ``top``, and link the packages installed
    there and in ``directories``; a link to a package of the repository leads into the copy. Why that could not be
    read, else None.
    """
    from stack_intel.doc_impact_facts import write_inside

    listed = git_history.tree_files(repo_top, base, needed=lambda path: path.endswith(_READ_AT_BASE))
    if listed is None:
        return "git could not list the files around the project"
    wanted = [path for path in listed if path.endswith(_READ_AT_BASE) and not path.startswith(f"{prefix}/")]
    contents: dict[str, bytes] = {}
    # git's time limit is for each call, and there may be very many files.
    for start in range(0, len(wanted), _BATCH):
        contents |= git_history.blob_contents(repo_top, base, wanted[start : start + _BATCH])
    if len(contents) != len(wanted):
        return f"{len(wanted) - len(contents)} of the files around the project could not be read"
    for path, data in contents.items():
        write_inside(top, path, data)
    link_packages(repo_top, top, list(dict.fromkeys([*map(posixpath.dirname, wanted), *directories])), base=True)
    return _link_ignored(repo_top, prefix, top)


def _write_submodule_configs(
    repo_top: Path, submodules: Mapping[str, str], top: Path, links: dict[str, bytes]
) -> tuple[list[str], str | None]:
    """Write to the copy ``top`` the configs that ``submodules``, each path with its commit, held, with those of the
    submodules in them: the frontend may extend one, by its path or through a package linked there. Their tracked
    links are added to ``links``. The folders written to, and a checked out submodule some of which the clone lacks;
    one that is not checked out stays absent, as in the work tree.
    """
    from stack_intel.doc_impact_facts import write_inside

    folders: list[str] = []
    unread = None
    pending = dict(submodules)
    while pending:
        folder, commit = pending.popitem()
        inside = repo_top / folder
        if not (inside / ".git").exists():
            continue
        listed = git_history.tree_files(inside, commit, needed=lambda _: False)
        nested = git_history.tree_entries(inside, commit, "160000")
        tracked = _tracked_links(inside, commit, None)
        if listed is None or nested is None or isinstance(tracked, str):
            unread = folder
            continue
        configs = [path for path in listed if path.endswith(_CONFIGS)]
        contents = git_history.blob_contents(inside, commit, configs)
        if len(contents) != len(configs):
            unread = folder
        for path, data in contents.items():
            write_inside(top, f"{folder}/{path}", data)
        links |= {f"{folder}/{path}": data for path, data in tracked.items()}
        pending |= {f"{folder}/{path}": held for path, held in nested.items()}
        folders += [folder, *(posixpath.dirname(f"{folder}/{path}") for path in contents)]
    return folders, unread


def _environment(prefix: str, interpreter: str | None) -> str | None:
    """The folder of the capture ``interpreter``'s environment, from the top of the git repository."""
    if interpreter is None:
        return None
    return posixpath.normpath(posixpath.join(prefix, posixpath.dirname(posixpath.dirname(interpreter))))


def _tracked_links(repo_top: Path, base: str, environment: str | None) -> dict[str, bytes] | str:
    """The symbolic links ``base`` tracked, each with its target, or why they could not be listed. A link to
    what is installed is left out, as the work tree's is linked in its place; so is one that cannot be read.
    """
    listed = git_history.tree_entries(repo_top, base, "120000")
    if listed is None:
        return "git could not list its symbolic links"
    links = [path for path in listed if path != environment and not set(path.split("/")) & set(_INSTALLED)]
    return git_history.blob_contents(repo_top, base, links)


def _is_itself(path: Path) -> bool:
    """Whether no symbolic link is on the way to the resolved ``path``."""
    return Path(os.path.realpath(path)) == path


def _write_links(links: Mapping[str, bytes], top: Path) -> None:
    """Write to the copy ``top`` each of ``links`` that leads to a place inside it, such as a config the
    frontend reads.
    """
    for path, data in links.items():
        target = data.decode("utf-8", "surrogateescape")
        led = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
        link = top / path
        if posixpath.isabs(target) or led == ".." or led.startswith("../") or not _is_itself(link.parent):
            continue
        with suppress(OSError):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target, target_is_directory=(link.parent / target).is_dir())


def _link_ignored(repo_top: Path, prefix: str, top: Path) -> str | None:
    """Link what git ignores outside ``prefix``, such as a config a workspace package builds. Why it could not
    be listed, else None.
    """
    listing = ("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    listed = git_history.run_git(repo_top, *listing)
    if listed is None:
        return "git could not list the ignored files around the project"
    for entry in listed.split("\0"):
        path = entry.rstrip("/")
        if not path or path.startswith(f"{prefix}/") or "node_modules" in path.split("/"):
            continue
        link = top / path
        # git lists a folder of ignored files and then what is in it, which the folder's link already holds.
        if not link.parent.resolve().is_relative_to(top):
            continue
        with suppress(OSError):
            link.parent.mkdir(parents=True, exist_ok=True)
        if link.parent.is_dir() and not link.exists():
            link.symlink_to(repo_top / path, target_is_directory=entry.endswith("/"))
    return None


def _whole_copy(
    runtime: AnalysisRuntime, config: Config, root: Path, written: Sequence[str], store: fact_store.FactStore
) -> RoutesResult | str:
    """The routes of the base copy at ``root``, both sides read there."""
    repo_root, backend, frontend = runtime.repo_root, config.backend, config.frontend
    assert backend is not None
    assert frontend is not None
    stdin = "".join(f"{path}\0" for path in written).encode("utf-8", "surrogateescape")
    if (
        git_history.run_git(root, "init", "-q") is None
        or git_history.git_bytes(root, "update-index", "--add", "--info-only", "-z", "--stdin", stdin=stdin)[0] != 0
    ):
        return "git could not set up a scratch copy"
    (root / ".git" / "info").mkdir(exist_ok=True)
    (root / ".git" / "info" / "exclude").write_text("".join(f"{name}\n" for name in _INSTALLED), encoding="utf-8")
    link_packages(repo_root, root, [frontend.root, *(posixpath.dirname(p) for p in written)], base=True)
    captured = backend.source == "capture"
    if captured and backend.capture is not None:
        link_interpreter(repo_root, root, backend.capture.python)
    toolchain = runtime.toolchain()
    with ThreadPoolExecutor(max_workers=1) as pool:
        scan = pool.submit(route_map.scan_frontend, root, frontend, toolchain, store=store)
        model = (
            route_map.build_backend_model(root, backend)
            if captured
            else runtime.build_backend_at(backend, root, route_map.list_repo_files(root).files)
        )
        return route_map.build_routes(model, scan.result())


def link_interpreter(repo_root: Path, root: Path, python: str) -> Path | None:
    """The link made to the virtual environment the capture interpreter lives in, when it is inside the
    repository.
    """
    environment = posixpath.dirname(posixpath.dirname(python))
    installed, link = repo_root / environment, root / environment
    if (
        environment
        and git_history.safe_path(environment)
        and installed.is_dir()
        and not link.exists()
        and _stays_inside(root, link.parent)
    ):
        # A tracked link above may lead to a folder the copy lacks, which `mkdir` does not make through it.
        Path(os.path.realpath(link.parent)).mkdir(parents=True, exist_ok=True)
        link.symlink_to(installed, target_is_directory=True)
        return link
    return None


def _stays_inside(root: Path, folder: Path) -> bool:
    """Whether no link leads ``folder`` out of the copy at ``root``, so that nothing made in it lands elsewhere."""
    return Path(os.path.realpath(folder)).is_relative_to(os.path.realpath(root))


def link_packages(repo_root: Path, root: Path, directories: Sequence[str], *, base: bool = False) -> None:
    """The work tree's installed packages, for imports the scratch copy resolves through them. ``base``: the copy
    is of a base revision, where a package git ignores is the work tree's, the copy having no other.
    """
    for directory in {"", *directories}:
        installed = repo_root / directory / "node_modules"
        link = root / directory / "node_modules"
        if installed.is_dir() and link.parent.is_dir() and not link.exists() and _stays_inside(root, link.parent):
            _link_each(repo_root.resolve(), root, installed, link, base=base)


def _link_each(repo_root: Path, root: Path, installed: Path, link: Path, *, base: bool) -> None:
    """One link per package, so that a workspace package is the base's copy and not the work tree's."""
    link.mkdir()
    for entry in installed.iterdir():
        if entry.name.startswith("@") and entry.is_dir() and not entry.is_symlink():
            _link_each(repo_root, root, entry, link / entry.name, base=base)
            continue
        target = entry
        if entry.is_symlink():
            real = entry.resolve()
            if real.is_relative_to(repo_root) and "node_modules" not in real.relative_to(repo_root).parts:
                held = real.relative_to(repo_root)
                if not (base and not (root / held).exists() and _only_ignored(repo_root, held)):
                    target = root / held
        (link / entry.name).symlink_to(target, target_is_directory=entry.is_dir())


def _only_ignored(repo_root: Path, folder: Path) -> bool:
    """Whether git tracks nothing at ``folder`` and would add nothing there, as of a build output. Of a folder in a
    submodule, or in another repository of its own, this repository cannot say.
    """
    if any((repo_root / holding / ".git").exists() for holding in (folder, *folder.parents[:-1])):
        return False
    listing = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return git_history.run_git(repo_root, *listing, "--", f":(literal){folder.as_posix()}") == ""


def text_lines(report: Report, config: str) -> list[str]:
    out: list[str] = []
    broken = report.broken
    unproven = [call for call in report.calls if call.cls == "unproven"]
    if broken:
        count = f"{len(broken)} frontend call{'s' if len(broken) != 1 else ''}"
        out.append(f"{PROG}: {count} left with no backend route (compared with {report.base[:12]})")
        out += [f"  {_line(call)}" for call in broken]
        out.append(f"To accept one on purpose, add [[route_check.ignore]] with method, path and reason to {config}.")
    if unproven:
        out.append(f"{PROG}: not proven, so not failed:")
        out += [f"  {_line(call)}" for call in unproven]
    if not report.calls and report.whole:
        base = " and ".join(commit[:12] for commit in (report.base, *report.others))
        if report.compared is None:
            out.append(f"{PROG}: no call lost: nothing a route or a call is read from differs from {base}")
        else:
            calls = f"{report.compared} frontend call{'s' if report.compared != 1 else ''}"
            said = f"{PROG}: {calls} compared with {base}, "
            if report.set_aside:
                many = "s" if report.set_aside != 1 else ""
                said += f"none newly lost ({report.set_aside} call{many} without a route not counted: "
                said += "accepted by [[route_check.ignore]], or broken before the merge)"
            else:
                said += "none lost"
            out.append(said)
    out += [f"{PROG}: {note}" for note in report.notes]
    return out


def _line(call: Call) -> str:
    name = f" ({call.function})" if call.function else ""
    cls = f"{call.cls:<5}" if call.cls != "unproven" else ""
    return f"{cls}{call.method} {call.path}  {call.file}:{call.line}{name}  {call.detail}"
