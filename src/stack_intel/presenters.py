"""Response rendering for the MCP tools.

Every reply goes through `envelope`, the one place that stamps the schema
version, completeness, diagnostics, analysis limitations and the stale-code
warning onto a result and emits it as text or JSON. Errors are bodies too
(`error_body`), so they get the same banner and JSON shape. The per-tool
functions build the text and the JSON payload side by side from one typed
query result, so the two formats cannot drift apart.
"""

from __future__ import annotations

import dataclasses
import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, TypedDict, cast

from stack_intel import problems, queries, route_strings, ts_bridge
from stack_intel.code_paths import is_test_path
from stack_intel.config import NotConfigured, table_names
from stack_intel.nav import ROLES
from stack_intel.result_types import (
    ERROR_FIELDS,
    SCHEMA_VERSION,
    ErrorCode,
    MatchFrontendSide,
    MatchRow,
    StringReferencedRow,
    route_where,
    target_where,
)
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel import nav, protocol_match, registries
    from stack_intel.analysis_runtime import RefreshResult, StatusSnapshot
    from stack_intel.jsx_usage import JsxUsage
    from stack_intel.protocol_match import ProtocolMatch
    from stack_intel.py_members import Member
    from stack_intel.registries import Pattern

STALE_CODE_WARNING = (
    "⚠ stack-intel changed since this server started (its code, or the version pinned for it); "
    "restart the stack-intel MCP server in your client to load it. "
    "These results come from the old code."
)

# Leads a reply when a loaded module file was modified so close to its load
# that the loaded bytes are unknown: neither stale nor current can be claimed.
UNCONFIRMED_CODE_WARNING = (
    "⚠ Cannot confirm that the analyzer code this server loaded matches the files on disk; restart the "
    "stack-intel MCP server in your client to be sure."
)

OUTPUT_FORMATS = ("text", "json")


@dataclass(frozen=True)
class Body:
    """One tool result, rendered both ways before the envelope is applied.

    ``is_error`` bodies carry no completeness: nothing was analyzed.
    ``limitations_in_status`` is False for a result whose limitations
    `status` does not list (the docs check's own), so the
    limitations line points only at the JSON. ``relevance`` says which of the
    limitations belong to this answer; without it all do. ``named_kinds`` are
    the kinds the text already names, which the limitations line leaves out.
    ``says_what_it_lacks`` is for a text that lists what it could not establish
    itself (`symbol_refs`): incomplete without diagnostics, it gets no banner.
    """

    text: str
    payload: dict[str, Any]
    is_error: bool = False
    limitations_in_status: bool = True
    relevance: queries.Relevance | None = None
    named_kinds: frozenset[str] = frozenset()
    says_what_it_lacks: bool = False


def error_body(code: ErrorCode, message: str, **fields: object) -> Body:
    """The one error shape: text is the message, JSON is
    ``{"schema_version": 3, "error": code, "message": message, **fields}``.

    ``fields`` must be the ones ``result_types.ERROR_FIELDS`` lists for ``code``,
    so every producer of an error code emits the same keys.
    """
    if code not in ERROR_FIELDS:
        raise ValueError(f"error code {code!r} is not in result_types.ERROR_FIELDS")
    spec = ERROR_FIELDS[code]
    allowed = {name.rstrip("?") for name in spec}
    required = {name for name in spec if not name.endswith("?")}
    unknown = set(fields) - allowed
    missing = required - set(fields)
    if unknown or missing:
        raise ValueError(f"error body {code!r}: unexpected fields {sorted(unknown)}, missing fields {sorted(missing)}")
    payload = {"schema_version": SCHEMA_VERSION, "error": code, "message": message, **fields}
    return Body(message, payload, is_error=True)


def invalid_argument(argument: str, value: object, allowed: Sequence[str], reason: str) -> Body:
    shown = ", ".join(repr(a) for a in allowed)
    text = f"Invalid {argument} {value!r}: {reason}."
    if allowed:
        text = f"{text} Allowed: {shown}."
    # `allowed` is present only for an argument with a fixed set of values.
    extra = {"allowed": list(allowed)} if allowed else {}
    return error_body("invalid_argument", text, argument=argument, value=value, **extra)


def unknown_arguments(tool: str, unknown: Sequence[str], value: object, allowed: Sequence[str]) -> Body:
    """An argument name the tool does not declare; ``argument`` and ``value``
    are the first unknown one.
    """
    names = ", ".join(repr(name) for name in unknown)
    noun = "argument" if len(unknown) == 1 else "arguments"
    text = f"Unknown {noun} {names} for {tool}. Allowed: {', '.join(repr(a) for a in allowed)}."
    return error_body("invalid_argument", text, argument=unknown[0], value=value, allowed=list(allowed))


def runtime_refusal(running: str, required: str) -> Body:
    message = (
        f"Python {running} is older than the backend's {required}; DI, routes and backend symbols "
        f"are refused, because the backend's PEP 758 `except A, B:` clauses do not parse on it and "
        f"the results would silently miss those files. Restart the stack-intel MCP server with Python "
        f">={required}. JSX usage, frontend symbols and status keep working."
    )
    return error_body("runtime_incompatible", message, running=running, required=required)


def frontend_unavailable(message: str, missing: str | None, fix: str, problem: str) -> Body:
    """``problem`` is the cause code: a toolchain probe code, ``helper_failed``,
    ``frontend_not_found`` or ``no_clients``. A message that already ends in the fix is not given it twice.
    """
    text = f"Frontend analysis unavailable: {problems.strip_fix(message, fix)}. Fix: {fix}."
    return error_body("frontend_unavailable", text, missing=missing, fix=fix, problem=problem)


def not_configured(tool: str, exc: NotConfigured) -> Body:
    """The tool needs tables the config lacks: a fact about the config, never retried."""
    return error_body("not_configured", exc.describe(tool), **exc.fields())


def json_text(payload: object) -> str:
    return json.dumps(payload, indent=2, sort_keys=True)


# The limitations line is one line of at most this many characters.
NOTE_CHARS = 200
_NOTE_LOCATIONS = 3
_KIND_ORDER = {kind: i for i, kind in enumerate(queries.RELEVANT_KINDS)}


def _location(lim: Mapping[str, object]) -> str:
    file, line = lim.get("file"), lim.get("line")
    return f"{file}:{line}" if file and line else str(file or "")


def _distinct_places(
    items: Sequence[tuple[Mapping[str, object], str | None]],
) -> list[tuple[Mapping[str, object], str | None]]:
    seen: set[tuple[object, ...]] = set()
    out = []
    for lim, phrase in items:
        key = (lim.get("kind"), lim.get("file"), lim.get("line"))
        if key not in seen:
            seen.add(key)
            out.append((lim, phrase))
    return out


def _group_label(kind: str, items: Sequence[Mapping[str, object]]) -> str:
    """``kind at file:line``, or ``kind ×3 at file:1, :5, other.py:2``."""
    places: list[str] = []
    seen_file = None
    for lim in items[:_NOTE_LOCATIONS]:
        file, line = lim.get("file"), lim.get("line")
        if file and line and file == seen_file:
            places.append(f":{line}")
        elif where := _location(lim):
            places.append(where)
        seen_file = file
    more = f", +{len(items) - _NOTE_LOCATIONS}" if len(items) > _NOTE_LOCATIONS else ""
    count = f" ×{len(items)}" if len(items) > 1 else ""
    at = f" at {', '.join(places)}{more}" if places else ""
    return f"{kind}{count}{at}"


def limitations_note(
    relevant: Sequence[Mapping[str, object]], *, in_status: bool = True, phrases: Sequence[str | None] | None = None
) -> str:
    """One line, at most `NOTE_CHARS` long, naming the limitations that can affect the answer
    (``phrases`` says more about one, by position); the rest of them are in `status`, and in the JSON.

    Limitations of the same kind that a phrase tells apart are named apart, and kinds that share
    a phrase share it: ``a at x:1 and b at x:2 (mounted only when F)``. Those a phrase says
    something about, which belong to the route itself, come first.
    """
    seen: set[tuple[object, ...]] = set()
    groups: dict[tuple[str, str | None], list[Mapping[str, object]]] = {}
    for lim, phrase in zip(relevant, phrases or [None] * len(relevant), strict=True):
        place = (lim.get("kind"), lim.get("file"), lim.get("line"), phrase)
        if place not in seen:
            seen.add(place)
            groups.setdefault((str(lim.get("kind") or "?"), phrase), []).append(lim)
    ordered = sorted(groups, key=lambda key: (key[1] is None, _KIND_ORDER.get(key[0], -1)))
    clusters: dict[str | tuple[str, str | None], list[tuple[str, str | None]]] = {}
    for key in ordered:
        clusters.setdefault(key[1] or key, []).append(key)
    labels = [
        " and ".join(_group_label(kind, groups[(kind, phrase)]) for kind, phrase in cluster)
        + (f" ({cluster[0][1]})" if cluster[0][1] else "")
        for cluster in clusters.values()
    ]
    sizes = [sum(len(groups[key]) for key in cluster) for cluster in clusters.values()]
    where = "status" if in_status else "output_format='json'"
    kept = len(labels)
    while True:
        hidden = sum(sizes[kept:])
        line = f"ⓘ may affect this answer: {'; '.join(labels[:kept])}{f'; {hidden} more in {where}' if hidden else ''}"
        if len(line) <= NOTE_CHARS or kept == 1:
            return printable(line if len(line) <= NOTE_CHARS else f"{line[: NOTE_CHARS - 1]}…")
        kept -= 1


def envelope(
    body: Body,
    output_format: str,
    *,
    stale: bool,
    unconfirmed: Sequence[Mapping[str, str]] = (),
    analysis: Mapping[str, Any] | None = None,
    banners: bool = True,
) -> str:
    """Format a tool response.

    Success JSON always carries ``schema_version``, ``complete``, ``diagnostics``,
    ``analysis_limitations`` (every one, each with ``relevant``: whether it can
    affect this answer), ``analyzer_code_stale`` and
    ``analyzer_code_unconfirmed``. ``analysis`` supplies the first three
    (``complete`` may be None when nothing was checked); without it the body is
    complete and has no problems. ``stale`` is a confirmed change to the loaded
    code; ``unconfirmed`` lists ``{"file", "reason"}`` for loaded files that
    cannot be compared, and without a confirmed change makes
    ``analyzer_code_stale`` null. Text leads with the stale or the unconfirmed
    warning, then the step-grouped incomplete banner, then the line naming the
    relevant limitations, if any.
    ``banners=False`` is for bodies that render their own (``status``).

    Error bodies get the code flags and warning only.
    """
    if output_format not in OUTPUT_FORMATS:
        raise ValueError(f"output_format {output_format!r} is not one of {OUTPUT_FORMATS}")
    text = body.text
    payload = dict(body.payload)
    if not body.is_error:
        analysis = analysis or {}
        complete = analysis.get("complete", True)
        diagnostics = queries.problem_dicts(analysis.get("diagnostics") or [])
        limitations = queries.problem_dicts(analysis.get("analysis_limitations") or [])
        scoped = body.relevance
        flags = list(scoped.flags) if scoped is not None and len(scoped.flags) == len(limitations) else None
        flags = flags if flags is not None else [True] * len(limitations)
        phrases: list[str | None] = [scoped.phrases.get(i) if scoped else None for i in range(len(limitations))]
        if any(d.get("problem") == "frontend_provisioning" for d in diagnostics):
            provisioning = problems.limitation(
                "frontend_provisioning",
                stage="toolchain",
                file=None,
                line=None,
                message=f"{ts_bridge.PROVISIONING_MESSAGE}. Fix: {ts_bridge.PROVISIONING_FIX}",
            )
            limitations = [*limitations, provisioning.as_dict()]
            flags.append(True)
            phrases.append(None)
        limitations = [{**lim, "relevant": flag} for lim, flag in zip(limitations, flags, strict=True)]
        payload.update(
            {
                "schema_version": SCHEMA_VERSION,
                "complete": complete,
                "diagnostics": diagnostics,
                "analysis_limitations": limitations,
            }
        )
        if banners:
            shown = [
                (lim, phrase)
                for lim, phrase in zip(limitations, phrases, strict=True)
                if lim["relevant"] and lim.get("kind") not in body.named_kinds
            ]
            if shown:
                note = limitations_note(
                    [lim for lim, _ in shown],
                    in_status=body.limitations_in_status,
                    phrases=[phrase for _, phrase in shown],
                )
                text = f"{note}\n\n{text}"
            if complete is False and (diagnostics or not body.says_what_it_lacks):
                text = f"{incomplete_banner(diagnostics)}\n\n{text}"
    payload["analyzer_code_stale"] = True if stale else (None if unconfirmed else False)
    payload["analyzer_code_unconfirmed"] = [dict(item) for item in unconfirmed]
    if stale:
        text = f"{STALE_CODE_WARNING}\n\n{text}"
    elif unconfirmed:
        text = f"{unconfirmed_code_warning(unconfirmed)}\n\n{text}"
    if output_format == "text":
        return text
    return json_text(payload)


def unconfirmed_code_warning(unconfirmed: Sequence[Mapping[str, str]]) -> str:
    """`UNCONFIRMED_CODE_WARNING` followed by each file and why it cannot be compared."""
    files = "; ".join(f"{item['file']} ({item['reason']})" for item in unconfirmed)
    return f"{UNCONFIRMED_CODE_WARNING} Unconfirmed: {files}."


_FRONTEND_NOT_ANALYZED = "the frontend was not analyzed, so frontend-derived results are n/a."
FRONTEND_NOT_ANALYZED_BANNER = f"⚠ INCOMPLETE — {_FRONTEND_NOT_ANALYZED}"


def incomplete_banner(diagnostics: Sequence[Mapping[str, object]]) -> str:
    """`problems.incomplete_banner`, except for a frontend that was not analyzed:
    its counts are n/a, not undercounts, so it gets its own sentence.
    """
    frontend = [d for d in diagnostics if d.get("kind") == "frontend_unavailable"]
    if not frontend:
        return problems.incomplete_banner(diagnostics)
    others = [d for d in diagnostics if d.get("kind") != "frontend_unavailable"]
    if not others:
        return FRONTEND_NOT_ANALYZED_BANNER
    return f"{problems.incomplete_banner(others)} Also, {_FRONTEND_NOT_ANALYZED}"


def omitted_note(
    shown: int,
    total: int,
    noun: str,
    indent: str = "",
    *,
    limit_for_all: int | None = None,
    narrow_with: str | None = None,
) -> str:
    """``… 40 more routes; pass limit=341 (or null) to see all, or narrow with path``.

    ``limit_for_all`` is the limit that shows every row when it differs from
    ``total``, as when one limit is shared by several groups. ``narrow_with``
    names the arguments that select fewer rows.
    """
    needed = total if limit_for_all is None else limit_for_all
    narrow = f", or narrow with {narrow_with}" if narrow_with else ""
    left = total - shown
    return (
        f"{indent}… {left} more {noun if left != 1 else _singular(noun)}; pass limit={needed} (or null) to see "
        f"all{narrow}"
    )


def _singular(noun: str) -> str:
    if noun.endswith("ies"):
        return f"{noun[:-3]}y"
    return noun.removesuffix("es") if noun.endswith(("ches", "sses")) else noun.removesuffix("s")


# What a reply reserves beyond its rows: the limitations line, a banner and the note that rows were left out.
_REPLY_RESERVE = 350


