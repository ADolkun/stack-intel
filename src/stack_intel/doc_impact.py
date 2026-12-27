"""``stack-intel doc-impact``: the docs and agent files a change touches.

A change is the work tree against the commit its branch forked from (``--base
REV``, ``HEAD`` by default, so committed, staged, unstaged and untracked work
count) or the index against ``HEAD`` (``--staged``). The command lists the
references in docs and agent files that the change touches:

- ``broken``: a reference that fails at the work tree and is touched, because it
  sits on a line the change wrote, names a file the change deleted or renamed,
  names a definition, route path or script the change removed, puts a name in a
  file the change took it from, or points into a file the change edited, and that
  either resolved at the base (read from the base commit) or is text no doc or
  agent file held at the base. It carries the fix ``doc-check`` gives it, or the
  rename git paired.
- ``changed``: a reference that does not fail but names a definition whose
  declaration the change wrote, or one the change removed (a name docs do not
  check, or a script ``bun run`` may still find elsewhere). Advisory.

Standard output holds one line per impact, broken first, capped at 20 lines (or
``--json`` / ``--format markdown``); nothing to report prints nothing. Notes (a
base git cannot find, a file that was not read) go to standard error and, with
``--json``, to ``limitations``. The exit code is 0 unless ``--fail-on-broken``
is given and an impact is ``broken``: then 1, except that ``--staged`` does not
fail while unstaged or untracked changes under the docs or code roots, or to a
file named by a file claim it fails for, exist, because the work tree is then not
what the commit will hold. 2 is a usage error.

A ``broken`` name (path, symbol, route, command or file claim) on a line the change
wrote does not fail either: it is listed and says so (``Impact.fails``). Such a line
is a sentence about something removed, another system or a local file far more often
than a mistake. A line is written when git's diff adds it, so a re-indented line or
the side of a move that git shows as added counts; while a merge waits for its
commit, only a line no merged side had. A link and an anchor fail on any line, and
so does a name an agent runs instead of reading: one in a JSON file it takes
commands or permissions from (``agent_json.reference_files``), or in a
``!`command``` span of a slash command or a skill.

When no changed file is a doc, an agent file, a Python, TypeScript or JavaScript
file, a command definition file or a path that was deleted or renamed, nothing
else is loaded or analyzed. The docs
that go through the analysis are the changed ones and the ones whose text holds
a name, path or route path the change touched (one ``git grep``).
"""

from __future__ import annotations

import argparse
import ast
import functools
import json
import os
import posixpath
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TextIO, cast

from stack_intel import git_history, problems, route_judgement
from stack_intel.agent_globs import path_glob
from stack_intel.code_paths import (
    PY_SUFFIXES,
    TS_SUFFIXES,
    directories_of,
    held_names,
    in_dot_dir,
    is_claim_file,
    is_test_path,
    is_under,
)
from stack_intel.definition_files import is_definition_file
from stack_intel.git_history import FileChange, Scope
from stack_intel.problems import ROUTES_CAPTURE_STALE, UNTRACKED_CODE_FILE, diagnostic_text, why_no_app
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import AnalysisRuntime, DocReportResult
    from stack_intel.cli import Context
    from stack_intel.config import BackendConfig, Config
    from stack_intel.doc_commands import CommandMention
    from stack_intel.doc_impact_facts import BaseRoutes, BuildAt, CodeDelta, Definition
    from stack_intel.doc_listings import Entry
    from stack_intel.doc_refs import Loaded
    from stack_intel.doc_report import Reference
    from stack_intel.doc_resolvers import Draft
    from stack_intel.markdown_facts import DocFacts
    from stack_intel.repo_files import RepoFiles
    from stack_intel.ts_facts import FactsCache

PROG = "doc-impact"
CONFIG_OPTIONAL = True
EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_USAGE = 2
SCHEMA_VERSION = 1
MAX_LINES = 20
_MAX_TERMS = 300
_GREP_CHUNK = 100
_PATH_CHUNK = 500
_READ_SUFFIXES = frozenset({"", ".md", ".mdc", ".mdx", ".markdown", ".txt", ".rst", ".adoc"})
_MIN_SEGMENT = 3
# A span a slash command or a skill runs before an agent reads the file.
_RUN_SPAN = re.compile(r"(?<!\S)!`([^`]+)`")

NAME_KINDS = frozenset({"path", "symbol", "route", "command", "file_claim"})
AGENT_FILE_NAMES = frozenset({"AGENTS.md", "CLAUDE.md", "GEMINI.md"})
AGENT_FILE_PREFIXES = (
    ".claude/",
    ".cursor/",
    ".agents/skills/",
    ".github/instructions/",
    ".github/agents/",
    ".github/prompts/",
    ".github/skills/",
    ".github/hooks/",
)
AGENT_FILES = frozenset({".github/copilot-instructions.md", ".mcp.json", ".github/mcp.json", ".vscode/mcp.json"})


def is_agent_file(path: str) -> bool:
    """A path an agent reads its instructions, skills, hooks or MCP servers from."""
    return posixpath.basename(path) in AGENT_FILE_NAMES or path in AGENT_FILES or path.startswith(AGENT_FILE_PREFIXES)


@dataclass(frozen=True)
class Impact:
    """``cls`` is ``broken`` or ``changed``; ``kind`` is the reference's kind (link, path, route, symbol, command).
    ``written``: the change wrote it into a sentence: on a line it wrote or rewrote, and nothing an agent runs.
    ``claimed_file``: the file a ``file_claim`` puts its name in.
    """

    doc: str
    line: int
    kind: str
    text: str
    cls: str
    cause: str
    fix: str | None
    agent_file: bool
    written: bool = False
    claimed_file: str | None = None

    @property
    def fails(self) -> bool:
        """Whether ``--fail-on-broken`` exits 1 for it."""
        return self.cls == "broken" and not (self.written and self.kind in NAME_KINDS)

    def as_dict(self) -> dict[str, Any]:
        return {
            "doc": self.doc,
            "line": self.line,
            "kind": self.kind,
            "text": self.text,
            "class": self.cls,
            "cause": self.cause,
            "fix": self.fix,
            "agent_file": self.agent_file,
            "fails": self.fails,
        }


@dataclass(frozen=True)
class ImpactReport:
    scope: str
    base: str | None
    impacts: tuple[Impact, ...] = ()
    limitations: tuple[dict[str, Any], ...] = ()
    unstaged_present: bool = False

    @property
    def broken(self) -> int:
        return sum(1 for impact in self.impacts if impact.cls == "broken")

    @property
    def failing(self) -> int:
        return sum(1 for impact in self.impacts if impact.fails)

    @property
    def silent(self) -> bool:
        return not self.impacts and not self.limitations


class Head(Protocol):
    """The work tree's doc report. ``docs`` are the docs that need checking; an
    implementation may check only those (``RuntimeHead`` does), and with
    ``lines`` only what `AnalysisRuntime.get_doc_report` resolves of them for
    those lines; ``wanted`` (None: everything) leaves references out, as it takes it.
    Its settings are those of the whole report, and with ``symbols`` so are its
    symbol rows and frontend problems; without, they may be empty.
    """

    def report(
        self,
        docs: Sequence[str],
        *,
        lines: Mapping[str, Sequence[range]] | None = None,
        symbols: bool = False,
        wanted: Loaded | None = None,
        history_for: Callable[[Draft], bool] | None = None,
    ) -> DocReportResult: ...

    def facts_cache(self) -> FactsCache: ...

    def backend_at(self, backend: BackendConfig) -> BuildAt:
        """How to build the backend of a copy of the checkout, reusing the work tree's analysis."""
        ...


class RuntimeHead:
    """The head report from ``AnalysisRuntime``, imported and built when the first question needs it.
    ``whole_reads``: a report focused on lines still reads the routes and symbols its docs' whole report
    reads, so an analysis that fails or a stale captured table gives the limitations it gives unfocused.
    """

    def __init__(
        self,
        repo_root: Path,
        config_arg: Path | None,
        *,
        whole_reads: bool = False,
        runtime: AnalysisRuntime | None = None,
    ) -> None:
        self._repo_root = repo_root
        self._config_arg = config_arg
        self._whole_reads = whole_reads
        self._runtime: Any = runtime

    @property
    def runtime(self) -> AnalysisRuntime:
        if self._runtime is None:
            from stack_intel.analysis_runtime import AnalysisRuntime
            from stack_intel.config import ConfigFile

            self._runtime = AnalysisRuntime(self._repo_root, ConfigFile.locate(self._repo_root, self._config_arg), [])
        return self._runtime

    def report(
        self,
        docs: Sequence[str],
        *,
        lines: Mapping[str, Sequence[range]] | None = None,
        symbols: bool = False,
        wanted: Loaded | None = None,
        history_for: Callable[[Draft], bool] | None = None,
    ) -> DocReportResult:
        # No hints: an impact is a failing reference, or a passing one touched by what the change itself did.
        return self.runtime.get_doc_report(
            docs,
            symbols=symbols,
            hints=False,
            lines=lines,
            whole_reads=self._whole_reads,
            prose_commands=True,
            wanted=wanted,
            history_for=history_for,
        )

    def facts_cache(self) -> FactsCache:
        return self.runtime.facts_cache()

    def backend_at(self, backend: BackendConfig) -> BuildAt:
        runtime = self.runtime
        return lambda root, visible: runtime.build_backend_at(backend, root, visible)


