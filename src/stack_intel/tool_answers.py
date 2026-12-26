"""The answer of each analysis tool: validate the arguments, refuse, analyze,
query, present and wrap in the envelope.

The MCP server (`server`) registers these functions as its tools, and the
commands of the same names (`tool_commands`) call them, so both transports give
the same reply. A function's signature is its tool's schema and its docstring
the tool's description. They answer from the module-level ``runtime``, which
``server.configure`` or the command sets.

This module imports neither ``mcp`` nor ``pydantic``, so a command does not pay
for the SDK: the argument constraints are ``annotated_types`` markers, which the
SDK reads as it reads pydantic's ``Field``.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import posixpath
import typing
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import annotated_types

from stack_intel import (
    analysis_runtime,
    doc_presenters,
    doc_queries,
    doc_rules,
    limitation_sites,
    nav,
    nav_python,
    nav_ts,
    presenters,
    problems,
    queries,
    ts_bridge,
)
from stack_intel.analysis_runtime import (
    AnalysisFailed,
    AnalysisRuntime,
    FrontendFailed,
    FrontendProblem,
    InvalidRoot,
    NotAnalysed,
)
from stack_intel.config import NotConfigured
from stack_intel.ts_bridge import ToolchainUnavailable

_log = logging.getLogger("stack_intel.tool_answers")

MatchMode = Literal["exact", "suffix", "contains", "auto"]
Side = Literal["backend", "frontend", "both"]
MentionKind = Literal["link", "path", "file_claim", "command", "route", "symbol"]
OutputFormat = Literal["text", "json"]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "WS"]
SymbolKindArg = Literal[
    "function",
    "class",
    "component",
    "method",
    "const",
    "variable",
    "type_alias",
    "interface",
    "enum",
    "namespace",
    "none",
]
NavView = Literal["references", "callers"]
Limit = Annotated[int | None, annotated_types.Ge(0)]
Name = Annotated[str, annotated_types.MinLen(1)]

# Default row cap for list-heavy tools: an unbounded `get_db` reverse lookup or a
# `<div>` usage scan runs to hundreds of KB, which buries the answer.
DEFAULT_LIMIT = 50


class DefaultLimit(int):
    """A tool's default `limit`. It is the number a caller may also pass, but only this
    object, which a caller who gave no `limit` is handed, gets the text budget.
    """


DEFAULT_LIMITS: Mapping[str, DefaultLimit] = {
    "route_match": DefaultLimit(DEFAULT_LIMIT),
    "route_unmatched": DefaultLimit(DEFAULT_LIMIT),
    "di_deps": DefaultLimit(DEFAULT_LIMIT),
    "di_reverse": DefaultLimit(DEFAULT_LIMIT),
    "jsx_usage": DefaultLimit(DEFAULT_LIMIT),
    "symbol_resolve": DefaultLimit(20),
    "symbol_refs": DefaultLimit(nav.DEFAULT_FILES),
    "protocol_implementers": DefaultLimit(20),
    "registry_lookup": DefaultLimit(DEFAULT_LIMIT),
    "doc_refs": DefaultLimit(DEFAULT_LIMIT),
}
# Characters a reply's text may take. It applies while `limit` is the tool's default; an explicit
# `limit` gets exactly that many rows, and null gets every row.
TEXT_BUDGETS: Mapping[str, int] = {
    "route_match": 3_000,
    "route_unmatched": 4_000,
    "di_deps": 4_000,
    "di_reverse": 6_000,
    "jsx_usage": 3_000,
    "symbol_resolve": 2_000,
    "protocol_implementers": 3_000,
    "registry_lookup": 4_000,
    "doc_refs": 5_000,
    "status": 3_000,
}


def _budget(tool: str, limit: int | None) -> int | None:
    return TEXT_BUDGETS[tool] if isinstance(limit, DefaultLimit) else None


# Set by `server.configure`, or by a tool command, before the first answer.
runtime: AnalysisRuntime | None = None


def current_runtime() -> AnalysisRuntime:
    if runtime is None:
        raise RuntimeError("no repository is configured; run `stack-intel mcp` or a tool command")
    return runtime


# The conditions read for the DI and routes results last answered from, by the identity of the
# result, which the entry keeps alive so no other result reuses it. A new analysis pushes out
# the oldest entry.
_conditions_of: dict[int, tuple[Mapping[str, Any], limitation_sites.Conditions]] = {}
_CONDITIONS_KEPT = 2


def _conditions(data: Mapping[str, Any]) -> limitation_sites.Conditions:
    """The branches ``data``'s conditional routes and mount limitations sit under, read from the source once per
    analysis.
    """
    found = _conditions_of.get(id(data))
    if found is None:
        found = (data, limitation_sites.read_conditions(current_runtime().repo_root, queries.condition_places(data)))
        _conditions_of[id(data)] = found
        while len(_conditions_of) > _CONDITIONS_KEPT:
            del _conditions_of[next(iter(_conditions_of))]
    return found[1]


class ErrorText(str):
    """A rendered error body. Direct callers get the text; the MCP client gets
    it with ``isError=True`` (see `server._tool`).
    """

    __slots__ = ()


def respond(
    body: presenters.Body, output_format: str, analysis: Mapping[str, Any] | None = None, *, banners: bool = True
) -> str:
    rt = current_runtime()
    code = rt.code_state()
    text = presenters.envelope(
        body,
        output_format,
        stale=code.stale is True,
        unconfirmed=rt.code_unconfirmed(code),
        analysis=analysis,
        banners=banners,
    )
    return ErrorText(text) if body.is_error else text


def _frontend_unavailable(problem: FrontendProblem, output_format: str) -> str:
    return respond(presenters.frontend_unavailable(**problem.fields()), output_format)


def answer(tool: str, output_format: str, body: Callable[[], str]) -> str:
    """Run a tool body, mapping every failure to an error body in the envelope."""
    if output_format not in presenters.OUTPUT_FORMATS:
        error = presenters.invalid_argument(
            "output_format", output_format, presenters.OUTPUT_FORMATS, "unknown output format"
        )
        return respond(error, "text")
    try:
        return body()
    except NotConfigured as exc:
        return respond(presenters.not_configured(tool, exc), output_format)
    except NotAnalysed as exc:
        return respond(presenters.error_body("not_analysed", str(exc)), output_format)
    except AnalysisFailed as exc:
        error = presenters.error_body(
            "analysis_failed", exc.message, analyzer=exc.analyzer, step=exc.step, missing=exc.missing
        )
        return respond(error, output_format)
    except ToolchainUnavailable as exc:
        return _frontend_unavailable(FrontendProblem.from_toolchain(exc.problem), output_format)
    except FrontendFailed as exc:
        return _frontend_unavailable(exc.problem, output_format)
    except InvalidRoot as exc:
        return respond(presenters.error_body("invalid_root", str(exc), root=exc.root), output_format)
    except Exception as exc:  # noqa: BLE001 -- a tool answers with an error, never raises
        # The traceback goes to the server log (stderr on stdio).
        _log.exception("%s failed unexpectedly", tool)
        message = f"{tool} failed unexpectedly at {problems.crash_site(exc)}: {type(exc).__name__}: {exc}"
        return respond(presenters.error_body("internal_error", message, tool=tool), output_format)


def _check_name(argument: str, value: str | None, *, required: bool = False) -> presenters.Body | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        return presenters.invalid_argument(argument, value, (), "must be a non-empty, non-whitespace string")
    return None


def _check_choice(
    argument: str, value: object, allowed: tuple[str, ...], *, optional: bool = False
) -> presenters.Body | None:
    if (optional and value is None) or value in allowed:
        return None
    return presenters.invalid_argument(argument, value, allowed, "not an accepted value")


def _check_limit(limit: object) -> presenters.Body | None:
    if limit is None or (isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0):
        return None
    return presenters.invalid_argument("limit", limit, (), "must be an integer >= 0, or null for every row")


def _first_error(*checks: presenters.Body | None) -> presenters.Body | None:
    return next((c for c in checks if c is not None), None)


def backend_refusal() -> presenters.Body | None:
    """Refuse backend analysis on an interpreter older than the backend needs:
    its PEP 758 `except A, B:` clauses would not parse, so results would silently
    miss those files.
    """
    rt = current_runtime()
    if rt.runtime_compatible():
        return None
    return presenters.runtime_refusal(*rt.runtime_versions())


def _check_dep_function(value: str) -> presenters.Body | None:
    if queries.is_dep_id(value) or queries.bare_dep_name(value) is not None:
        return None
    return presenters.invalid_argument(
        "dep_function", value, (), "a factory call must be name(arguments), with nothing after the closing parenthesis"
    )


def _repo_path(argument: str, value: str) -> tuple[str | None, presenters.Body | None]:
    """``value`` as a repository-relative POSIX path; an absolute path inside
    the repository is converted. The path need not exist (a lookup after a
    deletion still finds the docs naming it), so nothing is resolved on disk.
    """

    def invalid(reason: str) -> tuple[None, presenters.Body]:
        return None, presenters.invalid_argument(argument, value, (), reason)

    if "\0" in value:
        return invalid("must not contain a NUL byte")
    text = value.strip()
    if Path(text).is_absolute():
        repo_root = current_runtime().repo_root
        normalized = os.path.normpath(text)
        for root in dict.fromkeys((str(repo_root), str(repo_root.resolve()))):
            if normalized == root or normalized.startswith(root.rstrip(os.sep) + os.sep):
                text = Path(os.path.relpath(normalized, root)).as_posix()
                break
        else:
            return invalid("is outside the repository; give a repository-relative path")
    rel = doc_rules.normalize_repo_path(text)
    if rel is None:
        if posixpath.normpath(text) == ".":
            return invalid("names the repository root; give a file or directory inside it")
        return invalid("escapes the repository; give a repository-relative path")
    return rel, None


_MATCH_MODES = typing.get_args(MatchMode)
_SIDES = typing.get_args(Side)
_METHODS = typing.get_args(HttpMethod)
_SYMBOL_KINDS = typing.get_args(SymbolKindArg)
_NAV_VIEWS = typing.get_args(NavView)


def di_deps(
    handler: str | None = None,
    path: str | None = None,
    method: HttpMethod | None = None,
    match: MatchMode = "exact",
    limit: Limit = DEFAULT_LIMITS["di_deps"],
    output_format: OutputFormat = "text",
) -> str:
    """Which guards and dependencies does a FastAPI route have? The dependency
    chain of a route: app, router and include guards, route-decorator guards,
    handler parameters, and the transitive closure. With no handler or path,
    lists every dependency target. Lines are `def` lines.

    Args:
        handler: Handler short name ("create_item") or its module:qualname id.
        path: Route path ("/items"); parameter names are ignored.
        method: HTTP method (upper case); needs handler or path.
        match: "exact" (default), "suffix", "contains", or "auto".
        limit: Max rows; default 50, null for every row.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("handler", handler),
            _check_name("path", path),
            _check_choice("match", match, _MATCH_MODES),
            _check_choice("method", method, _METHODS, optional=True),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        if method is not None and handler is None and path is None:
            return respond(
                presenters.invalid_argument("method", method, (), "method needs handler or path"), output_format
            )
        current_runtime().config().require_backend()
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        data = current_runtime().get_di()
        result = queries.di_deps(
            data, handler=handler, path=path, method=method, match=match, limit=limit, conditions=_conditions(data)
        )
        return respond(presenters.di_deps(result, budget=_budget("di_deps", limit)), output_format, data)

    return answer("di_deps", output_format, body)