def fit_rows(rows: Sequence[str], budget: int | None, used: int = 0) -> list[str]:
    """The leading ``rows`` that fit in ``budget`` characters once ``used`` are spent on the rest of
    the reply, never fewer than one. Every row when there is no budget.
    """
    if budget is None:
        return list(rows)
    room = budget - used - _REPLY_RESERVE
    taken = 0
    for i, row in enumerate(rows):
        taken += len(row) + 1
        if taken > room and i > 0:
            return list(rows[:i])
    return list(rows)


def call_site(file: str, call_line: int, def_line: int | None) -> str:
    """`[file def D · call C]` for a frontend call: a bare `file:C` reads as the
    function's location, but C is the API call inside it.
    """
    if def_line is None or def_line == call_line:
        return f"[{file}:{call_line}]"
    return f"[{file} def {def_line} · call {call_line}]"


def problems_text(items: Sequence[Mapping[str, object]]) -> list[str]:
    """One line per diagnostic, naming its file and failed step (it is in the message)."""
    lines = []
    for p in items[:5]:
        fix = f" Fix: {p['fix']}" if p.get("fix") else ""
        lines.append(f"  [{p.get('kind')}] {problems.location_prefix(p)}{p.get('message')}{fix}")
    if len(items) > 5:
        lines.append(f"  ... and {len(items) - 5} more; see output_format='json'")
    return lines


def format_line_range(start: int, end: int | None) -> str:
    if end is not None and end != start:
        return f"{start}-{end}"
    return str(start)


def _target_where(info: Mapping[str, Any]) -> str:
    return f"[{target_where(info) or 'unresolved'}]"


def _with_alias(display: str, alias: str | None) -> str:
    return f"{display} [as {alias}]" if alias else display


def _mounted(relevance: queries.Relevance, row: Mapping[str, object]) -> str:
    """``  (mounted only when FEATURE_X_ENABLED)`` after a route on a conditional mount, else nothing."""
    text = relevance.mount_text(row)
    return f"  ({text})" if text else ""


# How a reply says that limitations of a kind are why a lookup found nothing.
_HIDING_SENTENCES = {
    "unresolved_include": (
        "{n} include is unresolved{where}, so its routes are missing",
        "{n} includes are unresolved{where}, so their routes are missing",
    ),
}


def _hiding_sentence(relevance: queries.Relevance) -> tuple[str, frozenset[str]]:
    """The relevant limitations that can hide what a lookup did not find, with their fixes, and their kinds."""
    groups: dict[str, list[Mapping[str, object]]] = {}
    for lim in relevance.relevant:
        kind = str(lim.get("kind"))
        if queries.ROUTE_MISSING in queries.RELEVANT_KINDS.get(kind, ()):
            groups.setdefault(kind, []).append(lim)
    if not groups:
        return "", frozenset()
    parts = []
    for kind, found in groups.items():
        items = [lim for lim, _ in _distinct_places([(lim, None) for lim in found])]
        where = _group_label(kind, items).partition(" at ")[2]
        singular, plural = _HIDING_SENTENCES.get(
            kind, (f"{{n}} {kind} limitation may hide it{{where}}", f"{{n}} {kind} limitations may hide it{{where}}")
        )
        parts.append(
            (singular if len(items) == 1 else plural).format(n=len(items), where=f" ({where})" if where else "")
        )
    every = [lim for items in groups.values() for lim in items]
    fixes = list(dict.fromkeys(printable(str(fix)) for lim in every if (fix := lim.get("fix"))))
    only = "" if all(lim.get("fix") for lim in every) else " for the ones it applies to"
    fix = f" Fix{only}: {'; '.join(fixes)}." if fixes else ""
    return f"{'; '.join(parts)}.{fix}", frozenset(groups)


def _not_found(text: str, relevance: queries.Relevance, hints: Sequence[str] = ()) -> tuple[str, frozenset[str]]:
    sentence, named = _hiding_sentence(relevance)
    return " ".join(part for part in (text, sentence, *hints) if part), named


def di_deps(result: queries.DependencyListing | queries.DiRouteSelection, *, budget: int | None = None) -> Body:
    if isinstance(result, queries.DependencyListing):
        return _dependency_listing(result, budget)
    return _di_routes(result, budget)


def _dependency_listing(result: queries.DependencyListing, budget: int | None) -> Body:
    functions = result.functions
    rows = []
    for row in functions.items:
        kind = "" if row["kind"] == "function" else f" ({row['kind']})"
        ident = f"  {row['id']}" if row["label"] != row["name"] else ""
        aliases = f"  [as {', '.join(row['aliases'])}]" if row["aliases"] else ""
        sub = ", ".join(row["sub_dep_labels"]) or "(leaf)"
        loc = _target_where(row)
        bound = f"  = {row['bound_to']}" if row.get("bound_to") else ""
        rows.append(f"  {row['name']}{kind}  {loc}{ident}{aliases}  -> {sub}{bound}")
    shown = fit_rows(rows, budget)
    lines = [f"Dependency targets ({functions.total}):", "", *shown]
    if len(shown) < functions.total:
        lines.append(omitted_note(len(shown), functions.total, "targets", "  "))
    lines.append("")
    lines.append(f"Routes: {result.route_count} total")
    payload = {
        "dependency_function_count": functions.total,
        "route_count": result.route_count,
        "dependency_functions": functions.items,
        "omitted": functions.omitted,
    }
    return Body("\n".join(lines), payload, relevance=result.relevance)


_DEP_SECTIONS = (
    ("app", "App deps:     "),
    ("router", "Router deps:  "),
    ("route decorator", "Route deps:   "),
    ("direct", "Direct deps:  "),
)


def _given(**arguments: str | None) -> str:
    """``name=value`` for each argument the caller gave, in order."""
    return ", ".join(f"{name}={value}" for name, value in arguments.items() if value is not None)


def _di_routes(result: queries.DiRouteSelection, budget: int | None) -> Body:
    q = result.query
    routes = result.routes
    if not routes.total:
        given = _given(handler=q.handler, path=q.path, method=q.method)
        text, named = _not_found(f"No route found matching {given} (match={q.match}).", result.relevance, result.hints)
        payload = {
            "matches": cast("list[object]", []),
            "match_count": 0,
            "omitted": 0,
            "hints": result.hints,
            "query": q.as_dict(),
        }
        return Body(text, payload, relevance=result.relevance, named_kinds=named)

    blocks = []
    for r in routes.items:
        lines = [f"{r['method']} {r['path']}  →  {r['handler']}()  [{route_where(r)}]{_mounted(result.relevance, r)}"]
        for via, label in _DEP_SECTIONS:
            shown = [_with_alias(d["display"], d.get("alias")) for d in r["deps"] if d["via"] == via]
            lines.append(f"  {label}{', '.join(shown) or '(none)'}")
        lines.append(f"  All deps:     {', '.join(r['all_dep_labels']) or '(none)'}")
        lines.append("")
        blocks.append("\n".join(lines))
    shown_blocks = fit_rows(blocks, budget)
    lines = list(shown_blocks)
    if len(shown_blocks) < routes.total:
        lines.append(
            omitted_note(
                len(shown_blocks), routes.total, "routes", narrow_with="a more specific path, handler or method"
            )
        )
    if result.hints:
        lines.append(" ".join(result.hints))
    payload = {
        "matches": routes.items,
        "match_count": routes.total,
        "omitted": routes.omitted,
        "hints": result.hints,
        "query": q.as_dict(),
    }
    return Body("\n".join(lines).rstrip("\n"), payload, relevance=result.relevance)


def di_reverse(
    result: queries.DependencyUsage | queries.UnknownDependency, *, detail: bool = False, budget: int | None = None
) -> Body:
    if isinstance(result, queries.UnknownDependency):
        return _unknown_dependency(result)
    lines = _di_reverse_preamble(result)
    groups_payload = []
    heads = [_dependency_group_head(group) for group in result.groups]
    left = None if budget is None else budget - sum(len(h) for h in heads) - len("\n".join(lines))
    for group, head in zip(result.groups, heads, strict=True):
        rows = _dependency_group_rows(group, result.relevance, detail=detail)
        shown = fit_rows([text for text, _route in rows], left)
        while len(shown) > 1 and not rows[len(shown) - 1][1]:
            shown.pop()
        if left is not None:
            left -= sum(len(r) + 1 for r in shown)
        shown_routes = sum(1 for _text, route in rows[: len(shown)] if route)
        lines += [*head.splitlines(), *shown]
        if shown_routes < group.route_count:
            lines.append(
                omitted_note(
                    shown_routes,
                    group.route_count,
                    "routes",
                    "    ",
                    limit_for_all=result.route_count,
                    narrow_with="dep_function (an id, or a more specific name)",
                )
            )
        lines.append("")
        groups_payload.append(
            {
                "dependency": group.target,
                "routes": group.routes,
                "route_count": group.route_count,
                "via_counts": group.via_counts,
                "omitted": group.omitted,
            }
        )
    payload = {
        "dep_function": result.dep_function,
        "matched_on": result.matched_on,
        "groups": groups_payload,
        "route_count": result.route_count,
        "omitted": sum(g.omitted for g in result.groups),
        "suggestions": cast("list[object]", []),
    }
    return Body("\n".join(lines).rstrip("\n"), payload, relevance=result.relevance)


def _unknown_dependency(result: queries.UnknownDependency) -> Body:
    text = f"Unknown dependency '{result.dep_function}': no dependency target has that id, name or alias."
    if result.suggestions:
        text = f"{text} Did you mean {', '.join(result.suggestions)}?"
    else:
        text = f"{text} {result.known_count} dependency targets exist; call di_deps() with no arguments to list them."
    payload = {
        "dep_function": result.dep_function,
        "matched_on": None,
        "groups": cast("list[object]", []),
        "route_count": 0,
        "omitted": 0,
        "suggestions": result.suggestions,
    }
    return Body(text, payload, relevance=result.relevance)


def _di_reverse_preamble(result: queries.DependencyUsage) -> list[str]:
    """How the query matched, when that is not simply the exact id or name given."""
    lines: list[str] = []
    if result.query_name != result.dep_function:
        lines.append(f"Matched on {result.matched_on} '{result.query_name}'; factory arguments are not filtered.")
    elif result.matched_on == "alias":
        lines.append(f"Matched on alias '{result.query_name}'.")
    if len(result.groups) > 1:
        lines.append(
            f"'{result.query_name}' matches {len(result.groups)} dependency targets; routes are listed per definition."
        )
    return [*lines, ""] if lines else lines


def _dependency_group_head(group: queries.DependencyGroup) -> str:
    info = group.target
    lines = [f"{info['name']}  {_target_where(info)}  {info['id']}", f"  Kind: {info['kind']}"]
    if info.get("bound_to"):
        lines.append(f"  Bound to: {info['bound_to']}")
    if info["aliases"]:
        lines.append(f"  Aliases: {', '.join(info['aliases'])}")
    lines.append(f"  Sub-deps: {', '.join(group.sub_dep_labels) or '(none)'}")
    lines.append(f"  Transitive: {', '.join(group.transitive_labels) or '(none)'}")
    breakdown = via_breakdown(group.via_counts.items())
    lines.append(f"  Routes using it ({group.route_count}{': ' + breakdown if breakdown else ''}):")
    return "\n".join(lines)


def _dependency_group_rows(
    group: queries.DependencyGroup, relevance: queries.Relevance, *, detail: bool
) -> list[tuple[str, bool]]:
    """Lines with whether each is a route. With ``detail``, one line per route with its handler and
    `def` line; otherwise compact rows (``METHOD /path  ← via <dependency path>``) under a line per router.
    """
    if detail:
        return [
            (
                (
                    f"    {r['method']} {r['path']}  →  {r['handler']}()  [{route_where(r)}]  "
                    f"({_via_text(r, group.target)})"
                    f"{_mounted(relevance, r)}"
                ),
                True,
            )
            for r in group.routes
        ]
    by_router: dict[str | None, list[Mapping[str, Any]]] = {}
    for r in group.routes:
        by_router.setdefault(r["router"], []).append(r)
    rows: list[tuple[str, bool]] = []
    for routes in by_router.values():
        rows.append((f"    {_common_prefix([r['path'] for r in routes])}  ({len(routes)})", False))
        rows += [
            (f"      {r['method']} {r['path']}  ← {_via_path_text(r, group.target)}{_mounted(relevance, r)}", True)
            for r in routes
        ]
    return rows


def _common_prefix(paths: Sequence[str]) -> str:
    """The leading path segments every path shares, ``/`` when none."""
    shared: list[str] = []
    for segments in zip(*(p.strip("/").split("/") for p in paths), strict=False):
        if len(set(segments)) != 1:
            break
        shared.append(segments[0])
    return f"/{'/'.join(shared)}" if shared else "/"


def _via_path_text(row: Mapping[str, Any], info: Mapping[str, Any]) -> str:
    """``direct``, ``router``, ``via a → b``: how the route reaches the dependency."""
    if row["via"] == "transitive":
        return f"via {' → '.join(row['via_path'])}" if row["via_path"] else "via a dependency"
    return _via_text(row, info)


def _via_text(row: Mapping[str, Any], info: Mapping[str, Any]) -> str:
    """The via label, plus the dependency as the route declared it when that differs from its name."""
    shown = _with_alias(row["via_dep"], row["via_alias"]) if row["via_dep"] else None
    return f"{row['via']}: {shown}" if shown and shown != info["name"] else row["via"]


def route_match(
    result: queries.RouteMatchResult, *, budget: int | None = None, consumers: queries.Consumers | None = None
) -> Body:
    """``consumers``: who uses the wrappers of the matched calls (`route_match consumers=true`); with
    None the reply is what it is without the argument.
    """
    if isinstance(result, queries.RouteMatches):
        body = _route_matches(result, budget, consumers)
    elif isinstance(result, queries.RouteSummary):
        body = _route_summary(result)
    elif isinstance(result, queries.RouteOrphans):
        body = _route_orphans(result, budget)
    elif isinstance(result, queries.RouteFrontendMissing):
        body = _route_frontend_missing(result, budget)
    else:
        body = _route_no_match(result)
    if consumers is None:
        return body
    if not isinstance(result, queries.RouteMatches):
        tail, _ = _consumer_tail(consumers, lambda m: _used_by(m, consumers), budget, len(body.text))
        if not consumers.earlier and consumers.not_checked is None:
            tail.insert(0, "Consumers: no matched frontend call in this answer to follow.")
        payload = {**body.payload, "consumers": _consumers_payload(consumers)}
        body = dataclasses.replace(body, text="\n".join([body.text, "", *tail]), payload=payload)
    relevance = None if body.relevance is None else body.relevance.joined(consumers.relevance)
    return dataclasses.replace(body, relevance=relevance)


_ROUTE_NARROW = "path, handler or frontend_func"


_NOT_ANALYZED = "n/a (frontend not analyzed)"
# Gap labels a note shows before summarizing the rest; the JSON lists all.
_GAPS_SHOWN = 5


def _gap_label(gap: queries.GapRow) -> str:
    where = gap.get("file")
    if where and gap.get("line") is not None:
        where = f"{where}:{gap['line']}"
    return f"{where} ({gap.get('kind')})" if where else str(gap.get("kind"))


def _gap_list(gaps: Sequence[queries.GapRow]) -> str:
    labels = list(dict.fromkeys(_gap_label(g) for g in gaps))
    shown = ", ".join(labels[:_GAPS_SHOWN])
    rest = len(labels) - _GAPS_SHOWN
    return f"{shown} and {rest} more (see output_format='json')" if rest > 0 else shown


