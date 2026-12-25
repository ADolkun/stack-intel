"""``stack-intel route-check``: a change that leaves a frontend call with no backend route.

The change is the work tree against the commit its branch forked from
(``--base REV``, ``HEAD`` by default), or, with ``--pushed``, from the remote's
default branch. A call is the method and path it requests, parameters aside, so
moving it or renaming a variable changes nothing. It fails the check when

- it had a route at the base and has none now (``lost``), or
- it is new with the change and has no route, while nothing the backend
  analysis could not read could serve it (``new``).

A root catch-all takes any path, so it is no call's route: a call that lost its
route to a catch-all the base already had is ``lost``.

Everything else is named and does not fail: a method or URL the analysis does
not know, a call site it could not read, a route a gap may hide, a new call
only a catch-all takes, a base that could not be read. A call that had no route at the base already is
silent. ``[[route_check.ignore]]`` accepts a call on purpose, with a reason.

The base is analysed only when the change could matter and a call at the work
tree has no route. Its files are written to a scratch repository; installed
packages are the work tree's.

Exit codes: 0 nothing proven, or nothing to check; 1 a proven call; 2 the
``--base`` revision cannot be read, or the analysis failed.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from stack_intel import git_history, problems, route_map
from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.cli import Context
    from stack_intel.config import Config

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

Key = tuple[str, str]  # method, path with its parameters unnamed
Result = Mapping[str, Any]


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
class Report:
    base: str
    calls: tuple[Call, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def broken(self) -> tuple[Call, ...]:
        return tuple(call for call in self.calls if call.cls != "unproven")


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
        help="compare with where this branch forked from the remote's default branch (for a pre-push hook)",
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
    base = _pushed_base(repo_root) if args.pushed else git_history.resolve_base(repo_root, args.base or "HEAD")
    if base is None:
        if args.base is None:
            why = "no remote branch to compare the push with" if args.pushed else "the repository has no commit yet"
            print(f"{PROG}: not checked: {why}", file=sys.stderr)
            return EXIT_OK
        print(
            printable(f"{PROG}: no common commit of {args.base!r} and HEAD; in CI, check out with fetch-depth: 0"),
            file=sys.stderr,
        )
        return EXIT_USAGE
    report = analyze(repo_root, config, base, args.config)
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


def _pushed_base(repo_root: Path) -> str | None:
    """Where ``HEAD`` forked from the remote's default branch, else from the branch's upstream."""
    listed = (git_history.run_git(repo_root, "remote") or "").split()
    remotes = sorted(listed, key=lambda name: name != "origin")
    names = [f"{remote}/{branch}" for remote in remotes for branch in ("HEAD", "main", "master")]
    for name in (*names, "@{upstream}"):
        base = git_history.resolve_base(repo_root, name)
        if base is not None:
            return base
    return None


def _matters(path: str, config: Config) -> bool:
    backend = config.backend
    assert backend is not None
    capture = backend.capture.file if backend.capture is not None else None
    extras = {posixpath.normpath(p) for p in (backend.lock, backend.python_version_file, capture) if p}
    return path.endswith((*PY_SUFFIXES, *_READ_AT_BASE, ".toml")) or path in extras


def analyze(repo_root: Path, config: Config, base: str, config_arg: Path | None) -> Report:
    changes = git_history.changed_files(repo_root, git_history.Scope("base", base))
    if changes is not None and not any(c.status in ("D", "R") or _matters(c.path, config) for c in changes):
        return Report(base)
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.config import ConfigFile

    runtime = AnalysisRuntime(repo_root, ConfigFile.locate(repo_root, config_arg), [])
    head = runtime.get_routes()
    unavailable = [d for d in head["diagnostics"] if d["kind"] == "frontend_unavailable"]
    if unavailable:
        return Report(base, notes=(f"not checked: the frontend was not analyzed: {unavailable[0]['message']}",))
    rows = list(head["frontend_only"])
    accepted = {(entry.method, _shape(entry.path)) for entry in config.route_ignore}
    notes = [
        f"[[route_check.ignore]] {entry.method} {entry.path} accepts no call without a route; remove it"
        for entry in config.route_ignore
        if (entry.method, _shape(entry.path)) not in {_key(row) for row in rows}
    ]
    if unread := {(d.get("file"), d.get("line")) for d in head["diagnostics"] if d["kind"] in _UNREAD_CALLS}:
        where = "place" if len(unread) == 1 else "places"
        notes.append(f"not checked: the frontend requests in {len(unread)} {where} that could not be read")
    served_now = _served(head, config)
    open_rows = [row for row in rows if _key(row) not in accepted]
    # A call only a catch-all takes is not in `frontend_only`.
    caught = [row for row in head["frontend_calls"] if served_now.get(_key(row)) == () and _key(row) not in accepted]
    if not open_rows and not caught:
        return Report(base, notes=tuple(notes))
    before = _routes_at(runtime, config, base)
    if isinstance(before, str):
        calls = tuple(_call("unproven", row, f"the base could not be read: {before}") for row in open_rows)
        return Report(base, calls, tuple(notes))
    return Report(base, _classify(head, before, open_rows, caught, config), tuple(notes))


def _classify(
    head: Result,
    before: Result,
    open_rows: Sequence[Mapping[str, Any]],
    caught: Sequence[Mapping[str, Any]],
    config: Config,
) -> tuple[Call, ...]:
    served = _served(before, config)
    seen = {_key(row) for row in before["frontend_calls"]}
    gaps = _gaps(head)
    old_gaps = {_gap_identity(gap) for gap in _gaps(before)}
    broken_backend = [d for d in head["diagnostics"] if d.get("stage") not in _FRONTEND_STAGES]
    guessed = {_key(row) for row in head["frontend_calls"] if row["confidence"] != "exact"}
    catch_all = {_key(row) for row in caught}
    base_routes = {(route["method"], route["path"]) for route in before["backend_routes"]}
    out: list[Call] = []
    for row in (*open_rows, *caught):
        key = _key(row)
        had = served.get(key)
        if not had and key in seen:
            continue
        covering = [gap for gap in gaps if _covers(gap, key)]
        if had:
            # A gap the base already had, at no known path, did not stop the base from serving the call.
            covering = [
                gap for gap in covering if _gap_identity(gap) not in old_gaps or problems.hidden_under(gap) is not None
            ]
        why = None
        if row["method"] == "UNKNOWN":
            why = "its method is not known"
        elif key in guessed:
            why = "its URL is one of several it may request"
        elif covering:
            why = f"a route the analysis could not read may serve it: {problems.gap_text(covering)}"
        elif had and all(match["confidence"] != "exact" for match in had):
            why = "the base only possibly served it"
        elif not had and broken_backend:
            why = f"the backend analysis is incomplete: {problems.gap_text(broken_backend)}"
        elif key in catch_all and not had:
            why = "only a catch-all route takes it"
        elif key in catch_all and not _stood(head, key, base_routes):
            why = "only a catch-all route this change added takes it now"
        if why is not None:
            out.append(_call("unproven", row, why))
        elif had:
            backend = had[0]["backend"]
            now = "; only a catch-all route takes it now" if key in catch_all else _other(head, key)
            out.append(_call("lost", row, f"was served by {backend['file']}:{backend['line']}{now}"))
        else:
            out.append(_call("new", row, f"no backend route{_other(head, key)}"))
    return tuple(sorted(dict.fromkeys(out), key=lambda call: (call.cls, call.file, call.line, call.path)))


def _stood(head: Result, key: Key, base_routes: set[tuple[str, str]]) -> bool:
    """Whether the base had every route that takes the call now."""
    return all(
        (match["backend"]["method"], match["backend"]["path"]) in base_routes
        for match in head["matches"]
        if _key(match["frontend"]) == key
    )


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


def _gap_identity(gap: Mapping[str, Any]) -> tuple[object, ...]:
    return gap.get("kind"), gap.get("file"), re.sub(r"\d+", "", str(gap.get("message", "")))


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


def _routes_at(runtime: AnalysisRuntime, config: Config, base: str) -> Result | str:
    """The routes and calls of ``base``, or why they could not be read."""
    from stack_intel.doc_impact_facts import write_inside

    repo_root, backend, frontend = runtime.repo_root, config.backend, config.frontend
    assert backend is not None
    assert frontend is not None
    listed = git_history.tree_files(repo_root, base)
    if listed is None:
        return "git could not list its files"
    source = posixpath.normpath(backend.source_dir)
    capture = backend.capture.file if backend.capture is not None else None
    extras = {posixpath.normpath(p) for p in (backend.lock, backend.python_version_file, capture) if p}
    wanted = [
        path
        for path in listed
        if path.endswith(_READ_AT_BASE)
        or path in extras
        or (path.endswith(PY_SUFFIXES) and (source == "." or path.startswith(f"{source}/")))
    ]
    contents = git_history.blob_contents(repo_root, base, wanted)
    with tempfile.TemporaryDirectory(prefix="stack-intel-base-") as scratch:
        root = Path(scratch).resolve()
        written = [path for path, data in contents.items() if write_inside(root, path, data) is not None]
        stdin = "".join(f"{path}\0" for path in written).encode("utf-8", "surrogateescape")
        if (
            git_history.run_git(root, "init", "-q") is None
            or git_history.git_bytes(root, "update-index", "--add", "-z", "--stdin", stdin=stdin)[0] != 0
        ):
            return "git could not set up a scratch copy"
        _link_packages(repo_root, root, [frontend.root, *(posixpath.dirname(p) for p in written)])
        captured = backend.source == "capture"
        result = route_map.compute_routes(
            root,
            config,
            toolchain=runtime.toolchain(),
            model_builder=None
            if captured
            else lambda at, table: runtime.build_backend_at(table, at, route_map.list_repo_files(at).files),
        )
    if any(d["kind"] == "frontend_unavailable" for d in result["diagnostics"]):
        return "its frontend could not be analyzed"
    if not result["frontend_calls"] or not result["backend_routes"]:
        return "it holds no frontend call or no backend route where the config looks"
    return result


def _link_packages(repo_root: Path, root: Path, directories: Sequence[str]) -> None:
    """The work tree's installed packages, for imports the scratch copy resolves through them."""
    for directory in {"", *directories}:
        installed = repo_root / directory / "node_modules"
        link = root / directory / "node_modules"
        if installed.is_dir() and link.parent.is_dir() and not link.exists():
            link.symlink_to(installed, target_is_directory=True)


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