def di_reverse(
    dep_function: Name,
    limit: Limit = DEFAULT_LIMITS["di_reverse"],
    detail: bool = False,  # noqa: FBT001, FBT002 -- a tool's parameters are public
    output_format: OutputFormat = "text",
) -> str:
    """Which routes does a FastAPI dependency guard? The blast radius: every
    route using it, labelled direct, route decorator, router, app or
    transitive. Compact rows by default, grouped by router, each with the
    dependency path it goes through; `detail` adds each handler's `def` line.

    Matches an exact module:qualname id, then an exact short name, then an exact
    alias. A name defined in several modules returns one group per definition.

    Args:
        dep_function: Id ("pkg.deps:get_db", "pkg.svc:Svc().get" for a bound
            method), name or alias ("get_db"); a factory call such as
            "require_permission(X)" matches on the text before "(".
        limit: Max rows across all groups; default 50, null for every row.
        detail: One full line per route (handler, file:line and how it reaches
            the dependency) instead of compact rows.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("dep_function", dep_function, required=True),
            _check_dep_function(dep_function),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        current_runtime().config().require_backend()
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        data = current_runtime().get_di()
        result = queries.di_reverse(data, dep_function, limit=limit, conditions=_conditions(data))
        return respond(
            presenters.di_reverse(result, detail=detail, budget=_budget("di_reverse", limit)), output_format, data
        )

    return answer("di_reverse", output_format, body)


def route_match(
    path: str | None = None,
    handler: str | None = None,
    frontend_func: str | None = None,
    match: MatchMode = "exact",
    limit: Limit = DEFAULT_LIMITS["route_match"],
    consumers: bool = False,  # noqa: FBT001, FBT002 -- a tool's parameters are public
    output_format: OutputFormat = "text",
) -> str:
    """Which backend handler does a frontend API call hit, and which frontend
    calls reach a handler? Matches a frontend API call to its backend handler,
    or the reverse.

    With no arguments, returns a coverage summary. A handler, function or path
    that exists but is unmatched falls back to the orphan lists. Backend lines
    are handler `def` lines; frontend rows show `def D · call C`. Without Node.js
    or Bun, or without TypeScript, returns the backend routes that fit, marked
    incomplete, and makes no claim about their frontend consumers.

    Args:
        path: Route path; parameter names are ignored ("/items/{id}").
        handler: Backend handler short name ("create_item").
        frontend_func: Frontend function name ("createItem").
        match: "exact" (default), "suffix", "contains", or "auto".
        limit: Max rows; default 50, null for every row.
        consumers: Also who uses each matched call's function (slower).
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("path", path),
            _check_name("handler", handler),
            _check_name("frontend_func", frontend_func),
            _check_choice("match", match, _MATCH_MODES),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        current_runtime().config().require(*analysis_runtime.ANALYZER_TABLES["route_map"])
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        data = current_runtime().get_routes()
        result = queries.route_match(
            data,
            path=path,
            handler=handler,
            frontend_func=frontend_func,
            match=match,
            limit=limit,
            conditions=_conditions(data),
        )
        budget = _budget("route_match", limit)
        found = _consumers(result, data, budget) if consumers else None
        body = presenters.route_match(result, budget=budget, consumers=found)
        return respond(body, output_format, data)

    return answer("route_match", output_format, body)