# One line per kind of effect behind a figure marked as a bound.
_EFFECT_NOTES = {
    queries.CALLS_MISSED: "Frontend calls may be missing from the scan",
    queries.VARIANTS_DROPPED: "Some URL variants of a frontend call were dropped",
    queries.CALLS_MISREAD: "A frontend call's URL may be misread",
    queries.ROUTES_MISSED: "Backend routes may be missing from the analysis",
    queries.ROUTES_MISPLACED: "Backend routes sit at a path with a part the analysis could not evaluate",
    queries.ROUTES_CHANGED: "Backend routes may be added, moved or removed in ways the analysis does not model",
    queries.CALLS_CAUGHT: "A mount the analysis misses or misplaces may catch requests for routes after it",
    queries.CALLS_UNPLACED: "A frontend-only call's hole may hold '/' and reach a route listed as backend-only",
    queries.STRINGS_UNREAD: "A file the route string search covers could not be read",
    queries.NAMED_APART: "Routes named by a string are listed apart, and some of them may be unused",
    queries.CALLERS_UNREAD: "A file outside the frontend root is not read and may call a route listed as backend-only",
    queries.CLIENTS_UNREAD: "The calls of a client [[frontend.unread]] lists are not read",
}


def _effect_notes(gaps: queries.OrphanGaps, figures: Sequence[str], indent: str = "") -> list[str]:
    return [f"{indent}⚠ {_EFFECT_NOTES[effect]} ({_gap_list(rows)})." for effect, rows in gaps.effects(figures).items()]


# Per orphan list: (an entry, what it lacks).
_ORPHAN_WORDS = {"backend_only": ("route", "caller"), "frontend_only": ("call", "route")}


def _orphan_notes(gaps: queries.OrphanGaps, figure: str, count: int) -> list[str]:
    """Why an orphan list may hold an entry that is no orphan in the app, or
    lack one that is.
    """
    entry, lacks = _ORPHAN_WORDS[figure]
    lines = []
    if gaps.confirmed(figure, count) is False:
        lines.append(
            f"  ⚠ Not confirmed: a {entry} here may have a {lacks} ({_gap_list(gaps.rows(figure, queries.DOWN))})."
        )
    # The files by name, not only the kind: a route listed may be called from one of them.
    unread = ("unread_caller", "unread_client")
    lines.extend(f"  ⚠ {printable(str(row['message']))}" for row in gaps.rows(figure) if row["kind"] in unread)
    if gaps.bound(figure, count) in _INCOMPLETE:
        lines.append(
            f"  ⚠ May be incomplete: a {entry} with no {lacks} may be missing here "
            f"({_gap_list(gaps.rows(figure, queries.UP))})."
        )
    return lines


def _missing_notes(gaps: queries.OrphanGaps, figure: str, entry: str, named: frozenset[str] = frozenset()) -> list[str]:
    """For a reply that found nothing: the findings that may hide what it looked for, except the
    kinds the reply already names.
    """
    if gaps.bound(figure, 0) not in _INCOMPLETE:
        return []
    rows = [row for row in gaps.rows(figure, queries.UP) if row["kind"] not in named]
    return [f"⚠ May be incomplete: a {entry} may be missing here ({_gap_list(rows)})."] if rows else []


class _OrphanGapFields(TypedDict):
    backend_only_confirmed: bool | None
    backend_only_gaps: list[queries.GapRow] | None
    backend_only_count_bound: str | None
    frontend_only_confirmed: bool | None
    frontend_only_gaps: list[queries.GapRow] | None
    frontend_only_count_bound: str | None


def _orphan_gap_fields(
    gaps: queries.OrphanGaps, backend_count: int | None, frontend_count: int | None
) -> _OrphanGapFields:
    """The JSON fields that qualify each side's orphan claim; a side not
    reported is null.
    """
    return {
        "backend_only_confirmed": gaps.confirmed("backend_only", backend_count),
        "backend_only_gaps": None if backend_count is None else gaps.rows("backend_only"),
        "backend_only_count_bound": gaps.bound("backend_only", backend_count),
        "frontend_only_confirmed": gaps.confirmed("frontend_only", frontend_count),
        "frontend_only_gaps": None if frontend_count is None else gaps.rows("frontend_only"),
        "frontend_only_count_bound": gaps.bound("frontend_only", frontend_count),
    }


# Bounds under which a list can be missing entries.
_INCOMPLETE = ("at_least", "unbounded")
_BOUND_WORDS = queries.BOUND_WORDS


def _orphan_heading(title: str, count: int, *, confirmed: bool | None, bound: str | None) -> str:
    flags = ["not confirmed"] if confirmed is False else []
    if bound in _INCOMPLETE:
        flags.append("may be incomplete")
    return f"{title}{', ' + ' and '.join(flags) if flags else ''} ({count}):"


def _count(value: object) -> str:
    return _NOT_ANALYZED if value is None else str(value)


def _figure(value: object, bound: str | None, extra: str | None = None) -> str:
    """A summary figure with what it bounds; the findings behind it are noted below."""
    words = [w for w in (extra, _BOUND_WORDS.get(bound or "")) if w]
    if bound in _BOUND_WORDS:
        words.append("see below")
    return f"{value} ({'; '.join(words)})" if words else str(value)


def _library_routes(summary: Mapping[str, Any]) -> str:
    """``8 (3 matched)``: the routes installed code adds, which neither coverage nor backend-only counts."""
    matched = summary.get("matched_library_routes")
    return f"{summary['library_routes']}" + ("" if matched is None else f" ({matched} matched)")


def _route_summary(result: queries.RouteSummary) -> Body:
    s = result.summary
    coverage = s.get("coverage_pct")
    gaps = result.gaps
    bounds = gaps.summary_bounds(s)
    if coverage is not None:
        coverage_line = _figure(f"{coverage}%", bounds["coverage_pct"])
    else:
        coverage_line = _NOT_ANALYZED if result.frontend_problem else "n/a (analysis incomplete)"
    skipped = s["test_calls_skipped"]
    calls = _figure(
        _count(s["frontend_calls"]),
        bounds["frontend_calls"],
        None if skipped is None else f"test-file calls skipped: {skipped}",
    )
    text = (
        f"Route matching summary:\n"
        f"  Backend routes:  {_figure(s['backend_routes'], bounds['backend_routes'])}\n"
        f"  Frontend calls:  {calls}\n"
        f"  Matched routes:  {_figure(_count(s['matched_routes']), bounds['matched_routes'])}\n"
        f"  Matched calls:   {_figure(_count(s['matched_calls']), bounds['matched_calls'])}\n"
        f"  Match rows:      {_figure(_count(s['match_rows']), bounds['match_rows'])}\n"
        f"  Backend-only:    {_figure(_count(s['backend_only']), bounds['backend_only'])}\n"
        f"  Frontend-only:   {_figure(_count(s['frontend_only']), bounds['frontend_only'])}\n"
        f"  Coverage:        {coverage_line}"
    )
    if s.get("backend_only_string_referenced"):
        text = f"{text}\n  Backend-only, named by a string: {s['backend_only_string_referenced']} (not counted above)"
    if s.get("library_routes"):
        text = f"{text}\n  Library routes:  {_library_routes(s)}"
    if result.frontend_problem:
        text = f"{text}\n  Frontend:        not analyzed: {result.frontend_problem}"
    bounded = [f for f in queries.SUMMARY_FIGURES if bounds[f] in _BOUND_WORDS]
    text = "\n".join([text, *_effect_notes(gaps, bounded, "  ")])
    payload = {
        "summary": s,
        "summary_bounds": bounds,
        "frontend_problem": result.frontend_problem,
        **_orphan_gap_fields(gaps, s["backend_only"], s["frontend_only"]),
    }
    return Body(text, payload, relevance=result.relevance)


# Every route_match reply to a query has these keys, whichever branch answered;
# a key that is not part of the answer is null ([] for `matches` and `hints`).
_ROUTE_QUERY_KEYS: dict[str, Any] = {
    "matches": [],
    "match_count": 0,
    "omitted": 0,
    "hints": [],
    "backend_only": None,
    "backend_only_count": None,
    "backend_omitted": None,
    "backend_only_string_referenced": None,
    "backend_only_string_referenced_count": None,
    "backend_string_referenced_omitted": None,
    "frontend_only": None,
    "frontend_only_count": None,
    "frontend_omitted": None,
    "backend_routes": None,
    "backend_route_count": None,
    "frontend_problem": None,
    "match_count_bound": None,
    "backend_route_count_bound": None,
    "backend_only_confirmed": None,
    "backend_only_gaps": None,
    "backend_only_count_bound": None,
    "frontend_only_confirmed": None,
    "frontend_only_gaps": None,
    "frontend_only_count_bound": None,
}


def _route_query_payload(query: queries.RouteQuery, **values: object) -> dict[str, Any]:
    unknown = set(values) - set(_ROUTE_QUERY_KEYS)
    if unknown:
        raise ValueError(f"route_match payload keys {sorted(unknown)} are not in _ROUTE_QUERY_KEYS")
    return {**_ROUTE_QUERY_KEYS, **values, "query": query.as_dict()}


def _frontend_line(f: MatchFrontendSide) -> str:
    client = f" via {f['client']}" if f.get("client") else ""
    return f"{f.get('function') or '(module)'}()  {call_site(f['file'], f['line'], f.get('def_line'))}{client}"


def _match_block(m: Mapping[str, Any], relevance: queries.Relevance) -> str:
    b, f = m["backend"], m["frontend"]
    possible = f"  (possible: {m['reason']})" if m["confidence"] == "possible" else ""
    return (
        f"{b['method']} {b['path']}{possible}\n"
        f"  Backend:  {b['handler']}()  [{route_where(b)}]{_mounted(relevance, b)}\n"
        f"  Frontend: {f['method']} {f['raw_path']}  {_frontend_line(f)}"
    )


def _route_matches(result: queries.RouteMatches, budget: int | None, consumers: queries.Consumers | None) -> Body:
    matches = result.matches
    if consumers is None:
        lines = list(fit_rows([_match_block(m, result.relevance) for m in matches.items], budget))
        if len(lines) < matches.total:
            lines.append(omitted_note(len(lines), matches.total, "matches", narrow_with=_ROUTE_NARROW))
    else:
        lines, _, _ = _matches_layout(result, budget, consumers, lambda m: _used_by(m, consumers))
    payload = _route_query_payload(
        result.query,
        matches=matches.items,
        match_count=matches.total,
        match_count_bound=result.gaps.bound("match_rows", matches.total),
        omitted=matches.omitted,
    )
    if consumers is not None:
        payload["consumers"] = _consumers_payload(consumers)
    return Body("\n".join(lines), payload, relevance=result.relevance)


# A pair's `Used by` line, or None; whether the cap on followed functions left the pair out.
UsedBy = Callable[[MatchRow], tuple[str | None, bool]]


def _matches_layout(
    result: queries.RouteMatches, budget: int | None, consumers: queries.Consumers, used_by: UsedBy
) -> tuple[list[str], int, int]:
    """(the lines of a `route_match consumers=true` answer with pairs, how many of its pairs are shown,
    how many of its earlier pairs).
    """
    matches = result.matches
    blocks = [_match_block(m, result.relevance) for m in matches.items]
    unfollowed = 0
    for i, m in enumerate(matches.items):
        line, left_out = used_by(m)
        blocks[i] += f"\n{line}" if line else ""
        unfollowed += left_out
    reserve, _ = _consumer_tail(consumers, used_by, 0, 0, unfollowed)
    shown = fit_rows(blocks, budget, sum(len(line) + 1 for line in reserve))
    if consumers.fits is not None:
        shown = shown[: consumers.fits[0]]
    unfollowed = sum(used_by(m)[1] for m in matches.items[: len(shown)])
    lines = list(shown)
    if len(shown) < matches.total:
        lines.append(omitted_note(len(shown), matches.total, "matches", narrow_with=_ROUTE_NARROW))
    tail, taken = _consumer_tail(consumers, used_by, budget, sum(len(line) + 1 for line in lines), unfollowed)
    if tail:
        lines.extend(["", *tail])
    return lines, len(shown), taken


def followed_functions(
    result: queries.RouteMatchResult, consumers: queries.Consumers, budget: int | None
) -> tuple[list[queries.Wrapper], tuple[int, int]]:
    """(the functions `route_match consumers=true` follows: those of the pairs and earlier pairs that
    fit the reply, at most `queries.CONSUMER_WRAPPERS`, in order; how many pairs and earlier pairs fit).
    Each followed pair's `Used by` line is fitted as if it took `_USED_BY_CHARS`, the most it can, so
    that the reply shows these rows whatever the lines say.
    """
    order: list[queries.Wrapper] = []

    def planned(m: MatchRow) -> tuple[str | None, bool]:
        held = consumers.holder(m)
        if isinstance(held, str):
            return f"  Used by:  not followed: {held}", False
        if held is None:
            return None, False
        if held not in order and len(order) < queries.CONSUMER_WRAPPERS:
            order.append(held)
        return ("x" * _USED_BY_CHARS, False) if held in order else (None, True)

    shown = 0
    if isinstance(result, queries.RouteMatches):
        _, shown, taken = _matches_layout(result, budget, consumers, planned)
        rows = [*result.matches.items[:shown], *consumers.earlier[:taken]]
    else:
        _, taken = _consumer_tail(consumers, planned, budget, len(route_match(result, budget=budget).text))
        rows = list(consumers.earlier[:taken])
    wanted: list[queries.Wrapper] = []
    for m in rows:
        held = consumers.holder(m)
        if isinstance(held, queries.Wrapper) and held in order and held not in wanted:
            wanted.append(held)
    return wanted, (shown, taken)


_CONSUMER_CALLERS = 3
_CONSUMER_DETAIL_CHARS = 160
_USED_BY_CHARS = 200


def _used_by(m: MatchRow, consumers: queries.Consumers) -> tuple[str | None, bool]:
    """(`  Used by:  N sites in M files: caller() file:line, …` for the function that holds a pair's
    call, from its proven sites only, at most `_USED_BY_CHARS` (fewer callers are named to fit), or
    None when it was not followed; whether the cap on followed functions left it out).
    """
    held = consumers.holder(m)
    if held is None:
        return None, False
    if isinstance(held, str):
        return f"  Used by:  not followed: {held}", False
    answer = consumers.answers.get(held)
    if answer is None:
        return None, consumers.not_checked is None
    if answer.status != "proven":
        detail = _short_text(f"{answer.cause}: {answer.detail}", _CONSUMER_DETAIL_CHARS)
        return _short_text(f"  Used by:  not checked: {detail}. Fix: {answer.fix}", _USED_BY_CHARS), False
    used = [site for site in answer.sites if site.role != "imports"]
    callers = sorted(answer.callers, key=lambda c: (is_test_path(c.file), c.file, c.line, c.name))
    head = f"  Used by:  {_plural(len(used), 'site')} in {_plural(len({s.file for s in used}), 'file')}"
    unproven = answer.residual_count("not_proven") + answer.residual_count("not_checked")
    rest = ""
    if unproven:
        rest = (
            f'; {_plural(unproven, "more site")} not proven (symbol_refs "{held.function}" '
            f'at="{held.file}:{held.line}")'
        )
    texts = []
    for count in range(min(len(callers), _CONSUMER_CALLERS), -1, -1):
        named = ", ".join(f"{c.name}() {c.file}:{c.lines[0]}" for c in callers[:count])
        if len(callers) > count:
            named += f"{', ' if count else ''}… {_plural(len(callers) - count, 'more caller')}"
        texts.append(f"{head}: {named}{rest}" if named else f"{head}{rest}")
    fitting = next((text for text in texts if len(text) <= _USED_BY_CHARS), texts[-1])
    return _short_text(fitting, _USED_BY_CHARS), False


def _short_text(text: str, limit: int) -> str:
    text = printable(text)
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


