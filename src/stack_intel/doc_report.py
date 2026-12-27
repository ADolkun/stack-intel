"""Results of the docs check: references, per-doc entries, the report and
its findings, plus the input rows (DI routes, symbol-table entries) the
resolver works on.

Kept apart from ``doc_refs`` so the resolver stays readable; ``doc_refs``
re-exports everything a caller needs.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, NamedTuple

from stack_intel.doc_regions import Unavailable
from stack_intel.doc_rules import BROKEN_STATUSES, NO_BINDINGS, DocRefsConfig, backend_route_segments, is_root_catch_all
from stack_intel.markdown_facts import Heading
from stack_intel.problems import Problem, partition
from stack_intel.result_types import library_text
from stack_intel.symbol_row import SymbolRow


@dataclass(frozen=True)
class Reference:
    """One thing a doc names.

    ``kind``: link, path, route, symbol, command or file_claim (a doc saying a name is
    in a file; its ``target`` is ``path::name``). ``text``: as written (an ignore
    entry matches it exactly). ``context``: the block it sits in (``prose``,
    ``heading``, ``table``, ``html``, or ``fence`` for a line of a code block;
    a code span carries its block's context). ``target``: the repository path, live route
    (``METHOD /path``) or name it resolved to, or for a missing path the path
    it was looked for at, so a lookup still finds docs naming a deleted file.
    ``checked``: the check's verdict depends on it (False for skipped,
    not-checked and Tier B references). ``defined_in``: ``file:line`` of the
    definitions it resolved to: owner-matched symbol-index entries for
    symbols, line 1 of the defining file for a subagent, skill or command
    name, handlers for routes, the page file for frontend routes.
    ``route``: ``(canonical method or None, path as written)`` for routes.
    ``fix``: for a failing reference, the one change that makes it pass, built
    from facts the check proved (``doc_fixes``); None otherwise. ``unread``: for a
    route that is ``not_checked`` because the analysis did not read every route,
    what it did not read. ``evidence``: False for a failing reference that no rename,
    removal or similar name was found for (``doc_fixes``).
    """

    doc: str
    line: int
    kind: str
    text: str
    context: str
    target: str | None
    status: str
    detail: str | None
    checked: bool
    defined_in: tuple[str, ...] = ()
    route: tuple[str | None, str] | None = None
    fix: str | None = None
    unread: tuple[str, ...] = ()
    # Fails but for its doc being a record of past work.
    in_record: bool = False
    evidence: bool = True
    absent: bool = False

    @property
    def broken(self) -> bool:
        return self.status in BROKEN_STATUSES


@dataclass(frozen=True)
class DocEntry:
    """One scope doc: the checks its rule allows, its headings and references.
    ``default_rule``: the rule is one of the built-in ``DEFAULT_RULES``.
    ``agent``: an agent instruction file, or a JSON file an agent reads
    (its references are the scripts and commands it names).
    """

    doc: str
    checks: tuple[str, ...]
    rule_reason: str | None
    headings: tuple[Heading, ...]
    references: tuple[Reference, ...]
    default_rule: bool = False
    agent: bool = False

    @property
    def outbound(self) -> tuple[Reference, ...]:
        """The doc's links (external ones included, as ``skipped``)."""
        return tuple(ref for ref in self.references if ref.kind == "link")


@dataclass(frozen=True)
class ConfigFinding:
    file: str
    line: int
    kind: str
    text: str
    message: str
    fix: str | None = None


class Finding(NamedTuple):
    file: str
    line: int
    kind: str
    status: str
    text: str
    message: str
    fix: str | None = None
    evidence: bool = True
    absent: bool = False

    @property
    def fails(self) -> bool:
        """A missing name that no line of code holds or held is listed, and passes: most are another
        system's.
        """
        return not self.absent


@dataclass(frozen=True)
class RouteRow:
    method: str
    path: str
    kind: str
    handler: str
    file: str
    line: int
    segments: tuple[str, ...] = ()
    library: str = ""  # where installed code defines the handler; ``file``/``line`` are then the include that mounts it
    handler_id: str = ""  # ``module:qualname``; ``handler`` is the short name
    other_app: bool = False  # served by a FastAPI app beside the configured one

    @property
    def display(self) -> str:
        return f"{self.method} {self.path}"

    @property
    def root_catch_all(self) -> bool:
        """The route starts with a catch-all (``/{full_path:path}``, or a
        parameter then catch-alls), so it serves almost any path. A route
        whose catch-all follows a configured prefix is found with
        ``is_root_catch_all(segments, prefixes)``.
        """
        return is_root_catch_all(self.segments)