def _consumers(result: queries.RouteMatchResult, data: Mapping[str, Any], budget: int | None) -> queries.Consumers:
    """Who uses the functions around the pairs that fit the reply: one `nav` request for all."""
    if (diag := queries.frontend_unavailable_diagnostic(data)) is not None:
        why = queries.frontend_problem_text(diag)
        if diag.get("problem") == ts_bridge.NO_CLIENTS:
            return queries.Consumers(not_checked=f"consumers need the frontend calls ({why})")
        return queries.Consumers(not_checked=f"consumers need the TypeScript helper ({why})")
    plan = queries.consumers_plan(result, data, _conditions(data))
    wanted, fits = presenters.followed_functions(result, plan, budget)
    plan = dataclasses.replace(plan, fits=fits)
    if not wanted:
        return plan
    answers = current_runtime().consumers([nav_ts.Definition(w.function, w.file, w.line) for w in wanted])
    if isinstance(answers, FrontendProblem):
        why = f"{answers.message}. Fix: {answers.fix}"
        return dataclasses.replace(plan, not_checked=f"consumers need the TypeScript helper ({why})")
    return dataclasses.replace(plan, answers=dict(zip(wanted, answers, strict=True)))


def _model(get: Callable[[], Mapping[str, Any]]) -> queries.Model:
    """The model ``get`` reads, the text of why it could not be read, or None when the config has no such
    analysis (a captured app has no DI model).
    """
    try:
        return get()
    except NotConfigured, NotAnalysed:
        return None
    except AnalysisFailed as exc:
        return exc.message
    except (ToolchainUnavailable, FrontendFailed) as exc:
        problem = FrontendProblem.from_toolchain(exc.problem) if isinstance(exc, ToolchainUnavailable) else exc.problem
        return f"{problem.message}. Fix: {problem.fix}"