_EARLIER_HEAD = "Possible callers of a route their call reaches when a hole holds the route's literal segment:"


def _consumer_tail(
    consumers: queries.Consumers, used_by: UsedBy, budget: int | None, used: int, unfollowed: int = 0
) -> tuple[list[str], int]:
    """(the lines after the matches: the earlier pairs that fit in what ``budget`` leaves once ``used``
    characters are spent, then why functions were not followed; how many earlier pairs are shown).
    ``unfollowed``: the shown matches whose function the cap left out. With no room, the lines are
    the reserve they need at least.
    """
    rows: list[tuple[str, bool]] = []
    for m in consumers.earlier:
        line, left_out = used_by(m)
        block = _match_block({**m, "confidence": "possible"}, consumers.relevance)
        rows.append((f"{block}\n{line}" if line else block, left_out))
    closing = _consumer_closing(consumers, unfollowed + sum(left_out for _, left_out in rows))
    if not rows:
        return closing, 0
    more = f"… {_plural(len(rows), 'more possible pair')}; narrow with {_ROUTE_NARROW}"
    room = None
    if budget is not None:
        room = budget - _REPLY_RESERVE - used - sum(len(line) + 1 for line in [_EARLIER_HEAD, more, *closing])
    taken: list[tuple[str, bool]] = []
    for text, left_out in rows[: None if consumers.fits is None else consumers.fits[1]]:
        if room is not None:
            room -= len(text) + 1
            if room < 0:
                break
        taken.append((text, left_out))
    closing = _consumer_closing(consumers, unfollowed + sum(left_out for _, left_out in taken))
    if not taken:
        return [f"{_EARLIER_HEAD} {_plural(len(rows), 'pair')}, not shown; narrow with {_ROUTE_NARROW}", *closing], 0
    lines = [_EARLIER_HEAD, *(text for text, _ in taken)]
    if len(taken) < len(rows):
        lines.append(f"… {_plural(len(rows) - len(taken), 'more possible pair')}; narrow with {_ROUTE_NARROW}")
    return [*lines, *closing], len(taken)


def _consumer_closing(consumers: queries.Consumers, unfollowed: int) -> list[str]:
    if consumers.not_checked is not None:
        return [f"not checked: {printable(consumers.not_checked)}"]
    if not unfollowed:
        return []
    return [
        (
            f"Used by: followed for the first {_plural(len(consumers.answers), 'function')} the pairs name; "
            f"{_plural(unfollowed, 'more pair')} not followed; narrow with {_ROUTE_NARROW}."
        )
    ]


def _consumers_payload(consumers: queries.Consumers) -> dict[str, Any]:
    wrappers = []
    for wrapper, answer in consumers.answers.items():
        proven = answer.status == "proven"
        used = [site for site in answer.sites if site.role != "imports"]
        wrappers.append(
            {
                "function": wrapper.function,
                "file": wrapper.file,
                "line": wrapper.line,
                "column": wrapper.column,
                "status": answer.status,
                "cause": answer.cause,
                "detail": answer.detail or None,
                "fix": answer.fix or None,
                "sites": len(used) if proven else None,
                "files": len({s.file for s in used}) if proven else None,
                "callers": [
                    {"name": c.name, "file": c.file, "line": c.line, "lines": list(c.lines)} for c in answer.callers
                ],
                "not_proven": answer.residual_count("not_proven") + answer.residual_count("not_checked"),
            }
        )
    return {
        "followed": len(consumers.answers),
        "earlier_matches": list(consumers.earlier),
        "wrappers": wrappers,
        "not_checked": consumers.not_checked,
    }


def _route_frontend_missing(result: queries.RouteFrontendMissing, budget: int | None) -> Body:
    """No orphan claim: an unanalyzed frontend proves nothing about consumers."""
    backend = result.backend
    lines = [
        f"Frontend not analyzed: {result.frontend_problem}",
        "No frontend consumer can be confirmed or ruled out until the frontend is analyzed.",
    ]
    named: frozenset[str] = frozenset()
    if result.query.frontend_func is not None:
        lines.append(f"frontend_func={result.query.frontend_func!r} cannot be looked up without the frontend.")
    if backend.total:
        rows = [
            f"  {r['method']} {r['path']}  →  {r['handler']}()  [{route_where(r)}]{_mounted(result.relevance, r)}"
            for r in backend.items
        ]
        shown = fit_rows(rows, budget, sum(len(line) + 1 for line in lines))
        lines.append(f"\nBackend routes that fit the query ({backend.total}):")
        lines.extend(shown)
        if len(shown) < backend.total:
            lines.append(omitted_note(len(shown), backend.total, "routes", "  ", narrow_with=_ROUTE_NARROW))
    elif result.query.handler is not None or result.query.path is not None:
        sentence, named = _hiding_sentence(result.relevance)
        lines.append("\nNo backend route fits the query." + (f" {sentence}" if sentence else ""))
        lines.extend(_missing_notes(result.gaps, "backend_routes", "route", named))
    payload = _route_query_payload(
        result.query,
        match_count=None,
        backend_routes=backend.items,
        backend_route_count=backend.total,
        backend_route_count_bound=result.gaps.bound("backend_routes", backend.total),
        omitted=backend.omitted,
        frontend_problem=result.frontend_problem,
    )
    return Body("\n".join(lines), payload, relevance=result.relevance, named_kinds=named)


def _list_rows(rows: Sequence[str], total: int, noun: str, budget: int | None, narrow_with: str | None) -> list[str]:
    """The rows of one list within its share of the budget, then the note for the rest."""
    shown = fit_rows(rows, budget)
    if len(shown) < total:
        shown.append(omitted_note(len(shown), total, noun, "  ", narrow_with=narrow_with))
    return shown


def _string_referenced_lines(
    named: queries.Page[StringReferencedRow], relevance: queries.Relevance, *, columns: bool, budget: int | None = None
) -> list[str]:
    """Backend-only routes some string names: possibly reached, so never confirmed orphans."""
    rows = []
    for r in named.items:
        route = f"{r['method']:<6} {r['path']:<50}" if columns else f"{r['method']} {r['path']} "
        rows.append(
            f"  {route} {r['handler']}()  [{route_where(r)}]  named at {route_strings.site_labels(r['strings'])}"
            f"{_mounted(relevance, r)}"
        )
    return [
        f"Backend only, but named by a string ({named.total}):",
        *_list_rows(rows, named.total, "routes", budget, _ROUTE_NARROW),
    ]


def _route_orphans(result: queries.RouteOrphans, budget: int | None) -> Body:
    backend, frontend, q = result.backend, result.frontend, result.query
    # A side is only consulted for a filter that names it; the other reports nothing.
    gap_fields = _orphan_gap_fields(
        result.gaps,
        backend.total if q.handler is not None or q.path is not None else None,
        frontend.total if q.frontend_func is not None or q.path is not None else None,
    )
    lines = [
        "No matched pair found. Unmatched entries that fit the query:",
        *_missing_notes(result.gaps, "match_rows", "match"),
    ]
    named = result.string_referenced
    share = None if budget is None else budget // max(1, sum(bool(p.total) for p in (backend, named, frontend)))
    if backend.total:
        confirmed, bound = gap_fields["backend_only_confirmed"], gap_fields["backend_only_count_bound"]
        title = "Backend routes with no frontend consumer" + ("" if confirmed else " found")
        lines.append("\n" + _orphan_heading(title, backend.total, confirmed=confirmed, bound=bound))
        lines.extend(_orphan_notes(result.gaps, "backend_only", backend.total))
        rows = [
            f"  {r['method']} {r['path']}  →  {r['handler']}()  [{route_where(r)}]{route_strings.mention_note(r)}"
            f"{_mounted(result.relevance, r)}"
            for r in backend.items
        ]
        lines.extend(_list_rows(rows, backend.total, "routes", share, _ROUTE_NARROW))
    if named.total:
        lines.extend(["", *_string_referenced_lines(named, result.relevance, columns=False, budget=share)])
    if frontend.total:
        confirmed, bound = gap_fields["frontend_only_confirmed"], gap_fields["frontend_only_count_bound"]
        title = "Frontend calls with no backend route" + ("" if confirmed else " found")
        lines.append("\n" + _orphan_heading(title, frontend.total, confirmed=confirmed, bound=bound))
        lines.extend(_orphan_notes(result.gaps, "frontend_only", frontend.total))
        rows = [f"  {c['method']} {c['path']}  ←  {_frontend_line(c)}" for c in frontend.items]
        lines.extend(_list_rows(rows, frontend.total, "calls", share, _ROUTE_NARROW))
    # The same keys as route_unmatched, so one reader handles both.
    payload = _route_query_payload(
        result.query,
        backend_only=backend.items,
        backend_only_count=backend.total,
        backend_omitted=backend.omitted,
        backend_only_string_referenced=named.items,
        backend_only_string_referenced_count=named.total,
        backend_string_referenced_omitted=named.omitted,
        frontend_only=frontend.items,
        frontend_only_count=frontend.total,
        frontend_omitted=frontend.omitted,
        omitted=backend.omitted + named.omitted + frontend.omitted,
        match_count_bound=result.gaps.bound("match_rows", 0),
        **gap_fields,
    )
    return Body("\n".join(lines), payload, relevance=result.relevance)


def _route_no_match(result: queries.RouteNoMatch) -> Body:
    q = result.query
    given = _given(path=q.path, handler=q.handler, frontend_func=q.frontend_func)
    text, named = _not_found(f"No match found for {given} (match={q.match}).", result.relevance, result.hints)
    text = "\n".join([text, *_missing_notes(result.gaps, "match_rows", "match", named)])
    return Body(
        text,
        _route_query_payload(q, hints=result.hints, match_count_bound=result.gaps.bound("match_rows", 0)),
        relevance=result.relevance,
        named_kinds=named,
    )


_UNMATCHED_KEYS = (
    "backend_only",
    "backend_only_count",
    "backend_omitted",
    "backend_only_string_referenced",
    "backend_only_string_referenced_count",
    "backend_string_referenced_omitted",
    "frontend_only",
    "frontend_only_count",
    "frontend_omitted",
    "backend_only_confirmed",
    "backend_only_gaps",
    "backend_only_count_bound",
    "frontend_only_confirmed",
    "frontend_only_gaps",
    "frontend_only_count_bound",
)


def route_unmatched(result: queries.UnmatchedRoutes, *, budget: int | None = None) -> Body:
    lines = []
    # Both sides' keys are in every reply; the side not asked for is null.
    payload: dict[str, Any] = {"side": result.side, **dict.fromkeys(_UNMATCHED_KEYS)}
    payload.update(
        _orphan_gap_fields(
            result.gaps,
            None if result.backend is None else result.backend.total,
            None if result.frontend is None else result.frontend.total,
        )
    )
    pages = (result.backend, result.string_referenced, result.frontend)
    share = None if budget is None else budget // max(1, sum(1 for p in pages if p is not None and p.total))
    if result.backend is not None:
        bo = result.backend
        confirmed, bound = payload["backend_only_confirmed"], payload["backend_only_count_bound"]
        lines.append(_orphan_heading("Backend-only routes", bo.total, confirmed=confirmed, bound=bound))
        lines.extend(_orphan_notes(result.gaps, "backend_only", bo.total))
        rows = [
            f"  {r['method']:<6} {r['path']:<50} {r['handler']}()  [{route_where(r)}]{route_strings.mention_note(r)}"
            f"{_mounted(result.relevance, r)}"
            for r in bo.items
        ]
        lines.extend(_list_rows(rows, bo.total, "routes", share, "side"))
        lines.append("")
        payload.update({"backend_only": bo.items, "backend_only_count": bo.total, "backend_omitted": bo.omitted})
    if result.string_referenced is not None:
        named = result.string_referenced
        if named.total:
            lines.extend([*_string_referenced_lines(named, result.relevance, columns=True, budget=share), ""])
        payload.update(
            {
                "backend_only_string_referenced": named.items,
                "backend_only_string_referenced_count": named.total,
                "backend_string_referenced_omitted": named.omitted,
            }
        )
    if result.frontend is not None:
        fo = result.frontend
        confirmed, bound = payload["frontend_only_confirmed"], payload["frontend_only_count_bound"]
        lines.append(_orphan_heading("Frontend-only calls", fo.total, confirmed=confirmed, bound=bound))
        lines.extend(_orphan_notes(result.gaps, "frontend_only", fo.total))
        rows = [f"  {c['method']:<6} {c['path']:<50} {_frontend_line(c)}" for c in fo.items]
        lines.extend(_list_rows(rows, fo.total, "calls", share, "side"))
        lines.append("")
        payload.update({"frontend_only": fo.items, "frontend_only_count": fo.total, "frontend_omitted": fo.omitted})
    payload["omitted"] = sum(p.omitted for p in pages if p is not None)
    return Body("\n".join(lines).rstrip("\n"), payload, relevance=result.relevance)


def _jsx_usage_row(u: JsxUsage) -> dict[str, Any]:
    return {
        "file": u.file,
        "line": u.line,
        "column": u.column,
        "snippet": u.snippet,
        "parent_function": u.parent_function,
        "tag_kind": u.tag_kind,
        "is_test": u.is_test,
    }


def jsx_usage(result: queries.JsxUsageResult, *, budget: int | None = None) -> Body:
    usages = result.usages
    filters = []
    if not result.include_self_close:
        filters.append("self-closing tags excluded")
    filters.append("test files included" if result.include_tests else "test files excluded")
    scope = f" ({', '.join(filters)})"
    named: frozenset[str] = frozenset()
    if not usages.total:
        lines = [f"No JSX usages of <{result.component}> found under {result.root}/{scope}."]
        unread, named = _not_looked_for(result.problems)
        lines.extend(unread)
    else:
        lines = [
            f"Found {usages.total} JSX usages of <{result.component}> across {result.file_count} file(s){scope}:",
            "",
        ]
        rows = []
        for u in usages.items:
            parent = f" in {u.parent_function}" if u.parent_function else ""
            test = " [test]" if u.is_test else ""
            rows.append(f"  {u.file}:{u.line}:{u.column}  {u.tag_kind}{parent}{test}\n    {u.snippet}")
        shown = fit_rows(rows, budget, sum(len(line) + 1 for line in lines))
        lines.extend(shown)
        if len(shown) < usages.total:
            lines.append(omitted_note(len(shown), usages.total, "usages", "  ", narrow_with="root, include_tests"))
    diagnostics = [p for p in result.problems if p.get("category")]
    if diagnostics:
        lines.append("")
        lines.append(f"⚠ {len(diagnostics)} file problem(s); results may be partial:")
        lines.extend(problems_text(diagnostics))
    payload = {
        "component": result.component,
        "usage_count": usages.total,
        "file_count": result.file_count,
        "usages": [_jsx_usage_row(u) for u in usages.items],
        "omitted": usages.omitted,
        "root": result.root,
        "include_self_close": result.include_self_close,
        "include_tests": result.include_tests,
    }
    return Body("\n".join(lines), payload, relevance=result.relevance, named_kinds=named)


def _symbol_row(row: queries.SymbolRow) -> dict[str, Any]:
    c = row.candidate
    return {
        "name": c.name,
        "file": c.file,
        "line": c.start_line,
        "end_line": c.end_line,
        "kind": c.kind,
        "scope": getattr(c, "scope", None),
        "container": getattr(c, "container", None),
        "exported": getattr(c, "exported", None),
        "is_test": getattr(c, "is_test", None),
        "signature": c.signature,
        "language": c.language,
        "score": c.score,
        "file_hint_match": row.file_hint_match,
        "protocol_method": bool(getattr(c, "protocol_method", False)),
        "protocols": [
            {
                "name": m.name,
                "id": m.id,
                "file": m.file,
                "line": m.line,
                "match": m.match,
                "confidence": m.confidence,
            }
            for m in getattr(c, "protocols", None) or ()
        ],
    }


