"""``stack-intel doc-impact``: the docs and agent files a change touches.

A change is the work tree against the commit its branch forked from (``--base
REV``, ``HEAD`` by default, so committed, staged, unstaged and untracked work
count) or the index against ``HEAD`` (``--staged``). The command lists the
references in docs and agent files that the change touches:

- ``broken``: a reference that fails at the work tree and is touched, because it
  sits on a line the change wrote, names a file the change deleted or renamed,
  names a definition, route path or script the change removed, or points into
  a file the change edited. It carries the fix ``doc-check`` gives it, or the
  rename git paired.
- ``changed``: a reference that does not fail but names a definition whose
  declaration the change wrote, or one the change removed (a name docs do not
  check, or a script ``bun run`` may still find elsewhere). Advisory.

Standard output holds one line per impact, broken first, capped at 20 lines (or
``--json`` / ``--format markdown``); nothing to report prints nothing. Notes (a
base git cannot find, a file that was not read) go to standard error and, with
``--json``, to ``limitations``. The exit code is 0 unless ``--fail-on-broken``
is given and an impact is ``broken``: then 1, except that ``--staged`` does not
fail while unstaged or untracked changes under the docs or code roots exist,
because the work tree is then not what the commit will hold. 2 is a usage error.

When no changed file is a doc, an agent file, a Python file, a script under
``frontend.root``, a command definition file or a path that was deleted or
renamed, nothing else is loaded or analyzed. The docs
that go through the analysis are the changed ones and the ones whose text holds
a name, path or route path the change touched (one ``git grep``).
"""

from __future__ import annotations

import argparse
import json
import posixpath
import sys
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import unquote

from stack_intel import git_history
from stack_intel.agent_globs import path_glob
from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES, is_under
from stack_intel.git_history import FileChange, Scope
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import DocReportResult
    from stack_intel.cli import Context
    from stack_intel.config import Config
    from stack_intel.doc_impact_facts import CodeDelta, Definition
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
_MIN_SEGMENT = 3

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
    """``cls`` is ``broken`` or ``changed``; ``kind`` is the reference's kind (link, path, route, symbol, command)."""

    doc: str
    line: int
    kind: str
    text: str
    cls: str
    cause: str
    fix: str | None
    agent_file: bool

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
    def silent(self) -> bool:
        return not self.impacts and not self.limitations


class Head(Protocol):
    """The work tree's doc report. ``docs`` are the docs that need checking; an
    implementation may check only those (``AnalysisRuntime`` builds the whole report)."""

    def report(self, docs: Sequence[str]) -> DocReportResult: ...

    def facts_cache(self) -> FactsCache: ...


class RuntimeHead:
    """The head report from ``AnalysisRuntime``, imported and built when the first question needs it."""

    def __init__(self, repo_root: Path, config_arg: Path | None) -> None:
        self._repo_root = repo_root
        self._config_arg = config_arg
        self._runtime: Any = None

    @property
    def runtime(self) -> Any:
        if self._runtime is None:
            from stack_intel.analysis_runtime import AnalysisRuntime
            from stack_intel.config import ConfigFile

            self._runtime = AnalysisRuntime(self._repo_root, ConfigFile.locate(self._repo_root, self._config_arg), [])
        return self._runtime

    def report(self, docs: Sequence[str]) -> DocReportResult:
        return self.runtime.get_doc_report()

    def facts_cache(self) -> FactsCache:
        return self.runtime.facts_cache()