def _framework(answer: nav.NavAnswer) -> queries.Framework | None:
    """The framework lines of a proven answer, from the DI and routes models the runtime caches."""
    target = answer.target
    if answer.status != "proven" or target is None:
        return None
    rt = current_runtime()
    routes: queries.Model = None
    enclosing: Mapping[tuple[str, int, int], nav.Enclosing] = {}
    if queries.is_python(target):
        di = _model(rt.get_di)
        if isinstance(di, Mapping):
            if queries.handled_routes(di, target):
                routes = _model(rt.get_routes)
            if queries.dependency_ids(di, target):
                enclosing = nav_python.enclosing_definitions(rt.repo_root, answer.sites)
    else:
        di = None
        routes = _model(rt.get_routes)
    conditions = {
        key: value for model in (di, routes) if isinstance(model, Mapping) for key, value in _conditions(model).items()
    }
    return queries.framework(answer, di=di, routes=routes, enclosing=enclosing, conditions=conditions)


def route_unmatched(
    side: Side = "both",
    limit: Limit = DEFAULT_LIMITS["route_unmatched"],
    output_format: OutputFormat = "text",
) -> str:
    """Which backend routes have no frontend consumer, and which frontend calls
    point at no backend route? Lists the orphans of either side; treat them as
    candidates, since a string or a non-call reference can still use a route.
    Needs Node.js or Bun, and TypeScript, for every side, because without the
    frontend every route would look unused.

    Args:
        side: "backend", "frontend", or "both" (default).
        limit: Max rows per side; default 50, null for every row.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(_check_choice("side", side, _SIDES), _check_limit(limit)):
            return respond(invalid, output_format)
        current_runtime().config().require(*analysis_runtime.ANALYZER_TABLES["route_map"])
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        rt = current_runtime()
        data = rt.get_routes()
        if (frontend_problem := rt.routes_frontend_problem()) is not None:
            return _frontend_unavailable(frontend_problem, output_format)
        result = queries.route_unmatched(data, side=side, limit=limit, conditions=_conditions(data))
        return respond(
            presenters.route_unmatched(result, budget=_budget("route_unmatched", limit)), output_format, data
        )

    return answer("route_unmatched", output_format, body)


def jsx_usage(
    component_name: Name,
    root: str | None = None,
    limit: Limit = DEFAULT_LIMITS["jsx_usage"],
    include_self_close: bool = True,  # noqa: FBT001, FBT002 -- a tool's parameters are public
    include_tests: bool = False,  # noqa: FBT001, FBT002 -- a tool's parameters are public
    output_format: OutputFormat = "text",
) -> str:
    """Where is a React component rendered? Every JSX render site of a component
    (`<Comp/>`, `<Comp>…</Comp>`) with file:line:column, tag kind and parent
    function, from the TypeScript parser.
    Scans .tsx, .jsx, .js, .mjs and .cjs files git sees. Needs Node.js or Bun,
    and TypeScript.

    Args:
        component_name: Exact tag name ("DataTable", "Ctx.Provider").
        root: Directory to scan, relative to the repo root. Default: the
            configured frontend root.
        limit: Max rows; default 50, null for every row.
        include_self_close: Include `<Foo />` usages. Default true.
        include_tests: Include test, spec and mock files. Default false.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("component_name", component_name, required=True),
            _check_name("root", root),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        rt = current_runtime()
        frontend = rt.config("jsx_usage").require_frontend()
        scan_root = root if root is not None else frontend.root
        root_dir = rt.resolve_root(scan_root)
        found = rt.get_jsx_usage(
            component_name, root_dir, include_self_close=include_self_close, include_tests=include_tests
        )
        result = queries.jsx_usages(
            component_name,
            found.usages,
            limit=limit,
            root=scan_root,
            include_self_close=include_self_close,
            include_tests=include_tests,
            found_problems=found.problems,
        )
        return respond(presenters.jsx_usage(result, budget=_budget("jsx_usage", limit)), output_format, result.analysis)

    return answer("jsx_usage", output_format, body)