NO_BODIES: Mapping[tuple[str, str, tuple[str, ...], int], str | Unavailable] = MappingProxyType({})


@dataclass(frozen=True)
class DocReport:
    """Everything the check and the lookup tool need.

    ``inbound`` maps a Markdown file to the ``(doc, line)`` of scope-doc links
    reaching it (a directory link reaches its README/index). ``reachable``:
    every Markdown file reached from the reachability root. ``problems`` holds
    diagnostics (``complete`` turns False) and limitations apart.

    ``only``: the docs a scoped report was limited to, None for a full one. A
    scoped report gives each of those docs the entry the full report gives
    it. It leaves out what is a verdict over every doc (``orphans``,
    ``inbound`` and ``reachable`` are empty) and the unused ignore entries of
    the other docs. Its ``routes`` and ``symbols`` are empty when none of its
    docs' checks read them.

    ``route_diagnostics``: the backend route analysis's own diagnostics, also among ``problems``.

    ``lines``: the lines a focused report was limited to in each of its docs,
    None for every line. Of each doc it holds the links, wherever they sit,
    and the references on those lines, each as the full report gives it. It
    names no unused ignore entry, and its ``routes`` and ``symbols`` are empty
    when none of the references it holds read them.
    """

    docs: Mapping[str, DocEntry]
    inbound: Mapping[str, tuple[tuple[str, int], ...]]
    orphans: tuple[str, ...]
    reachable: frozenset[str]
    config_findings: tuple[ConfigFinding, ...]
    routes: tuple[RouteRow, ...]
    route_limitations: tuple[Mapping[str, Any], ...]
    symbols: tuple[SymbolRow, ...]
    problems: tuple[Problem, ...]
    config: DocRefsConfig
    # Package directory → the names its `__init__.py` binds, as the check
    # used them, so the lookup qualifies dotted names the same way.
    package_bindings: Mapping[str, frozenset[str]] = NO_BINDINGS
    only: frozenset[str] | None = None
    route_diagnostics: tuple[Mapping[str, Any], ...] = ()
    # References of the generated files (the agent cards), which are not docs of the report.
    file_references: tuple[Reference, ...] = ()
    # What each region of a kind ``doc_generate`` writes should hold, by (doc, kind, arguments, begin line),
    # or why it is not generated: what ``doc-sync`` writes and ``doc-check`` compares.
    region_bodies: Mapping[tuple[str, str, tuple[str, ...], int], str | Unavailable] = NO_BODIES
    lines: Mapping[str, tuple[range, ...]] | None = None
    # The subagents, skills and commands the repository defines (`agent_names.AgentNames.symbol_rows`):
    # the definitions of the names an agent file's mentions resolve to outside the symbol index.
    agent_symbols: tuple[SymbolRow, ...] = ()
    # `path:line: message` lines that are no finding: generated text from another release, or text the
    # record of generated text does not hold (`generated_record`).
    notes: tuple[str, ...] = ()

    @property
    def diagnostics(self) -> list[Problem]:
        return partition(self.problems)[0]

    @property
    def limitations(self) -> list[Problem]:
        return partition(self.problems)[1]

    @property
    def complete(self) -> bool:
        return not self.diagnostics

    def references(self) -> Iterator[Reference]:
        for entry in self.docs.values():
            yield from entry.references
        yield from self.file_references

    def reference_counts(self) -> dict[str, dict[str, int]]:
        """``{kind: {status: count}}``."""
        counts: dict[str, dict[str, int]] = {}
        for ref in self.references():
            by_status = counts.setdefault(ref.kind, {})
            by_status[ref.status] = by_status.get(ref.status, 0) + 1
        return counts

    def findings(self) -> list[Finding]:
        """Every failure as ``(file, line, kind, status, text, message, fix, evidence)``,
        sorted by file, line, kind and text.
        """
        out = [
            Finding(
                ref.doc,
                ref.line,
                ref.kind,
                ref.status,
                ref.text,
                reference_message(ref),
                ref.fix,
                ref.evidence,
                ref.absent,
            )
            for ref in self.references()
            if ref.broken
        ]
        if self.config.reachability is not None:
            root = self.config.reachability.root
            out.extend(
                Finding(
                    doc,
                    1,
                    "orphan",
                    "orphaned",
                    doc,
                    f"orphaned doc: not reachable from {root}",
                    f"link {doc} from {root} or from a page reachable from it",
                )
                for doc in self.orphans
            )
        out.extend(Finding(f.file, f.line, f.kind, "unused", f.text, f.message, f.fix) for f in self.config_findings)
        return sorted(out, key=lambda f: (f.file, f.line, f.kind, f.text))