class Relevance:
    """Which changed paths the command looks at."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._scope = tuple(path_glob(pattern) for pattern in config.docs.scope) if config.docs is not None else ()
        skill_dirs = config.agents.skill_dirs if config.agents is not None else ()
        self._skill_dirs = tuple(f"{posixpath.normpath(root)}/" for root in skill_dirs)

    def is_doc(self, path: str) -> bool:
        return is_agent_file(path) or path.startswith(self._skill_dirs) or any(g.matches(path) for g in self._scope)

    def is_code(self, path: str) -> bool:
        frontend = self.config.frontend
        return path.endswith(PY_SUFFIXES) or (
            frontend is not None and path.endswith(TS_SUFFIXES) and is_under(path, frontend.root)
        )

    def relevant(self, change: FileChange) -> bool:
        from stack_intel.doc_impact_facts import is_definition_file

        if change.status in ("D", "R"):
            return True
        return self.is_doc(change.path) or self.is_code(change.path) or is_definition_file(change.path)


# ── Command line ─────────────────────────────────────────────────────────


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
    head = RuntimeHead(context.repo_root, args.config)
    report = analyze(context.repo_root, context.config, "staged" if args.staged else "base", args.base, head)
    if args.staged and args.fail_on_broken and report.broken and unstaged_changes(context.repo_root, context.config):
        report = ImpactReport(
            report.scope,
            report.base,
            report.impacts,
            (*report.limitations, _note("unstaged_changes_present", "unstaged changes present; not failing")),
            unstaged_present=True,
        )
    print_report(report, args, sys.stdout, sys.stderr)
    return EXIT_BROKEN if args.fail_on_broken and report.broken and not report.unstaged_present else EXIT_OK


def unstaged_changes(repo_root: Path, config: Config) -> bool:
    """Whether the work tree holds a change under the docs or the code roots that the index lacks."""
    changes = git_history.changed_files(repo_root, Scope("unstaged"))
    relevance = Relevance(config)
    return any(relevance.relevant(change) for change in changes or ())


# ── Analysis ─────────────────────────────────────────────────────────────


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
        return Scope("base", base), None
    if git_history.history_state(repo_root) == "shallow":
        message = (
            f"the base {rev!r} is not in this shallow clone, so the change cannot be measured; "
            "fetch the full history (git fetch --unshallow, or fetch-depth: 0 in CI)"
        )
    else:
        message = f"no common commit of {rev!r} and HEAD was found, so the change cannot be measured; pass --base REV"
    return None, _note("history_unavailable", message)


def _head_scope(repo_root: Path, kind: str) -> tuple[Scope | None, dict[str, Any] | None, list[FileChange] | None]:
    """The scope against ``HEAD`` (the base of an unqualified run and of ``--staged``), with its changes, read
    while ``HEAD`` itself is resolved: the changes name ``HEAD`` and need not wait for its commit."""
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
) -> ImpactReport:
    """The impacts of one change. ``changes`` replaces the files git lists (a
    caller that tracks a session filters them first)."""
    if changes is None and (kind == "staged" or rev == "HEAD"):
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
    relevance = Relevance(config)
    relevant = [change for change in listed if relevance.relevant(change)]
    if not relevant:
        return ImpactReport(kind, scope.base)
    report = _Analysis(repo_root, config, scope, head, relevance, relevant).run(kind)
    skipped = sum(1 for change in listed if change.unpaired)
    if not skipped:
        return report
    deleted = sum(1 for change in listed if change.status == "D")
    message = (
        f"move pairing skipped ({deleted} deleted × {skipped} new files); failures in new docs are not marked broken"
    )
    return replace(report, limitations=(*report.limitations, _note("move_pairing_skipped", message)))


def _identifier_words(delta: CodeDelta, changed: Iterable[Definition]) -> set[str]:
    return {d.name for d in delta.removed} | {d.name for d in changed} | {c.name for c in delta.commands}


def _route_terms(fragments: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for fragment in fragments:
        segments = [s for s in fragment.split("/") if s and not s.startswith(("{", ":", "<", "["))]
        long = [s for s in segments if len(s) >= _MIN_SEGMENT]
        if long:
            out.add(max(long, key=len))
    return out


def _intersects(header: range, lines: Iterable[range]) -> bool:
    return any(line.start < header.stop and header.start < line.stop for line in lines)


class _Analysis:
    def __init__(
        self, repo_root: Path, config: Config, scope: Scope, head: Head, relevance: Relevance, changes: list[FileChange]
    ) -> None:
        self.repo_root = repo_root
        self.config = config
        self.scope = scope
        self.head = head
        self.relevance = relevance
        self.changes = changes
        self.limitations: list[dict[str, Any]] = []

    def run(self, kind: str) -> ImpactReport:
        from stack_intel.doc_impact_facts import code_delta, is_definition_file

        changes = self.changes
        base = self.scope.base or ""
        docs = [c for c in changes if c.status != "D" and self.relevance.is_doc(c.path)]
        source = [c for c in changes if any(self.relevance.is_code(p) or is_definition_file(p) for p in c.paths)]
        lines = git_history.changed_lines(self.repo_root, self.scope, [*docs, *source])
        delta = code_delta(self.repo_root, self.config, source, base, self.head.facts_cache)
        self.limitations.extend(delta.limitations)
        changed = [d for defs in delta.head.values() for d in defs if _intersects(d.header, lines.get(d.file, ()))]
        candidates = self._candidates([c.path for c in docs], delta, changed, changes)
        if not candidates:
            return ImpactReport(kind, self.scope.base, limitations=tuple(self.limitations))
        impacts = self._classify(candidates, docs, lines, delta, changed)
        return ImpactReport(kind, self.scope.base, tuple(impacts), tuple(self.limitations))

    # Candidates ------------------------------------------------------------

    def _scope_docs(self) -> list[str]:
        code, listing = git_history.git_bytes(
            self.repo_root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
        )
        if code != 0:
            return []
        paths = (item.decode("utf-8", "surrogateescape") for item in listing.split(b"\0") if item)
        return sorted({p for p in paths if self.relevance.is_doc(p)})

    def _terms(
        self, delta: CodeDelta, changed: Iterable[Definition], changes: Iterable[FileChange]
    ) -> tuple[set[str], set[str]]:
        """``(identifiers, literals)`` a doc that is touched by the change would hold."""
        words = _identifier_words(delta, changed)
        literals = _route_terms(delta.fragments)
        for definition in changed:
            literals |= _route_terms(definition.paths)
        for change in changes:
            if change.status in ("D", "R"):
                old = change.old_path or change.path
                literals.update((old, posixpath.basename(old)))
                parent = posixpath.dirname(old)
                while parent and not (self.repo_root / parent).exists():
                    literals.add(parent)
                    parent = posixpath.dirname(parent)
            if self.relevance.is_doc(change.path):
                literals.add(posixpath.basename(change.path))
        return words, literals

    def _candidates(
        self, changed_docs: list[str], delta: CodeDelta, changed: list[Definition], changes: list[FileChange]
    ) -> list[str]:
        words, literals = self._terms(delta, changed, changes)
        found = set(changed_docs)
        if not words and not literals:
            return sorted(found)
        every = self._scope_docs()
        if len(words) + len(literals) > _MAX_TERMS:
            return sorted(found | set(every))
        for terms, whole_words in ((sorted(words), True), (sorted(literals), False)):
            for start in range(0, len(terms), _GREP_CHUNK):
                matched = self._grep(terms[start : start + _GREP_CHUNK], every, whole_words)
                if matched is None:
                    return sorted(found | set(every))
                found |= matched
        return sorted(found)

    def _grep(self, terms: Sequence[str], docs: Sequence[str], whole_words: bool) -> set[str] | None:
        if not terms or not docs:
            return set()
        argv = ["--literal-pathspecs", "grep", "-l", "-z", "-F", "-I", "--untracked"]
        if whole_words:
            argv.append("-w")
        for term in terms:
            argv += ["-e", term]
        found: set[str] = set()
        for start in range(0, len(docs), _PATH_CHUNK):
            code, out = git_history.git_bytes(self.repo_root, *argv, "--", *docs[start : start + _PATH_CHUNK])
            if code not in (0, 1):
                return None
            found.update(item.decode("utf-8", "surrogateescape") for item in out.split(b"\0") if item)
        return found

    # Classification --------------------------------------------------------

    def _classify(
        self,
        candidates: Sequence[str],
        docs: Sequence[FileChange],
        lines: dict[str, tuple[range, ...]],
        delta: CodeDelta,
        changed: Sequence[Definition],
    ) -> list[Impact]:
        from stack_intel.analysis_runtime import AnalysisFailed
        from stack_intel.config import NotConfigured

        try:
            result = self.head.report(candidates)
        except NotConfigured:
            return []
        except AnalysisFailed as exc:
            self.limitations.append(_note("analysis_unavailable", exc.message))
            return []
        return _Classifier(self, result, candidates, docs, lines, delta, changed).impacts()


@dataclass
class _Classifier:
    analysis: _Analysis
    result: DocReportResult
    candidates: Sequence[str]
    docs: Sequence[FileChange]
    lines: dict[str, tuple[range, ...]]
    delta: CodeDelta
    changed: Sequence[Definition]
    gone: dict[str, str | None] = field(init=False)
    moved_docs: dict[str, str] = field(init=False)
    old_paths: dict[str, str] = field(init=False)
    touched_files: set[str] = field(init=False)
    unpaired: set[str] = field(init=False)
    base_texts: dict[str, str] = field(init=False)

    def __post_init__(self) -> None:
        self.gone = {}
        self.moved_docs = {}
        self.old_paths = {}
        self.touched_files = set()
        self.unpaired = {change.path for change in self.analysis.changes if change.unpaired}
        self.base_texts = {}
        for change in self.analysis.changes:
            self.touched_files.update(change.paths)
            if change.status == "D":
                self.gone[change.path] = None
            elif change.status == "R" and change.old_path:
                self.gone[change.old_path] = change.path
                self.old_paths[change.path] = change.old_path
                if self.analysis.relevance.is_doc(change.path):
                    self.moved_docs[change.path] = change.old_path

    def impacts(self) -> list[Impact]:
        report = self.result.report
        by_name: dict[str, list[Any]] = {}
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
        out.sort(key=lambda i: (i.cls != "broken", i.doc, i.line, i.text))
        return out

    def _confirmed_removals(self, by_name: dict[str, list[Any]]) -> list[Definition]:
        """Removed definitions to match against references. The symbol index at the work tree confirms an
        indexed one: it has none with that name and container; a TypeScript one needs the frontend
        indexed. A definition of a file the index does not cover is matched only by a reference that
        fails, which already proves the name is defined nowhere."""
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

    def _base_text(self, path: str) -> str:
        """What ``path`` held at the base, under the path it had then ("" when it had no such file)."""
        old = self.old_paths.get(path, path)
        if old not in self.base_texts:
            data = git_history.show(self.analysis.repo_root, self.analysis.scope.base or "", old)
            self.base_texts[old] = "" if data is None else data.decode("utf-8", "replace")
        return self.base_texts[old]

    def _impact(self, ref: Any, removed: Sequence[Definition], by_name: dict[str, list[Any]]) -> Impact | None:
        why = (
            self._removal(ref, removed, by_name)
            or self._vanished_path(ref)
            or self._removed_command(ref)
            or self._link_of_moved_doc(ref)
        )
        if why is not None:
            cause, fix = why
            if ref.broken:
                return self._make(ref, "broken", cause, fix or ref.fix)
            return self._make(ref, "changed", cause, None)
        if not ref.broken:
            moved = self._changed_definition(ref)
            return self._make(ref, "changed", moved, None) if moved is not None else None
        if self._on_changed_line(ref.doc, ref.line):
            if ref.doc in self.unpaired or ref.text in self._base_text(ref.doc):
                return None
            return self._make(ref, "broken", ref.detail or "the reference was written by this change", ref.fix)
        return self._through_target(ref)

    @staticmethod
    def _make(ref: Any, cls: str, cause: str, fix: str | None) -> Impact:
        return Impact(ref.doc, ref.line, ref.kind, ref.text, cls, cause, fix, is_agent_file(ref.doc))

    def _removal(
        self, ref: Any, removed: Sequence[Definition], by_name: dict[str, list[Any]]
    ) -> tuple[str, str | None] | None:
        from stack_intel.doc_rules import PARAM, backend_route_segments, mention_segments, qualifiers_match, route_tail

        if ref.kind == "symbol" and ref.target and not ref.defined_in:
            parts = ref.target.split(".")
            for definition in removed:
                if parts[-1] != definition.name or not (ref.broken or definition.indexed):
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
                return f"{definition.qualified} was removed from {definition.file}", None
        if ref.kind == "route" and ref.broken and ref.route is not None and self.delta.fragments:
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
                    return f"the route path {fragment} was removed from {file}", None
        return None

    def _vanished_path(self, ref: Any) -> tuple[str, str | None] | None:
        if ref.kind not in ("path", "link") or not ref.broken or not ref.target:
            return None
        target = ref.target
        if target not in self.gone:
            tail = "/" + target.removeprefix("./")
            target = next((p for p in sorted(self.gone) if p.endswith(tail)), target)
        if target in self.gone:
            moved = self.gone[target]
            if moved is None:
                return f"{target} was deleted", None
            written = posixpath.relpath(moved, posixpath.dirname(ref.doc) or ".") if ref.kind == "link" else moved
            return f"{target} was renamed to {moved}", f"renamed to {written}; point the mention at {written}"
        inside = sorted(p for p in self.gone if is_under(p, target))
        if inside and not (self.analysis.repo_root / target).exists():
            return f"{target} was deleted", None
        return None

    def _link_of_moved_doc(self, ref: Any) -> tuple[str, str | None] | None:
        """A relative link that resolved from the doc's old directory at the base and no longer
        resolves from its new one: moving the doc broke it."""
        old_doc = self.moved_docs.get(ref.doc)
        if old_doc is None or ref.kind != "link" or not ref.broken or ref.text.startswith(("/", "#")):
            return None
        written = unquote(ref.text.partition("#")[0].partition("?")[0])
        if not written or "://" in written or ":" in written.partition("/")[0]:
            return None
        old_target = posixpath.normpath(posixpath.join(posixpath.dirname(old_doc), written))
        base = self.analysis.scope.base
        if (
            old_target.startswith("..")
            or base is None
            or not git_history.exists_at(self.analysis.repo_root, base, old_target)
        ):
            return None
        cause = f"{ref.doc} was moved from {old_doc}, where {written} resolved"
        if old_target in self.gone or not (self.analysis.repo_root / old_target).exists():
            return cause, None
        fixed = posixpath.relpath(old_target, posixpath.dirname(ref.doc) or ".")
        return cause, f"point the link at {fixed}"

    def _removed_command(self, ref: Any) -> tuple[str, str | None] | None:
        if ref.kind != "command" or not self.delta.commands or ref.status == "ok":
            return None
        from stack_intel.doc_commands import PACKAGE_RUNNERS, command_mentions
        from stack_intel.make_targets import strip_dot_slash

        mention = next(iter(command_mentions(ref.text)), None)
        if mention is None:
            return None
        doc_dir = posixpath.dirname(ref.doc)
        frontend = self.analysis.config.frontend
        for command in self.delta.commands:
            family = "script" if mention.runner in PACKAGE_RUNNERS else mention.runner
            if family != command.runner:
                continue
            name = strip_dot_slash(mention.name) if family == "make" else mention.name
            if name != command.name and name.rsplit(":", 1)[-1] != command.name:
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
            return f"{noun} `{command.name}` was removed from {command.file}", None
        return None

    def _through_target(self, ref: Any) -> Impact | None:
        """A failing reference on a line the change did not write: broken only when it resolved at the
        base and the change edited what it points at, which is proven for an anchor (the base file had
        the heading) and a route (a base route decorator served the mention). Other failures were there
        before the change."""
        if ref.kind == "link" and ref.status == "anchor_missing" and ref.target in self.touched_files:
            fragment = ref.text.partition("#")[2]
            if ref.target not in self.gone and self._had_anchor(ref.target, fragment):
                return self._make(ref, "broken", f"{ref.target} was changed and has no #{fragment} now", ref.fix)
        if ref.kind == "route" and ref.route is not None:
            for loc in ref.defined_in:
                file, _, number = loc.rpartition(":")
                if not number.isdigit() or file not in self.delta.head:
                    continue
                definition = next((d for d in self.delta.head[file] if int(number) in d.header), None)
                if definition is None:
                    continue
                before = next((d for d in self.delta.base.get(file, ()) if d.key == definition.key), None)
                if before is not None and before.decorators == definition.decorators:
                    continue
                where = f"{file}:{definition.line}"
                if ref.status == "method_differs":
                    if before is not None and self._served(before, ref.route):
                        cause = f"the route declaration at {where} no longer serves {ref.route[0]}"
                        return self._make(ref, "broken", cause, ref.fix)
                    continue
                return self._make(ref, "changed", f"route declaration changed at {where}", None)
        return None

    def _had_anchor(self, target: str, fragment: str) -> bool:
        from stack_intel.markdown_facts import doc_facts_from_text, match_anchor

        text = self._base_text(target)
        facts, _ = doc_facts_from_text(target, text) if text else (None, None)
        return facts is not None and match_anchor(fragment, facts.anchors)

    @staticmethod
    def _served(definition: Definition, route: tuple[str | None, str]) -> bool:
        """Whether a route decorator of ``definition`` served ``route``: the same method, and its path
        ends the mention's path (a router prefix may come before it)."""
        from stack_intel.doc_rules import PARAM, backend_route_segments, mention_segments, route_tail

        method, path = route
        tail = route_tail(path)
        mention = mention_segments(path if tail is None else tail)
        for served_method, served_path in definition.routes:
            parsed = backend_route_segments(served_path)
            start = len(mention) - len(parsed)
            if served_method == method and start >= 0 and _fits(mention, parsed, start, PARAM):
                return True
        return False

    def _changed_definition(self, ref: Any) -> str | None:
        if ref.kind not in ("symbol", "route"):
            return None
        for loc in ref.defined_in:
            file, _, number = loc.rpartition(":")
            if not number.isdigit() or file not in self.delta.head:
                continue
            at = int(number)
            for definition in self.changed:
                if definition.file == file and at in definition.header:
                    word = "signature" if definition.kind in ("function", "method") else "definition"
                    return f"{word} changed in {file}:{definition.line}"
        return None