def _protocol_method(match: ProtocolMatch, method: str) -> str:
    """`Protocol.method`, from the Protocol's id (`module:Qual.Name`)."""
    return f"{match.id.partition(':')[2]}.{method}"


def _protocols_line(protocols: list[Any], method: str) -> str:
    def where(matches: list[Any]) -> str:
        return ", ".join(
            f"{_protocol_method(m, method)} ({m.file}:{m.line})" + (" (names only)" if m.confidence == "low" else "")
            for m in matches
        )

    implements = [m for m in protocols if m.match != "undecided"]
    undecided = [m for m in protocols if m.match == "undecided"]
    if not implements:
        return f"calls typed as a Protocol it may implement (undecided) resolve to: {where(undecided)}"
    line = f"calls typed as a Protocol it implements resolve to: {where(implements)}"
    return f"{line}; may implement (undecided): {where(undecided)}" if undecided else line


def _not_looked_for(found: Sequence[object]) -> tuple[list[str], frozenset[str]]:
    """The `files_not_read` messages of a "none found" answer, and the kind to leave out of the note line."""
    messages = dict.fromkeys(p["message"] for p in queries.problem_dicts(found) if p.get("kind") == "files_not_read")
    return list(messages), frozenset({"files_not_read"} if messages else ())


def symbol_resolution(result: queries.SymbolResolution, *, budget: int | None = None) -> Body:
    rows = result.candidates
    payload: dict[str, Any] = {
        "name": result.name,
        "side": result.side,
        "kind": result.kind,
        "file_hint": result.file_hint,
        "candidate_count": rows.total,
        "candidates": [_symbol_row(row) for row in rows.items],
        "omitted": rows.omitted,
        "frontend_problem": result.frontend_problem,
    }
    tail: list[str] = []
    diagnostics = [p for p in result.problems if p.get("category")]
    if result.frontend_problem:
        tail.append(f"⚠ Frontend symbols missing: {result.frontend_problem}")
        # The line above already states the frontend problem; list only the others.
        diagnostics = [p for p in diagnostics if p.get("kind") != "frontend_unavailable"]
    if diagnostics:
        tail.append(f"⚠ {len(diagnostics)} file problem(s); results may be partial:")
        tail.extend(problems_text(diagnostics))

    if not rows.total:
        text = f"No candidates found for '{result.name}' (side={result.side}, kind={result.kind or 'any'})."
        unread, named = _not_looked_for(result.problems)
        return Body("\n".join([text, *unread, *tail]), payload, relevance=result.relevance, named_kinds=named)

    blocks = []
    for idx, row in enumerate(rows.items, start=1):
        c = row.candidate
        line_range = format_line_range(c.start_line, c.end_line)
        note = " (file_hint match)" if row.file_hint_match else ""
        container = getattr(c, "container", None)
        protocol_note = " (Protocol)" if getattr(c, "protocol_method", False) else ""
        where = f" in {container}{protocol_note}" if container else ""
        block = [f"  {idx}. {c.kind:<10} {c.file}:{line_range}{where}"]
        if c.signature:
            block.append(f"     {c.signature}")
        if protocols := getattr(c, "protocols", None):
            block.append(f"     {_protocols_line(protocols, c.name)}")
        block.append(f"     score {c.score:.2f}{note}")
        block.append("")
        blocks.append("\n".join(block))
    header = [f"{rows.total} candidate(s) for '{result.name}':", ""]
    shown = fit_rows(blocks, budget, sum(len(line) + 1 for line in [*header, *tail]))
    lines = [*header, *shown]
    if len(shown) < rows.total:
        lines.append(omitted_note(len(shown), rows.total, "candidates", "  ", narrow_with="kind, file_hint or side"))
    lines.extend(tail)
    return Body("\n".join(lines).rstrip("\n"), payload, relevance=result.relevance)


# While the reply has a budget: the lines listed per file, and the files each not-proven block lists.
_NAV_LINES = 20
_NAV_RESIDUAL_FILES = (3, 1, 0)
_NAV_RESIDUAL_TITLES = {
    ("not_proven", "unknown_receiver"): "not proven: {n} {sites} where the receiver has no known type",
    ("not_proven", "unresolved"): "not proven: {n} {sites} the engine names no definition for",
    ("not_proven", "several_definitions"): "not proven: {n} {sites} that may be this or another definition",
    ("not_proven", "projects_disagree"): (
        "not proven: {n} {sites} the tsconfig projects that hold the file do not agree on"
    ),
    ("not_proven", "unconfirmed"): "not proven: {n} {sites} the engine lists and defines elsewhere",
    ("not_proven", "calls_unread"): (
        "not proven: {n} {sites} in {files} the engine's call hierarchy does not read (each may be a call)"
    ),
    ("other_definition", "possible_override"): (
        "possible overrides: {n} {sites} of `{leaf}` in other classes (renaming one breaks an override): {owners}"
    ),
    ("other_definition", "another_definition"): "other definitions: {n} {sites} of another `{leaf}`: {owners}",
    ("not_proven", "module_mock"): (
        "not proven: {n} {sites} in {files} that replace the module with a mock (stand-ins for `{leaf}`)"
    ),
    ("not_proven", "string"): "not proven: {n} {strings} {mention} `{leaf}` (rename by hand)",
    ("not_checked", "syntax_error"): "not checked: {n} {sites} in {files} with a syntax error",
    ("not_checked", "encoding"): "not checked: {n} {sites} in {files} not in UTF-8",
    ("not_checked", "symlink"): "not checked: {n} {sites} in {files} that are symbolic links",
    ("not_checked", "notebook"): "not checked: {n} {sites} in {files} that are notebooks",
    ("not_checked", "no_project"): "not checked: {n} {sites} in {files} no tsconfig project includes",
    ("not_checked", "unsupported_file"): (
        "not checked: {n} {sites} in {files} the engine does not read (.vue, .svelte, .astro, .mdx, HTML)"
    ),
    ("not_checked", "engine_error"): "not checked: {n} {sites} the engine answered with an error",
    ("not_checked", "too_common"): "not checked: {n} more {sites} (name too common; pass at=)",
}


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun if count == 1 else noun + 's'}"


def _nav_site(site: nav.Site) -> dict[str, Any]:
    return {
        "file": site.file,
        "line": site.line,
        "column": site.column,
        "role": site.role,
        "in_string": site.in_string,
        "alias": site.alias or None,
    }


def _nav_file_rows(sites: Sequence[Any], files: int | None, *, capped: bool) -> list[str]:
    """`file: lines` rows, most sites first, and a last row counting what ``files`` left out."""
    grouped = queries.sites_by_file(sites)
    shown = grouped if files is None else grouped[:files]
    rows = []
    for file, lines in shown:
        listed = lines[:_NAV_LINES] if capped else lines
        more = f",… +{len(lines) - len(listed)}" if len(listed) < len(lines) else ""
        rows.append(f"    {file}: {','.join(map(str, listed))}{more}")
    return rows


def _nav_left_out(sites: Sequence[Any], shown: int) -> str | None:
    grouped = queries.sites_by_file(sites)
    if shown >= len(grouped):
        return None
    rest = grouped[shown:]
    return (
        f"    … {_plural(len(rest), 'more file')}, {_plural(sum(len(lines) for _, lines in rest), 'site')} "
        "(limit=null lists all)"
    )


def _nav_residual_lines(answer: nav.NavAnswer, files: int | None, *, capped: bool) -> list[str]:
    """The lines after the proven sites; each block lists at most ``files`` files."""
    leaf = answer.name.rpartition(".")[2]
    lines: list[str] = []
    for residual in answer.residuals:
        count = len(residual.sites)
        if residual.reason == "engine":
            continue
        owners = ", ".join(f"{owner} ({sites})" for owner, sites in residual.owners[:3])
        if len(residual.owners) > 3:
            owners += f", … {len(residual.owners) - 3} more"
        title = _NAV_RESIDUAL_TITLES[residual.status, residual.reason].format(
            n=count,
            leaf=leaf,
            owners=owners,
            sites="site" if count == 1 else "sites",
            strings="string" if count == 1 else "strings",
            mention="mentions" if count == 1 else "mention",
            files=_plural(len({site.file for site in residual.sites}), "file"),
        )
        if residual.reason == "too_common":
            lines.append(title)
            continue
        if files == 0:
            lines.append(title)
            continue
        rows = _nav_file_rows(residual.sites, files, capped=capped)
        lines.append(f"{title}:")
        lines.extend(rows)
        if (left_out := _nav_left_out(residual.sites, len(rows))) is not None:
            lines.append(left_out)
    if answer.unread:
        shown = ", ".join(answer.unread[:3]) + (f", … {len(answer.unread) - 3} more" if len(answer.unread) > 3 else "")
        lines.append(f"not checked: {_plural(len(answer.unread), 'file')} could not be read: {shown}")
    lines.extend(f"not checked: {note}" for note in answer.unchecked)
    if answer.engine_added:
        lines.append(f"engine disagreed: {_plural(answer.engine_added, 'site')} added from definition lookups")
    if answer.unlisted:
        lines.append(f"{_plural(answer.unlisted, 'more site')} in files git does not list")
    if answer.comments:
        lines.append(f"{_plural(answer.comments, 'comment')} {'mentions' if answer.comments == 1 else 'mention'} it")
    return lines


def _nav_payload(result: queries.NavResult) -> dict[str, Any]:
    answer = result.answer
    target = answer.target
    listed = queries.sites_by_file(answer.sites)
    kept = {file for file, _ in (listed if result.limit is None else listed[: result.limit])}
    roles = {
        role: {
            "sites": sum(1 for site in answer.sites if site.role == role),
            "files": len({site.file for site in answer.sites if site.role == role}),
        }
        for role in ROLES
        if any(site.role == role for site in answer.sites)
    }
    return {
        "name": answer.name,
        "view": answer.view,
        "status": answer.status,
        "cause": answer.cause,
        "detail": answer.detail or None,
        "fix": answer.fix or None,
        "engine": answer.engine or None,
        "target": None
        if target is None
        else {
            "name": target.name,
            "file": target.file,
            "line": target.line,
            "column": target.column,
            "kind": target.kind,
            "header": target.header,
        },
        "candidates": [
            {
                "file": c.file,
                "line": c.line,
                "kind": c.kind,
                "scope": c.scope,
                "container": c.container,
                "header": c.header,
            }
            for c in answer.candidates
        ],
        "reference_count": len(answer.sites),
        "file_count": len(listed),
        "roles": roles,
        "sites": [_nav_site(site) for site in answer.sites if site.file in kept],
        "omitted_files": len(listed) - len(kept),
        "callers": [
            {"name": c.name, "file": c.file, "line": c.line, "lines": list(c.lines)}
            for c in (answer.callers if result.limit is None else answer.callers[: result.limit])
        ],
        "caller_count": len(answer.callers),
        "residuals": [
            {
                "status": residual.status,
                "reason": residual.reason,
                "count": len(residual.sites),
                "sites": [_nav_site(site) for site in residual.sites],
                "owners": [{"definition": owner, "sites": sites} for owner, sites in residual.owners],
            }
            for residual in answer.residuals
        ],
        "counts": {
            "identifier_sites": answer.identifier_sites,
            "proven": answer.proven_identifiers,
            "other_definition": answer.residual_count("other_definition"),
            "not_proven": answer.residual_count("not_proven"),
            "not_checked": answer.residual_count("not_checked"),
            "strings": sum(len(r.sites) for r in answer.residuals if r.reason == "string"),
            "comments": answer.comments,
            "not_calls": answer.not_calls,
            "unlisted": answer.unlisted,
            "unlisted_callers": answer.unlisted_callers,
            "handed_to": list(answer.handed_to),
            "imported_as": list(answer.imported_as),
            "engine_added": answer.engine_added,
        },
        "unread": list(answer.unread),
        "unchecked": list(answer.unchecked),
        "requests": answer.requests,
        "framework": _framework_payload(result.framework),
    }


# Rows of one kind a framework block lists before it counts the rest.
_FRAMEWORK_ROWS = 3


def _more(count: int, noun: str) -> str:
    return f"… {_plural(count, noun)} more" if count > 0 else ""


def _route_text(row: queries.RouteLine, counted: str = "") -> str:
    possible = f"  (possible: {row.possible})" if row.possible else ""
    mount = f"  ({row.mount})" if row.mount else ""
    return f"{row.method} {row.path}{possible}{counted}{mount}"


def framework_lines(found: queries.Framework) -> list[str]:
    """What the target's sites mean in the application: the routes a dependency guards and where its
    sites are, the routes a handler handles, the routes a frontend function calls.
    """
    lines: list[str] = []
    for dep in found.dependencies:
        g = dep.guarded
        lines.append(
            f"FastAPI dependency: guards {_plural(g.routes, 'route')} ({via_breakdown(g.via)}); "
            f'di_reverse "{g.label}" lists them'
        )
        lines.append(f"  route handlers: {_plural(dep.handler_sites, 'site')}, {_plural(dep.handler_routes, 'route')}")
        if dep.through:
            named = ", ".join(
                f"{other.label} {other.file}:{other.line} ({_plural(sites, 'site')}, {_plural(other.routes, 'route')})"
                for other, sites in dep.through[:_FRAMEWORK_ROWS]
            )
            more = _more(len(dep.through) - _FRAMEWORK_ROWS, "dependency")
            lines.append(f"  dependencies using it: {named}{', ' + more if more else ''}")
        if dep.router_sites:
            places = ", ".join(f"{file}:{line}" for file, line in dep.router_sites[:_FRAMEWORK_ROWS])
            more = _more(len(dep.router_sites) - _FRAMEWORK_ROWS, "site")
            lines.append(f"  router or app dependencies=[…]: {places}{', ' + more if more else ''}")
        if dep.aliases:
            named = ", ".join(
                f"{alias} {file}:{line} ({_plural(routes, 'route')} of its file)"
                for alias, file, line, routes in dep.aliases[:_FRAMEWORK_ROWS]
            )
            more = _more(len(dep.aliases) - _FRAMEWORK_ROWS, "alias")
            lines.append(f"  aliases: {named}{', ' + more if more else ''}")
    for row in found.handles[:_FRAMEWORK_ROWS]:
        counted = ""
        if row.calls is not None:
            counted = f" ({_plural(row.calls, 'matched frontend call')}"
            counted += f", {row.more_possible} more possible)" if row.more_possible else ")"
        lines.append(f"FastAPI route handler: handles {_route_text(row, counted)}")
    if len(found.handles) > _FRAMEWORK_ROWS:
        lines.append(f"  {_more(len(found.handles) - _FRAMEWORK_ROWS, 'route')}")
    lines.extend(
        f"calls {_route_text(row)} → {row.handler}() {row.file}:{row.line}" for row in found.calls[:_FRAMEWORK_ROWS]
    )
    hidden = found.calls[_FRAMEWORK_ROWS:]
    if hidden:
        possible = sum(1 for row in hidden if row.possible)
        lines.append(f"  {_more(len(hidden), 'route')}{f' ({possible} possible)' if possible else ''}")
    lines.extend(f"not checked: {printable(note)}" for note in found.not_checked)
    return lines


def via_breakdown(via: Iterable[tuple[str, int]]) -> str:
    """``140 direct, 81 transitive``: how routes get a dependency, as `di_reverse` counts them."""
    return ", ".join(f"{n} {label}" for label, n in sorted(via))