def symbol_resolve(
    name: Name,
    kind: SymbolKindArg | None = None,
    file_hint: str | None = None,
    side: Side = "both",
    limit: Limit = DEFAULT_LIMITS["symbol_resolve"],
    output_format: OutputFormat = "text",
) -> str:
    """Where is a Python or TypeScript name defined, and which definition does
    a same-name symbol mean? Ranked candidates across the repository's Python
    and frontend TypeScript/JavaScript (.ts, .tsx, .mts, .cts, .js, .jsx, .mjs,
    .cjs) with file, line range, kind, scope, signature and score. A Python
    method also names the Protocol methods that calls typed as a Protocol
    resolve to (LSP files those calls there, not under the class). Repository
    files only; references and callers are `symbol_refs`.

    Args:
        name: Exact symbol name ("DataTable", "list_items").
        kind: Optional filter: function, class, component, method, const,
            variable, type_alias, interface, enum, namespace, or none (any).
        file_hint: Substring or glob of the path; matches score 1.0.
        side: "backend" (Python anywhere in the repository, with or without
            [backend]), "frontend" (TypeScript under [frontend] root), or
            "both" (default).
        limit: Max rows; default 20, null for every row.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("name", name, required=True),
            _check_name("file_hint", file_hint),
            _check_choice("kind", kind, _SYMBOL_KINDS, optional=True),
            _check_choice("side", side, _SIDES),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        if current_runtime().symbol_side(side) != "frontend" and (refusal := backend_refusal()):
            return respond(refusal, output_format)
        kind_filter = None if kind in (None, "none") else kind
        found = current_runtime().resolve_symbol(name, side=side, kind=kind_filter, file_hint=file_hint)
        result = queries.symbol_resolution(name, found, side=side, kind=kind_filter, file_hint=file_hint, limit=limit)
        return respond(
            presenters.symbol_resolution(result, budget=_budget("symbol_resolve", limit)),
            output_format,
            result.analysis,
        )

    return answer("symbol_resolve", output_format, body)


def symbol_refs(
    name: Name,
    view: NavView = "references",
    at: str | None = None,
    file_hint: str | None = None,
    side: Side = "both",
    limit: Limit = DEFAULT_LIMITS["symbol_refs"],
    output_format: OutputFormat = "text",
) -> str:
    """Where is this Python or TypeScript name used, who calls it, and what
    would renaming it touch? Whole project with tests, read from disk. Lists
    the sites the engine proves, then every other place that spells the name
    as not proven or not checked. Rename impact: limit=null.

    Args:
        name: "current_user", "Store.call".
        view: "references" (default) or "callers".
        at: "path:line" of the definition or of a use.
        file_hint: Part of the defining file's path.
        side: "backend", "frontend" or "both" (default).
        limit: Files or callers listed; default 12, null for all.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("name", name, required=True),
            _check_choice("view", view, _NAV_VIEWS),
            _check_name("at", at),
            _check_name("file_hint", file_hint),
            _check_choice("side", side, _SIDES),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        if at is not None and nav.parse_at(at) is None:
            return respond(presenters.invalid_argument("at", at, (), 'must be "path:line"'), output_format)
        if current_runtime().symbol_side(side) != "frontend" and (refusal := backend_refusal()):
            return respond(refusal, output_format)
        found = current_runtime().symbol_refs(name, view=view, at=at, file_hint=file_hint, side=side)
        result = queries.symbol_refs(found, limit=limit, framework=_framework(found))
        budget = nav.TEXT_BUDGET[view] if isinstance(limit, DefaultLimit) else None
        return respond(presenters.navigation(result, budget=budget), output_format, result.analysis)

    return answer("symbol_refs", output_format, body)


