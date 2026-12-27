"""Response rendering for the docs check (``doc_check.py --json``) and
`doc_refs`, from the typed results in `doc_queries`.

The envelope, `Body` and the shared fragments come from `presenters`, so a
docs reply has the same banners and JSON shape as every other tool's.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from stack_intel import doc_queries, problems
from stack_intel.presenters import Body, fit_rows, incomplete_banner, omitted_note
from stack_intel.queries import Page
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.doc_compare import Compared
    from stack_intel.doc_report import Finding


def _finding_line(finding: Finding) -> str:
    fix = f". Fix: {finding.fix}" if finding.fix else ""
    return f"{finding.file}:{finding.line}: {finding.message}{fix}"


UNSEEN_HEADING = (
    "No rename, removal or similar name was found for these; they may be another system's names, "
    "and a missing symbol whose name no code ever held does not fail the check:"
)


def unread_routes_line(result: doc_queries.DocCheck) -> str | None:
    """What says up front that route references went unchecked for want of routes, and why; None when none did."""
    count = result.unread_routes
    if not count:
        return None
    references = "route reference" if count == 1 else "route references"
    reasons = problems.listed(result.unread_reasons)
    return f"{count} {references} NOT CHECKED, as routes the analysis did not read may serve them: {reasons}"


def doc_check_lines(result: doc_queries.DocCheck) -> tuple[list[str], list[str]]:
    """(finding lines, note lines). A finding line is ``path:line: message``,
    `printable`, those with evidence first, each group in the report's order; the notes are the incomplete banner with every diagnostic,
    then the limitations banner with every limitation. The CLI prints the two
    apart, so its standard output holds only findings.
    """
    findings = [printable(_finding_line(f)) for f in sorted(result.findings, key=lambda f: not f.evidence)]
    notes: list[str] = []
    if not result.complete:
        notes.append(incomplete_banner(result.diagnostics))
        for p in result.diagnostics:
            fix = f" Fix: {p['fix']}" if p.get("fix") else ""
            notes.append(printable(f"  [{p.get('kind')}] {problems.location_prefix(p)}{p.get('message')}{fix}"))
    if shown := result.relevance.relevant:
        notes.append(problems.limitations_banner(shown, total=len(result.limitations)))
    return findings, notes


def passing_lines(compared: Compared) -> list[str]:
    """The lines of the new findings a change does not fail for that have evidence; the others are counted.
    With no base read nothing is known to be new, and every one is listed.
    """
    listed = [f for f in compared.passing if f.evidence or compared.base is None]
    return [printable(f"{_finding_line(f)}. Does not fail") for f in listed]


def compared_notes(compared: Compared, flag: str) -> list[str]:
    """What ``doc-check`` with ``flag``, ``--base`` or ``--pushed``, says beside the findings it prints, so that
    none is left unsaid.
    """
    notes = list(compared.notes)
    listed = f"run doc-check without {flag} to list"
    if unseen := 0 if compared.base is None else sum(not f.evidence for f in compared.passing):
        other = (
            "finding, with no rename, removal or similar name, does"
            if unseen == 1
            else ("findings, with no rename, removal or similar name, do")
        )
        notes.append(f"{unseen} other new {other} not fail; {listed} {'it' if unseen == 1 else 'them'}")
    if older := compared.older:
        already = "finding was" if older == 1 else "findings were"
        notes.append(
            f"{older} {already} already at {(compared.base or '')[:12]}; {listed} {'it' if older == 1 else 'them'}"
        )
    return [printable(f"doc-check: {note}") for note in notes]


def doc_check(result: doc_queries.DocCheck, compared: Compared | None = None) -> Body:
    """The ``--json`` reply. Its text is only the finding lines: `envelope`
    adds the banners, and the CLI's text output comes from `doc_check_lines`.
    With ``compared`` its findings are the ones the base did not have.
    """
    new = result.findings if compared is None else compared.new
    passing = frozenset(() if compared is None else compared.passing)
    payload = {
        "findings": [
            {
                "file": f.file,
                "line": f.line,
                "kind": f.kind,
                "status": f.status,
                "text": f.text,
                "message": f.message,
                "fix": f.fix,
                "evidence": f.evidence,
                "fails": f.fails and f not in passing,
            }
            for f in new
        ],
        "finding_count": len(new),
        "base": None if compared is None else compared.base,
        "older_count": None if compared is None or compared.base is None else compared.older,
        "notes": result.notes,
        "doc_count": result.doc_count,
        "reference_count": result.reference_count,
        "checked_count": result.checked_count,
        "reference_counts": result.reference_counts,
        "in_records": result.in_records,
        "routes_not_checked": (
            {"references": result.unread_routes, "reasons": list(result.unread_reasons)}
            if result.unread_routes
            else None
        ),
        "home_outside": result.home_outside,
        "rule_docs": result.rule_docs,
        "agent_files": {
            "files": result.agent_files.files,
            "references": result.agent_files.references,
            "findings": result.agent_files.findings,
        },
    }
    return Body("\n".join(_finding_line(f) for f in new), payload, relevance=result.relevance)


# What selects fewer rows in a docs lookup.
_NARROW = "a more specific file, route, symbol or doc"


def _doc_ref_line(row: Mapping[str, object]) -> str:
    """``  docs/a.md:12  route  GET /x  ok``; a status other than ok carries its detail."""
    detail = f" ({row['detail']})" if row["detail"] and row["status"] != "ok" else ""
    ambiguous = "  [also defined outside it]" if row.get("ambiguous") else ""
    return f"  {row['file']}:{row['line']}  {row['kind']}  {row['text']}  {row['status']}{detail}{ambiguous}"


def _page_fields(name: str, rows: Page[Any] | None, *, plural: str | None = None) -> dict[str, Any]:
    key = plural or f"{name}s"
    if rows is None:
        return {key: None, f"{name}_count": None, f"{name}_omitted": None}
    return {key: rows.items, f"{name}_count": rows.total, f"{name}_omitted": rows.omitted}


def _rows_block[Row](
    title: str, rows: Page[Row], noun: str, render: Callable[[Row], str], budget: int | None = None
) -> list[str]:
    shown = fit_rows([render(row) for row in rows.items], budget)
    lines = [f"{title} ({rows.total}):", *shown]
    if len(shown) < rows.total:
        lines.append(omitted_note(len(shown), rows.total, noun, "  ", narrow_with=_NARROW))
    return lines


def _definition_line(result: doc_queries.DocRefs, row: Mapping[str, object]) -> str:
    if result.kind == "route":
        library = f" · {row['library']}" if row.get("library") else ""
        return f"Live route: {row['method']} {row['path']}  {row['handler']}()  [{row['file']}:{row['line']}{library}]"
    container = f" in {row['container']}" if row.get("container") else ""
    return f"  {row['kind']:<10} {row['file']}:{row['line']}{container}"


def _doc_refs_definitions(result: doc_queries.DocRefs, budget: int | None) -> list[str]:
    rows = result.definitions
    if rows is None:
        return [] if result.not_analyzed is None else [result.not_analyzed, ""]
    if not rows.total:
        if result.kind == "route":
            return [f"No live route matches {result.query_text}.", ""]
        return [f"No definition of {result.value} in the symbol index.", ""]
    if result.kind == "route":
        lines = fit_rows([_definition_line(result, row) for row in rows.items], budget // 2 if budget else budget)
        if len(lines) < rows.total:
            lines.append(omitted_note(len(lines), rows.total, "routes", narrow_with=_NARROW))
        return [*lines, ""]
    block = _rows_block(
        f"Definitions of {result.value}",
        rows,
        "definitions",
        lambda r: _definition_line(result, r),
        budget // 2 if budget else budget,
    )
    return [*block, ""]


# How many defining owners the ambiguity note names before it counts the rest.
_OWNERS_SHOWN = 5


def _ambiguity_note(result: doc_queries.DocRefs) -> list[str]:
    """One line naming the owners a symbol query's definitions span, since
    its mentions may then be of different symbols.
    """
    if not result.ambiguous or not result.owners:
        return []
    shown = ", ".join(result.owners[:_OWNERS_SHOWN])
    rest = len(result.owners) - _OWNERS_SHOWN
    more = f" and {rest} more" if rest > 0 else ""
    return [
        (
            f"Ambiguous: {result.value} is defined in {len(result.owners)} places ({shown}{more}), "
            "so these mentions may name different symbols."
        ),
        "",
    ]


def _doc_refs_mentions(result: doc_queries.DocRefs, budget: int | None) -> list[str]:
    rows = result.mentions
    assert rows is not None
    narrowed = f"{result.mention_kind} " if result.mention_kind else ""
    if not rows.total:
        if narrowed:
            return [f"No {narrowed}mention of {result.query_text}; kind left the other kinds out."]
        return [f"No doc mentions {result.query_text}."]
    if result.symbol_docs is not None and result.symbol_docs.total:
        return _doc_refs_file(result, rows, result.symbol_docs, budget)
    shown = fit_rows([_doc_ref_line(row) for row in rows.items], budget)
    lines = [f"{rows.total} {narrowed}mention(s) of {result.query_text} in {result.doc_count} doc(s):", *shown]
    if len(shown) < rows.total:
        lines.append(omitted_note(len(shown), rows.total, "mentions", "  ", narrow_with=_NARROW))
    return lines


def _doc_refs_file(
    result: doc_queries.DocRefs,
    rows: Page[doc_queries.MentionRow],
    symbols: Page[doc_queries.SymbolDocRow],
    budget: int | None,
) -> list[str]:
    """The mentions of the file and its routes as rows, those of its symbols as a count per doc."""
    total = rows.total - result.symbol_count
    own = [row for row in rows.items if row["kind"] != "symbol"]
    entries = [f"  {row['file']}  {row['count']}, first at line {row['line']}" for row in symbols.items]
    # The counts keep their room, a quarter of the reply at most; the file's rows have the rest.
    held = 0 if budget is None else min(budget // 4, sum(len(entry) + 1 for entry in entries))
    lines = [f"No doc names {result.query_text} or a route in it."]
    if total:
        shown = fit_rows([_doc_ref_line(row) for row in own], budget, held)
        lines = [f"{total} mention(s) of {result.query_text} or a route in it:", *shown]
        if len(shown) < total:
            lines.append(omitted_note(len(shown), total, "mentions", "  ", narrow_with=_NARROW))
    lines += ["", "Mentions of its symbols, by doc (kind='symbol' lists them):"]
    counts = fit_rows(entries, budget, sum(len(line) + 1 for line in lines))
    lines += counts
    if len(counts) < symbols.total:
        lines.append(omitted_note(len(counts), symbols.total, "docs", "  ", narrow_with=_NARROW))
    return lines


def _doc_refs_doc(result: doc_queries.DocRefs, budget: int | None) -> list[str]:
    assert result.links is not None
    assert result.references is not None
    assert result.inbound is not None
    if result.in_scope:
        lines = [f"{result.value}: checks {', '.join(result.checks or []) or '(none)'}"]
    else:
        lines = [f"{result.value} is not a doc the check reads (outside its scope, or not in the repository)."]
    if result.reachable is None:
        lines.append("Reachability: outside the orphan check.")
    else:
        word = "reachable" if result.reachable else "NOT reachable"
        lines.append(f"Reachability: {word} from {result.reachability_root}.")
    lines.append("")
    share = None if budget is None else budget // 3
    lines += _rows_block("Links", result.links, "links", _doc_ref_line, share)
    lines.append("")
    lines += _rows_block("References", result.references, "references", _doc_ref_line, share)
    lines.append("")
    lines += _rows_block("Linked from", result.inbound, "links", lambda r: f"  {r['file']}:{r['line']}", share)
    return lines


def doc_refs(result: doc_queries.DocRefs, *, budget: int | None = None) -> Body:
    """Every reply has the same keys whatever the query kind; a list the kind
    does not use is null, with its count and omitted.
    """
    if result.kind == "doc":
        lines = _doc_refs_doc(result, budget)
    else:
        lines = [
            *_doc_refs_definitions(result, budget),
            *_ambiguity_note(result),
            # A file query lists no definitions, so its mentions have the whole reply.
            *_doc_refs_mentions(result, budget if result.kind == "file" or not budget else budget // 2),
        ]
    payload: dict[str, Any] = {
        "query": {"kind": result.kind, "value": result.value, "method": result.method},
        **_page_fields("definition", result.definitions),
        **_page_fields("mention", result.mentions),
        "doc_count": result.doc_count,
        "mention_kind": result.mention_kind,
        **_page_fields("symbol_doc", result.symbol_docs),
        **_page_fields("link", result.links),
        **_page_fields("reference", result.references),
        **_page_fields("inbound", result.inbound, plural="inbound"),
        "reachable": result.reachable,
        "checks": result.checks,
        "in_scope": result.in_scope,
        "ambiguous": result.ambiguous,
        "owners": result.owners,
    }
    pages = (
        result.definitions,
        result.mentions,
        result.symbol_docs,
        result.links,
        result.references,
        result.inbound,
    )
    payload["omitted"] = sum(p.omitted for p in pages if p is not None)
    # Most of a lookup's limitations are the docs check's own, which
    # status does not list.
    return Body("\n".join(lines), payload, limitations_in_status=False, relevance=result.relevance)