def _route_line_payload(row: queries.RouteLine) -> dict[str, Any]:
    return {
        "method": row.method,
        "path": row.path,
        "handler": row.handler,
        "file": row.file,
        "line": row.line,
        "mount": row.mount,
        "possible": row.possible,
        "frontend_calls": row.calls,
        "more_possible_calls": row.more_possible,
    }


def _guarded_payload(g: queries.Guarded) -> dict[str, Any]:
    return {
        "id": g.dep_id,
        "name": g.label,
        "file": g.file,
        "line": g.line,
        "routes": g.routes,
        "via_counts": dict(g.via),
    }


def _framework_payload(found: queries.Framework | None) -> dict[str, Any] | None:
    if found is None:
        return None
    return {
        "dependencies": [
            {
                **_guarded_payload(dep.guarded),
                "handler_sites": dep.handler_sites,
                "handler_routes": dep.handler_routes,
                "through": [{**_guarded_payload(other), "sites": sites} for other, sites in dep.through],
                "router_sites": [{"file": file, "line": line} for file, line in dep.router_sites],
                "aliases": [
                    {"alias": alias, "file": file, "line": line, "routes": routes}
                    for alias, file, line, routes in dep.aliases
                ],
            }
            for dep in found.dependencies
        ],
        "handles": [_route_line_payload(row) for row in found.handles],
        "calls": [_route_line_payload(row) for row in found.calls],
        "not_checked": list(found.not_checked),
    }


def navigation(result: queries.NavResult, *, budget: int | None = None) -> Body:
    """`symbol_refs` body: the definition, the count line, roles, files with the most sites first,
    then every site that is not proven. A reply with nothing unproven has no such line.
    """
    answer = result.answer
    payload = _nav_payload(result)
    capped = budget is not None
    if answer.status == "not_found":
        text = answer.detail or f"No definition of '{answer.name}' found."
        unread, named = _not_looked_for(answer.problems)
        lines = [text, *unread, *(f"not checked: {note}" for note in answer.unchecked)]
        return Body(
            "\n".join(lines),
            payload,
            named_kinds=named,
            says_what_it_lacks=not (answer.unread or answer.residuals),
        )
    if answer.status == "ambiguous":
        lines = [
            f"'{answer.name}' has {len(answer.candidates)} definitions; pass at=\"file:line\" of one, or file_hint:"
        ]
        for c in answer.candidates:
            lines.append(f"  {c.kind:<10} {c.file}:{c.line}{f' in {c.container}' if c.container else ''}")
            if c.header:
                lines.append(f"     {c.header}")
        lines.extend(f"not checked: {note}" for note in answer.unchecked)
        return Body("\n".join(lines), payload, says_what_it_lacks=not (answer.unread or answer.residuals))

    head: list[str] = []
    if answer.status == "not_proven":
        head.append(f"not proven: {answer.cause}: {answer.detail}. Fix: {answer.fix}.")
    if answer.target is not None:
        head.append(f"{answer.target.name}  {answer.target.file}:{answer.target.line}")
        if answer.target.header:
            head.append(f"  {answer.target.header}")
    if result.framework is not None:
        head.extend(framework_lines(result.framework))
    after: list[str] = []
    rows: list[str] = []
    spelled: list[Any] = []
    left_out: str | None = None
    if answer.status == "proven":
        scope = f"(whole project, from disk; {answer.engine})"
        files = len({site.file for site in answer.sites})
        references = f"{_plural(len(answer.sites), 'reference')} in {_plural(files, 'file')}"
        if answer.view == "callers":
            calls = sum(len(caller.lines) for caller in answer.callers)
            if not answer.callers and _may_be_called(answer):
                head.append(f"no proven caller, which does not show that there is none {scope}")
            else:
                head.append(f"{_plural(len(answer.callers), 'caller')}, {_plural(calls, 'call site')} {scope}")
            rows = [
                f"    {caller.name}  {caller.file}:{caller.line}  calls at {','.join(map(str, caller.lines))}"
                for caller in (answer.callers if result.limit is None else answer.callers[: result.limit])
            ]
            after.append(f'{references}, {answer.not_calls} of them not calls (view="references" lists them)')
            if answer.handed_to:
                named = ", ".join(f"@{name}" for name in answer.handed_to)
                after.append(f"{named} receives it and may call it")
            if answer.imported_as:
                named = ", ".join(f"`{name}`" for name in answer.imported_as)
                after.append(f"imported as {named}; uses of that name other than calls are not followed")
            if answer.unlisted_callers:
                after.append(
                    f"{_plural(answer.unlisted_callers, 'more caller')} not named: the call is not a proven "
                    "reference, or the file is not listed by git or not checked"
                )
        else:
            head.append(f"{references} {scope}")
            for role in ROLES:
                sites = [site for site in answer.sites if site.role == role]
                if not sites:
                    continue
                head.append(f"  {role}: {_plural(len(sites), 'site')}, {_plural(len({s.file for s in sites}), 'file')}")
            if aliases := Counter(site.alias for site in answer.sites if site.alias):
                named = ", ".join(f"{alias} ({count})" for alias, count in aliases.most_common(3))
                more = f", … {len(aliases) - 3} more" if len(aliases) > 3 else ""
                head.append(f"  under another name: {_plural(sum(aliases.values()), 'site')}: {named}{more}")
            if answer.sites:
                head.append("  files:")
            rows = _nav_file_rows(answer.sites, result.limit, capped=capped)
    else:
        spelled = [site for residual in answer.residuals if residual.reason == "engine" for site in residual.sites]
        files = _plural(len({site.file for site in spelled}), "file")
        verb = "spells" if len(spelled) == 1 else "spell"
        head.append(
            f"{_plural(len(spelled), 'site')} {verb} `{answer.name.rpartition('.')[2]}` in {files}; none is proven:"
        )
        rows = _nav_file_rows(spelled, result.limit, capped=capped)
    # Under a budget the blocks after the proven sites give way first: fewer files each, then counts only.
    tail: list[str] = []
    shown: list[str] = []
    for per_block in _NAV_RESIDUAL_FILES if capped else (result.limit,):
        tail = [*after, *_nav_residual_lines(answer, per_block, capped=capped)]
        used = sum(len(line) + 1 for line in [*head, *tail])
        shown = fit_rows(rows, budget, used) if rows else []
        if budget is None or used + sum(len(row) + 1 for row in shown) <= budget:
            break
    if answer.status == "proven":
        if answer.view == "callers" and len(shown) < len(answer.callers):
            left_out = f"    … {_plural(len(answer.callers) - len(shown), 'more caller')} (limit=null lists all)"
        elif answer.view == "references":
            left_out = _nav_left_out(answer.sites, len(shown))
    else:
        left_out = _nav_left_out(spelled, len(shown))
    lines = [*head, *shown, *([left_out] if left_out else []), *tail]
    return Body("\n".join(lines), payload, says_what_it_lacks=True)


def _may_be_called(answer: nav.NavAnswer) -> bool:
    """Whether a callers answer with no caller leaves room for one: anything not read or not proven, a
    string or a use as a value, a decorator or a renaming import that passes the function on, or a
    special method, which syntax calls.
    """
    name = answer.target.name.rpartition(".")[2] if answer.target is not None else ""
    return bool(
        (name.startswith("__") and name.endswith("__"))
        or answer.unlisted_callers
        or answer.handed_to
        or answer.imported_as
        or answer.unread
        or answer.unchecked
        or any(site.role != "imports" for site in answer.sites)
        or any(residual.reason != "another_definition" for residual in answer.residuals)
    )


# What fails while the last helper run in a mode crashed, keyed by helper mode.
_HELPER_MODE_IMPACT = {
    "facts": "JSX usage and frontend symbols fail until a facts-mode helper run succeeds.",
    "routes": "Route matching fails until a routes-mode helper run succeeds.",
}


def _problem_detail(problem: Mapping[str, Any]) -> str:
    return f"{problems.strip_fix(str(problem.get('message')), problem.get('fix'))}. Fix: {problem.get('fix')}."


def _runtime_text(runtime: Mapping[str, Any]) -> str:
    """``bun 1.4.5 (/opt/bun/bin/bun, from PATH; node not found)``."""
    source = f"from {ts_bridge.NODE_ENV}" if runtime["source"] == "env" else "from PATH"
    # PATH is searched for node first, so a Bun found there under its own name means there was no node.
    fallback = runtime["source"] == "path" and runtime["kind"] == "bun" and PurePath(runtime["path"]).stem != "node"
    return (
        f"{runtime['kind']} {runtime['version']} ({runtime['path']}, {source}{'; node not found' if fallback else ''})"
    )


def _toolchain_text(t: Mapping[str, Any]) -> str:
    if t["state"] == "not_configured":
        return "Frontend toolchain: not needed (no [frontend] table), so it is not probed"
    ts = t["typescript"]
    found = f"{_runtime_text(t['runtime'])}, typescript {ts['version']} ({ts['dir']})"
    if t["state"] == "ok":
        return f"Frontend toolchain: {found}: ok"
    if t["state"] == "helper_failed":
        # Each mode serves different tools and recovers on its own, so each
        # outstanding failure is listed with what it breaks.
        parts = [
            (
                f"the last TypeScript helper run in {mode} mode failed: {_problem_detail(failure)} "
                f"{_HELPER_MODE_IMPACT[mode]}"
            )
            for mode, failure in t["helper_failures"].items()
        ]
        return f"Frontend toolchain: {found}, but " + " Also, ".join(parts)
    detail = _problem_detail(t["problem"] or {})
    return (
        f"Frontend toolchain: unavailable: {detail} "
        f"DI tools are unaffected; JSX usage, frontend symbols and route matching need it."
    )


def _limitation_places(items: Sequence[Mapping[str, object]], cap: int | None) -> str:
    """``file:1, :5, other.py:2``: the places of one kind's limitations, ``cap`` of them at most."""
    places: list[str] = []
    seen_file = None
    for lim in items[:cap]:
        file, line = lim.get("file"), lim.get("line")
        places.append(f":{line}" if file and line and file == seen_file else _location(lim) or "no file")
        seen_file = file
    if cap is not None and len(items) > cap:
        places.append(f"+{len(items) - cap} more")
    return ", ".join(places)


def _status_limitations(limitations: Sequence[Mapping[str, object]], room: int) -> list[str]:
    """Every limitation, by kind with its places, in at most ``room`` characters: when the places
    do not fit, each kind shows fewer of them and counts the rest.
    """
    groups: dict[str, list[Mapping[str, object]]] = {}
    for lim in limitations:
        groups.setdefault(str(lim.get("kind") or "?"), []).append(lim)
    ordered = sorted(groups, key=lambda kind: _KIND_ORDER.get(kind, -1))
    head = (
        f"  ⓘ {len(limitations)} analysis limitation(s), all listed here; their messages are in output_format='json':"
    )
    lines: list[str] = []
    for cap in (None, 8, 4, 2, 1, 0):
        lines = [
            printable(f"    {kind} ×{len(groups[kind])}: {_limitation_places(groups[kind], cap)}") for kind in ordered
        ]
        if len(head) + sum(len(line) + 1 for line in lines) <= room:
            break
    return [head, *lines]


def status(s: StatusSnapshot, *, budget: int | None = None) -> Body:
    """`status` body; ``s`` is an `analysis_runtime.StatusSnapshot`. ``budget`` is the characters
    its text may take, which the limitations list adjusts to.
    """
    lines: list[str] = []
    if s.complete is False:
        lines.append(_status_incomplete_banner(s))
    lines += [
        "stack-intel status:",
        f"  Repo root:      {s.repo_root}",
        f"  Config:         {s.config.get('path')}",
        f"  Git SHA:        {s.git_sha or '(unknown)'}",
        f"  Python:         {s.python}",
        f"  Complete:       {_complete_text(s)}",
        f"  DI cache:       {_cache_text(s.cache['di'])}",
        f"  Routes cache:   {_cache_text(s.cache['routes'])}",
        f"  {_toolchain_text(s.toolchain)}",
    ]
    if (fact_store := _fact_store_text(s.cache.get("fact_store"))) is not None:
        lines.append(f"  Fact store:     {fact_store}")
    if s.navigation:
        lines.append(f"  Navigation:     {_navigation_text(s.navigation)}")
    if s.fastapi:
        lines.append(f"  Include model:  {s.fastapi['include_model']} ({s.fastapi['summary']})")
    if s.library_capture is not None:
        lines.append(f"  Library capture: {_library_capture_text(s.library_capture)}")
    if s.repo is not None:
        lines.append(f"  Repo:           {_repo_text(s.repo)}")
    if s.config.get("error"):
        lines.append(f"  Config error:   {s.config['error']}")
    if s.python_version_file is not None:
        lines.append(
            f"  Python version file: {s.python_version_file['file']}: {s.python_version_file['error']}; "
            f"the floor is the tool's own {s.python_required}"
        )
    if s.runtime_compatible is False:
        lines.append(
            f"  Python {s.python_running} is older than the backend's {s.python_required}; "
            f"DI, routes and backend symbols are refused. Restart the server with Python >={s.python_required}."
        )
    lines += [f"  Toolchain warning: {warning}" for warning in s.toolchain.get("warnings") or []]
    for name, info in s.analyzers.items():
        error = f" last_error={info['last_error']}" if info["last_error"] else ""
        runtime_ms = "" if info["last_runtime_ms"] is None else f" last_runtime_ms={info['last_runtime_ms']}"
        lines.append(f"  {name}: {info['state']}{runtime_ms}{error}")
    if s.diagnostics:
        lines.append(f"  Diagnostics ({len(s.diagnostics)}):")
        lines.extend("  " + line for line in problems_text(s.diagnostics))
    counts = _status_counts_lines(s)
    if s.limitations:
        used = sum(len(line) + 1 for line in [*lines, *counts])
        lines.extend(_status_limitations(s.limitations, 2000 if budget is None else max(budget - used, 300)))
    lines += counts
    return Body("\n".join(lines), _status_payload(s))


def _navigation_text(block: Mapping[str, Any]) -> str:
    engine, installed, tested = block["engine"], block["installed"], block["tested"]
    if block["usable"]:
        return f"{engine} {installed} (symbol_refs)"
    found = f"{engine} {installed} is installed" if installed else f"{engine} is not installed"
    return (
        f"{found} and {tested} is tested, so symbol_refs proves nothing; run `uv sync` where stack-intel is installed"
    )


def _repo_text(block: Mapping[str, Any]) -> str:
    parts: list[str] = []
    if (cargo := block["cargo"]) is not None:
        root = cargo["root"]
        if root is None:
            head = "Cargo: no Cargo.toml"
        elif cargo["reason"] is not None:
            head = f"Cargo workspace at {root or '.'}: {cargo['reason']}"
        else:
            count = len(cargo["members"])
            head = f"Cargo workspace at {root or '.'} ({count} member{'' if count == 1 else 's'})"
        parts.append(head + _pins_text(cargo["pins"]))
    if (go := block["go"]) is not None:
        count = len(go["modules"])
        head = f"Go: {count} module{'' if count == 1 else 's'}"
        if go["workspace"] is not None:
            head += f", workspace {go['workspace']}"
        parts.append(head + _pins_text(go["pins"]))
    return "; ".join(parts)


def _pins_text(pins: Sequence[Mapping[str, str]]) -> str:
    return "".join(f", {pin['kind']} {pin['value']} ({pin['file']})" for pin in pins)


