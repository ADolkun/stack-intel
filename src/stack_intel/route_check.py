"""``stack-intel route-check``: a change that leaves a frontend call with no backend route.

The change is the work tree against the commit its branch forked from
(``--base REV``, ``HEAD`` by default), or, with ``--pushed``, against the newest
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
installed packages are the work tree's, and submodules are not in it.

Exit codes: 0 nothing proven, or nothing to check; 1 a proven call; 2 the
``--base`` revision cannot be read, the analysis failed, or the app or the frontend
at the work tree was not analyzed (with ``--pushed``, a frontend not analyzed is 0).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import posixpath
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from stack_intel import git_history, problems, route_map
from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES, is_test_path
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.cli import Context
    from stack_intel.config import BackendConfig, Config

PROG = "route-check"
CONFIG_OPTIONAL = True
EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_USAGE = 2
SCHEMA_VERSION = 1
_READ_AT_BASE = (*TS_SUFFIXES, ".json")
_HOLE = re.compile(r"\{[^{}]*\}")
_FRONTEND_STAGES = frozenset({"frontend routes", "route strings"})
_STATIC_METHODS = frozenset({"GET", "HEAD"})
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


class _Blind(Exception):
    """A side of the app at the work tree was not analyzed, so there is nothing to compare."""


class _NoFrontend(_Blind):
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


@dataclass(frozen=True)
class _Change:
    """``frontend``: whether the change touched what the frontend is read from. ``added`` are the
    paths it creates, ``touched`` the base's paths it changes, ``submodules`` the ones it moves.
    """

    frontend: bool
    backend: bool
    added: tuple[str, ...] = ()
    touched: frozenset[str] = frozenset()
    submodules: tuple[str, ...] = ()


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

    @property
    def broken(self) -> tuple[Call, ...]:
        return tuple(call for call in self.calls if call.cls != "unproven")

    def proves_unrouted(self, call: Call) -> bool:
        return self.identical or (call.method, _shape(call.path)) in self.unrouted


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
    repo_root, config = context.repo_root, context.config
    if config.backend is None or config.frontend is None or not config.frontend.clients:
        what = "[backend]" if config.backend is None else "[[frontend.clients]] entry"
        print(f"{PROG}: off: {config.display} has no {what}")
        return EXIT_OK
    if args.base is not None and args.base.startswith("-"):
        print(f"{PROG}: --base {args.base!r} is not a revision", file=sys.stderr)
        return EXIT_USAGE
    if args.pushed:
        bases = _pushed_bases(repo_root)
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
        report = _compare(repo_root, config, bases, args.config)
    except _Blind as exc:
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
    unproven = [c for c in reports[0].calls if c.cls == "unproven" and (c.method, c.path, c.file) not in broken]
    calls = sorted([*broken.values(), *unproven], key=lambda call: (call.cls, call.file, call.line, call.path))
    return replace(reports[0], calls=tuple(calls))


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


def analyze(repo_root: Path, config: Config, base: str, config_arg: Path | None) -> Report:
    change = _changed(repo_root, config, base)
    if change is None:
        return Report(base, identical=True)
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.config import ConfigFile

    runtime = AnalysisRuntime(repo_root, ConfigFile.locate(repo_root, config_arg), [])
    head = runtime.get_routes()
    if unresolved := problems.why_no_app(head["diagnostics"]):
        raise _Blind(unresolved)
    for row in head["diagnostics"]:
        if row["kind"] == "frontend_unavailable":
            message = problems.strip_fix(row["message"], row.get("fix"))
            raise _NoFrontend(f"the frontend was not analyzed: {message}. Fix: {row.get('fix')}")
    accepted = {(entry.method, _shape(entry.path)) for entry in config.route_ignore}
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
        if (entry.method, _shape(entry.path)) not in found
    ]
    if unread := _unread(head):
        where = "place" if len(unread) == 1 else "places"
        notes.append(f"not checked: the frontend requests in {len(unread)} {where} that could not be read")
    rows, caught, doubtful = ([row for row in group if _key(row) not in accepted] for group in (rows, caught, doubtful))
    if not rows and not caught and not doubtful:
        return Report(base, notes=tuple(notes))
    before = _routes_at(runtime, config, base, change)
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
    ordered = sorted(
        {call for call in calls if call is not None}, key=lambda call: (call.cls, call.file, call.line, call.path)
    )
    return Report(base, tuple(ordered), tuple(notes), unrouted)


def _within(path: str, root: str) -> bool:
    return root in (".", path) or path.startswith(f"{root}/")


def _overlapping(paths: Iterable[str], roots: Sequence[str]) -> tuple[str, ...]:
    return tuple(path for path in sorted(paths) if any(_within(path, root) or _within(root, path) for root in roots))


def _frontend_roots(config: Config) -> list[str]:
    assert config.frontend is not None
    modules = [client.module for client in config.frontend.clients if client.module]
    return [posixpath.normpath(path) for path in (config.frontend.root, *modules)]


def _gitlinks(repo_root: Path, base: str) -> set[str]:
    """The submodules the base or the index holds."""
    listings = (("ls-tree", "-r", "-z", base), ("ls-files", "-s", "-z"))
    return {
        entry.partition("\t")[2]
        for argv in listings
        for entry in (git_history.run_git(repo_root, *argv) or "").split("\0")
        if entry.startswith("160000 ")
    }


def _changed(repo_root: Path, config: Config, base: str) -> _Change | None:
    """What the change touches that a route or a call is read from; None for nothing."""
    changes = git_history.changed_files(repo_root, git_history.Scope("base", base))
    if changes is None:
        return _Change(frontend=True, backend=True)
    backend = config.backend
    assert backend is not None
    capture = backend.capture.file if backend.capture is not None else None
    extras = {posixpath.normpath(p) for p in (backend.lock, backend.python_version_file, capture) if p}
    prefix = (git_history.run_git(repo_root, "rev-parse", "--show-prefix") or "").strip()
    paths = [change.path.removeprefix(prefix) for change in changes]
    touched = frozenset((change.old_path or change.path).removeprefix(prefix) for change in changes)
    added = tuple(c.path.removeprefix(prefix) for c in changes if c.status in ("A", "R"))
    roots = [posixpath.normpath(backend.source_dir), *_frontend_roots(config)]
    submodules = _overlapping(_gitlinks(repo_root, base) & {*paths, *touched}, roots)
    moved = any(change.status in ("D", "R") for change in changes)
    frontend = moved or any(path.endswith((*TS_SUFFIXES, ".json", ".toml")) for path in paths)
    python = moved or any(path.endswith((*PY_SUFFIXES, ".toml")) or path in extras for path in paths)
    if not (frontend or python or submodules):
        return None
    return _Change(frontend, python or bool(submodules), added, touched, submodules)


def _unread(result: Result) -> set[tuple[str | None, int | None]]:
    return {(d.get("file"), d.get("line")) for d in result["diagnostics"] if d["kind"] in _UNREAD_CALLS}


def _route_key(method: str, path: str) -> Key:
    return method, _shape(path).rstrip("/")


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
    call = _shape(row["path"]).split("/")
    return any(
        ours != "{}" and theirs == "{}"
        for route in routes
        for ours, theirs in zip(call, _shape(route["path"]).split("/"), strict=False)
    )


class _Judge:
    """What the base proves about a call of the work tree."""

    def __init__(
        self, repo_root: Path, head: Result, before: _Base, base: str, config: Config, change: _Change
    ) -> None:
        self.head, self.change = head, change
        self.served_now, self.served = _served(head, config), _served(before.routes, config)
        self.seen = {_key(row) for row in before.routes["frontend_calls"]}
        self.now_mounted, self.was_mounted = _mounts(head), _mounts(before.routes)
        self.gaps = _gaps(head)
        self.new_gaps = [gap for gap in self.gaps if _gap_identity(repo_root, gap) not in before.gaps]
        self.base_gaps = _gaps(before.routes)
        self.base_broken = any(d.get("stage") not in _FRONTEND_STAGES for d in before.routes["diagnostics"])
        backend = config.backend
        assert backend is not None
        # Read only where an old gap makes them matter: a large merge adds many files.
        self.added_text = cache(lambda: _added_text(repo_root, base, change, backend))
        self.added_sources = cache(lambda: [_text(repo_root / path) for path in change.added])
        self.mounted_handlers = {(r["file"], r["handler"]) for r in head["backend_routes"]}
        self.broken_backend = [d for d in head["diagnostics"] if d.get("stage") not in _FRONTEND_STAGES]
        self.guessed = {_key(row) for row in head["frontend_calls"] if row["confidence"] != "exact"}
        self.base_unread = Counter(file for file, _ in _unread(before.routes))
        now_unread = Counter(file for file, _ in _unread(head))
        # Requests the base could not read, gone from a file the change touched, may have moved anywhere.
        self.read_since = any(f in change.touched and n > now_unread[f] for f, n in self.base_unread.items())
        self.lacking = _overlapping(_gitlinks(repo_root, base), _frontend_roots(config))
        self.base_lacks_module = any(
            d["kind"] == "frontend_client_module_missing" for d in before.routes["diagnostics"]
        )
        listed = git_history.run_git(repo_root, "ls-files", "-z", "-co", "--exclude-standard") or ""
        self.files = [path for path in listed.split("\0") if path]

    def was_unrouted(self, key: Key) -> bool:
        """Whether the base holds the call and proves no route of its own served it."""
        # As for a lost call, a gap at no known path says nothing about this one.
        hidden = any(_covers(gap, key) and problems.hidden_under(gap) is not None for gap in self.base_gaps)
        if key not in self.seen or self.base_broken or hidden:
            return False
        return all(match["confidence"] != "exact" for match in self.served.get(key, ()))

    def _within_reach(self, had: Sequence[Mapping[str, Any]]) -> bool:
        """Whether the change may have handed the route to a mount the analysis cannot read: it
        moved the handler, or newly names the handler's module.
        """
        for match in had:
            backend = match["backend"]
            # Still mounted, at another path: a rename, not a move.
            if (backend["file"], backend["handler"]) in self.mounted_handlers:
                continue
            module = posixpath.splitext(backend["file"])[0].removesuffix("/__init__")
            stem = re.escape(posixpath.basename(module))
            dotted = rf"{re.escape(posixpath.basename(posixpath.dirname(module)))}\.{stem}\b"
            # A quoted name counts where a list or a call holds it, not where it is assigned.
            listed = rf"""(?:^|[\[({{,])\s*["']{stem}["']\s*(?:[,)\]}}]|$)"""
            if re.search(rf"""{dotted}|{listed}|^\s*-\s*{stem}\s*$""", self.added_text(), re.MULTILINE):
                return True
            defined = re.compile(rf"^\s*(?:async\s+)?def {re.escape(backend['handler'])}\(", re.MULTILINE)
            if any(defined.search(source) for source in self.added_sources()):
                return True
        return False

    def _doubt(self, row: Mapping[str, Any], *, had: bool) -> str | None:
        """Why the analysis cannot say the call has no route now."""
        key = _key(row)
        if row["method"] == "UNKNOWN":
            return "its method is not known"
        if key in self.guessed:
            return "its URL is one of several it may request"
        # A gap the base already had, at no known path, did not stop the base from serving the call.
        covering = [gap for gap in self.gaps if _covers(gap, key)]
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
        return _call("lost", row, f"was served by {_where(had[0])}{now}")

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
    call = [segment for segment in _shape(path).split("/") if segment]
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


def _shape(path: str) -> str:
    return _HOLE.sub("{}", path.partition("?")[0])


def _key(row: Mapping[str, Any]) -> Key:
    return row["method"], _shape(row["path"])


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
        if row.get("stage") not in _FRONTEND_STAGES
        and (problems.may_hide_routes(row) or row.get("static_files") is True)
    ]


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _added_text(repo_root: Path, base: str, change: _Change, backend: BackendConfig) -> str:
    """The lines the change adds to what a mount could read: the backend's own modules and config
    files, new ones whole.
    """
    roots = {posixpath.normpath(backend.source_dir), posixpath.normpath(backend.root)}
    prefix = (git_history.run_git(repo_root, "rev-parse", "--show-prefix") or "").strip()

    def read(path: str) -> bool:
        if not any(_within(path, root) for root in roots) or is_test_path(path):
            return False
        return path.endswith((".toml", ".yaml", ".yml")) or (
            path.endswith(PY_SUFFIXES) and _within(path, posixpath.normpath(backend.source_dir))
        )

    options = ("--unified=0", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")
    diff = git_history.run_git(repo_root, "diff", *options, base) or ""
    lines: list[str] = []
    wanted = False
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            wanted = read(line.removeprefix("+++ b/").removeprefix(prefix))
        elif wanted and line.startswith("+"):
            lines.append(line[1:])
    lines += [line for path in change.added if read(path) for line in _text(repo_root / path).split("\n")]
    # An import of a name hands it to nothing.
    return "\n".join(line for line in lines if not line.lstrip().startswith(("from ", "import ")))


def _gap_identity(root: Path, gap: Mapping[str, Any]) -> tuple[object, ...]:
    """A gap with the statement it stands at, so that one whose call or arguments changed is another gap."""
    message = re.sub(r"\d+", "", str(gap.get("message", "")))
    return gap.get("kind"), gap.get("file"), message, _statement(root, gap.get("file"), gap.get("line"))


def _statement(root: Path, file: object, line: object) -> str:
    if not isinstance(file, str) or not isinstance(line, int):
        return ""
    try:
        tree = ast.parse((root / file).read_bytes())
    except OSError, SyntaxError, ValueError:
        return ""
    holding = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt) and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    return ast.dump(min(holding, key=lambda node: (node.end_lineno or node.lineno) - node.lineno)) if holding else ""


def _covers(gap: Mapping[str, Any], key: Key) -> bool:
    method, path = key
    if gap.get("static_files") is True and method not in _STATIC_METHODS:
        return False
    prefix = gap.get("prefix") if gap.get("static_files") is True else problems.hidden_under(gap)
    if not isinstance(prefix, str):
        return True
    prefix = _shape(prefix).rstrip("/")
    return path == prefix or path.startswith(f"{prefix}/")


def _other(head: Result, key: Key) -> str:
    """The methods the app does serve the path with, for a call whose method no route has."""
    methods = sorted(
        {r["method"] for r in (*head["backend_routes"], *head["library_routes"]) if _shape(r["path"]) == key[1]}
        - {key[0]}
    )
    return f"; the path is served for {', '.join(methods)}" if methods else ""


@contextmanager
def _outside_the_hook() -> Generator[None]:
    held = {name: os.environ.pop(name) for name in _HOOK_REPOSITORY if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(held)


def _routes_at(runtime: AnalysisRuntime, config: Config, base: str, change: _Change) -> _Base | str:
    """The routes and calls of ``base``, or why they could not be read whole."""
    from stack_intel.doc_impact_facts import write_inside

    repo_root, backend, frontend = runtime.repo_root, config.backend, config.frontend
    assert backend is not None
    assert frontend is not None
    if change.submodules:
        return f"the change moves the submodule {change.submodules[0]}, whose files the base copy lacks"
    listed = git_history.tree_files(repo_root, base)
    if listed is None:
        return "git could not list its files"
    source = posixpath.normpath(backend.source_dir)
    captured = backend.source == "capture"
    capture = backend.capture.file if backend.capture is not None else None
    extras = {posixpath.normpath(p) for p in (backend.lock, backend.python_version_file, capture) if p}
    # A captured table is fresh only against every file its import read.
    wanted = [
        path
        for path in listed
        if captured
        or path.endswith(_READ_AT_BASE)
        or path in extras
        or (path.endswith(PY_SUFFIXES) and (source == "." or path.startswith(f"{source}/")))
    ]
    prefix = (git_history.run_git(repo_root, "rev-parse", "--show-prefix") or "").strip()
    contents = git_history.blob_contents(repo_root, base, [prefix + path for path in wanted])
    if len(contents) != len(wanted):
        return f"this clone lacks {len(wanted) - len(contents)} of its files"
    with tempfile.TemporaryDirectory(prefix="stack-intel-base-") as scratch, _outside_the_hook():
        root = Path(scratch).resolve()
        written = [
            path.removeprefix(prefix)
            for path, data in contents.items()
            if write_inside(root, path.removeprefix(prefix), data) is not None
        ]
        stdin = "".join(f"{path}\0" for path in written).encode("utf-8", "surrogateescape")
        if (
            git_history.run_git(root, "init", "-q") is None
            or git_history.git_bytes(root, "update-index", "--add", "-z", "--stdin", stdin=stdin)[0] != 0
        ):
            return "git could not set up a scratch copy"
        (root / ".git" / "info").mkdir(exist_ok=True)
        (root / ".git" / "info" / "exclude").write_text("node_modules\n.venv\nvenv\n", encoding="utf-8")
        _link_packages(repo_root, root, [frontend.root, *(posixpath.dirname(p) for p in written)])
        if captured and backend.capture is not None:
            _link_interpreter(repo_root, root, backend.capture.python)
        result = route_map.compute_routes(
            root,
            config,
            toolchain=runtime.toolchain(),
            model_builder=None
            if captured
            else lambda at, table: runtime.build_backend_at(table, at, route_map.list_repo_files(at).files),
        )
        gaps = frozenset(_gap_identity(root, gap) for gap in _gaps(result))
    if any(d["kind"] == "frontend_unavailable" for d in result["diagnostics"]):
        return "its frontend could not be analyzed"
    if not result["frontend_calls"] or not result["backend_routes"]:
        return "it holds no frontend call or no backend route where the config looks"
    return _Base(result, gaps)


def _link_interpreter(repo_root: Path, root: Path, python: str) -> None:
    """The virtual environment the capture interpreter lives in, when it is inside the repository."""
    environment = posixpath.dirname(posixpath.dirname(python))
    installed, link = repo_root / environment, root / environment
    if environment and git_history.safe_path(environment) and installed.is_dir() and not link.exists():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(installed, target_is_directory=True)


def _link_packages(repo_root: Path, root: Path, directories: Sequence[str]) -> None:
    """The work tree's installed packages, for imports the scratch copy resolves through them."""
    for directory in {"", *directories}:
        installed = repo_root / directory / "node_modules"
        link = root / directory / "node_modules"
        if installed.is_dir() and link.parent.is_dir() and not link.exists():
            _link_each(repo_root.resolve(), root, installed, link)


def _link_each(repo_root: Path, root: Path, installed: Path, link: Path) -> None:
    """One link per package, so that a workspace package is the base's copy and not the work tree's."""
    link.mkdir()
    for entry in installed.iterdir():
        if entry.name.startswith("@") and entry.is_dir() and not entry.is_symlink():
            _link_each(repo_root, root, entry, link / entry.name)
            continue
        target = entry
        if entry.is_symlink():
            real = entry.resolve()
            if real.is_relative_to(repo_root) and "node_modules" not in real.relative_to(repo_root).parts:
                target = root / real.relative_to(repo_root)
        (link / entry.name).symlink_to(target, target_is_directory=entry.is_dir())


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
    out += [f"{PROG}: {note}" for note in report.notes]
    return out


def _line(call: Call) -> str:
    name = f" ({call.function})" if call.function else ""
    cls = f"{call.cls:<5}" if call.cls != "unproven" else ""
    return f"{cls}{call.method} {call.path}  {call.file}:{call.line}{name}  {call.detail}"