def protocol_implementers(
    protocol: str | None = None,
    file_hint: str | None = None,
    limit: Limit = DEFAULT_LIMITS["protocol_implementers"],
    output_format: OutputFormat = "text",
) -> str:
    """Which classes implement a Python Protocol, and which nearly do?
    Explicit and structural implementers (structural with a confidence),
    Protocols extending it, undecided classes with their reasons, and near
    misses with the members that fail, as ty decides assignability. With no
    protocol, lists every Protocol and its members. Python anywhere in the
    repository, with or without [backend].

    Args:
        protocol: Name ("Runner"), qualname ("Outer.Runner") or
            module:qualname id ("pkg.run:Runner").
        file_hint: Substring or glob of the path; picks among same-named
            Protocols, or filters the listing.
        limit: Max rows per list; default 20, null for every row.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(
            _check_name("protocol", protocol),
            _check_name("file_hint", file_hint),
            _check_limit(limit),
        ):
            return respond(invalid, output_format)
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        found = current_runtime().protocol_implementers(protocol, file_hint=file_hint)
        result = queries.protocol_implementers(protocol, found, file_hint=file_hint, limit=limit)
        return respond(
            presenters.protocol_implementers(result, budget=_budget("protocol_implementers", limit)),
            output_format,
            result.analysis,
        )

    return answer("protocol_implementers", output_format, body)


def registry_lookup(
    key: str | None = None,
    registry: str | None = None,
    limit: Limit = DEFAULT_LIMITS["registry_lookup"],
    output_format: OutputFormat = "text",
) -> str:
    """Which class or call provides a registry key? For each [[registries]]
    entry of the config: the provider, where the key's value is written and
    the constant it comes from, and where the provider is wired in. Bindings
    whose key is not proven are listed with their reasons, never dropped. With
    no key, each registry's entry and unresolved counts; with a registry and no
    key, its entries.

    Args:
        key: The key, exact ("search"); an entry whose key is an f-string with
            unknown parts holds every key those parts can spell.
        registry: The name of one [[registries]] entry; default all.
        limit: Max rows per list; default 50, null for every row.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if invalid := _first_error(_check_name("key", key), _check_name("registry", registry), _check_limit(limit)):
            return respond(invalid, output_format)
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        rt = current_runtime()
        names = tuple(entry.name for entry in rt.config("registry_lookup").registries)
        if names and (invalid := _check_choice("registry", registry, names, optional=True)):
            return respond(invalid, output_format)
        result = queries.registry_lookup(key, registry, rt.registry_lookup(), limit=limit)
        if result.status == "not_found" and key is not None:
            result.problems.extend(queries.problem_dicts(rt.unread_python(key)))
        return respond(
            presenters.registry_lookup(result, budget=_budget("registry_lookup", limit)),
            output_format,
            result.analysis,
        )

    return answer("registry_lookup", output_format, body)


