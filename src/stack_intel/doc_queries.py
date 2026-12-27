"""Query semantics for the docs check and `doc_refs`: pure functions
over a `doc_refs.DocReport`.

Nothing here reads a file, runs the analysis or formats text, as in `queries`.
`doc_refs` is never imported at load, because it needs markdown-it-py and the server
must start without it (``tests/test_server_start.py``): a report reaches these functions already built, and its
types are read by attribute. Path, route and owner rules come from `doc_rules`,
the same ones the check resolves references with, so a lookup and the check
agree on what a mention names.

Keep this module importable on an older interpreter (no PEP 695/758 syntax), like
the rest of the server.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from stack_intel import doc_rules
from stack_intel.code_paths import is_under
from stack_intel.problems import limitation
from stack_intel.queries import DOC_ROUTE_KINDS, DOCS, AnswerScope, Page, Relevance, page, problem_dicts, relevance_of
from stack_intel.result_types import ProblemDict

if TYPE_CHECKING:
    from stack_intel.doc_report import DocReport, Reference


@dataclass(frozen=True)
class AgentFiles:
    """What the check covered of the agent files: ``files`` read (instruction
    files and the JSON files agents read), ``references`` they name and
    ``findings`` in them (structure and references).
    """

    files: int = 0
    references: int = 0
    findings: int = 0


@dataclass(frozen=True)
class DocCheck:
    """The docs check's verdict over a `doc_refs.DocReport`.

    ``findings`` are `doc_report.Finding` rows in the report's order (file,
    line, kind, text). ``doc_count`` counts the docs that are no agent files, which ``agent_files``
    counts. ``reference_count`` counts every reference the docs and agent files
    name and ``checked_count`` the ones whose status decides the verdict
    (skipped, not-checked and Tier B references are not). ``limitations``
    are the report's own plus the DI route gaps the runtime passed in
    (`queries.BACKEND_ROUTE_GAP_KINDS`): a failing route reference that a gap
    `problems.may_hide_routes` accepts could serve is `not_checked`, but for a whole
    path the analysis knows with another method under a gap that only hides router
    registrations. A `mount_shadows_route` gap never does, and a StaticFiles mount only for
    `GET` and `HEAD`. ``docs_configured`` is False when the config has no
    ``[docs]`` table or it has no scope: only the agent files were checked.
    ``rule_docs`` lists each doc a rule narrowed (``doc``, ``checks``,
    ``reason``, ``default``: a built-in rule, not the config's).
    ``unchecked``: the status of each reference that is not checked, counted.
    ``home_outside``: the ``~/`` paths no ``[docs.home_paths]`` key maps and the ``~name/`` paths, which lie
    outside the repository and are left out of every count above.
    ``agent_files``: the part of the above that lies in agent files.
    ``unread_routes``: the route mentions and route tables left ``not_checked``
    because the analysis did not read every route, and ``unread_reasons``: what it did not
    read. Either makes the answer not complete, though ``complete`` (no
    diagnostic) alone decides the exit code.
    """

    findings: list[Any]
    doc_count: int
    reference_counts: dict[str, dict[str, int]]
    reference_count: int
    checked_count: int
    complete: bool
    diagnostics: Sequence[Mapping[str, object]]
    limitations: Sequence[Mapping[str, object]]
    docs_configured: bool = True
    rule_docs: list[dict[str, Any]] = field(default_factory=list)
    agent_files: AgentFiles = AgentFiles()
    # Instruction files, those another one imports among them: what `agent_files.files` counts.
    agent_paths: frozenset[str] = frozenset()
    notes: list[str] = field(default_factory=list)
    unchecked: dict[str, int] = field(default_factory=dict)
    home_outside: int = 0
    unread_routes: int = 0
    unread_reasons: tuple[str, ...] = ()
    # References that would fail but for their doc being a record of past work.
    in_records: int = 0

    @property
    def default_rule_docs(self) -> int:
        return sum(1 for row in self.rule_docs if row["default"] and row["doc"] not in self.agent_paths)

    @property
    def analysis(self) -> dict[str, Any]:
        complete = self.complete and not self.unread_routes
        return {"complete": complete, "diagnostics": self.diagnostics, "analysis_limitations": self.limitations}

    @property
    def relevance(self) -> Relevance:
        """A route limitation can hide or flip only a route reference, so it belongs to a check that reported one."""
        routes = bool(self.reference_counts.get("route") or self.unread_routes)
        flags = tuple(routes or lim.get("kind") not in DOC_ROUTE_KINDS for lim in self.limitations)
        return Relevance(tuple(self.limitations), flags)


def _report_problems(report: DocReport, extra: Iterable[Any] = ()) -> tuple[list[ProblemDict], list[ProblemDict]]:
    """(diagnostics, limitations) of ``report``, with ``extra`` problems sorted
    into the two by their ``category``. ``report.route_limitations`` holds only
    route gaps: the runtime filters the DI limitations before the report is
    built, so the check's route verdicts and this list agree.
    """
    added = problem_dicts(extra)
    diagnostics = [*problem_dicts(report.diagnostics), *(p for p in added if p.get("category"))]
    limitations = [
        *problem_dicts(report.limitations),
        *(p for p in added if not p.get("category")),
        *(cast("ProblemDict", dict(lim)) for lim in report.route_limitations),
    ]
    return diagnostics, limitations


def _docs_not_configured(config_path: str | None) -> ProblemDict:
    note = limitation(
        "not_configured",
        stage=doc_rules.STAGE,
        file=config_path,
        line=None,
        message="no [docs] scope: no docs were checked, only the agent files",
    )
    return problem_dicts([note])[0]


def _outside_home(ref: Reference) -> bool:
    return ref.detail in (doc_rules.HOME_UNMAPPED, doc_rules.HOME_OTHER_USER)


def _counts(references: Iterable[Any]) -> dict[str, dict[str, int]]:
    """``{kind: {status: count}}``."""
    counts: dict[str, dict[str, int]] = {}
    for ref in references:
        by_status = counts.setdefault(ref.kind, {})
        by_status[ref.status] = by_status.get(ref.status, 0) + 1
    return counts


def doc_check(
    report: DocReport | None,
    extra_findings: Iterable[Any] = (),
    *,
    config_path: str | None = None,
    agent_files: Collection[str] = (),
) -> DocCheck:
    """``report`` is a `doc_refs.DocReport`, or None without ``[docs]`` and
    without agent files to read (then ``config_path`` names the config the
    limitation points at); ``extra_findings`` (the agent files') are merged into
    its findings in the same order, but for a file a rule turns every check off for. ``agent_files``: the agent files
    the structure check read.
    """
    if report is None:
        findings = sorted(extra_findings, key=lambda f: (f.file, f.line, f.kind, f.text))
        agents = AgentFiles(len(set(agent_files)), 0, sum(1 for f in findings if f.file in set(agent_files)))
        return DocCheck(
            findings,
            0,
            {},
            0,
            0,
            complete=True,
            diagnostics=[],
            limitations=[_docs_not_configured(config_path)],
            docs_configured=False,
            agent_files=agents,
            agent_paths=frozenset(agent_files),
        )
    diagnostics, limitations = _report_problems(report)
    docs_configured = report.config.docs_configured
    if not docs_configured:
        limitations = [*limitations, _docs_not_configured(report.config.path)]
    everything = list(report.references())
    references = [ref for ref in everything if not _outside_home(ref)]
    extra = [f for f in extra_findings if not report.config.checks_off(f.file)]
    findings = sorted([*report.findings(), *extra], key=lambda f: (f.file, f.line, f.kind, f.text))
    agent_docs = {entry.doc for entry in report.docs.values() if entry.agent}
    agent_paths = agent_docs | set(agent_files)
    unchecked = Counter(ref.status for ref in references if not ref.checked)
    unread = [ref for ref in references if ref.unread]
    return DocCheck(
        findings=findings,
        doc_count=len(report.docs.keys() - agent_docs),
        reference_counts=_counts(references),
        reference_count=len(references),
        checked_count=sum(1 for ref in references if ref.checked),
        complete=not diagnostics,
        agent_paths=frozenset(agent_paths),
        diagnostics=diagnostics,
        limitations=limitations,
        docs_configured=docs_configured,
        agent_files=AgentFiles(
            len(agent_paths),
            sum(
                1 for entry in report.docs.values() if entry.agent for ref in entry.references if not _outside_home(ref)
            ),
            sum(1 for f in findings if f.file in agent_paths),
        ),
        rule_docs=[
            {"doc": entry.doc, "checks": list(entry.checks), "reason": entry.rule_reason, "default": entry.default_rule}
            for entry in report.docs.values()
            if entry.rule_reason is not None
        ],
        notes=list(report.notes),
        unchecked=dict(unchecked),
        home_outside=len(everything) - len(references),
        in_records=sum(ref.in_record for ref in references),
        unread_routes=len(unread),
        unread_reasons=tuple(dict.fromkeys(reason for ref in unread for reason in ref.unread)),
    )


# A symbol query: an identifier or a dotted name (`$` for JavaScript names), or a
# subagent, skill or command name as the check reads one in an agent file
# (`code-review`, `frontend:test`, `/deploy`; `doc_rules.agent_name`).
_DOC_SYMBOL_RE = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
# Route statuses whose `defined_in` is the code the mention names: the path
# matched a live route (any method), an unmounted one, or a frontend page.
# Prefix, suffix and weak-parameter fits name no single route, so they would
# tie a doc to every handler under a path.
_ROUTE_DEFINED_STATUSES = frozenset({"ok", "method_differs", "unmounted", "frontend"})


def parse_doc_route(text: str) -> tuple[str | None, str] | None:
    """``"METHOD /path"`` or ``"/path"`` as the docs check reads a route in a
    doc, so a query and a mention normalize alike; None when it is neither.
    """
    return doc_rules.parse_route_text(text)


def is_doc_symbol(text: str) -> bool:
    if _DOC_SYMBOL_RE.fullmatch(text) is not None:
        return True
    return text == text.strip() and bool(doc_rules.agent_name(text) or doc_rules.slash_command(text))


def doc_lookup_needs_frontend(*, file: str | None, symbol: str | None, frontend_root: str) -> bool:
    """Whether the answer depends on frontend definition locations: a symbol
    query, or a file query under ``frontend_root`` (its symbols resolve to it
    only through those locations).
    """
    return symbol is not None or (file is not None and is_under(file, frontend_root))


class Definition(TypedDict):
    """A symbol query's definition (``name`` to ``scope``) or a route query's live route (``method`` to
    ``library``).
    """

    kind: str
    file: str
    line: int
    name: NotRequired[str]
    container: NotRequired[str | None]
    language: NotRequired[str]
    scope: NotRequired[str]
    method: NotRequired[str]
    path: NotRequired[str]
    handler: NotRequired[str]
    library: NotRequired[str]


class MentionRow(TypedDict):
    """A doc's reference, as a lookup lists it."""

    file: str
    line: int
    kind: str
    text: str
    target: str | None
    status: str
    detail: str | None
    message: str | None
    fix: str | None
    checked: bool
    defined_in: list[str]
    ambiguous: bool | None


class SymbolDocRow(TypedDict):
    """A doc's mentions of the symbols a file defines: how many, and the first line."""

    file: str
    count: int
    line: int


class InboundRow(TypedDict):
    file: str
    line: int


@dataclass(frozen=True)
class DocRefs:
    """`doc_refs` over a `doc_refs.DocReport`.

    ``kind`` is the query kind (file, route, symbol or doc) and ``value`` the
    query as normalized (``method`` only for routes). ``symbol_docs`` (file
    queries without a kind filter) counts the symbol mentions among
    ``mentions`` by doc. Lists a kind does not
    use are None: ``definitions`` for route and symbol queries, ``mentions``
    and ``doc_count`` for file, route and symbol queries, ``links``,
    ``references``, ``inbound``, ``checks``, ``in_scope`` and ``reachable``
    for doc queries (``reachable`` is also None for a doc outside the orphan
    check). ``ambiguous`` (symbol queries only) is true when the definitions
    span more than one owner or file, so the mentions may be of different
    symbols; ``owners`` then names each (``Owner (file)``, or the file of a
    module-level one). ``not_analyzed`` says why a route or symbol query has
    no ``definitions`` at all: the config lacks the tables that would supply
    them, so "none found" would be a claim nothing checked.
    """

    kind: str
    value: str
    method: str | None
    complete: bool
    diagnostics: Sequence[Mapping[str, object]]
    limitations: Sequence[Mapping[str, object]]
    definitions: Page[Definition] | None = None
    mentions: Page[MentionRow] | None = None
    doc_count: int | None = None
    symbol_docs: Page[SymbolDocRow] | None = None
    symbol_count: int = 0
    mention_kind: str | None = None
    links: Page[MentionRow] | None = None
    references: Page[MentionRow] | None = None
    inbound: Page[InboundRow] | None = None
    reachable: bool | None = None
    reachability_root: str | None = None
    checks: list[str] | None = None
    in_scope: bool | None = None
    ambiguous: bool | None = None
    owners: list[str] | None = None
    not_analyzed: str | None = None

    @property
    def analysis(self) -> dict[str, Any]:
        return {"complete": self.complete, "diagnostics": self.diagnostics, "analysis_limitations": self.limitations}

    @property
    def relevance(self) -> Relevance:
        defined = frozenset(d["file"] for d in (self.definitions.items if self.definitions else ()))
        return relevance_of(AnswerScope(frozenset({DOCS}), files=defined), self.limitations)

    @property
    def query_text(self) -> str:
        return f"{self.method} {self.value}" if self.method else self.value


def _location_file(location: str) -> str:
    return location.rsplit(":", 1)[0]


def _ref_row(ref: Reference, message: Callable[[Reference], str], *, ambiguous: bool | None = None) -> MentionRow:
    return {
        "file": ref.doc,
        "line": ref.line,
        "kind": ref.kind,
        "text": ref.text,
        "target": ref.target,
        "status": ref.status,
        "detail": ref.detail,
        "message": message(ref) if ref.status in doc_rules.BROKEN_STATUSES else None,
        "fix": ref.fix if ref.status in doc_rules.BROKEN_STATUSES else None,
        "checked": ref.checked,
        "defined_in": list(ref.defined_in),
        "ambiguous": ambiguous,
    }


def _ref_order(ref: Reference) -> tuple[str, int, str, str]:
    return (ref.doc, ref.line, ref.kind, ref.text)


def _path_variants(path: str, prefixes: Iterable[str]) -> list[tuple[str, ...]]:
    """``path`` as segments, as written and with a configured route prefix
    added or omitted, the variants the check tries for a mention.
    """
    return [doc_rules.mention_segments(variant) for variant in doc_rules.route_path_variants(path, prefixes)]


def _same_route_path(a: str, b: str, prefixes: Iterable[str]) -> bool:
    """Either path fills the other, parameter names ignored (``{id}`` and
    ``{appointment_id}`` agree; ``/appointments/42`` fits ``{id}``). A
    ``.../tail`` mention ``a`` agrees with a query that ends that way.
    """
    tail = doc_rules.route_tail(a)
    if tail is not None:
        segments = doc_rules.mention_segments(tail)
        return any(_same_route_end(segments, y) for y in _path_variants(b, prefixes))
    return any(
        doc_rules.match_segments(x, y) == "exact" or doc_rules.match_segments(y, x) == "exact"
        for x in _path_variants(a, prefixes)
        for y in _path_variants(b, prefixes)
    )


def _same_route_end(tail: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """The tail fills the end of ``path``, or that end fills the tail."""
    return any(
        doc_rules.match_segments(tail, path[start:]) == "exact"
        or doc_rules.match_segments(path[start:], tail) == "exact"
        for start in range(len(path))
    )


def _file_mention(ref: Reference, path: str, nonlocal_defs: frozenset[tuple[str, str]]) -> tuple[bool, bool | None]:
    """(whether ``ref`` mentions the file or directory ``path``, ambiguous).
    A symbol counts only through a definition outside a function body: a
    local variable or parameter (``id``, ``value``) is not what a doc names.
    """
    if ref.kind in ("link", "path", "command"):
        # An in-page anchor link targets its own doc; it does not mention it.
        own_anchor = ref.kind == "link" and ref.target == ref.doc
        return ref.target is not None and not own_anchor and is_under(ref.target, path), None
    if ref.kind == "file_claim":
        return is_under((ref.target or "").rpartition("::")[0], path), None
    if ref.kind == "route":
        if ref.status not in _ROUTE_DEFINED_STATUSES:
            return False, None
        return any(is_under(_location_file(loc), path) for loc in ref.defined_in), None
    name = doc_rules.last_part(ref.target or "")
    # An agent name is defined whole: `ship.it` is a skill, not `it` of `ship`.
    files = [_location_file(loc) for loc in ref.defined_in if {(loc, name), (loc, ref.target)} & nonlocal_defs]
    if not any(is_under(f, path) for f in files):
        return False, None
    return True, any(not is_under(f, path) for f in files)


def _symbol_matches(ref: Reference, query: str, locations: frozenset[str]) -> bool:
    """A bare query matches the whole name or its first or last part
    (``Appointment`` finds ``Appointment.status``; ``status`` finds it too). A
    dotted query names one attribute of one owner, so it matches that text, a
    name that goes on from it (``AuditAction.X.value``), or a longer dotted
    name ending in it. With definitions, that longer name must resolve to one
    of them (``models.Appointment.status``), never another owner's ``status``;
    without any, owners can't be told apart, so every such name matches.
    """
    name = ref.target
    if not name:
        return False
    if "." not in query:
        return name == query or name.startswith(query + ".") or name.endswith("." + query)
    if name == query or name.startswith(query + "."):
        return True
    if not locations:
        return name.endswith("." + query)
    return (
        "." in name
        and name.rsplit(".", 1)[-1] == query.rsplit(".", 1)[-1]
        and any(loc in locations for loc in ref.defined_in)
    )


def _definition_owners(definitions: Iterable[Mapping[str, Any]]) -> list[str]:
    """Each distinct defining owner: ``Owner (file)``, or the file alone for a
    module-level definition.
    """
    owners = {(d["container"], d["file"]) for d in definitions}
    return [
        f"{container} ({file})" if container else file
        for container, file in sorted(owners, key=lambda o: (o[1], o[0] or ""))
    ]


def _symbol_definitions(
    symbols: Iterable[Any],
    query: str,
    bindings: Mapping[str, frozenset[str]] = doc_rules.NO_BINDINGS,
    agent_symbols: Iterable[Any] = (),
) -> list[Definition]:
    """Symbol-table rows for ``query``; a dotted ``Owner.attr`` needs a row
    for ``attr`` whose container and module fit the qualifiers as the check
    resolves them (`doc_rules.qualifiers_match`, with the report's package
    ``bindings``). A subagent, skill or command of ``agent_symbols`` is a
    definition when its name is the whole query, as the check resolves it.
    """
    parts = query.split(".")
    if len(parts) == 1:
        rows = [s for s in symbols if s.name == query]
    else:
        rows = [
            s
            for s in symbols
            if s.name == parts[-1]
            and doc_rules.qualifiers_match(
                s.container, s.file, parts[:-1], name=s.name, scope=s.scope, bindings=bindings
            )
        ]
    rows.extend(s for s in agent_symbols if s.name == query)
    rows.sort(key=lambda s: (s.file, s.line, s.name))
    return [
        {
            "name": s.name,
            "kind": s.kind,
            "container": s.container,
            "file": s.file,
            "line": s.line,
            "language": s.language,
            "scope": s.scope,
        }
        for s in rows
    ]


def _route_definitions(
    routes: Iterable[Any], method: str | None, path: str, prefixes: Iterable[str]
) -> list[Definition]:
    variants = _path_variants(path, prefixes)
    rows = [
        r
        for r in routes
        if doc_rules.methods_compatible(method, r.method)
        and any(doc_rules.match_segments(v, r.segments) == "exact" for v in variants)
    ]
    rows.sort(key=lambda r: (r.path, r.method, r.file, r.line))
    return [
        {
            "method": r.method,
            "path": r.path,
            "kind": r.kind,
            "handler": r.handler,
            "file": r.file,
            "line": r.line,
            **({"library": r.library} if r.library else {}),
        }
        for r in rows
    ]


def doc_refs_lookup(
    report: DocReport,
    *,
    file: str | None = None,
    route: str | None = None,
    symbol: str | None = None,
    doc: str | None = None,
    limit: int | None,
    kind: str | None = None,
    frontend_problems: Iterable[Any] = (),
) -> DocRefs:
    """``report`` is a `doc_refs.DocReport`. ``kind`` narrows a file query to one kind of mention. Exactly one of ``file``
    (repository-relative, need not exist), ``route`` (``METHOD /path`` or
    ``/path``), ``symbol`` or ``doc`` is given; the tool validates them first.
    ``frontend_problems`` join the analysis of a lookup that needs frontend
    definitions.
    """
    # The report exists, so its module (and markdown-it-py) is already loaded.
    from stack_intel.doc_report import reference_message

    given = [
        name
        for name, value in (("file", file), ("route", route), ("symbol", symbol), ("doc", doc))
        if value is not None
    ]
    if len(given) != 1:
        raise ValueError(f"give exactly one of file, route, symbol or doc, got {given or 'none'}")
    diagnostics, limitations = _report_problems(report, frontend_problems)
    analysis = {"complete": not diagnostics, "diagnostics": diagnostics, "limitations": limitations}

    if doc is not None:
        return _doc_lookup(report, doc, limit, reference_message, analysis)

    method: str | None = None
    definitions: list[Definition] | None = None
    owners: list[str] | None = None
    not_analyzed: str | None = None
    rows: list[MentionRow] = []
    symbol_docs: Page[SymbolDocRow] | None = None
    refs = sorted(report.references(), key=_ref_order)
    config = report.config
    if file is not None:
        value = file
        nonlocal_defs = frozenset(
            (s.location, s.name) for s in (*report.symbols, *report.agent_symbols) if s.scope != "local"
        )
        for ref in refs:
            hit, ambiguous = _file_mention(ref, file, nonlocal_defs)
            if hit and kind in (None, ref.kind):
                rows.append(_ref_row(ref, reference_message, ambiguous=ambiguous))
        # What names the file itself comes before its routes, and both before its symbols.
        rows.sort(key=lambda row: (row["kind"] == "symbol", row["kind"] == "route"))
        if kind is None:
            symbol_docs = page(_symbol_docs(rows), limit)
    elif route is not None:
        parsed = parse_doc_route(route)
        if parsed is None:
            raise ValueError(f"route {route!r} is not 'METHOD /path' or '/path'")
        method, value = parsed
        prefixes = report.config.route_prefixes
        for ref in refs:
            if ref.kind != "route" or ref.route is None:
                continue
            ref_method, ref_path = ref.route
            if method is not None and ref_method is not None and ref_method != method:
                continue
            if _same_route_path(ref_path, value, prefixes):
                rows.append(_ref_row(ref, reference_message))
        if config.backend_configured:
            definitions = _route_definitions(report.routes, method, value, prefixes)
        else:
            not_analyzed = f"Routes not analyzed: no [backend] table in {config.path}."
    else:
        assert symbol is not None
        # `/deploy` names what the check resolves the span `/deploy` to: the command or skill `deploy`.
        value = symbol = doc_rules.slash_command(symbol) or symbol
        definitions = _symbol_definitions(report.symbols, symbol, report.package_bindings, report.agent_symbols)
        owners = _definition_owners(definitions)
        locations = frozenset(f"{d['file']}:{d['line']}" for d in definitions or ())
        rows = [
            _ref_row(ref, reference_message)
            for ref in refs
            if ref.kind == "symbol" and _symbol_matches(ref, symbol, locations)
        ]

    return DocRefs(
        kind=given[0],
        value=value,
        method=method,
        complete=analysis["complete"],
        diagnostics=diagnostics,
        limitations=limitations,
        definitions=None if definitions is None else page(definitions, limit),
        mentions=page(rows, limit),
        doc_count=len({row["file"] for row in rows}),
        symbol_docs=symbol_docs,
        mention_kind=kind,
        symbol_count=sum(row["kind"] == "symbol" for row in rows),
        ambiguous=None if owners is None else len(owners) > 1,
        owners=owners,
        not_analyzed=not_analyzed,
    )


def _symbol_docs(rows: Iterable[MentionRow]) -> list[SymbolDocRow]:
    found: dict[str, SymbolDocRow] = {}
    for row in rows:
        if row["kind"] == "symbol":
            entry = found.setdefault(row["file"], {"file": row["file"], "count": 0, "line": row["line"]})
            entry["count"] += 1
    return list(found.values())


def _doc_lookup(
    report: DocReport,
    doc: str,
    limit: int | None,
    message: Callable[[Reference], str],
    analysis: Mapping[str, Any],
) -> DocRefs:
    entry = report.docs.get(doc)
    references = list(entry.references) if entry is not None else []
    links = [_ref_row(ref, message) for ref in references if ref.kind == "link"]
    code = [_ref_row(ref, message) for ref in references if ref.kind != "link"]
    inbound: list[InboundRow] = [{"file": source, "line": line} for source, line in report.inbound.get(doc, ())]
    config = report.config
    return DocRefs(
        kind="doc",
        value=doc,
        method=None,
        complete=analysis["complete"],
        diagnostics=analysis["diagnostics"],
        limitations=analysis["limitations"],
        links=page(links, limit),
        references=page(code, limit),
        inbound=page(inbound, limit),
        reachable=(doc in report.reachable) if config.in_orphan_scope(doc) else None,
        reachability_root=None if config.reachability is None else config.reachability.root,
        checks=list(entry.checks) if entry is not None else None,
        in_scope=entry is not None,
    )