class Relevance:
    """Which changed paths the command looks at."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._scope = tuple(path_glob(pattern) for pattern in config.docs.scope) if config.docs is not None else ()
        skill_dirs = config.agents.skill_dirs if config.agents is not None else ()
        self._skill_dirs = tuple(f"{posixpath.normpath(root)}/" for root in skill_dirs)
        backend = config.backend
        # A captured app's routes can go stale on a lock change (`_Analysis._captured_stale`).
        self._captured_lock = backend.lock if backend is not None and backend.source == "capture" else None

    def is_doc(self, path: str) -> bool:
        return is_agent_file(path) or path.startswith(self._skill_dirs) or any(g.matches(path) for g in self._scope)

    def is_code(self, path: str) -> bool:
        frontend = self.config.frontend
        return path.endswith(PY_SUFFIXES) or (
            frontend is not None and path.endswith(TS_SUFFIXES) and is_under(path, frontend.root)
        )

    def relevant(self, change: FileChange) -> bool:
        if change.status in ("D", "R"):
            return True
        return (
            self.is_doc(change.path)
            or self.is_code(change.path)
            or is_definition_file(change.path)
            or change.path == self._captured_lock
            # A package clause can turn a go directory into a command or out of one.
            or change.path.endswith(".go")
            or (change.status == "A" and change.path.endswith(".rs"))
        )


def _searched_docs(repo_root: Path, config: Config, relevance: Relevance) -> dict[str, dict[str, list[str]]]:
    """The docs ``doc-check`` reads, as ``{repository: {file to grep: the docs it holds}}``, the repository
    being ``""`` or a submodule's directory: ``git grep`` reads a symlink's target path, not what it
    points at, and stops at a submodule, so each file is searched where it is.
    """
    from stack_intel.agent_files import instruction_scope
    from stack_intel.config import AgentsConfig
    from stack_intel.repo_files import list_repo_files

    listed = list_repo_files(repo_root)
    imported = instruction_scope(repo_root, listed, config.agents or AgentsConfig())
    docs = {path for path in listed.files if relevance.is_doc(path)}.union(imported)
    root = Path(os.path.realpath(repo_root))

    @functools.cache
    def repository(directory: str) -> str:
        if not directory or (root / directory / ".git").exists():
            return directory
        return repository(posixpath.dirname(directory))

    searched: dict[str, dict[str, list[str]]] = {}
    for doc in sorted(docs):
        path = doc
        # `listed.symlinks` has the tracked links only, `is_symlink` none that git checked out as a file.
        if doc in listed.symlinks or (root / doc).is_symlink():
            path = os.path.relpath(os.path.realpath(root / doc), root)
            # A dangling link, or one that leaves the repository, is read as an absent doc.
            if path.startswith("..") or not (root / path).is_file():
                continue
        owner = repository(posixpath.dirname(path))
        inner = path.removeprefix(f"{owner}/") if owner else path
        searched.setdefault(owner, {}).setdefault(inner, []).append(doc)
    return searched


def may_be_read(path: str) -> bool:
    """Whether a doc may be read from ``path``, by its suffix."""
    return PurePosixPath(path).suffix.lower() in _READ_SUFFIXES


def read_through(
    repo_root: Path, config: Config, relevance: Relevance, paths: Iterable[str]
) -> tuple[dict[str, list[str]], str | None]:
    """``{file: docs read from it}`` for the files that are no doc by name, a symlink's target or an ``@``
    import. Empty, and nothing listed, unless one of ``paths`` may be such a file. With it, why the files could
    not be listed, else None.
    """
    if all(relevance.is_doc(path) or not may_be_read(path) for path in paths):
        return {}, None
    from stack_intel.repo_files import RepoFilesError

    try:
        searched = _searched_docs(repo_root, config, relevance)
    except RepoFilesError as exc:
        return {}, str(exc)
    out: dict[str, list[str]] = {}
    for owner, files in searched.items():
        for inner, docs in files.items():
            path = f"{owner}/{inner}" if owner else inner
            if not relevance.is_doc(path):
                out[path] = docs
    return out, None


def add_arguments(parser: argparse.ArgumentParser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--base",
        metavar="REV",
        default="HEAD",
        help="compare the work tree with where this branch forked from REV (default: HEAD)",
    )
    scope.add_argument("--staged", action="store_true", help="compare the index with HEAD (for a pre-commit hook)")
    parser.add_argument("--json", action="store_true", help="print the result as one JSON document")
    parser.add_argument("--format", choices=("text", "markdown"), default="text", help="how to print the impacts")
    parser.add_argument("--fail-on-broken", action="store_true", help="exit 1 when an impact is broken")


def run(args: argparse.Namespace, context: Context) -> int:
    if args.json and args.format != "text":
        print(f"{PROG}: --json and --format {args.format} cannot be combined", file=sys.stderr)
        return EXIT_USAGE
    if args.base.startswith("-"):
        print(f"{PROG}: --base {args.base!r} is not a revision", file=sys.stderr)
        return EXIT_USAGE
    head = RuntimeHead(context.repo_root, args.config, whole_reads=True)
    kind = "staged" if args.staged else "base"
    report = analyze(context.repo_root, context.config, kind, args.base, head, focus=True, gate=args.fail_on_broken)
    claimed = {i.claimed_file for i in report.impacts if i.fails and i.claimed_file is not None}
    if args.fail_on_broken:
        # The text is capped, so what fails comes first.
        report = replace(report, impacts=tuple(sorted(report.impacts, key=lambda i: (i.cls != "broken", not i.fails))))
        if args.staged and report.failing and unstaged_changes(context.repo_root, context.config, claimed):
            note = _note("unstaged_changes_present", "unstaged changes present; not failing")
            report = replace(report, limitations=(*report.limitations, note), unstaged_present=True)
    print_report(report, args, sys.stdout, sys.stderr)
    return EXIT_BROKEN if args.fail_on_broken and report.failing and not report.unstaged_present else EXIT_OK


def unstaged_changes(repo_root: Path, config: Config, claimed: AbstractSet[str] = frozenset()) -> bool:
    """Whether the work tree holds a change under the docs or the code roots that the index lacks, or (for a
    captured app) to the lock, which can make the captured table stale: so ``--staged --fail-on-broken``
    does not fail while the lock has an unstaged edit. Outside those roots only the files of ``claimed``, those
    of the file claims the check fails for, count.
    """
    changes = git_history.changed_files(repo_root, Scope("unstaged"))
    relevance = Relevance(config)
    read, unlisted = read_through(repo_root, config, relevance, (change.path for change in changes or ()))
    return unlisted is not None or any(
        relevance.relevant(change) or change.path in read or not claimed.isdisjoint(change.paths)
        for change in changes or ()
    )


def _base_routes_unavailable(why: str) -> dict[str, Any]:
    return _note("base_routes_unavailable", f"{why}, so a failing route mention is broken only as new text")


def _note(kind: str, message: str, file: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "file": file, "message": message}


def resolve_scope(repo_root: Path, kind: str, rev: str) -> tuple[Scope | None, dict[str, Any] | None]:
    """The scope to measure, or the ``history_unavailable`` limitation that says why there is none."""
    if kind == "staged":
        base = git_history.head_commit(repo_root)
        if base is None:
            return None, _note(
                "history_unavailable", "the repository has no commit yet, so there is nothing to compare"
            )
        return Scope("staged", base), None
    base = git_history.resolve_base(repo_root, rev)
    if base is not None:
        if rev == "HEAD" or not git_history.partial_clone(repo_root):
            return Scope("base", base), None
        lacking = git_history.lacks_objects(repo_root, base)
        if lacking is False:
            return Scope("base", base), None
        if lacking is None:
            message = (
                f"git could not check whether this partial clone holds the files of the base {rev!r}, "
                "so the change cannot be measured"
            )
        else:
            message = (
                f"the base {rev!r} has files this partial clone has not downloaded, so the change cannot be "
                "measured; download them (git backfill) or use a full clone"
            )
        return None, _note("history_unavailable", message)
    if git_history.history_state(repo_root) == "shallow":
        message = (
            f"the base {rev!r} is not in this shallow clone, so the change cannot be measured; "
            "fetch the full history (git fetch --unshallow, or fetch-depth: 0 in CI)"
        )
    else:
        message = (
            f"no common commit of {rev!r} and HEAD was found, so the change cannot be measured; "
            "name an existing commit with --base REV"
        )
    return None, _note("history_unavailable", message)


def _head_scope(repo_root: Path, kind: str) -> tuple[Scope | None, dict[str, Any] | None, list[FileChange] | None]:
    """The scope against ``HEAD`` (the base of an unqualified run and of ``--staged``), with its changes, read
    while ``HEAD`` itself is resolved: the changes name ``HEAD`` and need not wait for its commit.
    """
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(git_history.changed_files, repo_root, Scope("staged" if kind == "staged" else "base", "HEAD"))
        scope, missing = resolve_scope(repo_root, kind, "HEAD")
        listed = job.result()
    return scope, missing, listed


def analyze(
    repo_root: Path,
    config: Config,
    kind: str,
    rev: str,
    head: Head,
    *,
    changes: Sequence[FileChange] | None = None,
    broken_only: bool = False,
    base_commit: str | None = None,
    focus: bool = False,
    gate: bool = False,
) -> ImpactReport:
    """The impacts of one change. ``changes`` replaces the files git lists (a
    caller that tracks a session filters them first). ``broken_only`` lists only
    ``broken`` impacts, and does not check the docs that only name a definition
    whose declaration changed, which can be ``changed`` and never ``broken``.
    ``base_commit`` is compared with as it is, in place of where ``rev`` forked
    from ``HEAD`` (a session's start, which no branch contains). With ``focus``
    a change of docs alone resolves only the references it can touch (``_Analysis._focus``):
    the impacts stay the same, and so do the limitations with a ``RuntimeHead`` that has
    ``whole_reads``; without it a limitation of a reference left out is not listed.
    ``gate``: the caller fails on what is broken, so a doc that held the text does not excuse a name in a
    JSON file an agent runs.
    """
    if base_commit is not None:
        scope, missing, listed = Scope("base", base_commit), None, None
    elif changes is None and (kind == "staged" or rev == "HEAD"):
        scope, missing, listed = _head_scope(repo_root, kind)
    else:
        scope, missing = resolve_scope(repo_root, kind, rev)
        listed = None
    if scope is None or missing is not None:
        return ImpactReport(kind, None, limitations=(missing,) if missing else ())
    if changes is not None:
        listed = list(changes)
    elif listed is None:
        listed = git_history.changed_files(repo_root, scope)
    if listed is None:
        message = "git could not list the changes"
        return ImpactReport(kind, scope.base, limitations=(_note("history_unavailable", message),))
    listed = git_history.flag_chance_renames(repo_root, scope, listed)
    relevance = Relevance(config)
    read, why = read_through(repo_root, config, relevance, (change.path for change in listed))
    unlisted = () if why is None else (_note("analysis_unavailable", why),)
    # A code file anywhere may have lost a name a doc puts in it; an added one had none.
    relevant = [
        change
        for change in listed
        if relevance.relevant(change) or change.path in read or (change.status != "A" and is_claim_file(change.path))
    ]
    if not relevant:
        return ImpactReport(kind, scope.base, limitations=unlisted)
    analysis = _Analysis(
        repo_root,
        config,
        scope,
        head,
        relevance,
        relevant,
        broken_only=broken_only,
        focused=focus,
        read_through=read,
        gate=gate,
    )
    report = analysis.run(kind)
    # The search for candidates lists the files too, and says so itself.
    report = replace(report, limitations=(*report.limitations, *(n for n in unlisted if n not in report.limitations)))
    skipped = sum(1 for change in listed if change.unpaired)
    if not skipped:
        return report
    deleted = sum(1 for change in listed if change.status == "D")
    message = (
        f"move pairing skipped ({deleted} deleted × {skipped} new files); failures in new docs are not marked broken"
    )
    return replace(report, limitations=(*report.limitations, _note("move_pairing_skipped", message)))


def _identifier_words(delta: CodeDelta, changed: Iterable[Definition]) -> set[str]:
    # A go pattern (`./...`) names no changed directory, and an alias need not name a package, so a
    # cargo or go change looks at every doc that runs the tool.
    commands = {
        c.runner.split()[0] if c.runner.startswith(("cargo", "go", "just", "task")) else c.name for c in delta.commands
    }
    return {d.name for d in delta.removed} | {d.name for d in changed} | commands


def _namespace_parts(mention: CommandMention) -> tuple[str, ...]:
    """The parts of a namespaced just or task name: ``a::b`` or ``a:b`` and the module words before a
    just recipe each name a declaration of their own file.
    """
    separator = "::" if mention.runner == "just" else ":"
    return (*mention.args, *mention.name.split(separator))


def _route_terms(fragments: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for fragment in fragments:
        segments = [s for s in fragment.split("/") if s and "{" not in s and not s.startswith((":", "<", "["))]
        long = [s for s in segments if len(s) >= _MIN_SEGMENT]
        if long:
            out.add(max(long, key=len))
    return out


def _unnamed_routes(delta: CodeDelta) -> list[Definition]:
    """The base definitions the change redeclared or removed that serve a route whose path gives no segment
    to tell it by (a parameter alone, short words, a constant): the mounted path holds what a doc writes.
    """
    now = {(file, d.key): d.decorators for file, definitions in delta.head.items() for d in definitions}
    before = [
        d for file, definitions in delta.base.items() for d in definitions if now.get((file, d.key)) != d.decorators
    ]
    return [
        d
        for d in (*before, *delta.removed)
        if _route_count(d) > len(d.routes) or any(not _route_terms((path,)) for _, path in d.routes)
    ]


def _redeclares_route(delta: CodeDelta) -> bool:
    """Whether a route path was removed, or the decorators of a route handler changed."""
    # `_unnamed_routes` holds a handler that left its file, which `delta.removed` leaves out as moved.
    if delta.fragments or _unnamed_routes(delta) or any(_route_count(d) for d in delta.removed):
        return True
    for file, definitions in delta.head.items():
        before: dict[tuple[str | None, str], Definition] = {}
        for definition in delta.base.get(file, ()):
            before.setdefault(definition.key, definition)
        if any(
            d.key in before
            and before[d.key].decorators != d.decorators
            and (_route_count(before[d.key]) or _route_count(d))
            for d in definitions
        ):
            return True
    return False


def _route_mention_patterns() -> tuple[tuple[str, bool], ...]:
    """``(pattern, ignore case)``: a doc with a route mention holds one of them on some line. A method and a
    path, a code span opening with a path, or an upper-case method that markup, a link or a line break parts
    from its path.
    """
    from stack_intel.doc_rules import ROUTE_METHODS

    plain = "|".join(ROUTE_METHODS)
    return (
        (rf"({plain})[[:blank:]]+(\.\.\.|…)?/|`[[:blank:]]*(\.\.\.|…)?/", True),
        (rf"({plain}|WEBSOCKET)[^[:alnum:]]*(/|$)", False),
    )


def _may_declare_route(path: Path) -> bool:
    """A file that cannot be read or parsed may declare one. A dangling symlink, an editor's lock, holds nothing."""
    if not path.is_file():
        return False
    try:
        source = path.read_bytes()
        ast.parse(source)
    except OSError, SyntaxError, ValueError:
        return True
    return _DECLARES_ROUTE.search(source) is not None


def _intersects(header: range, lines: Iterable[range]) -> bool:
    return any(line.start < header.stop and header.start < line.stop for line in lines)


_BaseRow = tuple[str, tuple[str, ...], str, str, str]  # method, segments, path, file, handler
_DECLARES_ROUTE = re.compile(
    rb"@[\w.]+\.(?:get|post|put|patch|delete|head|options|trace|websocket|api_route|route)\("
    rb"|\.add_(?:api_)?(?:websocket_)?route\(|\b(?:APIRouter|FastAPI)\("
)
_ROUTER_REGISTRATIONS = frozenset({"opaque_router_call", "unresolved_include"})


class _Analysis:
    def __init__(
        self,
        repo_root: Path,
        config: Config,
        scope: Scope,
        head: Head,
        relevance: Relevance,
        changes: list[FileChange],
        *,
        broken_only: bool = False,
        focused: bool = False,
        read_through: Mapping[str, Sequence[str]] | None = None,
        gate: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.config = config
        self.scope = scope
        self.head = head
        self.relevance = relevance
        self.changes = changes
        self.broken_only = broken_only
        self.focused = focused
        self.read_through = read_through or {}
        self.gate = gate
        self.limitations: list[dict[str, Any]] = []
        self.claiming: dict[str, dict[tuple[int, str], str]] = {}
        # The lines the change wrote itself, by doc, and the docs that are a symlink to another file.
        self.wrote: dict[str, tuple[range, ...]] = {}
        self.linked: dict[str, str] = {}
        self._unnamed: list[tuple[str, str]] | None = None

    @functools.cached_property
    def claimed(self) -> dict[str, tuple[str, set[str]]]:
        """``{file: (its path at the base, the names it held there and holds no longer)}`` of the changed files a
        doc may put a name in that lost one, by their current path. Left out: an added file, a rename git may have
        paired by chance, whose old path is not known to be its own, and a deleted file, whose path fails by
        itself unless it was written short and now leads to another file (a blind spot).
        """
        from stack_intel.file_reads import read_regular_text

        changed = {
            change.old_path or change.path: change
            for change in self.changes
            if change.status not in ("A", "D") and is_claim_file(change.path)
        }
        found: dict[str, tuple[str, set[str]]] = {}
        for old, data in git_history.blob_contents(self.repo_root, self.scope.base or "", sorted(changed)).items():
            change = changed[old]
            if change.chance:
                continue
            path = change.path
            try:
                now = read_regular_text(self.repo_root / path, self.repo_root, errors="replace")
            except OSError:
                continue
            if lost := held_names(data.decode("utf-8", "replace")) - held_names(now):
                found[path] = (old, lost)
        return found

    @functools.cached_property
    def base_routes(self) -> BaseRoutes | None:
        """The routes the app served at the base; None when they cannot be read."""
        from stack_intel.doc_impact_facts import BaseBuildError, base_routes

        backend = self.config.backend
        if backend is None or backend.source == "capture":
            return None
        error = ""
        try:
            found = base_routes(self.repo_root, backend, self.scope.base or "", self.head.backend_at(backend))
        except BaseBuildError as exc:
            found, error = None, f" ({type(exc.__cause__).__name__})"
        except git_history.GitError as exc:
            found = None
            self.limitations.append(_note("analysis_unavailable", str(exc)))
        if found is None:
            self.limitations.append(_base_routes_unavailable(f"the routes at the base could not be analyzed{error}"))
        return found

    def unnamed_served(self, delta: CodeDelta) -> list[tuple[str, str]]:
        """``(method, path)`` of the base routes of the handlers ``_unnamed_routes`` gives: their words are
        a prefix declared elsewhere, so only the mounted path holds them.
        """
        if self._unnamed is None:
            handlers = {(d.file, name) for d in _unnamed_routes(delta) for name in (d.name, d.qualified)}
            found = self.base_routes if handlers else None
            self._unnamed = [
                (method, path)
                for method, path, file, handler in (found.served if found is not None else ())
                if (file, handler) in handlers
            ]
        return self._unnamed

    def run(self, kind: str) -> ImpactReport:
        from stack_intel.doc_impact_facts import code_delta, touches_cargo_or_go

        changes = self.changes
        base = self.scope.base or ""
        written = [
            c for c in changes if c.status != "D" and (self.relevance.is_doc(c.path) or c.path in self.read_through)
        ]
        source = [
            c
            for c in changes
            if any(self.relevance.is_code(p) or is_definition_file(p) for p in c.paths)
            or any(touches_cargo_or_go(p) for p in c.paths)
        ]
        lines: dict[str, tuple[range, ...]] = {}
        try:
            lines = git_history.changed_lines(self.repo_root, self.scope, [*written, *source])
            self.wrote = dict(lines) if self.broken_only else self._own_lines(written, lines)
        except git_history.GitError as exc:
            self.limitations.append(_note("analysis_unavailable", str(exc)))
        docs: list[FileChange] = []
        for change in written:
            if (read_as := self.read_through.get(change.path)) is None:
                docs.append(change)
                continue
            for doc in read_as:
                docs.append(change if doc == change.path else change._replace(path=doc, old_path=None))
                lines[doc] = lines.get(change.path, ())
                self.wrote[doc] = self.wrote.get(change.path, ())
        delta = code_delta(self.repo_root, self.config, source, base, self.head.facts_cache)
        self.limitations.extend(delta.limitations)
        changed = [d for defs in delta.head.values() for d in defs if _intersects(d.header, lines.get(d.file, ()))]
        candidates = self._candidates([c.path for c in docs], delta, changed, changes)
        for doc, target in self.linked.items():
            self.wrote.setdefault(doc, self.wrote.get(target, ()))
        if not candidates:
            self._note_captured_routes(self._captured_stale())
            return ImpactReport(kind, self.scope.base, limitations=tuple(self.limitations))
        focus = self._focus(docs, source, lines) if self.focused else None
        own = [d for d in changed if _intersects(d.own, lines.get(d.file, ()))]
        impacts = self._classify(candidates, docs, lines, delta, own, focus)
        if self.broken_only:
            impacts = [impact for impact in impacts if impact.cls == "broken"]
        return ImpactReport(kind, self.scope.base, tuple(impacts), tuple(self.limitations))

    def _own_lines(
        self, docs: Sequence[FileChange], lines: Mapping[str, tuple[range, ...]]
    ) -> dict[str, tuple[range, ...]]:
        """Those of ``lines`` that are the change's own: while a merge waits for its commit, a line is added
        against ``HEAD`` also where a merged side wrote it, and that side's copy tells.
        """
        own = dict(lines)
        paths = {change.path for change in docs}
        for commit in git_history.merge_heads(self.repo_root):
            # Listed against that side: a doc this side renamed has another name there.
            scope = replace(self.scope, base=commit)
            if (listed := git_history.changed_files(self.repo_root, scope)) is None:
                raise git_history.GitError("git could not say which lines changed")
            theirs = git_history.changed_lines(self.repo_root, scope, [c for c in listed if c.path in paths])
            own = {
                path: tuple(
                    shared
                    for one in found
                    for other in theirs.get(path, ())
                    if (shared := range(max(one.start, other.start), min(one.stop, other.stop)))
                )
                for path, found in own.items()
            }
        return own

    def _focus(
        self, docs: Sequence[FileChange], source: Sequence[FileChange], lines: Mapping[str, tuple[range, ...]]
    ) -> dict[str, tuple[range, ...]] | None:
        """The lines to resolve in each changed doc when the change is docs written or edited and nothing
        else, None for any other change. With no code or definition file changed and no path deleted or
        renamed, nothing was removed, moved or redeclared, so a reference is an impact in two ways only:
        it fails on a line the change wrote (``_on_changed_line``), or it is a link whose anchor an edited
        doc lost (``_through_target``). The head report need resolve only those lines and the links.
        """
        if source or self.claiming or any(change.status in ("D", "R") for change in self.changes):
            return None
        return {change.path: lines.get(change.path, ()) for change in docs}

    def _terms(
        self, delta: CodeDelta, changed: Iterable[Definition], changes: Iterable[FileChange]
    ) -> tuple[set[str], set[str]]:
        """``(identifiers, literals)`` a doc that is touched by the change would hold. A changed
        definition's name only makes a reference ``changed``; its route paths can make one ``broken``.
        """
        words = _identifier_words(delta, () if self.broken_only else changed)
        literals = _route_terms(delta.fragments)
        literals |= _route_terms(path for _, path in self.unnamed_served(delta))
        for definition in changed:
            literals |= _route_terms(definition.paths)
        for change in changes:
            if change.status in ("D", "R"):
                old = change.old_path or change.path
                literals.update((old, posixpath.basename(old)))
                if old.endswith(".py"):
                    # An import writes the module with dots.
                    literals.add(".".join(old.removesuffix(".py").removesuffix("/__init__").split("/")[-2:]))
                parent = posixpath.dirname(old)
                while parent and not _holds_a_file(self.repo_root / parent):
                    # A relative link writes a folder by its own name alone.
                    literals.update((parent, posixpath.basename(parent)))
                    parent = posixpath.dirname(parent)
            read_as = self.read_through.get(change.path, ())
            if self.relevance.is_doc(change.path) or read_as:
                literals.update(posixpath.basename(path) for path in (change.path, *read_as))
        return words, literals

    def _serves_wordless(self, delta: CodeDelta) -> bool:
        """Whether a redeclared route's path, as a doc may write it, has no word to search by."""
        if not (served := self.unnamed_served(delta)):
            return False
        # Imported here: a change that redeclares no route does not load the docs rules.
        from stack_intel.doc_rules import route_path_variants

        prefixes = self.config.docs.route_prefixes if self.config.docs else ()
        return any(
            not _route_terms((written,)) for _, path in served for written in route_path_variants(path, prefixes)
        )

    def _candidates(
        self, changed_docs: list[str], delta: CodeDelta, changed: list[Definition], changes: list[FileChange]
    ) -> list[str]:
        words, literals = self._terms(delta, changed, changes)
        # A redeclared route can break a mention in a doc told only by a name; a changed name alone cannot.
        handlers = {d.name for d in changed} - words if self.broken_only and _redeclares_route(delta) else set()
        # A removed prefix or `add_api_route` path is a fragment: no handler's decorators hold it. An edited
        # handler's path only makes a mention `changed`.
        edited = () if self.broken_only else tuple(path for definition in changed for path in definition.paths)
        # Unmounted or re-pointed routes give no path to search by either.
        wordless = (
            delta.rewired
            or self._serves_wordless(delta)
            or any(not _route_terms((path,)) for path in (*delta.fragments, *edited))
        )
        found = set(changed_docs)
        if not words and not literals and not handlers and not wordless and not self.claimed:
            return sorted(found)
        from stack_intel.repo_files import RepoFilesError

        try:
            searched = _searched_docs(self.repo_root, self.config, self.relevance)
        except RepoFilesError as exc:
            self.limitations.append(_note("analysis_unavailable", str(exc)))
            return []
        narrow = len(words) + len(literals) + len(handlers) <= _MAX_TERMS
        for owner, files in searched.items():
            matched = (
                self._matching(words, literals, handlers, self.repo_root / owner, sorted(files), wordless=wordless)
                if narrow
                else None
            )
            for path in files if matched is None else matched:
                # `git grep` also names the files under a doc that a directory replaced on disk.
                found.update(files.get(path, ()))
            for inner, docs in files.items():
                target = f"{owner}/{inner}" if owner else inner
                self.linked.update((doc, target) for doc in docs if doc != target)
            self.claiming.update(self._claiming(self.repo_root / owner, files))
        return sorted(found.union(self.claiming))

    def _claiming(self, repository: Path, files: Mapping[str, Sequence[str]]) -> dict[str, dict[tuple[int, str], str]]:
        """``{doc: {(line, text): path as written}}`` of the strong file claims in ``files`` of a name that left a
        file of the base name the claim writes: the only claims the change can have made false.
        """
        if not self.claimed:
            return {}
        gone = {(posixpath.basename(path), name) for path, (_, lost) in self.claimed.items() for name in lost}
        bases, names = {base for base, _ in gone}, {name for _, name in gone}
        holding = self._matching(set(), bases, set(), repository, sorted(files), wordless=False)
        if holding is not None and len(names) <= _MAX_TERMS:
            holding = self._matching(names, set(), set(), repository, sorted(holding), wordless=False)
        if holding is not None and not holding:
            return {}
        from stack_intel.doc_claims import STRONG_FORMS, last_identifier
        from stack_intel.markdown_facts import read_doc_facts

        claiming: dict[str, dict[tuple[int, str], str]] = {}
        for file in files if holding is None else holding:
            facts = read_doc_facts(repository / file, file)[0]
            claims = {
                (claim.line, claim.text): claim.path
                for claim in (facts.file_claims if facts is not None else ())
                if claim.form in STRONG_FORMS and (posixpath.basename(claim.path), last_identifier(claim.name)) in gone
            }
            if claims:
                claiming.update(dict.fromkeys(files.get(file, ()), claims))
        return claiming

    def _matching(
        self,
        words: set[str],
        literals: set[str],
        handlers: set[str],
        repository: Path,
        files: list[str],
        *,
        wordless: bool,
    ) -> set[str] | None:
        """Those of ``files`` holding a term; None when the search fails."""
        found: set[str] = set()
        if handlers:
            naming = self._grep(repository, sorted(handlers), files, whole_words=True)
            if naming is None:
                return None
            routed = self._writing_routes(repository, sorted(naming))
            if routed is None:
                return None
            found |= routed
        # A route with no word to search by is one any route mention may mean.
        if wordless:
            routed = self._writing_routes(repository, files)
            if routed is None:
                return None
            found |= routed
        for terms, whole_words in ((sorted(words), True), (sorted(literals), False)):
            for start in range(0, len(terms), _GREP_CHUNK):
                matched = self._grep(repository, terms[start : start + _GREP_CHUNK], files, whole_words=whole_words)
                if matched is None:
                    return None
                found |= matched
        return found

    def _writing_routes(self, repository: Path, docs: Sequence[str]) -> set[str] | None:
        """Those of ``docs`` with a route mention, None when the search fails."""
        found: set[str] = set()
        for pattern, ignore_case in _route_mention_patterns():
            matched = self._grep(repository, [pattern], docs, regex=True, ignore_case=ignore_case)
            if matched is None:
                return None
            found |= matched
        return found

    def _grep(
        self,
        repository: Path,
        terms: Sequence[str],
        docs: Sequence[str],
        *,
        whole_words: bool = False,
        regex: bool = False,
        ignore_case: bool = False,
    ) -> set[str] | None:
        if not terms or not docs:
            return set()
        syntax = ["-E" if regex else "-F", *(["-i"] if ignore_case else [])]
        # `docs` is listed already: `--untracked` alone would drop a tracked one that .gitignore also matches.
        argv = ["--literal-pathspecs", "grep", "--no-color", "-l", "-z", *syntax, "-I", "--untracked"]
        argv.append("--no-exclude-standard")
        if whole_words:
            argv.append("-w")
        for term in terms:
            argv += ["-e", term]
        found: set[str] = set()
        for start in range(0, len(docs), _PATH_CHUNK):
            code, out = git_history.git_bytes(repository, *argv, "--", *docs[start : start + _PATH_CHUNK])
            if code not in (0, 1):
                return None
            found.update(item.decode("utf-8", "surrogateescape") for item in out.split(b"\0") if item)
        return found

    def _classify(
        self,
        candidates: Sequence[str],
        docs: Sequence[FileChange],
        lines: dict[str, tuple[range, ...]],
        delta: CodeDelta,
        changed: Sequence[Definition],
        focus: Mapping[str, Sequence[range]] | None = None,
    ) -> list[Impact]:
        from stack_intel.analysis_runtime import AnalysisFailed
        from stack_intel.config import NotConfigured
        from stack_intel.doc_refs import Loaded

        wanted = Loaded(
            routes=not self.broken_only or self._may_break_a_route(candidates, lines, delta),
            symbols=not self.broken_only or self._may_break_a_symbol(candidates, lines, delta),
        )
        try:
            # The symbol rows are read only to confirm a removed definition (`_confirmed_removals`, `_removal`).
            result = self.head.report(
                candidates,
                lines=focus,
                symbols=bool(delta.removed),
                wanted=wanted,
                history_for=self._listable(lines, delta) if self.broken_only else None,
            )
        except NotConfigured:
            return []
        except AnalysisFailed as exc:
            self.limitations.append(_note("analysis_unavailable", exc.message))
            return []
        stale = next(
            (lim["message"] for lim in result.report.route_limitations if lim.get("kind") == ROUTES_CAPTURE_STALE),
            None,
        )
        self._note_captured_routes(stale)
        self.limitations.extend(
            _note(problem.kind, why_no_app([problem.as_dict()], named=False) or problem.message, problem.file)
            for problem in result.report.problems
            # Route mentions under an app that did not resolve are unchecked, not unaffected.
            if problem.kind in (UNTRACKED_CODE_FILE, "unresolved_app")
        )
        return _Classifier(self, result, candidates, docs, lines, delta, changed).impacts()

    def _listable(self, lines: Mapping[str, tuple[range, ...]], delta: CodeDelta) -> Callable[[Draft], bool]:
        """Which failing references a report of broken impacts alone may list with a fix git history
        words: one on a line the change wrote, or one that names what the change removed or moved.
        """
        from stack_intel.doc_rules import last_part

        removed = {definition.name for definition in delta.removed}
        gone = [change.old_path or change.path for change in self.changes if change.status in ("D", "R")]
        # A link a doc's move broke names, from its new directory, nothing the change removed.
        moved_docs = {change.path for change in self.changes if change.status == "R"}

        def listable(draft: Draft) -> bool:
            if any(draft.line in span for span in lines.get(draft.doc, ())):
                return True
            if draft.kind == "link" and draft.doc in moved_docs:
                return True
            target = (draft.target or draft.text).removeprefix("./")
            if draft.kind == "symbol":
                return last_part(target) in removed
            return any(p == target or p.endswith("/" + target) or p.startswith(target + "/") for p in gone)

        return listable

    def _may_break_a_route(
        self, candidates: Sequence[str], lines: Mapping[str, tuple[range, ...]], delta: CodeDelta
    ) -> bool:
        """Whether ``_Classifier._impact`` can find a route reference ``broken``, so a report of broken
        impacts alone needs the routes. A failing route mention is broken in these ways: a route path the
        change removed fits it (``_removal``, from ``delta.fragments``), its line is one the change wrote
        (``_on_changed_line``), the decorators of a definition that serves it changed (``_through_target``),
        or the base served it (``_lost_route``, which needs ``delta.rewired`` for a route of the app).
        When none can hold, leaving the route references out of the head report lists the same impacts. A report
        of broken impacts alone still reads no doc for a part of a prefix held in a name (``f"/{V}"``).
        """
        if delta.fragments or delta.rewired or _unnamed_routes(delta) or any(lines.get(doc) for doc in candidates):
            return True
        for file, definitions in delta.head.items():
            before: dict[tuple[str | None, str], str] = {}
            for definition in delta.base.get(file, ()):
                before.setdefault(definition.key, definition.decorators)
            if any(d.key in before and before[d.key] != d.decorators for d in definitions):
                return True
        return False

    def _may_break_a_symbol(
        self, candidates: Sequence[str], lines: Mapping[str, tuple[range, ...]], delta: CodeDelta
    ) -> bool:
        """Whether ``_Classifier._impact`` can find a symbol reference or a file claim ``broken``: only through
        ``_removal``, which needs a removed definition, through ``_dropped_claim``, which needs a doc in
        ``claiming``, or on a line the change wrote (``_on_changed_line``).
        """
        return bool(delta.removed or self.claiming) or any(lines.get(doc) for doc in candidates)

    def _captured_stale(self) -> str | None:
        """Why a captured app's table is stale, when the change edits the lock and no analysis ran to say:
        the lock is no input of ``is_input``, since a lock change makes the table stale or leaves it fresh.
        """
        backend = self.config.backend
        if backend is None or backend.source != "capture" or backend.lock is None:
            return None
        if not any(path == backend.lock for change in self.changes for path in change.paths):
            return None
        from stack_intel import app_routes
        from stack_intel.repo_files import RepoFilesError, list_repo_files

        try:
            visible = list_repo_files(self.repo_root).files
        except RepoFilesError as exc:
            return str(exc)
        return app_routes.load(self.repo_root, backend, app_routes.WorkTree(self.repo_root, visible)).stale

    def _note_captured_routes(self, stale: str | None) -> None:
        """A captured app's routes are a committed table, not the code: say so whenever the table is
        stale or the change edits what it was captured from, so no route impact is ever implied absent.
        """
        backend = self.config.backend
        if backend is None or backend.source != "capture" or backend.capture is None:
            return
        from stack_intel import app_routes

        table = backend.capture.file
        recorded = app_routes.recorded_inputs(self.repo_root, backend)
        if stale is not None:
            message = f"route mentions were not checked: {stale}"
        elif any(app_routes.is_input(path, backend, recorded) for change in self.changes for path in change.paths):
            message = (
                f"the routes come from the captured table {table}, and this change edits what it was captured "
                "from, so a route impact of the change may not be listed; run stack-intel capture --if-stale "
                "and doc-impact again"
            )
        else:
            return
        self.limitations.append(_note("routes_captured", message, table))


@dataclass(frozen=True)
class _Cause:
    """Why the change touches a reference. ``proof`` says whether the reference resolved at the base;
    when it did not or cannot tell, a failing reference is broken only as new text.
    """

    text: str
    fix: str | None
    proof: Callable[[], bool]


def _holds_a_file(path: Path) -> bool:
    """A file, or a folder with one in it: ``git mv`` leaves the folders above what it moved, empty."""
    return path.is_file() or any(found.is_file() for found in path.rglob("*"))


def _ends_as(path: str, tails: Sequence[str]) -> bool:
    return any(path == tail or path.endswith(f"/{tail}") for tail in tails)


class _Block(NamedTuple):
    """A listing or one diagram label: the folder its first line names, the folders it may be read from and
    how many of its entries the base must hold.
    """

    top: str
    entries: Sequence[Entry]
    starts: Sequence[str]
    need: int


class _Drawn(NamedTuple):
    """A doc's blocks that may name what the change removed, with its path at the base, its lines now and
    every folder a drawn path may still stand under, and its imports of removed modules with the file each was.
    """

    before: str
    lines: Sequence[str]
    facts: DocFacts
    roots: Sequence[str]
    blocks: Sequence[_Block]
    imports: Sequence[tuple[Entry, str]]


def _stands_as_module(place: Path) -> bool:
    """A file of this name with any ending (``.pyx``, a compiled or generated file git ignores), or a file in
    a folder of this name, which imports as a namespace package. ``__pycache__`` outlives the sources.
    """
    return any(found.is_file() for found in place.parent.glob(f"{place.name}.*")) or any(
        found.is_file() and "__pycache__" not in found.parts for found in place.rglob("*")
    )


def _import_fix(module: str, old: str, new: str, prefixes: Sequence[str]) -> str | None:
    """The dotted name of ``new`` from the import root that held ``module`` as ``old``; None where ``new`` is
    no module there.
    """
    held_at = old.removesuffix(".py").removesuffix("/__init__").removesuffix(module.replace(".", "/"))
    if not new.endswith(".py") or max((p for p in prefixes if new.startswith(p)), key=len) != held_at:
        return None
    parts = new.removeprefix(held_at).removesuffix(".py").removesuffix("/__init__").split("/")
    if not all(part.isidentifier() for part in parts):
        return None
    renamed = ".".join(parts)
    return f"renamed to {renamed}; point the mention at {renamed}"


def _read(start: str, top: str, entry: Entry) -> str:
    return posixpath.normpath(posixpath.join(start, top, entry.path))


def _drawn_fix(written: str, path: str, moved: str, *, sure: bool) -> str:
    """A drawn entry is read from the folders above it, so ``moved``, a repository path, can stand in its
    place only where the entry writes such a path.
    """
    name = written.rstrip("/").removeprefix("./")
    slash = "/" if written.endswith("/") else ""
    if name != path and posixpath.dirname(moved) != posixpath.dirname(path):
        if sure:
            return f"renamed to {moved}{slash}; move the entry there"
        return f"possibly renamed to {moved}{slash}; check, then move the entry there"
    new = moved if name == path else posixpath.join(posixpath.dirname(name), posixpath.basename(moved))
    if sure:
        return f"renamed to {new}{slash}; point the mention at {new}{slash}"
    return f"possibly renamed to {new}{slash}; check, then point the mention there"


def _text(path: Path) -> str | None:
    """A file of the work tree, read as ``_blob`` reads one at the base."""
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return None


def _go_subcommand(text: str) -> str | None:
    from stack_intel.doc_commands import subcommand

    return subcommand("go", text.split()[1:])


def _names_dir(written: str, directory: str) -> bool:
    """Whether a go package path as a doc writes it (``./cmd/x``, ``./...``, ``../a/b/...``, ``x.go``)
    may name ``directory``, read from any directory: its path ends that directory, or for a
    ``/...`` pattern, a directory above it.
    """
    path = written.removesuffix("...").rstrip("/") if written.endswith("...") else written
    if path.endswith(".go"):
        path = posixpath.dirname(path)
    parts = [part for part in path.split("/") if part not in ("", ".", "..")]
    tail = "/".join(parts)
    if written.endswith("..."):
        return not tail or f"/{tail}/" in f"/{directory}/"
    return directory == tail or directory.endswith("/" + tail) if tail else True


def _settled(*, value: bool) -> Callable[[], bool]:
    return lambda: value


def _preferred_makefiles(makefile: str) -> list[str]:
    """The paths beside ``makefile`` that make reads instead of it."""
    from stack_intel.make_targets import MAKEFILE_NAMES

    directory, name = posixpath.split(makefile)
    preferred = MAKEFILE_NAMES[: MAKEFILE_NAMES.index(name)] if name in MAKEFILE_NAMES else ()
    return [posixpath.join(directory, other) for other in preferred]


def _leads_to(doc: str, written: str, path: str) -> bool:
    """Whether ``written`` in ``doc`` can mean ``path``: it is the path, its end, or leads there from the doc."""
    written = posixpath.normpath(written)
    from_doc = posixpath.normpath(posixpath.join(posixpath.dirname(doc), written))
    return path in (written, from_doc) or path.endswith(f"/{written}")


@dataclass
class _Classifier:
    """Every way a reference becomes ``broken`` proves one of the two cases the rule allows: the
    reference resolved at the base (each ``_Cause.proof``, and ``_through_target``), or the change wrote
    its text and no doc or agent file held that text at the base (``_told_by_base_text``).
    """

    analysis: _Analysis
    result: DocReportResult
    candidates: Sequence[str]
    docs: Sequence[FileChange]
    lines: dict[str, tuple[range, ...]]
    delta: CodeDelta
    changed: Sequence[Definition]
    gone: dict[str, str | None] = field(init=False)
    moved_docs: dict[str, str] = field(init=False)
    chance_docs: set[str] = field(init=False)
    old_paths: dict[str, str] = field(init=False)
    added: set[str] = field(init=False)
    touched_files: set[str] = field(init=False)
    unpaired: set[str] = field(init=False)
    pending: list[Impact] = field(init=False)
    moved: list[Impact] = field(init=False)
    _blobs: dict[str, str | None] = field(init=False)
    _doc_lines: dict[str, list[str] | None] = field(init=False)
    _left_alone: dict[str, Sequence[Definition]] = field(init=False)
    _types: dict[str, str | None] = field(init=False)
    _folders: dict[str, tuple[str, bool] | None] = field(init=False)
    _routes: tuple[_BaseRow, ...] | None = field(init=False)
    _base_gaps: frozenset[tuple[object, ...]] = field(init=False)

    def __post_init__(self) -> None:
        self.gone = {}
        self.moved_docs = {}
        self.chance_docs = set()
        self.old_paths = {}
        self.added = set()
        self.touched_files = set()
        self.unpaired = {change.path for change in self.analysis.changes if change.unpaired}
        self.pending = []
        self.moved = []
        self._folders = {}
        self._blobs = {}
        self._doc_lines = {}
        self._left_alone = {}
        self._types = {}
        self._types_asked: set[str] = set()
        self._routes = None
        self._base_gaps = frozenset()
        for change in self.analysis.changes:
            self.touched_files.update(change.paths)
            self.touched_files.update(self.analysis.read_through.get(change.path, ()))
            if change.status == "D":
                self.gone[change.path] = None
            elif change.status == "A":
                self.added.add(change.path)
            elif change.status == "R" and change.old_path:
                self.gone[change.old_path] = None if change.chance else change.path
                self.old_paths[change.path] = change.old_path
                if self.analysis.relevance.is_doc(change.path) or change.path in self.analysis.read_through:
                    self.moved_docs[change.path] = change.old_path
                    if change.chance:
                        self.chance_docs.add(change.path)

    def impacts(self) -> list[Impact]:
        report = self.result.report
        by_name = self._by_name = dict[str, list[Any]]()
        for row in report.symbols:
            by_name.setdefault(row.name, []).append(row)
        removed = self._confirmed_removals(by_name)
        out: list[Impact] = []
        for doc in self.candidates:
            entry = report.docs.get(doc)
            if entry is None:
                continue
            for ref in entry.references:
                impact = self._impact(ref, removed, by_name)
                if impact is not None:
                    out.append(impact)
        out.extend(self._told_by_base_text())
        out.extend(self._drawn(out))
        out.sort(key=lambda i: (i.cls != "broken", i.doc, i.line, i.text))
        return out

    def _confirmed_removals(self, by_name: dict[str, list[Any]]) -> list[Definition]:
        """Removed definitions to match against references. The symbol index at the work tree confirms an
        indexed one: it has none with that name and container; a TypeScript one needs the frontend
        indexed. A definition of a file the index does not cover (a Python file under a skipped
        directory) is matched only by a reference that fails, which already proves the name is defined nowhere.
        """
        config = self.analysis.config
        typescript_indexed = config.frontend is not None and not self.result.frontend_problems
        out = []
        skipped = False
        for definition in self.delta.removed:
            if definition.file.endswith(TS_SUFFIXES) and not typescript_indexed:
                skipped = True
                continue
            if not definition.indexed or not any(
                row.container == definition.container for row in by_name.get(definition.name, ())
            ):
                out.append(definition)
        if skipped:
            self.analysis.limitations.append(
                _note(
                    "frontend_unavailable",
                    "frontend definitions were not indexed, so removed TypeScript definitions were not matched to docs",
                )
            )
        return out

    def _on_changed_line(self, doc: str, line: int) -> bool:
        return any(line in span for span in self.lines.get(doc, ()))

    @property
    def _base(self) -> str:
        return self.analysis.scope.base or ""

    def _blob(self, path: str) -> str | None:
        """The text ``path`` held at the base (a path as it was then), None when it held no file."""
        if path not in self._blobs:
            data = git_history.show(self.analysis.repo_root, self._base, path)
            self._blobs[path] = None if data is None else data.decode("utf-8", "replace")
        return self._blobs[path]

    def _type_at_base(self, path: str) -> str | None:
        if path not in self._types:
            self._types[path] = git_history.object_type(self.analysis.repo_root, self._base, path)
        return self._types[path]

    def _impact(self, ref: Reference, removed: Sequence[Definition], by_name: dict[str, list[Any]]) -> Impact | None:
        producers = (
            lambda: self._removal(ref, removed, by_name),
            lambda: self._vanished_path(ref),
            lambda: self._removed_command(ref),
            lambda: self._link_of_moved_doc(ref),
            lambda: self._dropped_claim(ref),
        )
        if (cause := self._lost_under_gap(ref)) is not None:
            return self._make(ref, "broken", cause.text, ref.fix)
        if (lost := self._skill_path(ref)) is not None:
            return lost
        if not ref.broken:
            from stack_intel.doc_rules import is_dunder

            # A doc's bare `__init__` means the idea or the package file, not one class's method.
            target = ref.target or ""
            if ref.kind == "symbol" and "." not in target and is_dunder(target):
                return None
            why = next((cause for produce in producers if (cause := produce()) is not None), None)
            if why is not None:
                return self._make(ref, "changed", why.text, None)
            # `broken_only` drops what is only changed, so it is not read for.
            moved = None if self.analysis.broken_only else self._changed_definition(ref)
            if moved is None:
                return None
            impact = self._make(ref, "changed", moved, None)
            if not self._on_changed_line(ref.doc, ref.line):
                return impact
            self.moved.append(impact)
            return None
        unproven: _Cause | None = None
        for produce in producers:
            cause = produce()
            if cause is None:
                continue
            if cause.proof():
                return self._make(ref, "broken", cause.text, cause.fix or ref.fix)
            unproven = unproven or cause
        if unproven is not None:
            self._pend(self._make(ref, "broken", unproven.text, unproven.fix or ref.fix))
            return None
        # A reworded line keeps its mention, which the new-text rule below would leave out as old.
        if self.delta.rewired and (lost := self._lost_route(ref)) is not None:
            return lost
        if self._on_changed_line(ref.doc, ref.line):
            self._pend(self._make(ref, "broken", ref.detail or "the reference was written by this change", ref.fix))
            return None
        found = self._through_target(ref) or self._removed_unnamed_route(ref)
        return found or self._lost_route(ref)

    def _skill_path(self, ref: Reference) -> Impact | None:
        """A skill may describe another project, so the docs check passes its missing paths. A file the change
        itself takes away, on a line the doc held while the file was there, was this repository's. Not so under
        a dot directory outside the skill's folder: a tool keeps its files at the same place in every project.
        """
        if ref.status != "not_checked" or ref.kind not in ("path", "link") or "/" not in ref.text:
            return None
        if ref.detail != "a skill may describe another project":
            return None
        root = self.analysis.repo_root
        paths = [ref.target or ""]
        if ref.kind == "path":
            from stack_intel.doc_rules import ALL_EXTENSIONS, ALL_FILE_NAMES, split_path_token

            if (parsed := split_path_token(ref.text, ALL_EXTENSIONS, ALL_FILE_NAMES)) is None:
                return None
            bases = ("", posixpath.dirname(ref.doc), *(r.prefix for r in self.result.report.config.path_roots))
            paths = [posixpath.normpath(posixpath.join(base, parsed.path)) for base in bases]
        if any((root / path).exists() for path in paths):
            return None
        own = re.match(r"(?:.*/)?skills/[^/]+/", ref.doc)
        paths = [path for path in paths if not in_dot_dir(path) or (own and path.startswith(own[0]))]
        if (path := next((path for path in paths if path in self.gone), None)) is None:
            return None
        from stack_intel.repo_files import list_repo_files

        # One untracked and ignored is still in this checkout's reach, only not in another's.
        if list_repo_files(root).ignored([path]):
            return None
        before = self._doc_at_base(ref.doc)
        held = None if before is None else self._blob(before)
        if held is None or self._line_of(ref.doc, ref.line) not in held.split("\n"):
            return None
        if (moved := self.gone[path]) is None:
            return self._make(ref, "broken", f"{path} was deleted", None)
        written = posixpath.relpath(moved, posixpath.dirname(ref.doc) or ".") if ref.kind == "link" else moved
        fix = f"renamed to {written}; point the mention at {written}"
        return self._make(ref, "broken", f"{path} was renamed to {moved}", fix)

    def _pend(self, impact: Impact) -> None:
        if impact.doc not in self.unpaired:
            self.pending.append(impact)

    def _make(self, ref: Reference, cls: str, cause: str, fix: str | None) -> Impact:
        written = any(ref.line in span for span in self.analysis.wrote.get(ref.doc, ())) and not self._runs(ref)
        claimed = (ref.target or "").rpartition("::")[0] or None if ref.kind == "file_claim" else None
        agent = is_agent_file(ref.doc)
        return Impact(ref.doc, ref.line, ref.kind, ref.text, cls, cause, fix, agent, written, claimed)

    def _runs(self, ref: Reference) -> bool:
        """Whether an agent runs what ``ref`` names instead of reading it, so that it is no sentence."""
        from stack_intel.agent_files import COMMANDS_DIR, skill_roots
        from stack_intel.agent_json import is_reference_file
        from stack_intel.config import AgentsConfig

        if is_reference_file(ref.doc):
            return True
        roots = (COMMANDS_DIR, *skill_roots(self.analysis.config.agents or AgentsConfig()))
        if not ref.doc.startswith(tuple(f"{posixpath.normpath(root)}/" for root in roots)):
            return False
        return any(ref.text in span for span in _RUN_SPAN.findall(self._line_of(ref.doc, ref.line) or ""))

    def _line_of(self, doc: str, line: int) -> str | None:
        if doc not in self._doc_lines:
            try:
                text = (self.analysis.repo_root / doc).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._doc_lines[doc] = None
            else:
                self._doc_lines[doc] = text.split("\n")
        lines = self._doc_lines[doc]
        return lines[line - 1] if lines is not None and 0 < line <= len(lines) else None

    def _told_by_base_text(self) -> list[Impact]:
        """What only the base's docs and agent files can tell, asked for every mention of the run at once. A
        ``pending`` failure is listed where the change wrote its text: its line holds the text as written (a
        link written percent-encoded is not, so it is dropped) and no such file held it, wherever it sits now
        (a paragraph moved or copied between docs keeps its old failures). Where the run fails (``gate``), only
        a JSON file an agent runs excuses a name in one: a doc that held the text never ran it. A ``moved``
        mention, ``changed`` on a changed line, is left out where the change wrote it, and listed where its text
        moved there.
        """
        from stack_intel.agent_json import is_reference_file

        read: list[Impact] = []
        run: list[Impact] = []
        for impact in self.pending:
            if impact.text in (self._line_of(impact.doc, impact.line) or ""):
                (run if self.analysis.gate and is_reference_file(impact.doc) else read).append(impact)
        texts = sorted({impact.text for impact in [*read, *self.moved]})
        ran_texts = sorted({impact.text for impact in run})
        held = self._held_at_base(texts) if texts else set()
        ran = self._held_at_base(ran_texts, by_agents=True) if ran_texts else set()
        if held is None or ran is None:
            why = "git could not say what the docs held at the base"
            self.analysis.limitations.append(_note("analysis_unavailable", why))
            return self.moved
        return [
            *(i for i in read if i.text not in held),
            *(i for i in run if i.text not in ran),
            *(i for i in self.moved if i.text in held),
        ]

    def _held_at_base(self, texts: Sequence[str], *, by_agents: bool = False) -> set[str] | None:
        """Which of ``texts`` a doc or agent file held at the base, with ``by_agents`` only the JSON files an
        agent runs; None when git cannot say.
        """
        from stack_intel.agent_json import reference_files

        repo_root, base = self.analysis.repo_root, self.analysis.scope.base
        if base is None:
            return None
        paths = git_history.files_holding(repo_root, base, texts)
        if paths is None:
            paths = git_history.tree_files(repo_root, base)
            if paths is None:
                return None
        if by_agents:
            docs = reference_files(paths)
        else:
            relevance, read = self.analysis.relevance, self.analysis.read_through
            found = {path for path in paths if relevance.is_doc(path) or path in read}
            # A file read under its new name was read under its old one, whatever led to it.
            found.update(
                {old for new, old in self.moved_docs.items() if new in read and new not in self.chance_docs}
                & set(paths)
            )
            gone = sorted(path for path in set(paths) & set(self.gone) - found if may_be_read(path))
            if gone:
                if (before := self._read_at_base(gone)) is None:
                    return None
                found.update(before)
            docs = sorted(found)
        contents = git_history.blob_contents(repo_root, base, docs)
        if len(contents) != len(docs):
            return None
        bodies = [data.decode("utf-8", "replace") for data in contents.values()]
        return {text for text in texts if any(text in body for body in bodies)}

    def _read_at_base(self, paths: Sequence[str]) -> set[str] | None:
        """Those of ``paths`` a doc was read from at the base: a symlink of a doc or of the Claude rules led
        to it, or an agent file imported it. None when git cannot say.
        """
        from stack_intel.agent_imports import committed, import_files, imported_paths, loaded, session_roots

        repo_root, base, relevance = self.analysis.repo_root, self.analysis.scope.base or "", self.analysis.relevance
        code, listing = git_history.git_bytes(repo_root, "ls-tree", "-r", "-z", base)
        if code != 0:
            return None
        entries = [entry.partition("\t") for entry in listing.decode("utf-8", "surrogateescape").split("\0") if entry]
        symlinks = {path for mode, _, path in entries if mode.startswith("120000")}
        files = {path for _, _, path in entries}
        importers = import_files(files)
        readers = sorted(symlinks.union(importers))
        contents = git_history.blob_contents(repo_root, base, readers)
        if len(contents) != len(readers):
            return None
        text = {path: data.decode("utf-8", "replace") for path, data in contents.items()}
        imported = {path for rel in importers for path in imported_paths(rel, text[rel])}

        known: dict[str, str | None] = dict(text)
        missed: set[str] = set()

        def blob(path: str) -> str | None:
            if path not in known:
                missed.add(path)
            return known.get(path)

        tree = committed(repo_root, files, {link: text[link] for link in symlinks}, blob)
        rules = f"{tree.real('.claude/rules') or '.claude/rules'}/"
        rules = sorted(p for p in files if p.startswith(rules) and p.endswith(".md"))
        start, later = session_roots(files)
        # One git call for each level of imports, not for each file.
        while True:
            walked = loaded(tree, start, rules, later)
            if not missed:
                break
            found = git_history.blob_contents(repo_root, base, sorted(missed))
            known.update({p: found[p].decode("utf-8", "replace") if p in found else None for p in missed})
            missed.clear()
        imported.update(walked, filter(None, map(tree.real, walked)))
        targets = imported.union(
            posixpath.normpath(posixpath.join(posixpath.dirname(link), text[link]))
            for link in symlinks
            if link in imported or relevance.is_doc(link) or f"{link}/".startswith(".claude/rules/")
        )
        return {path for path in paths if any(path == t or path.startswith(f"{t}/") for t in targets)}

    def _dropped_claim(self, ref: Reference) -> _Cause | None:
        """A claim that a name is in a file that held it at the base and holds it no longer."""
        written = self.analysis.claiming.get(ref.doc, {}).get((ref.line, ref.text))
        if written is None or ref.kind != "file_claim" or not ref.broken:
            return None
        path, _, name = (ref.target or "").rpartition("::")
        old, lost = self.analysis.claimed.get(path, (path, set()))
        # A renamed file held the name at the base for this claim only if the written path led to its old path.
        if name not in lost or (old != path and not _leads_to(ref.doc, written, old)):
            return None
        return _Cause(f"{name} is no longer in {path}", None, _settled(value=True))

    def _removal(self, ref: Reference, removed: Sequence[Definition], by_name: dict[str, list[Any]]) -> _Cause | None:
        from stack_intel.doc_rules import qualifiers_match

        if ref.kind == "symbol" and ref.target and not ref.defined_in:
            parts = ref.target.split(".")
            for definition in removed:
                if parts[-1] != definition.name or not (ref.broken or definition.indexed):
                    continue
                if not ref.broken and self._names_a_tool(ref, definition.file):
                    continue
                if len(parts) == 1:
                    if by_name.get(definition.name):
                        continue
                elif not qualifiers_match(
                    definition.container,
                    definition.file,
                    parts[:-1],
                    name=definition.name,
                    scope=definition.scope,
                    bindings=self.result.report.package_bindings,
                ):
                    continue
                # A bare name resolved at the base as a word of the code file that defined it; a
                # qualified one only through the symbol index, which lists the definition when indexed.
                cause = f"{definition.qualified} was removed from {definition.file}"
                return _Cause(cause, None, _settled(value=len(parts) == 1 or definition.indexed))
        return self._removed_route(ref) if ref.broken else None

    def _removed_route(self, ref: Reference) -> _Cause | None:
        from stack_intel.doc_rules import PARAM, backend_route_segments, mention_segments, route_tail

        if ref.kind == "route" and ref.route is not None and self.delta.fragments:
            path = ref.route[1]
            tail = route_tail(path)
            mention = mention_segments(path if tail is None else tail)
            prefixes = set(self.analysis.config.docs.route_prefixes) if self.analysis.config.docs else set()
            for fragment, file in self.delta.fragments.items():
                if fragment.rstrip("/") in prefixes:
                    continue
                parsed = backend_route_segments(fragment)
                literals = [s for s in parsed if s and not s.startswith("\0")]
                if not literals or (len(parsed) < 2 and len(literals[0]) < _MIN_SEGMENT + 1):
                    continue
                if any(_fits(mention, parsed, start, PARAM) for start in range(len(mention) - len(parsed) + 1)):
                    cause = f"the route path {fragment} was removed from {file}"
                    return _Cause(cause, None, lambda: self._served_at_base(ref))
        return None

    def _lost_under_gap(self, ref: Reference) -> _Cause | None:
        """A route the base served that nothing serves now, whose mention is only ``not_checked`` because
        part of the app was not read: broken unless the change may have handed it to that part.
        """
        if ref.kind != "route" or ref.status != "not_checked" or not ref.unread:
            return None
        # A frontend page that could not be read is no reason to look for a route.
        if not all(gap.partition(" ")[0] in problems.BACKEND_ROUTE_GAP_KINDS for gap in ref.unread):
            return None
        if not self._backend_touched:
            return None
        had = self._serving_at_base(ref)
        if not had or self._still_fits(ref) or self._untracked_route or any(self._may_be_hidden(row) for row in had):
            return None
        _, _, path, file, handler = had[0]
        return self._removed_route(ref) or _Cause(
            f"{path} was served by {handler} in {file}", None, _settled(value=True)
        )

    def _still_fits(self, ref: Reference) -> bool:
        """Whether something the app serves now could answer the mention, by a parameter, a catch-all or a
        StaticFiles mount: the docs check asks those only of a mention it found failing.
        """
        from stack_intel.doc_rules import (
            is_root_catch_all,
            match_segments,
            match_suffix,
            mention_segments,
            methods_compatible,
            route_path_variants,
            route_tail,
        )

        method, path = cast("tuple[str | None, str]", ref.route)
        report = self.result.report
        prefixes = report.config.route_prefixes
        tail = route_tail(path)
        variants = [mention_segments(v) for v in ([tail] if tail is not None else route_path_variants(path, prefixes))]
        match = match_suffix if tail is not None else match_segments
        for row in report.routes:
            if is_root_catch_all(row.segments, prefixes) and not methods_compatible(method, row.method):
                continue
            if any(match(variant, row.segments) is not None for variant in variants):
                return True
        return method in (None, "GET", "HEAD") and any(
            gap.get("static_files") is True for gap in report.route_limitations
        )

    def _may_be_hidden(self, row: _BaseRow) -> bool:
        """The route check's judgement, but for one gap: a router registration the change left as it was
        does not excuse the route by sharing its prefix, as it did not stop the base from serving it.
        """
        method, _, path, file, handler = row
        report = self.result.report
        covering = [gap for gap in self._head_gaps if route_judgement.covers(gap, method, route_judgement.shape(path))]
        if not covering:
            return True
        if any(
            self._head_gap_identities[id(gap)] not in self._base_gaps
            or (problems.hidden_under(gap) is not None and gap.get("kind") not in _ROUTER_REGISTRATIONS)
            for gap in covering
        ):
            return True
        mounted = {(row.file, row.handler) for row in report.routes}
        return route_judgement.within_reach(
            ((file, handler, method, path),),
            mounted,
            lambda: self._added[0],
            lambda: self._added[1],
            lambda: self._declared,
        )

    @functools.cached_property
    def _head_gaps(self) -> list[Mapping[str, Any]]:
        report = self.result.report
        return [gap for gap in (*report.route_limitations, *report.route_diagnostics) if problems.may_hide_routes(gap)]

    @functools.cached_property
    def _head_gap_identities(self) -> dict[int, tuple[object, ...]]:
        """``route_judgement.gap_identities`` of ``_head_gaps``, by each gap's ``id``."""
        identities = route_judgement.gap_identities(self.analysis.repo_root, self._head_gaps)
        return dict(zip(map(id, self._head_gaps), identities, strict=True))

    @functools.cached_property
    def _since_base(self) -> list[FileChange]:
        """Every change since the base, whatever part of it the caller asked about."""
        return git_history.changed_files(self.analysis.repo_root, Scope("base", self._base)) or []

    @functools.cached_property
    def _backend_touched(self) -> bool:
        """Whether the change holds a file the backend could be read from."""
        backend = self.analysis.config.backend
        assert backend is not None
        roots = (posixpath.normpath(backend.root), posixpath.normpath(backend.source_dir))
        return any(
            route_judgement.within(path, root) and not path.endswith((".md", *TS_SUFFIXES))
            for change in self._since_base
            for path in (change.path, change.old_path)
            if path
            for root in roots
        )

    @functools.cached_property
    def _untracked_route(self) -> bool:
        """Whether a Python file git does not track yet may declare a route: the analysis has not read it."""
        from stack_intel.repo_files import list_repo_files

        # Not the change list: the hooks read it from a copy of the index that holds the session's new files.
        listed = list_repo_files(self.analysis.repo_root)
        return any(
            path.endswith(PY_SUFFIXES) and not is_test_path(path) and _may_declare_route(self.analysis.repo_root / path)
            for path in listed.files - listed.tracked
        )

    @functools.cached_property
    def _declared(self) -> list[route_judgement.Declared]:
        root, backend = self.analysis.repo_root, self.analysis.config.backend
        assert backend is not None
        modified = [change.path for change in self._since_base if change.status == "M"]
        return route_judgement.declared_since(root, self._base, modified, backend)

    @functools.cached_property
    def _added(self) -> tuple[str, list[str]]:
        """What the change added that a mount could read: its lines, and its new files whole."""
        root, backend = self.analysis.repo_root, self.analysis.config.backend
        assert backend is not None
        added = [change.path for change in self._since_base if change.status in ("A", "R")]
        text = route_judgement.added_text(root, self._base, added, backend)
        return text, [route_judgement.text(root / path) for path in added]

    def _deleted_but_passed(self, ref: Reference) -> bool:
        """A tracked file in an ignored directory, deleted by the change, by its whole path. The docs check
        passes its mention as ignored by git, or as a file a build may make, or, with its directory
        gone, unread. ``changed``, never ``broken``: a commit that only untracks the file looks the same
        in another checkout.
        """
        from stack_intel.doc_resolvers import MAY_BE_GENERATED, NO_FIRST_DIRECTORY

        detail = ref.detail or ""
        passed = ref.status == "local_only" or detail == NO_FIRST_DIRECTORY or detail.endswith(MAY_BE_GENERATED)
        return passed and ref.target in self.gone

    def _vanished_path(self, ref: Reference) -> _Cause | None:
        if ref.kind not in ("path", "link") or not ref.target or not (ref.broken or self._deleted_but_passed(ref)):
            return None
        target = ref.target
        if target not in self.gone:
            tail = "/" + target.removeprefix("./")
            target = next((p for p in sorted(self.gone) if p.endswith(tail)), target)
        proof = (lambda: self._link_at_base(ref)) if ref.kind == "link" else (lambda: self._path_at_base(ref, target))
        folder, sure = target not in self.gone, True
        if not folder:
            moved = self.gone[target]
        else:
            root = self.analysis.repo_root
            if not any(is_under(p, target) for p in self.gone) or _holds_a_file(root / target):
                return None
            moved, sure = self._moved_folder(target) or (None, True)
        if moved is None:
            return _Cause(f"{target} was deleted", None, proof)
        written = posixpath.relpath(moved, posixpath.dirname(ref.doc) or ".") if ref.kind == "link" else moved
        home = self.result.report.config.home_key(ref.text) if ref.text.startswith("~/") else None
        if home is not None:
            from stack_intel.doc_rules import under_home_key

            written = under_home_key(home, moved)
        if folder and ref.text.split("#")[0].endswith("/"):
            written += "/"
        fix = f"renamed to {written}; point the mention at {written}"
        if not sure:
            fix = f"possibly renamed to {written}; check, then point the mention there"
        return _Cause(f"{target} was renamed to {moved}", fix, proof)

    def _drawn(self, listed: Sequence[Impact]) -> list[Impact]:
        """What folder listings and diagram labels name that the change took away: never a path that was not
        there at the base, nor on a line the doc did not hold then. Git is asked about no block that names
        nothing the change removed, and about the others in batches.
        """
        if not self.gone:
            return []
        lost = {str(path) for gone in self.gone for path in (PurePosixPath(gone), *PurePosixPath(gone).parents)}
        lost.discard(".")
        drawn = {doc: found for doc in self.candidates if (found := self._blocks(doc, lost)) is not None}
        if not drawn:
            return []
        self._load_drawn(drawn)
        told = {(impact.doc, impact.line) for impact in listed}
        taken = [
            (doc, entry, path)
            for doc, found in drawn.items()
            for entry, path in self._taken(found, lost)
            if (doc, entry.line) not in told
        ]
        if not taken:
            return []
        return [self._drawn_impact(draft) for draft in self._still_failing(drawn, taken)]

    def _blocks(self, doc: str, lost: AbstractSet[str]) -> _Drawn | None:
        """The drawn blocks of ``doc`` that name a path of ``lost`` and the imports of modules the change
        removed, None where there is neither.
        """
        from stack_intel import doc_listings
        from stack_intel.markdown_facts import doc_facts_from_text

        before = self._doc_at_base(doc)
        if before is None or (new := _text(self.analysis.repo_root / doc)) is None:
            return None
        if "```" not in new and "~~~" not in new:
            return None
        facts, _ = doc_facts_from_text(doc, new)
        if facts is None:
            return None
        here = posixpath.dirname(doc)
        roots = ("", here, *(root.prefix for root in self.result.report.config.path_roots))
        # A listing is read from the folder that held most of it, and only where that is two entries or more:
        # a tree of another project shares a name or two by chance.
        blocks = [_Block(top, entries, ("", here), 2) for top, entries in doc_listings.listings(facts.fences)]
        blocks += [_Block("", [entry], roots, 1) for entry in doc_listings.diagram_paths(facts.fences)]
        named = [
            block
            for block in blocks
            if any(_read(start, block.top, entry) in lost for start in block.starts for entry in block.entries)
        ]
        stands_under = (*roots, *map(str, PurePosixPath(doc).parents))
        imported = [
            (entry, old)
            for entry in doc_listings.imports(facts.fences)
            if (old := self._removed_module(entry.path)) is not None
        ]
        if not named and not imported:
            return None
        return _Drawn(before, new.splitlines(), facts, stands_under, named, imported)

    def _removed_module(self, module: str) -> str | None:
        """The file that was ``module``, a dotted import written as a path, and that the change removed or
        moved; None where no import root held it, or something that may still be the module stands.
        """
        tails = (f"{module}.py", f"{module}/__init__.py")
        # Before git is asked for the files.
        if not any(_ends_as(old, tails) for old in self.gone):
            return None
        places = [f"{root}{module}" for root in self._import_prefixes]
        files = [path for place in places for path in (f"{place}.py", f"{place}/__init__.py")]
        old = next((path for path in files if path in self.gone), None)
        if old is None or any(_stands_as_module(self.analysis.repo_root / place) for place in places):
            return None
        # A file under a root no config names, or one a sparse checkout keeps off the disk.
        left = (self._repo_files.files | self._repo_files.tracked) - self.gone.keys()
        if any(_ends_as(file, tails) or any(is_under(file, place) for place in places) for file in left):
            return None
        return old

    @functools.cached_property
    def _repo_files(self) -> RepoFiles:
        from stack_intel.repo_files import list_repo_files

        return list_repo_files(self.analysis.repo_root)

    @functools.cached_property
    def _import_prefixes(self) -> list[str]:
        from stack_intel.doc_refs import import_roots

        roots = import_roots(self.result.report.config, self._repo_files.tracked)
        return [posixpath.join(root, "") for root in roots]

    def _load_drawn(self, drawn: Mapping[str, _Drawn]) -> None:
        """The docs of ``drawn`` as they were and what their entries name there, each in one git process."""
        root = self.analysis.repo_root
        texts = [found.before for found in drawn.values() if found.before not in self._blobs]
        for path, data in git_history.blob_contents(root, self._base, texts).items():
            self._blobs[path] = data.decode("utf-8", "replace")
        named = {
            _read(start, block.top, entry)
            for found in drawn.values()
            for block in found.blocks
            for start in block.starts
            for entry in block.entries
        }
        # git fails the whole listing on a path that leaves the repository.
        outside = {path for path in named if path.partition("/")[0] in (".", "..")}
        self._types.update(dict.fromkeys(outside))
        unknown = sorted(named - self._types.keys())
        for start in range(0, len(unknown), _PATH_CHUNK):
            self._types.update(git_history.object_types(root, self._base, unknown[start : start + _PATH_CHUNK]))

    def _taken(self, drawn: _Drawn, lost: AbstractSet[str]) -> Iterator[tuple[Entry, str]]:
        """``(entry, path)`` for each drawn entry of a line the doc held, whose path the base held, the change
        removed something of and no folder it may be read from has now; and for each import of ``drawn``
        on such a line.
        """
        old = self._blob(drawn.before)
        if old is None:
            return
        held = set(old.splitlines())
        for block in drawn.blocks:
            found = max(
                (
                    [
                        (entry, path)
                        for entry in block.entries
                        if self._held(path := _read(start, block.top, entry), folder=entry.folder)
                    ]
                    for start in block.starts
                ),
                key=len,
            )
            if len(found) < block.need or 2 * len(found) < len(block.entries):
                continue
            for entry, path in found:
                if path in lost and drawn.lines[entry.line - 1] in held and not self._stands(entry, block, drawn):
                    yield entry, path
        yield from ((entry, path) for entry, path in drawn.imports if drawn.lines[entry.line - 1] in held)

    def _stands(self, entry: Entry, block: _Block, drawn: _Drawn) -> bool:
        return any(_holds_a_file(self.analysis.repo_root / _read(start, block.top, entry)) for start in drawn.roots)

    def _still_failing(self, drawn: Mapping[str, _Drawn], taken: Sequence[tuple[str, Entry, str]]) -> list[Draft]:
        """``taken`` as failing path references: without the folders git still tracks a file under, the paths
        it ignores now, the whole paths some file or folder the change did not move still ends with, and what the
        docs' own rules excuse.
        """
        from stack_intel.doc_refs import failing_paths
        from stack_intel.doc_resolvers import Draft

        repo = self._repo_files
        # A sparse checkout and a folder of links leave no file on disk under a folder git still tracks.
        left = repo.tracked - self.gone.keys()
        ignored = repo.ignored({asked for _, _, path in taken for asked in (path, f"{path}/")})
        # What this change moved into place is the removed path itself, not another one a doc may mean. The last
        # term: submodules and nested repositories, folders with no listed file.
        stayed = repo.files - set(self.gone.values())
        standing = stayed | directories_of(stayed) | (repo.dirs - directories_of(repo.files))
        drafts = [
            Draft(
                doc,
                entry.line,
                "path",
                entry.text,
                "import" if entry.module else "fence",
                target=path,
                status="missing",
            )
            for doc, entry, path in taken
            if not (self._types.get(path) == "tree" and any(is_under(file, path) for file in left))
            and ignored.isdisjoint((path, f"{path}/"))
            # A doc may write a path from a package it does not sit in.
            and not (entry.whole and any(_ends_as(found, (posixpath.normpath(entry.path),)) for found in standing))
        ]
        return failing_paths(drafts, self.result.report.config, repo.files, lambda doc: drawn[doc].facts)

    def _drawn_impact(self, draft: Draft) -> Impact:
        path = cast("str", draft.target)
        moved, sure = (self.gone[path], True) if path in self.gone else self._moved_folder(path) or (None, True)
        gone = "holds no file now" if draft.text.endswith("/") else "was deleted"
        said = f"{path} {gone}" if moved is None else f"{path} was renamed to {moved}"
        fix = None
        if moved is not None and draft.context == "import":
            fix = _import_fix(draft.text, path, moved, self._import_prefixes)
        elif moved is not None:
            fix = _drawn_fix(draft.text, path, moved, sure=sure)
        return Impact(draft.doc, draft.line, "path", draft.text, "broken", said, fix, is_agent_file(draft.doc))

    def _held(self, path: str, *, folder: bool) -> bool:
        """Whether the base had ``path``, a folder where ``folder``."""
        kind = self._type_at_base(path)
        return kind == "tree" if folder else kind is not None

    def _moved_folder(self, folder: str) -> tuple[str, bool] | None:
        """Where the change moved ``folder`` (``git_history.folder_destination``), and whether no file of it was
        edited. None where more than half were: it may be another folder of the same boilerplate.
        """
        if folder not in self._folders:
            self._folders[folder] = self._folder_move(folder)
        return self._folders[folder]

    def _folder_move(self, folder: str) -> tuple[str, bool] | None:
        root = self.analysis.repo_root
        held = git_history.folder_files(root, self._base, folder)
        if git_history.moved_folder(self.gone, held, folder) is None:
            return None
        history = git_history.HistoryReader(root, cache_dir=git_history.history_cache_dir(root))
        if (past := history.moved_from(folder, lambda path: (root / path).is_file())) is None:
            return None
        finals = {old: None if moved is None else moved.new for old, moved in past[1].items()}
        if (new := git_history.folder_destination(held, self.gone, folder, finals)) is None:
            return None
        before = git_history.blob_contents(root, self._base, held)
        same = sum(
            path in before
            and before[path].decode("utf-8", "replace") == _text(root / (new + path.removeprefix(folder)))
            for path in held
        )
        return (new, same == len(held)) if 2 * same >= len(held) else None

    def _link_of_moved_doc(self, ref: Reference) -> _Cause | None:
        """A relative link that resolved from the doc's old directory at the base and no longer
        resolves from its new one: moving the doc broke it.
        """
        old_doc = self.moved_docs.get(ref.doc)
        if old_doc is None or ref.kind != "link" or not ref.broken or ref.text.startswith(("/", "#")):
            return None
        written = ref.text.partition("#")[0].partition("?")[0]
        if not written or "://" in written or ":" in written.partition("/")[0]:
            return None
        from stack_intel.doc_resolvers import link_target

        old_target = link_target(old_doc, written, self._exists_at_base, self._blob)
        if old_target is None or not self._link_at_base(ref):
            return None
        if ref.doc in self.chance_docs:
            return _Cause(f"{ref.doc} was moved, and {written} no longer resolves from it", None, _settled(value=True))
        cause = f"{ref.doc} was moved from {old_doc}, where {written} resolved"
        if old_target in self.gone or not (self.analysis.repo_root / old_target).exists():
            return _Cause(cause, None, _settled(value=True))
        fixed = posixpath.relpath(old_target, posixpath.dirname(ref.doc) or ".")
        return _Cause(cause, f"point the link at {fixed}", _settled(value=True))

    def _removed_command(self, ref: Reference) -> _Cause | None:
        """A command whose definition the change removed. The name is looked up as the docs check looks
        it up, which finds a definition in any file of the runner (``ok``, or ``not_checked`` when it is
        not where the doc runs it), so the mention resolved at the base. Not proven: a mise task run in a
        named directory (a monorepo looks only in the nearest config root), and a make target whose
        directory had a makefile make reads first.
        """
        if ref.kind != "command" or not self.delta.commands:
            return None
        from stack_intel.doc_commands import PACKAGE_RUNNERS, command_mentions
        from stack_intel.make_targets import strip_dot_slash

        mentions = command_mentions(ref.text)
        mention = next(iter(mentions), None)
        if mention is not None and mention.runner in ("cargo", "go"):
            return self._touched(mention)
        if mentions and mentions[-1].runner in ("just", "task"):
            return self._touched(mentions[-1])
        if ref.status == "ok" or mention is None or mention.kind != "script" or mention.selection or mention.workspaces:
            return None
        doc_dir = posixpath.dirname(ref.doc)
        frontend = self.analysis.config.frontend
        for command in self.delta.commands:
            family = "script" if mention.runner in PACKAGE_RUNNERS else mention.runner
            if family != command.runner:
                continue
            name = strip_dot_slash(mention.name) if family == "make" else mention.name
            if name != command.name:
                continue
            if mention.directory is not None:
                named = {
                    posixpath.normpath(mention.directory),
                    posixpath.normpath(posixpath.join(doc_dir, mention.directory)),
                }
                named = {"" if n == "." else n for n in named}
                if command.directory not in named:
                    continue
            else:
                near = {"", doc_dir}
                under_frontend = (
                    family == "script"
                    and frontend is not None
                    and (frontend.root in (".", "") or is_under(command.directory, frontend.root))
                )
                if command.directory not in near and not under_frontend:
                    continue
            noun = {"script": "script", "make": "make target", "mise": "mise task"}[family]
            cause = f"{noun} `{command.name}` was removed from {command.file}"
            if family == "mise":
                return _Cause(cause, None, _settled(value=mention.directory is None))
            if family == "make":
                return _Cause(cause, None, partial(self._read_first, command.file))
            return _Cause(cause, None, _settled(value=True))
        return None

    def _touched(self, mention: CommandMention) -> _Cause | None:
        """A cargo, go, just or task command whose package, target, alias, recipe, task or directory the
        change touched. Nothing is proven (cargo and go may find what the files do not show, and the
        justfile and Taskfile readers are not proven exact), so it is listed as changed, a removal too.
        """
        for command in self.delta.commands:
            if command.runner == "cargo" and mention.runner == "cargo" and command.name == mention.name:
                what = f"`{command.name}`"
            elif (
                command.runner.split()[0] == mention.runner
                and mention.runner in ("just", "task")
                and command.name in (mention.name, *_namespace_parts(mention))
            ):
                if command.runner.endswith(" removed"):
                    return _Cause(
                        f"the change removes `{command.name}` from {command.file}", None, _settled(value=False)
                    )
                if command.runner.endswith(" unread"):
                    unread = f"the change leaves {command.file} unreadable to the docs check"
                    return _Cause(unread, None, _settled(value=False))
                what = f"`{command.name}`"
            elif command.runner == "go module" and mention.runner == "go":
                what = "the module"
            elif (
                (
                    command.runner == "go"
                    or (command.runner == "go main" and _go_subcommand(mention.text) in ("run", "build", "install"))
                )
                # `go install` mentions are unchecked scripts; their relative package paths still count.
                and (mention.kind == "path" or mention.name.startswith("."))
                and _names_dir(mention.name, command.name)
            ):
                what = command.name or "the root package"
            else:
                continue
            return _Cause(f"the change touches {what} ({command.file})", None, _settled(value=False))
        return None

    def _read_first(self, makefile: str) -> bool:
        """Whether make read ``makefile`` at the base: no makefile it prefers sat beside it."""
        if makefile not in self._types_asked:
            # Every changed makefile at once, so that the git processes do not grow with their number.
            files = dict.fromkeys([makefile, *(c.file for c in self.delta.commands if c.runner == "make")])
            self._types_asked.update(files)
            wanted = dict.fromkeys(path for file in files for path in _preferred_makefiles(file))
            unknown = [path for path in wanted if path not in self._types]
            self._types.update(git_history.object_types(self.analysis.repo_root, self._base, unknown))
        return all(self._type_at_base(path) is None for path in _preferred_makefiles(makefile))

    def _exists_at_base(self, path: str) -> bool:
        return self._type_at_base(path) is not None

    def _doc_at_base(self, doc: str) -> str | None:
        return None if doc in self.added else self.old_paths.get(doc, doc)

    def _link_at_base(self, ref: Reference) -> bool:
        """Whether a link resolved at the base, read as the docs check reads it from where its doc was:
        the path existed, and a fragment into a Markdown file named a heading or id there. A fragment
        into a directory or a ``?plain=1`` line link is not proven.
        """
        from stack_intel.doc_resolvers import link_target
        from stack_intel.doc_rules import is_markdown

        doc = self._doc_at_base(ref.doc)
        if doc is None or self.analysis.scope.base is None:
            return False
        raw_path, has_fragment, fragment = ref.text.partition("#")
        path_part, _, query = raw_path.partition("?")
        target = doc
        if path_part:
            reached = link_target(doc, path_part, self._exists_at_base, self._blob)
            if reached is None:
                return False
            target = reached
            kind = self._type_at_base(target)
            if kind is None or (kind == "blob" and path_part.endswith("/")):
                return False
            if not has_fragment:
                return True
            if kind == "tree":
                return False
            if not is_markdown(target):
                return True
        if "plain=1" in query.split("&"):
            return False
        return self._had_anchor(target, fragment)

    def _had_anchor(self, path: str, fragment: str) -> bool:
        from stack_intel.markdown_facts import doc_facts_from_text, match_anchor

        text = self._blob(path)
        facts, _ = doc_facts_from_text(path, text) if text else (None, None)
        return bool(fragment) and facts is not None and match_anchor(fragment, facts.anchors)

    def _path_at_base(self, ref: Reference, target: str) -> bool:
        """Whether a path mention found ``target`` at the base, read as the docs check reads it. A path it
        tried first (``ref.target``) was found by the same lookup at the base, where ``target`` existed,
        unless the doc moved, which changes the directories it tries; a path written from the repository
        root or a code root is tried there wherever the doc is. A path only ``target``'s ending matches
        was found when the docs check takes any path with that ending: its first directory was a
        top-level entry, or none under a code root (so no code root claimed the path).
        """
        from stack_intel.doc_rules import ALL_EXTENSIONS, ALL_FILE_NAMES, split_path_token

        doc = self._doc_at_base(ref.doc)
        if ref.text.startswith("~/"):
            return doc is not None and target == ref.target
        parsed = split_path_token(ref.text, ALL_EXTENSIONS, ALL_FILE_NAMES)
        if doc is None or parsed is None:
            return False
        written = posixpath.normpath(parsed.path)
        roots = [root.prefix for root in self.result.report.config.path_roots]
        from_roots = {written, *(posixpath.normpath(posixpath.join(root, written)) for root in roots)}
        if target == ref.target:
            return posixpath.dirname(doc) == posixpath.dirname(ref.doc) or target in from_roots
        if cast("str", ref.target).removeprefix("./") != written or "/" not in written or written.startswith("../"):
            return False
        if target in from_roots or target == posixpath.normpath(posixpath.join(posixpath.dirname(doc), written)):
            return True
        first = written.split("/", 1)[0]
        if self._type_at_base(first) is not None:
            return True
        return not any(self._type_at_base(posixpath.join(root, first)) == "tree" for root in roots)

    def _base_route_table(self) -> tuple[_BaseRow, ...]:
        """The routes the app served at the base, as ``(method, segments, path)``, root catch-alls left out
        as the docs check leaves them out of its matching; empty with a limitation when they cannot be read.
        """
        from stack_intel.doc_rules import backend_route_segments, is_root_catch_all

        if self._routes is None:
            backend = self.analysis.config.backend
            captured = backend is not None and backend.source == "capture"
            found = self.analysis.base_routes
            if found is not None:
                self._base_gaps = found.gaps
            # A backend that was read says for itself what it could not do.
            if found is None and (backend is None or captured):
                why = (
                    "the routes come from a captured table, which is not read at the base"
                    if captured
                    else "the routes at the base could not be analyzed"
                )
                self.analysis.limitations.append(_base_routes_unavailable(why))
            prefixes = self.result.report.config.route_prefixes
            rows = (
                (method, backend_route_segments(path), path, file, handler)
                for method, path, file, handler in (found.routes if found is not None else ())
            )
            self._routes = tuple(row for row in rows if not is_root_catch_all(row[1], prefixes))
        return self._routes

    def _served_at_base(self, ref: Reference) -> bool:
        return bool(self._serving_at_base(ref))

    def _serving_at_base(self, ref: Reference) -> list[_BaseRow]:
        """The base routes that served a route mention: the configured app's, else a second app's."""
        return self._serving_in_app(ref) or self._serving_in_a_second_app(ref)

    def _serving_in_a_second_app(self, ref: Reference) -> list[_BaseRow]:
        """As the docs check excuses a mention: a base route of a second app that serves its whole path
        with its method, or ends with its ``.../tail``.
        """
        from stack_intel.doc_rules import (
            backend_route_segments,
            match_suffix,
            mention_segments,
            methods_compatible,
            route_path_variants,
            route_tail,
            serves_whole,
        )

        method, path = cast("tuple[str, str]", ref.route)
        found = self.analysis.base_routes
        rows = [
            (verb, backend_route_segments(route), route, file, handler)
            for verb, route, file, handler in (found.others if found is not None else ())
            if methods_compatible(method, verb)
        ]
        tail = route_tail(path)
        if tail is not None:
            segments = mention_segments(tail)
            configured = self._base_route_table()
            ends = {
                r[2] for r in configured if methods_compatible(method, r[0]) and match_suffix(segments, r[1]) == "exact"
            }
            # The check excuses no `ambiguous` tail: it was failing at the base.
            if len(ends) > 1:
                return []
            return [row for row in rows if match_suffix(segments, row[1], in_catch_all=False) == "exact"]
        prefixes = self.result.report.config.route_prefixes
        variants = [mention_segments(variant) for variant in route_path_variants(path, prefixes)]
        return [row for row in rows if serves_whole(variants, row[1], prefixes)]

    def _serving_in_app(self, ref: Reference) -> list[_BaseRow]:
        """Whether a route mention resolved at the base: a base route with a method it allows fits its
        whole path (as written, or with a configured prefix left out or added), or, for a ``.../tail``,
        the routes it ends are one path.
        """
        from stack_intel.doc_rules import (
            added_prefix_variants,
            match_segments,
            match_suffix,
            mention_segments,
            methods_compatible,
            omitted_prefix_variants,
            route_tail,
        )

        method, path = cast("tuple[str, str]", ref.route)
        table = self._base_route_table()
        tail = route_tail(path)
        if tail is not None:
            segments = mention_segments(tail)
            found = [r for r in table if methods_compatible(method, r[0]) and match_suffix(segments, r[1]) == "exact"]
            return found if len({row[2] for row in found}) == 1 else []
        prefixes = self.result.report.config.route_prefixes
        # The docs check's order: a path served as written, with any method, is not read under another prefix.
        for variants in ((path, *omitted_prefix_variants(path, prefixes)), added_prefix_variants(path, prefixes)):
            mentions = [mention_segments(variant) for variant in variants]
            fitting = [row for row in table if any(match_segments(m, row[1]) == "exact" for m in mentions)]
            if fitting:
                return [row for row in fitting if methods_compatible(method, row[0])]
        return []

    def _through_target(self, ref: Reference) -> Impact | None:
        """A failing reference on a line the change did not write: broken only when it resolved at the
        base and the change edited what it points at, which is proven for an anchor (the base file had
        the heading) and a route (a base route served the mention, and the declaration that serves its
        path now changed). Other failures were there before the change.
        """
        if ref.kind == "link" and ref.status == "anchor_missing" and ref.target in self.touched_files:
            fragment = ref.text.partition("#")[2]
            if ref.target not in self.gone and self._link_at_base(ref):
                return self._make(ref, "broken", f"{ref.target} was changed and has no #{fragment} now", ref.fix)
        if ref.kind == "route" and ref.route is not None:
            for loc in ref.defined_in:
                file, _, number = loc.rpartition(":")
                if not number.isdigit() or file not in self.delta.head:
                    continue
                definition = next((d for d in self.delta.head[file] if int(number) in d.own), None)
                if definition is None:
                    continue
                before = next(iter(self._base_at.get((file, definition.key), ())), None)
                if before is not None and before.decorators == definition.decorators:
                    continue
                where = f"{file}:{definition.line}"
                if ref.status == "method_differs":
                    handlers = {(before.file, before.name), (before.file, before.qualified)} if before else set()
                    if any((row[3], row[4]) in handlers for row in self._serving_at_base(ref)):
                        cause = f"the route declaration at {where} no longer serves {ref.route[0]}"
                        return self._make(ref, "broken", cause, ref.fix)
                    continue
                return self._make(ref, "changed", f"route declaration changed at {where}", None)
        return None

    def _lost_route(self, ref: Reference) -> Impact | None:
        """A failing mention the base served, where the change took wiring away, or only a second app served it."""
        if ref.kind != "route" or ref.route is None or not self._backend_touched:
            return None
        # Without removed wiring nothing tells a report of broken impacts which docs to open for an app's route.
        if not self.delta.rewired and self._serving_in_app(ref):
            return None
        had = self._serving_at_base(ref)
        if not had:
            return None
        _, _, path, file, handler = had[0]
        return self._make(ref, "broken", f"{path} was served by {handler} in {file}", ref.fix)

    def _removed_unnamed_route(self, ref: Reference) -> Impact | None:
        """A failing mention the base served by a route from ``_Analysis.unnamed_served``."""
        if ref.kind != "route" or ref.route is None:
            return None
        unnamed = set(self.analysis.unnamed_served(self.delta))
        for method, _, path, _, _ in self._serving_at_base(ref) if unnamed else ():
            if (method, path) in unnamed:
                return self._make(ref, "broken", f"the route {method} {path} was removed", ref.fix)
        return None

    def _changed_definition(self, ref: Reference) -> str | None:
        from stack_intel.doc_resolvers import START_OF_ROUTE

        cause = self._definition_change(ref)
        # A prefix names no route, so a change under it is none of what it says. A route moved deeper
        # leaves its old path the start of one, which only the base tells apart.
        prefix = cause is not None and ref.detail == START_OF_ROUTE and ref.route is not None
        if prefix and self._base_route_table() and not self._serving_at_base(ref):
            return None
        return cause

    def _definition_change(self, ref: Reference) -> str | None:
        if ref.kind not in ("symbol", "route"):
            return None
        shared = self._shared(ref)
        for loc in ref.defined_in:
            file, _, number = loc.rpartition(":")
            if not number.isdigit() or file not in self.delta.head or self._names_a_tool(ref, file):
                continue
            at = int(number)
            for definition in self._changed_by_file.get(file, ()):
                if at not in definition.own or (shared and not self._line_names(ref, definition)):
                    continue
                where = f"{file}:{definition.line}"
                before = self._before_route_change(definition)
                if before is None and definition.key not in self._base_keys:
                    if ref.kind == "symbol":
                        if self._meant_an_older(ref, definition.name):
                            continue
                        return f"added in {where}"
                    # A handler that was only renamed says nothing of the others the mention points at.
                    if (cause := self._new_handler(definition, where)) is not None:
                        return cause
                    continue
                if before is None:
                    word = "signature" if definition.kind in ("function", "method") else "definition"
                    return f"{word} changed in {where}"
                if ref.kind == "route":
                    return f"{_route_change(before, definition)} in {where}"
                if before.method_free != definition.method_free:
                    return f"route declaration changed in {where}"
        return None

    def _shared(self, ref: Reference) -> bool:
        """Whether a bare name is defined in several files of the application, one of which the change left
        alone: it says nothing about one of them, unless its line names the file, or the class of a member. Not
        so where one of that name left its file: that one may be what the line meant.
        """
        if ref.kind != "symbol" or not (name := ref.target) or "." in name or name in self._left_a_file:
            return False
        rows = [row for row in self._by_name.get(name, ()) if row.location in ref.defined_in]
        real = [
            row
            for row in rows
            if row.scope not in ("local", "object") and not is_test_path(row.file) and not in_dot_dir(row.file)
        ]
        counted = [row for row in real if row.scope != "class"] or real or rows
        if len({row.file for row in counted}) < 2:
            return False
        return any(
            row.file not in self.touched_files
            or (
                (changed := self._changed_by_file.get(row.file)) is not None
                and not any(row.line in definition.own for definition in changed)
            )
            for row in counted
        )

    def _line_names(self, ref: Reference, definition: Definition) -> bool:
        line = self._line_of(ref.doc, ref.line) or ""
        owner = definition.container
        return posixpath.basename(definition.file) in line or bool(
            owner and re.search(rf"\b{re.escape(owner)}\b", line)
        )

    @functools.cached_property
    def _base_keys(self) -> frozenset[object]:
        return frozenset(d.key for definitions in self.delta.base.values() for d in definitions)

    @functools.cached_property
    def _left_a_file(self) -> Mapping[str, Sequence[str]]:
        """Each name with a definition that a compared file no longer has, and those files."""
        # Not `delta.removed`: that leaves out a name another changed file still defines, as if it moved there.
        out: dict[str, list[str]] = {}
        for file, definitions in self.delta.base.items():
            kept = {d.key for d in self.delta.head.get(file, ())}
            for name in {d.name for d in definitions if d.key not in kept}:
                out.setdefault(name, []).append(file)
        return out

    @functools.cached_property
    def _base_at(self) -> Mapping[_At, Sequence[Definition]]:
        return _by_place(self.delta.base)

    @functools.cached_property
    def _head_at(self) -> Mapping[_At, Sequence[Definition]]:
        return _by_place(self.delta.head)

    @functools.cached_property
    def _changed_by_file(self) -> Mapping[str, Sequence[Definition]]:
        out: dict[str, list[Definition]] = {}
        for definition in self.changed:
            out.setdefault(definition.file, []).append(definition)
        return out

    def _names_a_tool(self, ref: Reference, file: str) -> bool:
        """Whether ``ref`` is a plain word that more likely names a tool or a branch than the definition in
        ``file``: ``main``, or any lower-case word for a script under a dot directory, on a line that does
        not name the file.
        """
        if ref.kind != "symbol" or not (ref.text.isalpha() and ref.text.islower()):
            return False
        hidden = in_dot_dir(file)
        if not hidden and ref.text != "main":
            return False
        left = self._left_a_file.get(ref.text, ())
        line = self._line_of(ref.doc, ref.line) or ""
        if any(posixpath.basename(path) in line for path in (file, *left)):
            return False
        # One of that name that left application code may be what a line about a tool's word meant.
        return ref.text == "main" or not any(not in_dot_dir(path) for path in left)

    def _meant_an_older(self, ref: Reference, name: str) -> bool:
        """Whether the mention already meant a definition that is still there, so a new one of its name is
        not what it was written about. One of that name that left its file may be what it meant: then it did not.
        """
        return name not in self._left_a_file and any(self._defined_at_base(loc, name) for loc in ref.defined_in)

    def _defined_at_base(self, loc: str, name: str) -> bool:
        """True only where it can be proved: a compared file's own, or one in a Python file the change left
        alone. Neither holds a definition inside a function body.
        """
        from stack_intel.doc_impact_facts import python_file

        file, _, number = loc.rpartition(":")
        if not number.isdigit():
            return False
        if file in self.delta.head:
            return any(
                d.line == int(number) and d.name == name and (file, d.key) in self._base_at
                for d in self.delta.head[file]
            )
        if not file.endswith(".py") or file in self.touched_files:
            return False
        if file not in self._left_alone:
            text = self._blob(file)
            self._left_alone[file] = () if text is None else python_file(file, text.encode()).definitions or ()
        return any(d.line == int(number) and d.name == name for d in self._left_alone[file])

    def _new_handler(self, definition: Definition, where: str) -> str | None:
        """What a handler of a name its file did not have means for a route it serves. It can replace only
        a handler that is gone, and changes a method only of routes nothing in the file serves now.
        """
        paths = {path for _, path in definition.routes}
        kept = {d.key for d in self.delta.head.get(definition.file, ())}
        gone = [
            d
            for d in self.delta.base.get(definition.file, ())
            if d.key not in kept and paths & {path for _, path in d.routes}
        ]
        same = [d for d in gone if d.routes == definition.routes]
        if same:
            # Another name alone changes nothing a route mention says.
            if any(_unnamed(d) == _unnamed(definition) for d in same):
                return None
            return f"signature changed in {where}"
        served = {route for d in self.delta.head.get(definition.file, ()) for route in d.routes}
        replaced = [d for d in gone if not served.intersection(d.routes)]
        if not replaced:
            return f"added in {where}"
        return f"{_route_change(replaced[0], definition)} in {where}"

    def _before_route_change(self, definition: Definition) -> Definition | None:
        """The base definition, when only route decorators differ from it."""
        place = definition.file, definition.key
        before, after = self._base_at.get(place, ()), self._head_at.get(place, ())
        if len(before) != 1 or len(after) != 1 or before[0].decorators == definition.decorators:
            return None
        routed = _route_count(before[0]) or _route_count(definition)
        return before[0] if routed and before[0].route_free == definition.route_free else None


_At = tuple[str, tuple[str | None, str]]


def _by_place(side: Mapping[str, Sequence[Definition]]) -> Mapping[_At, Sequence[Definition]]:
    """One side's definitions by file and key."""
    out: dict[_At, list[Definition]] = {}
    for file, definitions in side.items():
        for definition in definitions:
            out.setdefault((file, definition.key), []).append(definition)
    return out


def _unnamed(definition: Definition) -> tuple[str, ...]:
    """``route_free`` with the definition's own name left out of its signature."""
    signature, *decorators = definition.route_free or ("",)
    return signature.replace(f"def {definition.name}(", "def (", 1), *decorators


def _route_count(definition: Definition) -> int:
    return len(definition.method_free) - len(definition.route_free)


def _route_change(before: Definition, after: Definition) -> str:
    """The methods are named only where the handler serves one route: with more, the change may be to
    another one than the doc mentions.
    """
    if _route_count(before) == _route_count(after) == len(before.routes) == len(after.routes) == 1:
        ((old_method, old_path),), ((new_method, new_path),) = before.routes, after.routes
        if old_path == new_path and old_method and new_method and old_method != new_method:
            return f"route method changed from {old_method} to {new_method}"
    return "route declaration changed"


def _fits(mention: Sequence[str], fragment: Sequence[str], start: int, param: str) -> bool:
    return all(
        want == have or (want == param and have != "") for want, have in zip(fragment, mention[start:], strict=False)
    )


def _display(impact: Impact) -> str:
    written = impact.kind in ("route", "link") or (impact.kind == "file_claim" and impact.text.startswith("`"))
    return impact.text if written else f"`{impact.text}`"


def _spared(impact: Impact, *, marked: bool) -> str | None:
    """What a run with ``--fail-on-broken`` (``marked``) says of a ``broken`` impact it does not fail for."""
    return (
        "does not fail: this change wrote the line" if marked and impact.cls == "broken" and not impact.fails else None
    )


def text_lines(report: ImpactReport, *, marked: bool = False) -> list[str]:
    lines = []
    for impact in report.impacts:
        line = f"{impact.doc}:{impact.line}: {impact.cls}: {_display(impact)} ({impact.cause})"
        line += f". Fix: {impact.fix}" if impact.fix else ""
        if said := _spared(impact, marked=marked):
            line += f". {said[0].upper()}{said[1:]}"
        lines.append(printable(line))
    return _capped(lines)


def _capped(lines: list[str], *, markdown: bool = False) -> list[str]:
    if len(lines) <= MAX_LINES:
        return lines
    more = f"… {len(lines) - MAX_LINES} more (--json for all)"
    # A line right after a table would render as one more row.
    return [*lines[:MAX_LINES], *([""] if markdown else []), more]


def _cell(text: str) -> str:
    escaped = "".join(f"\\{ch}" if ch in "\\|<>[]`*_~!#&" else ch for ch in text)
    return printable(escaped)


def markdown_lines(report: ImpactReport, *, marked: bool = False) -> list[str]:
    if not report.impacts:
        return []
    broken = report.broken
    rows = []
    for impact in report.impacts:
        cause = "; ".join(filter(None, (impact.cause, _spared(impact, marked=marked))))
        rows.append(
            f"| {impact.cls} | {_cell(f'{impact.doc}:{impact.line}')} | {_cell(impact.text)} | {_cell(cause)} | "
            f"{_cell(impact.fix or '')} |"
        )
    shown = _capped(rows, markdown=True)
    heading = f"### Docs impact: {broken} broken, {len(report.impacts) - broken} changed"
    return [heading, "", "| Class | Where | Reference | Cause | Fix |", "| --- | --- | --- | --- | --- |", *shown]


def json_document(report: ImpactReport) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "scope": report.scope,
        "base": report.base,
        "impacts": [impact.as_dict() for impact in report.impacts],
        "limitations": list(report.limitations),
    }


def print_report(report: ImpactReport, args: argparse.Namespace, out: TextIO, err: TextIO) -> None:
    if report.silent:
        return
    for note in report.limitations:
        message = diagnostic_text(note) if note["kind"] == "unresolved_app" else note["message"]
        print(printable(f"{PROG}: {note['kind']}: {message}"), file=err)
    if args.json:
        print(json.dumps(json_document(report), indent=2, ensure_ascii=True), file=out)
        return
    render = markdown_lines if args.format == "markdown" else text_lines
    lines = render(report, marked=args.fail_on_broken)
    for line in lines:
        print(line, file=out)