def doc_refs(
    file: str | None = None,
    route: str | None = None,
    symbol: str | None = None,
    doc: str | None = None,
    kind: MentionKind | None = None,
    limit: Limit = DEFAULT_LIMITS["doc_refs"],
    output_format: OutputFormat = "text",
) -> str:
    """Which docs mention a file, route or symbol, and does each mention still
    match the code? Lists the docs with the line and the status; or, for a doc,
    its links, code references and the docs linking to it. Give exactly one
    argument.

    Args:
        file: Repository path of a file or directory; need not exist, so the
            docs naming a deleted file are found. Also finds docs naming a
            route it handles or a symbol it defines; text counts the symbol
            mentions by doc.
        route: "METHOD /path" or "/path" ("POST /items/{id}/checkout");
            parameter names are ignored, a mention without a method matches
            any method, and a configured route prefix may be added or omitted.
        symbol: Name or dotted name ("CheckoutBlockedDetail", "Item.status").
            A name also matches the first or last part of a dotted mention,
            and the reply says `ambiguous` when its definitions span more than
            one owner or file; a dotted name matches only that owner's attribute.
            A subagent, skill or command name ("code-review", "/deploy") finds
            the file that defines it.
        doc: A Markdown doc ("docs/items.md").
        kind: With ``file``, list only mentions of this kind.
        limit: Max rows per list; default 50, null for every row.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        given = {"file": file, "route": route, "symbol": symbol, "doc": doc}
        if invalid := _first_error(*(_check_name(name, value) for name, value in given.items())):
            return respond(invalid, output_format)
        named = [name for name, value in given.items() if value is not None]
        if len(named) != 1:
            argument = named[1] if named else "file"
            reason = "give exactly one of file, route, symbol or doc"
            return respond(presenters.invalid_argument(argument, given[argument], (), reason), output_format)
        if kind is not None and file is None:
            reason = "narrows a file query only"
            return respond(presenters.invalid_argument("kind", kind, (), reason), output_format)
        if route is not None and doc_queries.parse_doc_route(route) is None:
            methods = ", ".join((*_METHODS, "WebSocket"))
            reason = f"must be 'METHOD /path' or '/path', with METHOD one of {methods}"
            return respond(presenters.invalid_argument("route", route, (), reason), output_format)
        if symbol is not None and not doc_queries.is_doc_symbol(symbol):
            reason = "must be a name, a dotted name or an agent name, such as 'Item', 'Item.status' or 'code-review'"
            return respond(presenters.invalid_argument("symbol", symbol, (), reason), output_format)
        paths: dict[str, str | None] = {"file": None, "doc": None}
        for name in ("file", "doc"):
            if (value := given[name]) is not None:
                rel, invalid = _repo_path(name, value)
                if invalid is not None:
                    return respond(invalid, output_format)
                paths[name] = rel
        if paths["doc"] is not None and not paths["doc"].lower().endswith(".md"):
            reason = "must be a Markdown file ending in .md"
            return respond(presenters.invalid_argument("doc", doc, (), reason), output_format)
        if invalid := _check_limit(limit):
            return respond(invalid, output_format)
        config = current_runtime().config()
        config.require_docs()
        # Routes and backend symbols come from the backend analysis.
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        found = current_runtime().get_doc_report()
        needs_frontend = config.frontend is not None and doc_queries.doc_lookup_needs_frontend(
            file=paths["file"], symbol=symbol, frontend_root=config.frontend.root
        )
        result = doc_queries.doc_refs_lookup(
            found.report,
            file=paths["file"],
            route=route,
            symbol=symbol,
            doc=paths["doc"],
            kind=kind,
            limit=limit,
            frontend_problems=found.frontend_problems if needs_frontend else (),
        )
        return respond(
            doc_presenters.doc_refs(result, budget=_budget("doc_refs", limit)), output_format, result.analysis
        )

    return answer("doc_refs", output_format, body)