_MESSAGE_HEADS: Mapping[tuple[str, str], str] = {
    ("link", "missing"): "broken link",
    ("link", "anchor_missing"): "broken anchor",
    ("path", "missing"): "stale path",
    ("route", "missing"): "route not found",
    ("route", "weak_param"): "route not found",
    ("route", "ambiguous"): "route not specific",
    ("route", "method_differs"): "route method differs",
    ("route", "unmounted"): "route not mounted",
    ("symbol", "missing"): "symbol not found",
    ("file_claim", "wrong_file"): "name not in the file the doc names",
    ("command", "missing"): "command not found",
    ("region", "stale"): "stale generated text",
    ("region", "other_release"): "generated text from another release",
    ("region", "invalid_region"): "invalid generated region",
}


def reference_message(ref: Reference) -> str:
    """``broken link: ./x.md (docs/x.md does not exist)`` and the like."""
    head = _MESSAGE_HEADS.get((ref.kind, ref.status), f"{ref.kind} {ref.status}")
    return f"{head}: {ref.text} ({ref.detail})" if ref.detail else f"{head}: {ref.text}"


def route_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[RouteRow, ...]:
    """DI route rows (``build_di`` ``routes``/``unmounted_routes``) → RouteRow."""
    return tuple(
        RouteRow(
            method=str(row["method"]),
            path=str(row["path"]),
            kind=str(row.get("kind", "")),
            handler=str(row.get("handler", "")),
            file=str(row.get("file", "")),
            line=int(row.get("line") or 0),
            segments=backend_route_segments(str(row["path"])),
            library=library_text(row["library"]) if row.get("library") else "",
            handler_id=str(row.get("handler_id", "")),
            other_app=bool(row.get("other_app")),
        )
        for row in rows
    )


def symbol_rows(symbols: Iterable[Any]) -> tuple[SymbolRow, ...]:
    """Accepts ``SymbolRow`` objects as they are (``SymbolIndex.python_universe``,
    ``typescript_universe``), ``{name, kind, container, file, line, language}``
    mappings and the ``(rel, PySymbol)`` / ``(rel, TsDecl)`` pairs that
    ``SymbolIndex.python_symbols`` and ``typescript_decls`` return. Each
    attribute a class's methods assign on ``self`` is a row of its own: a doc
    names ``Class.attr`` for it as for a class variable.
    """
    out: list[SymbolRow] = []
    for item in symbols:
        if type(item) is SymbolRow:
            out.append(item)
            continue
        if isinstance(item, Mapping):
            out.append(
                SymbolRow(
                    name=str(item["name"]),
                    kind=str(item.get("kind", "")),
                    container=item.get("container"),
                    file=str(item["file"]),
                    line=int(item.get("line") or 0),
                    language=str(item.get("language", "python" if str(item["file"]).endswith(".py") else "typescript")),
                    scope=str(item.get("scope", "module")),
                )
            )
            continue
        rel, symbol = item
        language = "python" if rel.endswith(".py") else "typescript"
        out.append(
            SymbolRow(
                name=symbol.name,
                kind=symbol.kind,
                container=symbol.container,
                file=rel,
                line=symbol.line,
                language=language,
                scope=getattr(symbol, "scope", "module"),
            )
        )
        owner = f"{symbol.container}.{symbol.name}" if symbol.container else symbol.name
        out.extend(
            SymbolRow(attr, "variable", owner, rel, symbol.line, language, "class")
            for attr in getattr(symbol, "instance_attrs", ())
        )
    return tuple(out)