def _library_capture_text(block: Mapping[str, Any]) -> str:
    if not block["present"]:
        return f"{block['file']} does not exist; run stack-intel capture"
    entries = block["entries"]
    applied = block["applied"]
    counts = (
        f"{entries['includes']} includes ({entries['routes']} routes), {entries['dependencies']} dependencies"
        if applied is None
        else f"{applied['includes']} includes ({applied['routes']} routes), "
        f"{applied['dependencies']} dependencies applied"
    )
    versions = ", ".join(f"{name} {version}" for name, version in block["distributions"].items())
    stale = [*block["problems"], *block["stale"]]
    suffix = f"; stale: {len(stale)} (run stack-intel capture)" if stale else ""
    return f"{block['file']}: {counts}; {versions or 'no distributions'}{suffix}"


def _status_payload(s: StatusSnapshot) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "repo_root": s.repo_root,
        "tool_dir": s.tool_dir,
        "git_sha": s.git_sha,
        "runtime": {
            "python": s.python,
            "executable": s.executable,
            "runtime_compatible": s.runtime_compatible,
            "python_running": s.python_running,
            "python_required": s.python_required,
            "python_version_file": s.python_version_file,
        },
        "analyzers": s.analyzers,
        "cache": s.cache,
        "toolchain": s.toolchain,
        "fastapi": s.fastapi,
        "library_capture": s.library_capture,
        "config": s.config,
        "navigation": s.navigation,
        "repo": s.repo,
        "counts": s.counts,
    }
    if s.counts_error is not None:
        payload["counts_error"] = s.counts_error
    if s.counts_errors:
        payload["counts_errors"] = s.counts_errors
    return payload


def _status_counts_lines(s: StatusSnapshot) -> list[str]:
    if s.counts_error is not None:
        return [f"  Counts: not loaded: {s.counts_error['message']}"]
    if s.counts is None:
        return []
    lines = ["  Counts:"]
    di, routes = s.counts.get("di"), s.counts.get("routes")
    if di is not None:
        lines.append(
            f"    DI: {di['routes']} routes ({di['http']} HTTP, {di['websocket']} WebSocket), "
            f"{di['dependency_functions']} dependency targets, {di['files_scanned']} files"
        )
    if routes is not None:
        lines.append(
            f"    Routes: {routes['backend_routes']} backend routes, {routes['frontend_calls']} frontend calls, "
            f"{routes['matched_routes']} matched routes, {routes['matched_calls']} matched calls, "
            f"{routes['backend_only']} backend-only, {routes['frontend_only']} frontend-only"
        )
    lines += [
        f"    {name}: {'not configured' if error['error'] == 'not_configured' else 'failed'}: {error['message']}"
        for name, error in (s.counts_errors or {}).items()
    ]
    return lines


def _complete_text(s: StatusSnapshot) -> str:
    if s.complete is None and all(info["state"] == "not_configured" for info in s.analyzers.values()):
        return "n/a (no analyzer configured)"
    return _tri(value=s.complete)


def _tri(*, value: bool | None) -> str:
    return "unknown (an analysis has not run on the current sources)" if value is None else str(value).lower()


def _cache_text(info: Mapping[str, Any]) -> str:
    if not info["loaded"]:
        return "not loaded"
    if info["fresh"]:
        return "fresh"
    return "loaded; its sources changed moments ago, so the next call checks them again"


def _fact_store_text(info: Mapping[str, Any] | None) -> str | None:
    """A line only when the store was reset or turned itself off: either costs time, never an answer."""
    if info is None or info["path"] is None:
        return None
    if info["state"] == "off":
        return f"off for this process ({info['reason']}); facts are computed again. File: {info['path']}"
    if info["resets"]:
        return f"{info['path']} was corrupt and was started again; the old file is beside it, named .corrupt"
    return None


def _status_incomplete_banner(s: StatusSnapshot) -> str:
    if s.diagnostics:
        return incomplete_banner(s.diagnostics)
    failed = [name for name, info in s.analyzers.items() if info["state"] == "failed"]
    if failed:
        noun = "their results are" if len(failed) > 1 else "its results are"
        details = "; ".join(f"{name} failed ({s.analyzers[name]['last_error']})" for name in failed)
        return f"⚠ INCOMPLETE — {details}; {noun} missing until a rerun succeeds."
    return "⚠ INCOMPLETE — a loaded analysis reported an incomplete run."


def refresh(result: RefreshResult) -> Body:
    """``result`` is an `analysis_runtime.RefreshResult`. Without an analyzed
    frontend the matched counts would read as "nothing matched", so they are
    null and the text names the problem instead. An analyzer the config does
    not configure was not rebuilt: its counts are null and the text says which
    table it lacks.
    """
    if result.not_configured is not None:
        return _refresh_not_configured(result)
    routes = dict(cast("Mapping[str, object]", result.routes_summary))
    frontend_problem = result.frontend_problem
    if frontend_problem is None:
        routes_line = (
            f"{routes['matched_calls']}/{routes['frontend_calls']} frontend calls matched, "
            f"{routes['matched_routes']}/{routes['backend_routes']} backend routes matched"
        )
        problem_text = None
    else:
        problem_text = queries.frontend_problem_text(frontend_problem.as_diagnostic_fields())
        routes.update(dict.fromkeys(queries.FRONTEND_SUMMARY_KEYS))
        routes_line = f"{routes['backend_routes']} backend routes; frontend not analyzed: {problem_text}"
    text = (
        f"Caches dropped and rebuilt.\n"
        f"  DI: {result.dependency_function_count} dependency targets, {result.di_route_count} routes\n"
        f"  Routes: {routes_line}"
    )
    payload = {
        "status": "refreshed",
        "dependency_function_count": result.dependency_function_count,
        "di_route_count": result.di_route_count,
        "routes_summary": routes,
        "frontend_problem": problem_text,
    }
    return Body(text, payload)


def _refresh_not_configured(result: RefreshResult) -> Body:
    """A refresh that rebuilt DI only (no ``[frontend]``) or nothing (no ``[backend]``)."""
    exc = cast("NotConfigured", result.not_configured)
    missing = f"no {table_names(exc.tables, 'or')} table in {exc.config}"
    if result.dependency_function_count is None:
        text = f"Caches dropped; nothing to rebuild: {missing}."
    else:
        text = (
            f"Caches dropped and rebuilt.\n"
            f"  DI: {result.dependency_function_count} dependency targets, {result.di_route_count} routes\n"
            f"  Routes: not rebuilt: {missing}"
        )
    payload = {
        "status": "refreshed",
        "dependency_function_count": result.dependency_function_count,
        "di_route_count": result.di_route_count,
        "routes_summary": None,
        "frontend_problem": None,
        "not_configured": exc.fields(),
    }
    return Body(text, payload)


# While the reply has a budget: the Protocol's member lines shown above the lists, and the longest row.
_PROTOCOL_MEMBER_LINES = 8
_SIGNATURE_CHARS = 160
_PROTOCOL_ROW_CHARS = 300


def protocol_rule(need: int, members: int) -> str:
    """The rule line under a Protocol's answer, the threshold only when it leaves classes out; the whole rule is
    in docs/tools.md.
    """
    threshold = f"; classes defining fewer than {need} of its {members} members are not checked" if need > 1 else ""
    return f"Verdicts as ty decides assignability; low confidence: no member's types were compared{threshold}."


def protocol_implementers(
    result: queries.ProtocolListing | queries.ProtocolAnswer, *, budget: int | None = None
) -> Body:
    if isinstance(result, queries.ProtocolListing):
        return _protocol_listing(result, budget)
    if result.status == "found":
        return _protocol_found(result, budget)
    return _protocol_not_found(result)


def _class_ref(rec: protocol_match.ClassRec) -> dict[str, Any]:
    return {"name": rec.name, "id": rec.id, "file": rec.file, "line": rec.line, "is_test": is_test_path(rec.file)}


_TEST_MARK = "  [test]"


def _class_row(rec: protocol_match.ClassRec, *details: str) -> str:
    """``  Name  file:line  details``, with ``[test]`` last for a class under a test path."""
    test = _TEST_MARK if is_test_path(rec.file) else ""
    return "  ".join(["", rec.qualname, f"{rec.file}:{rec.line}", *details]) + test


def _member_kind(member: Member) -> str:
    attribute = member.attribute
    if attribute is not None and attribute.classvar:
        return "classvar"
    if attribute is not None and attribute.final:
        return "final"
    return member.kind


def _params_text(params: Sequence[Any]) -> str:
    parts: list[str] = []
    positional_only = [p for p in params if p.kind == "positional_only"]
    # A `__x` name is positional-only without a `/` in the source (PEP 484); only a real `/` is shown.
    slash = bool(positional_only) and not all(p.name.startswith("__") for p in positional_only)
    starred = any(p.kind == "var_positional" for p in params)
    for i, param in enumerate(params):
        if param.kind == "keyword_only" and not starred:
            parts.append("*")
            starred = True
        prefix = {"var_positional": "*", "var_keyword": "**"}.get(param.kind, "")
        annotation = f": {param.annotation}" if param.annotation else ""
        default = " = …" if param.has_default else ""
        parts.append(f"{prefix}{param.name}{annotation}{default}")
        if (
            slash
            and param.kind == "positional_only"
            and (i + 1 == len(params) or params[i + 1].kind != "positional_only")
        ):
            parts.append("/")
    return ", ".join(parts)


def member_signature(name: str, member: Member) -> str:
    """A Protocol member as its declaration reads, rebuilt from its shape (`py_members.Member`)."""
    if (function := member.function) is not None:
        binding = {"classmethod": "@classmethod ", "staticmethod": "@staticmethod "}.get(function.binding, "")
        keyword = "async def" if function.is_async else "def"
        returns = f" -> {function.returns}" if function.returns else ""
        overloads = f"  ({function.overloads} overloads)" if function.overloads else ""
        text = f"{binding}{keyword} {name}({_params_text(function.params)}){returns}{overloads}"
    elif (prop := member.property) is not None:
        returns = f" -> {prop.returns}" if prop.returns else ""
        text = f"@property {name}{returns}{'  (settable)' if prop.settable else ''}"
    elif (attribute := member.attribute) is not None:
        annotation = attribute.annotation
        for flag, wrapper in ((attribute.classvar, "ClassVar"), (attribute.final, "Final")):
            if flag:
                annotation = f"{wrapper}[{annotation}]" if annotation else wrapper
        text = f"{name}: {annotation}" if annotation else name
    else:
        text = f"class {name}"
    return _short_text(text, _SIGNATURE_CHARS)


def _protocol_payload(entry: queries.ProtocolEntry, *, signatures: bool) -> dict[str, Any]:
    members = []
    for found in entry.members:
        row: dict[str, Any] = {"name": found.name, "kind": _member_kind(found.member)}
        if signatures:
            row.update(
                line=found.member.line, file=found.owner.file, signature=member_signature(found.name, found.member)
            )
        members.append(row)
    payload = {**_class_ref(entry.rec), "type_params": list(entry.type_params), "members": members}
    if signatures:
        payload["open"] = entry.open or None
    return payload


def _protocol_title(entry: queries.ProtocolEntry) -> str:
    params = f"[{', '.join(entry.type_params)}]" if entry.type_params else ""
    return f"{entry.rec.qualname}{params}"


def _protocol_listing(result: queries.ProtocolListing, budget: int | None) -> Body:
    found = result.protocols
    rows = []
    for entry in found.items:
        test = "  [test]" if is_test_path(entry.rec.file) else ""
        names = _short_text(", ".join(m.name for m in entry.members) or "(no members)", _SIGNATURE_CHARS)
        rows.append(f"  {_protocol_title(entry)}  {entry.rec.file}:{entry.rec.line}  {names}{test}")
    where = f" in files matching '{printable(result.file_hint)}'" if result.file_hint else ""
    if not found.total:
        text = f"No Protocols{where}."
    else:
        closing = "Pass protocol=<name> for its implementers and near misses."
        head = f"Protocols{where} ({found.total}):"
        shown = fit_rows(rows, budget, len(head) + len(closing) + 2)
        lines = [head, *shown]
        if len(shown) < found.total:
            lines.append(omitted_note(len(shown), found.total, "Protocols", "  ", narrow_with="file_hint"))
        lines.append(closing)
        text = "\n".join(lines)
    payload = {
        "file_hint": result.file_hint,
        "protocols": [_protocol_payload(entry, signatures=False) for entry in found.items],
        "protocol_count": found.total,
        "omitted": found.omitted,
    }
    return Body(text, payload, relevance=result.relevance)


def _check_reason(check: protocol_match.MemberCheck) -> str:
    return printable(check.reason or check.outcome)


def _check_payload(check: protocol_match.MemberCheck) -> dict[str, Any]:
    """A member's line in the class's lineage; null with the file for a member the lineage does not define."""
    defined = bool(check.file)
    return {
        "member": check.member,
        "file": check.file if defined else None,
        "line": check.line if defined else None,
        "reason": _check_reason(check),
    }


def _undecided_reasons(verdict: protocol_match.ProtocolVerdict) -> list[dict[str, Any]]:
    """Why a class is undecided: the class-wide doubt first (a base or decorator that may make ty accept it),
    with the members that fail without it, then each member that could not be decided.
    """
    reasons: list[dict[str, Any]] = []
    if verdict.reason:
        reasons.append({"member": None, "file": None, "line": None, "reason": printable(verdict.reason)})
        reasons.extend(_check_payload(check) for check in verdict.checks if check.outcome in ("mismatch", "missing"))
    reasons.extend(_check_payload(check) for check in verdict.undecided)
    return reasons


def _reason_text(reasons: Sequence[Mapping[str, Any]]) -> str:
    return "; ".join(f"{r['member']}: {r['reason']}" if r["member"] else r["reason"] for r in reasons)


def _implementer_label(verdict: protocol_match.ProtocolVerdict) -> str:
    if verdict.match == "explicit":
        return f"explicit via {verdict.via.qualname}" if verdict.via is not None else "explicit"
    return "structural, low confidence" if verdict.confidence == "low" else "structural"


def _near_miss_label(verdict: protocol_match.ProtocolVerdict) -> str:
    missing = ", ".join(check.member for check in verdict.missing)
    undecided = "; ".join(f"undecided {check.member}: {_check_reason(check)}" for check in verdict.undecided)
    if verdict.match == "mismatch":
        parts = [f"{check.member}: {_check_reason(check)}" for check in verdict.mismatches]
        if missing:
            parts.append(f"missing: {missing}")
        text = f"mismatch: {'; '.join(parts)}"
    else:
        text = f"partial (missing: {missing})"
    return f"{text}; {undecided}" if undecided else text


def _capped(row: str, budget: int | None) -> str:
    if budget is None or len(row) <= _PROTOCOL_ROW_CHARS:
        return row
    mark = _TEST_MARK if row.endswith(_TEST_MARK) else ""
    return f"{row[: _PROTOCOL_ROW_CHARS - 1 - len(mark)]}…{mark}"


_CutList = tuple[str, list[str], queries.Page[Any], str]


def _cut_list_reserve(section: _CutList) -> int:
    """What a list needs at least: its heading, its first row and the note for the rest."""
    head, rows, page, noun = section
    if not page.total:
        return len(head.partition(" (")[0]) + len(": none.") + 1
    first = len(rows[0]) + 1 if rows else 0
    return len(head) + 2 + first + len(omitted_note(0, page.total, noun, "  ")) + 1