def _fits(mention: Sequence[str], fragment: Sequence[str], start: int, param: str) -> bool:
    return all(
        want == have or (want == param and have != "") for want, have in zip(fragment, mention[start:], strict=False)
    )


# ── Output ───────────────────────────────────────────────────────────────


def _display(impact: Impact) -> str:
    return impact.text if impact.kind in ("route", "link") else f"`{impact.text}`"


def text_lines(report: ImpactReport) -> list[str]:
    lines = []
    for impact in report.impacts:
        line = f"{impact.doc}:{impact.line}: {impact.cls}: {_display(impact)} ({impact.cause})"
        lines.append(printable(line + (f". Fix: {impact.fix}" if impact.fix else "")))
    return _capped(lines)


def _capped(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LINES:
        return lines
    return [*lines[:MAX_LINES], f"… {len(lines) - MAX_LINES} more (--json for all)"]


def _cell(text: str) -> str:
    escaped = "".join(f"\\{ch}" if ch in "\\|<>[]`*_~!#&" else ch for ch in text)
    return printable(escaped)


def markdown_lines(report: ImpactReport) -> list[str]:
    if not report.impacts:
        return []
    broken = report.broken
    rows = [
        f"| {impact.cls} | {_cell(f'{impact.doc}:{impact.line}')} | {_cell(impact.text)} | {_cell(impact.cause)} | "
        f"{_cell(impact.fix or '')} |"
        for impact in report.impacts
    ]
    shown = _capped(rows)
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


def print_report(report: ImpactReport, args: argparse.Namespace, out: Any, err: Any) -> None:
    if report.silent:
        return
    for note in report.limitations:
        print(printable(f"{PROG}: {note['kind']}: {note['message']}"), file=err)
    if args.json:
        print(json.dumps(json_document(report), indent=2, ensure_ascii=True), file=out)
        return
    lines = markdown_lines(report) if args.format == "markdown" else text_lines(report)
    for line in lines:
        print(line, file=out)