def _cut_lists(sections: Sequence[_CutList], budget: int | None, used: int) -> list[str]:
    """Each list under its heading, with the note for the rows it leaves out. Under a budget, a list takes rows
    only while the room left still holds what every later list needs at least, so a list with no room shows only
    its heading and note.
    """
    lines: list[str] = []
    for index, (head, rows, page, noun) in enumerate(sections):
        if not page.total:
            lines.append(f"{head.partition(' (')[0]}: none.")
            used += len(lines[-1]) + 1
            continue
        shown = rows
        if budget is not None:
            note = len(omitted_note(0, page.total, noun, "  ")) + 1
            later = sum(_cut_list_reserve(other) for other in sections[index + 1 :])
            room = budget - _REPLY_RESERVE - used - later - len(head) - 2 - note
            shown = []
            for row in rows:
                room -= len(row) + 1
                if room < 0:
                    break
                shown.append(row)
        section = [f"{head}:", *shown]
        if len(shown) < page.total:
            section.append(omitted_note(len(shown), page.total, noun, "  "))
        lines.extend(section)
        used += sum(len(line) + 1 for line in section)
    return lines


def _empty_lists() -> dict[str, Any]:
    return {
        "implementers": [],
        "implementer_count": 0,
        "extending": [],
        "extending_count": 0,
        "undecided": [],
        "undecided_count": 0,
        "near_misses": [],
        "near_miss_count": 0,
        "omitted": 0,
    }


def _protocol_found(result: queries.ProtocolAnswer, budget: int | None) -> Body:
    entry = result.protocol
    assert entry is not None
    implementers, extending, undecided, near = (
        result.implementers,
        result.extending,
        result.undecided,
        result.near_misses,
    )
    rule = protocol_rule(result.need, len(entry.members))
    header = [f"{_protocol_title(entry)} (Protocol)  {entry.rec.file}:{entry.rec.line}  {entry.rec.id}"]
    signatures = [f"  {member_signature(m.name, m.member)}" for m in entry.members]
    shown_members = signatures if budget is None else signatures[:_PROTOCOL_MEMBER_LINES]
    header.extend(shown_members)
    if len(shown_members) < len(signatures):
        left = len(signatures) - len(shown_members)
        header.append(f"  … {left} more members; pass limit=null or output_format=json to see all")
    if not entry.members:
        header.append("  (no members: every class implements it)")
    if entry.open:
        header.append(f"  Its members may be more than these: {printable(entry.open)}.")

    undecided_reasons = [_undecided_reasons(v) for v in undecided.items]
    explicit = result.explicit
    sections: tuple[_CutList, ...] = (
        (
            f"Implementers ({implementers.total}: {explicit} explicit, {implementers.total - explicit} structural)",
            [_capped(_class_row(v.cls, _implementer_label(v)), budget) for v in implementers.items],
            implementers,
            "implementers",
        ),
        (
            f"Protocols extending it ({extending.total})",
            [_capped(_class_row(v.cls), budget) for v in extending.items],
            extending,
            "Protocols",
        ),
        (
            f"Undecided ({undecided.total})",
            [
                _capped(_class_row(v.cls, _reason_text(reasons)), budget)
                for v, reasons in zip(undecided.items, undecided_reasons, strict=True)
            ],
            undecided,
            "classes",
        ),
        (
            f"Near misses ({near.total})",
            [_capped(_class_row(v.cls, _near_miss_label(v)), budget) for v in near.items],
            near,
            "near misses",
        ),
    )
    used = sum(len(line) + 1 for line in [*header, rule])
    lines = [*header, *_cut_lists(sections, budget, used), rule]

    payload = {
        "status": result.status,
        "query": result.query,
        "file_hint": result.file_hint,
        "protocol": _protocol_payload(entry, signatures=True),
        "candidates": cast("list[object]", []),
        "suggestions": cast("list[object]", []),
        "implementers": [
            {
                **_class_ref(v.cls),
                "match": v.match,
                "via": v.via.id if v.via is not None else None,
                "confidence": v.confidence,
            }
            for v in implementers.items
        ],
        "implementer_count": implementers.total,
        "extending": [_class_ref(v.cls) for v in extending.items],
        "extending_count": extending.total,
        "undecided": [
            {**_class_ref(v.cls), "reasons": reasons}
            for v, reasons in zip(undecided.items, undecided_reasons, strict=True)
        ],
        "undecided_count": undecided.total,
        "near_misses": [
            {
                **_class_ref(v.cls),
                "kind": v.match,
                "missing": [check.member for check in v.missing],
                "mismatches": [_check_payload(check) for check in v.mismatches],
                "undecided": [_check_payload(check) for check in v.undecided],
            }
            for v in near.items
        ],
        "near_miss_count": near.total,
        "omitted": result.omitted,
        "rule": rule,
    }
    return Body("\n".join(lines), payload, relevance=result.relevance)


def _protocol_not_found(result: queries.ProtocolAnswer) -> Body:
    """``ambiguous``, ``not_found`` or ``not_a_protocol``: every list empty."""
    query = printable(result.query)
    where = f" in files matching '{printable(result.file_hint)}'" if result.file_hint else ""
    named: frozenset[str] = frozenset()
    if result.status == "ambiguous":
        lines = [
            f"{len(result.candidates)} Protocols named '{query}'{where}; pass file_hint or the module:qualname id:"
        ]
        lines.extend(_class_row(rec, rec.id) for rec in result.candidates)
    elif result.status == "not_a_protocol":
        assert result.protocol is not None
        rec = result.protocol.rec
        lines = [f"'{query}' is a class, not a Protocol:", _class_row(rec, rec.id)]
        if result.candidates[1:]:
            lines.append("Other classes of that name:")
            lines.extend(_class_row(other, other.id) for other in result.candidates[1:])
    else:
        unread, named = _not_looked_for(result.analysis["analysis_limitations"])
        lines = [f"No Protocol named '{query}'{where}.", *unread]
        if result.suggestions:
            lines.append(f"Did you mean {', '.join(result.suggestions)}?")
        lines.append("With no protocol, the tool lists every Protocol.")
    protocol = None
    if result.protocol is not None:
        protocol = {**_protocol_payload(result.protocol, signatures=True), "open": None}
    payload = {
        "status": result.status,
        "query": result.query,
        "file_hint": result.file_hint,
        "protocol": protocol,
        "candidates": [_class_ref(rec) for rec in result.candidates],
        "suggestions": list(result.suggestions),
        **_empty_lists(),
        "rule": None,
    }
    return Body("\n".join(lines), payload, relevance=result.relevance, named_kinds=named)


# While the reply has a budget, a line of an entry or a row is cut to this many characters.
_REGISTRY_LINE_CHARS = 300

# A part of a row, and whether it may be cut to keep the row within its length.
_Part = tuple[str, bool]


def _fit_parts(indent: str, parts: Sequence[_Part], budget: int | None) -> str:
    """``parts`` joined by two spaces, the empty ones left out. Under a budget, a line past
    `_REGISTRY_LINE_CHARS` cuts its cuttable parts, the last first, so the locations, the key and the reason
    stay whole; only when those alone are too long is the line itself cut.
    """
    shown = [(printable(text), cut) for text, cut in parts if text]
    line = indent + "  ".join(text for text, _ in shown)
    if budget is None or len(line) <= _REGISTRY_LINE_CHARS:
        return line
    over = len(line) - _REGISTRY_LINE_CHARS
    for i in range(len(shown) - 1, -1, -1):
        text, cut = shown[i]
        if over <= 0 or not cut:
            continue
        keep = max(len(text) - over, 1)
        over -= len(text) - keep
        shown[i] = (_short_text(text, keep), cut)
    return _short_text(indent + "  ".join(text for text, _ in shown), _REGISTRY_LINE_CHARS)


def _place(file: str, line: int) -> str:
    """``file:line``, or the file alone for a binding that stands for the whole file (line 0)."""
    return f"{file}:{line}" if line else file


def _registry_target(found: registries.Resolved) -> dict[str, Any] | None:
    rec = found.checked.target
    if rec is None:
        return None
    return {"name": rec.name, "id": rec.id, "file": rec.file, "line": rec.line}


def _registry_payload(found: registries.Resolved) -> dict[str, Any]:
    registry = found.checked.registry
    return {
        "name": registry.name,
        "kind": registry.kind,
        "target": _registry_target(found),
        "key": registry.key,
        "entry_count": len(found.entries),
        "test_entry_count": sum(1 for e in found.entries if e.is_test),
        "unresolved_count": len(found.unresolved),
        "error": found.checked.error,
        "note": found.checked.note,
    }


def _registry_row(found: registries.Resolved) -> str:
    """``plugin (constructor PluginSpec, key name): 42 entries, 5 in tests, 3 unresolved``."""
    registry = found.checked.registry
    head = f"{registry.name} ({registry.kind} {printable(registry.target)}, key {registry.key})"
    if found.checked.error is not None:
        return f"{head}: not searched: {printable(found.checked.error)}"
    count = len(found.entries)
    tests = sum(1 for e in found.entries if e.is_test)
    counts = f"{count} {'entry' if count == 1 else 'entries'}, {tests} in tests, {len(found.unresolved)} unresolved"
    note = f"; {printable(found.checked.note)}" if found.checked.note else ""
    return f"{head}: {counts}{note}"


def _entry_payload(m: queries.RegistryMatch) -> dict[str, Any]:
    e = m.entry
    return {
        "registry": e.registry,
        "key": e.key,
        "pattern": e.pattern.text if e.pattern is not None else None,
        "match": m.match,
        "is_test": e.is_test,
        "provider": {
            "kind": e.provider.kind,
            "name": e.provider.name,
            "bound": e.provider.bound,
            "file": e.provider.file,
            "line": e.provider.line,
        },
        "via": [{"name": v.name, "file": v.file, "line": v.line} for v in e.via],
        "value": {"file": e.value.file, "line": e.value.line, "text": e.value.text},
        "constant": (
            {"name": e.constant.name, "file": e.constant.file, "line": e.constant.line} if e.constant else None
        ),
        "wiring": [{"file": w.file, "line": w.line, "text": w.text} for w in e.wiring],
        "wiring_count": e.wiring_count,
    }


def _unresolved_payload(u: registries.Unresolved) -> dict[str, Any]:
    return {
        "registry": u.registry,
        "file": u.file,
        "line": u.line,
        "text": u.text,
        "reason": u.reason,
        "key": u.key,
        "is_test": u.is_test,
    }


def _entry_block(e: registries.Entry, *, named: bool, budget: int | None) -> str:
    """An entry as up to three lines.

    The key with the provider's place and the provider, where the value is written with the constant it comes from,
    and the wiring::

        exporter "csv"  pkg/export/csv.py:14  CsvExporter
          pkg/export/csv.py:15  (constant CSV  pkg/export/names.py:3)  format = CSV
          wired at pkg/export/__init__.py:22, pkg/app.py:40
    """
    label = f'"{e.key}"' if e.key is not None else f'pattern "{cast("Pattern", e.pattern).text}"'
    provider = e.provider.name if e.provider.kind == "class" else f"{e.provider.name}(…)"
    if e.provider.bound:
        provider = f"{e.provider.bound} = {provider}"
    via = ", ".join(f"{v.name}() {v.file}:{v.line}" for v in e.via)
    head: list[_Part] = [
        (f"{e.registry} {label}" if named else label, False),
        (f"{e.provider.file}:{e.provider.line}", False),
        ("[test]" if e.is_test else "", False),
        (provider, True),
        (f"via {via}" if via else "", False),
    ]
    lines = [_fit_parts("  ", head, budget)]
    at_provider = (e.value.file, e.value.line) == (e.provider.file, e.provider.line)
    if e.constant is not None or not at_provider:
        c = e.constant
        value: list[_Part] = [
            (f"{e.value.file}:{e.value.line}", False),
            (f"(constant {c.name}  {c.file}:{c.line})" if c is not None else "", False),
            (e.value.text, True),
        ]
        lines.append(_fit_parts("    ", value, budget))
    if e.wiring_count:
        more = e.wiring_count - len(e.wiring)
        tail = f", and {more} more" if more > 0 else ""
        wired = f"wired at {', '.join(f'{w.file}:{w.line}' for w in e.wiring)}{tail}"
        lines.append(_fit_parts("    ", [(wired, False)], budget))
    return "\n".join(lines)


def _unresolved_row(u: registries.Unresolved, *, named: bool, budget: int | None) -> str:
    """``  plugin  pkg/a.py:12  key "k"  [test]  <reason>  <source text>``; the source text is cut first."""
    parts: list[_Part] = [
        (u.registry if named else "", False),
        (_place(u.file, u.line), False),
        (f'key "{u.key}"' if u.key is not None else "", False),
        ("[test]" if u.is_test else "", False),
        (u.reason, False),
        (u.text, True),
    ]
    return _fit_parts("  ", parts, budget)


def _suggestion_text(s: queries.KeySuggestion) -> str:
    return f"{printable(s.key)} (undecided)" if s.undecided else printable(s.key)


def registry_lookup(result: queries.RegistryAnswer, *, budget: int | None = None) -> Body:
    entries, unresolved = result.entries, result.unresolved
    named = len(result.registries) > 1
    not_searched = result.not_searched
    lines: list[str] = []
    if result.status == "summary":
        rows = [_fit_parts("  ", [(_registry_row(found), True)], budget) for found in result.registries]
        closing = "Pass registry=<name> for its entries, or key=<key> for the entries holding it."
        lines = [f"Registries ({len(rows)}):", *fit_rows(rows, budget, len(closing) + 20)]
        if len(lines) - 1 < len(rows):
            lines.append(omitted_note(len(lines) - 1, len(rows), "registries", "  "))
        lines.append(closing)
    else:
        if result.status == "listing":
            lines.append(_fit_parts("", [(_registry_row(result.registries[0]), True)], budget))
        elif not_searched:
            names = ", ".join(f"{f.checked.registry.name} ({f.checked.error})" for f in not_searched)
            lines.append(_fit_parts("", [(f"Not searched: {names}", True)], budget))
        query = printable(result.query or "")
        where = f" in {result.registry}" if result.registry else ""
        if result.status == "not_found":
            lines.append(f'No entry holds the key "{query}"{where}.')
            lines.extend(_not_looked_for(result.problems)[0])
            if result.suggestions:
                close = ", ".join(_suggestion_text(s) for s in result.suggestions)
                lines.append(_fit_parts("", [(f"Did you mean {close}?", True)], budget))
        elif result.status == "pattern_only":
            lines.append(f'No entry holds the key "{query}"{where} exactly; these patterns can spell it.')
        sections: list[_CutList] = []
        if result.status != "not_found":
            blocks = [_entry_block(m.entry, named=named, budget=budget) for m in entries.items]
            sections.append((f"Entries ({entries.total})", blocks, entries, "entries"))
        if result.status == "listing" or unresolved.total:
            head = f"Unresolved ({unresolved.total})"
            if result.query is not None:
                head = f'{head}, "{query}" may be among them'
            rows = [_unresolved_row(u, named=named, budget=budget) for u in unresolved.items]
            sections.append((head, rows, unresolved, "unresolved bindings"))
        used = sum(len(line) + 1 for line in lines)
        lines.extend(_cut_lists(sections, budget, used))
    payload = {
        "status": result.status,
        "query": result.query,
        "registry": result.registry,
        "registries": [_registry_payload(found) for found in result.registries],
        "not_searched": [{"name": f.checked.registry.name, "error": f.checked.error} for f in not_searched],
        "entries": [_entry_payload(m) for m in entries.items],
        "entry_count": None if result.status == "summary" else entries.total,
        "unresolved": [_unresolved_payload(u) for u in unresolved.items],
        "unresolved_count": None if result.status == "summary" else unresolved.total,
        "suggestions": [{"key": s.key, "undecided": s.undecided} for s in result.suggestions],
        "omitted": result.omitted,
    }
    return Body("\n".join(lines), payload, relevance=result.relevance, says_what_it_lacks=bool(not_searched))
