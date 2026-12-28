"""Query semantics for the MCP tools: pure functions over analyzer data.

Each function takes analyzer output (DI JSON v3, routes JSON v3, JSX usages or a
symbol result) plus the tool's arguments and returns a typed result. Nothing here
touches the filesystem or formats text. Rows pass through from the
analyzers unchanged apart from the display labels added here.

Name matching is exact. The only fuzzy output is the close-name
suggestion list for a name that matched nothing.

Keep this module importable on an older interpreter (no PEP 695/758 syntax), like
the rest of the server.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

from stack_intel import problems, route_paths, route_strings
from stack_intel.backend_model import UNRESOLVED_PATH_PART
from stack_intel.code_paths import in_dot_dir, is_test_path
from stack_intel.limitation_sites import Conditions
from stack_intel.protocol_match import ClassRec, listing_threshold
from stack_intel.result_types import (
    BackendRouteRow,
    DiagnosticDict,
    DiDependencyFunction,
    DiDepRow,
    DiResult,
    DiRoute,
    DiRouter,
    FrontendCallRow,
    MatchBackendSide,
    MatchFrontendSide,
    MatchRow,
    MountSiteRow,
    ProblemDict,
    RouteRow,
    RoutesResult,
    StringReferencedRow,
)
from stack_intel.symbol_resolve import SymbolCandidate, file_hint_matches
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel import nav, registries

MATCH_MODES = ("exact", "suffix", "contains", "auto")

# How a route reaches a dependency, in the order the label is decided: the most
# specific declaration wins, and a dependency reached only through another
# dependency is `transitive`.
VIA_ORDER = ("direct", "route decorator", "router", "app")


@dataclass(frozen=True)
class Page[T]:
    """The rows shown after a limit, plus how many matched in total."""

    items: list[T]
    total: int
    omitted: int


def bounded[T](items: list[T], limit: int | None) -> tuple[list[T], int]:
    assert limit is None or limit >= 0, f"limit must be None or >= 0, got {limit!r}"
    if limit is None:
        return items, 0
    return items[:limit], max(0, len(items) - limit)


def page[T](items: list[T], limit: int | None) -> Page[T]:
    visible, omitted = bounded(items, limit)
    return Page(visible, len(items), omitted)


def close_names(name: str, known: Iterable[str]) -> list[str]:
    return difflib.get_close_matches(name, sorted(set(known)), n=3, cutoff=0.6)


def unknown_name_hint(label: str, name: str | None, known: Iterable[str]) -> str | None:
    """'did you mean' text when ``name`` is not a known handler/function, else None."""
    known_set = set(known)
    if not name or name in known_set:
        return None
    close = close_names(name, known_set)
    if close:
        return f"Unknown {label} '{name}'; did you mean {', '.join(close)}?"
    return f"Unknown {label} '{name}'."


def slash_hint(path: str | None, match: str, known_paths: Iterable[str]) -> str | None:
    """Trailing slashes are significant (the app sets ``redirect_slashes=False``),
    so say when the other spelling exists instead of silently matching it.
    """
    if not path or match != "exact":
        return None
    key = route_paths.path_key(path)
    other = key[:-1] if key.endswith("/") and key != "/" else f"{key}/"
    if any(route_paths.path_key(p) == other for p in known_paths):
        return f"A route exists at '{other}' (trailing slash differs; slashes are significant)."
    return None


def no_match_hints(path: str | None, match: str, unknown: list[str | None]) -> list[str]:
    hints = [h for h in unknown if h]
    # Loosening the path match only helps when a path was actually given.
    if path and match == "exact":
        hints.append("Try match='suffix' for loose path matching.")
    return hints


# What an answer is about. A limitation is shown with an answer when its kind
# can change an answer of that type (`RELEVANT_KINDS`), when it sits on the
# routes the answer shows (`AnswerScope.on_chain`), or, for a route that is
# conditional or deferred, when it is the one that makes it so.
ROUTE = "route"  # routes that were found: whether they are live, their path and their dependencies
ROUTE_LIST = "route_list"  # counts and orphan lists: routes or calls may be missing or misplaced
ROUTE_MISSING = "route_missing"  # a route lookup that found nothing
DEPENDENCY = "dependency"  # one route's dependency chain
REVERSE_DEPENDENCY = "reverse_dependency"  # the routes using a dependency, and the dependency index
SYMBOL = "symbol"
PROTOCOL = "protocol"
REGISTRY = "registry"
JSX_USAGE = "jsx_usage"
DOCS = "docs"

# Routes the analysis misses, so a list may lack them and a lookup may find nothing.
_HIDING = frozenset({ROUTE_LIST, ROUTE_MISSING, REVERSE_DEPENDENCY, DOCS})
# Routes the analysis counts may be moved, removed or shadowed (Starlette dispatches to the first
# route that matches, so one the analysis misses may answer for a route it lists): any answer that
# shows a route is affected.
_ALTERING = frozenset({ROUTE, DEPENDENCY, *_HIDING})
# A route sits at a placeholder path, so a lookup by path may miss it.
_MISPLACING = frozenset({ROUTE_LIST, ROUTE_MISSING, DOCS})
# Routes the analysis keeps out of the live set.
_NOT_LIVE = frozenset({ROUTE_MISSING, DOCS})
# A dependency's sub-dependencies are unknown, so a route using it may use any dependency.
_DEPENDENCIES_UNKNOWN = frozenset({REVERSE_DEPENDENCY})
_FRONTEND = frozenset({ROUTE, ROUTE_LIST, ROUTE_MISSING, SYMBOL, JSX_USAGE, DOCS})
# Only the routes, calls or files the finding names are affected.
_ON_CHAIN: frozenset[str] = frozenset()

# Every limitation kind, with the answer types it can change wherever it is. A
# kind with no type is shown only where it sits on the answer's own routes. The
# order is the order a reply lists them in. A kind missing here is shown with
# every answer, so a new or renamed kind cannot make an answer look complete.
RELEVANT_KINDS: Mapping[str, frozenset[str]] = {
    "unresolved_include": _ALTERING,
    # A Python file not parsed: the docs check's words, the symbol index's definitions, and the routes
    # of a backend file, which may shadow a route the analysis found.
    "oversized_code_file": frozenset({*_ALTERING, SYMBOL, PROTOCOL, REGISTRY}),
    **dict.fromkeys(("unresolved_route_router", "router_include_cycle"), _HIDING),
    **dict.fromkeys(
        (
            "unread_router_change",
            "opaque_router_call",
            "asgi_mount",
            "unsupported_route_registration",
            "unsupported_router_argument",
            "unresolved_mount_path",
            "opaque_router_change",
            "custom_router_class",
            "recursive_router_call",
            "router_call_limit",
            "unimported_router_change",
            "unresolved_lazy_modules",
            "library_capture_stale",
            "routes_capture_stale",
        ),
        _ALTERING,
    ),
    **dict.fromkeys(("unresolved_route_path", "unresolved_route_prefix", "unresolved_include_prefix"), _MISPLACING),
    "mount_shadows_route": frozenset({ROUTE_LIST, ROUTE, DEPENDENCY}),
    "unresolved_redirect_slashes": frozenset({ROUTE_MISSING}),
    "unread_caller": frozenset({ROUTE_LIST}),
    "unread_client": frozenset({ROUTE, ROUTE_LIST, ROUTE_MISSING}),
    **dict.fromkeys(("unmounted_router", "deferred_router_mount", "deferred_route_registration"), _NOT_LIVE),
    **dict.fromkeys(("conditional_router_mount", "conditional_import"), _ON_CHAIN),
    **dict.fromkeys(
        ("unresolved_dependency", "unresolved_dependencies", "shared_dependency_id", "opaque_decorator"),
        _DEPENDENCIES_UNKNOWN,
    ),
    # A route of unknown methods answers as ANY, so it may take the requests of a route after it.
    "unresolved_route_methods": frozenset({ROUTE, DEPENDENCY}),
    **dict.fromkeys(("unresolved_http_method", "unresolved_prop_value"), _ON_CHAIN),
    **dict.fromkeys(
        ("url_variants_truncated", "string_search_unread", "unscanned_import", "unplaced_hole_call"),
        frozenset({ROUTE_LIST}),
    ),
    "not_configured": frozenset({ROUTE_LIST, ROUTE_MISSING, SYMBOL, DOCS}),
    "files_not_read": frozenset({SYMBOL, PROTOCOL, REGISTRY, JSX_USAGE}),
    "frontend_provisioning": _FRONTEND,
    **dict.fromkeys(
        (
            "frontend_definitions_unavailable",
            "frontend_pages_unavailable",
            "next_app_unread",
            "submodule_missing",
            "history_too_long",
            "history_timeout",
            "history_unreadable",
            "unparsable_code_file",
            "undecodable_code_file",
            "untracked_code_file",
        ),
        frozenset({DOCS}),
    ),
}

# The limitations that can hide or flip a route a doc names; `not_configured` can hide any reference.
DOC_ROUTE_KINDS = frozenset(k for k, types in RELEVANT_KINDS.items() if {DOCS, ROUTE_MISSING} <= types) - {
    "not_configured"
}

# A limitation placed this far above a route's `def` line may be on its decorators.
_DECORATOR_LINES = 15


def _row_key(row: Mapping[str, object]) -> tuple[object, ...]:
    return (row.get("method"), row.get("path"), row.get("file"), row.get("line"))


@dataclass(frozen=True)
class AnswerScope:
    """What an answer rests on: the types it has, and the routes and files it shows.

    ``routes`` are the route rows shown (DI rows carry ``chain`` and ``deps``,
    routes JSON rows do not), ``files`` the other files it rests on, and
    ``route_lines`` the `def` line of every live route by file, which bounds
    where a route's decorators can start. ``routers`` maps a router id to the
    file and line that define it. ``claimed`` is every place any route of the
    analysis lists as deciding whether it runs (``mount_sites``). ``paths`` are
    the route paths a path-specific answer is about (None: the answer is not
    about a path), which an unresolved include with a known prefix is checked
    against.
    """

    types: frozenset[str]
    routes: tuple[RouteRow, ...] = ()
    files: frozenset[str] = frozenset()
    route_lines: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    routers: Mapping[str, tuple[str, int]] = field(default_factory=dict)
    claimed: frozenset[tuple[str, int]] = frozenset()
    paths: tuple[str, ...] | None = None

    def on_chain(self, lim: Mapping[str, object]) -> bool:
        file, line = lim.get("file"), cast("int | None", lim.get("line"))
        if file is None:
            return False
        if file in self.files:
            return True
        for row in self.routes:
            if file == row.get("file") and (line is None or self._decorated(row, line)):
                return True
            deps = cast("Sequence[DiDepRow]", row.get("deps", ()))
            if any((d.get("file"), d.get("line")) == (file, line) for d in deps):
                return True
            if any(self.routers.get(rid) == (file, line) for rid in cast("Sequence[str]", row.get("chain", ()))):
                return True
        return False

    def _decorated(self, row: RouteRow, line: int) -> bool:
        before = max((n for n in self.route_lines.get(row["file"], ()) if n < row["line"]), default=0)
        return max(before, row["line"] - _DECORATOR_LINES) < line <= row["line"]


@dataclass(frozen=True)
class Relevance:
    """Which of an analysis's limitations an answer shows, and what its routes say about their mount.

    ``flags`` is aligned with ``limitations``; an answer that was never scoped has
    none, and every limitation then counts as relevant.
    """

    limitations: tuple[Mapping[str, object], ...] = ()
    flags: tuple[bool, ...] = ()
    mounts: Mapping[tuple[object, ...], str] = field(default_factory=dict)
    # By index into ``limitations``: what a mount-state limitation says about the branch it sits in.
    phrases: Mapping[int, str] = field(default_factory=dict)

    @property
    def relevant(self) -> list[Mapping[str, object]]:
        if len(self.flags) != len(self.limitations):
            return list(self.limitations)
        return [lim for lim, flag in zip(self.limitations, self.flags, strict=True) if flag]

    def mount_text(self, row: Mapping[str, object]) -> str | None:
        """``mounted only when FEATURE_X_ENABLED`` for a route on a conditional mount, else None."""
        return self.mounts.get(_row_key(row))

    def joined(self, other: Relevance) -> Relevance:
        """What two answers over the same analysis show together."""
        if not other.limitations:
            return self
        if not self.limitations:
            return other
        every = (True,) * len(self.limitations)
        mine = self.flags if len(self.flags) == len(self.limitations) else every
        theirs = other.flags if len(other.flags) == len(other.limitations) else every
        return Relevance(
            self.limitations,
            tuple(a or b for a, b in zip(mine, theirs, strict=True)),
            {**other.mounts, **self.mounts},
            {**other.phrases, **self.phrases},
        )


def _mount_sites(row: RouteRow) -> Sequence[MountSiteRow]:
    return cast("Sequence[MountSiteRow]", row.get("mount_sites") or ())


def _site_keys(row: RouteRow) -> set[tuple[str, int]]:
    return {(site["file"], site["line"]) for site in _mount_sites(row)}


def _place(lim: Mapping[str, object]) -> tuple[str, int] | None:
    file, line = lim.get("file"), lim.get("line")
    return (file, line) if isinstance(file, str) and isinstance(line, int) else None


def relevance_of(
    scope: AnswerScope, limitations: Sequence[Mapping[str, object]], conditions: Conditions | None = None
) -> Relevance:
    """Which of ``limitations`` belong to the answer ``scope`` describes.

    A limitation of a conditional or deferred mount belongs to a route in that
    state when its place is one the route lists as deciding whether it runs. One
    no route of the analysis lists belongs to every route in its state, since it
    cannot be tied to the routes it concerns. A condition is named for a route
    only from the places that route lists.
    """
    conditions = conditions or {}
    flags = [False] * len(limitations)
    mount_state: dict[int, str] = {}
    for i, lim in enumerate(limitations):
        kind = lim.get("kind")
        types = RELEVANT_KINDS.get(kind) if isinstance(kind, str) else None
        if types is None or types & scope.types:
            flags[i] = scope.paths is None or _could_add_route(lim, scope.paths)
        elif kind in problems.MOUNT_STATE_KINDS:
            mount_state[i] = problems.MOUNT_STATE_KINDS[kind]
        elif scope.on_chain(lim):
            flags[i] = True
    mounts: dict[tuple[object, ...], str] = {}
    states: set[str] = set()
    for row in scope.routes:
        state = row.get("mount")
        if state not in ("conditional", "deferred"):
            continue
        states.add(state)
        sites = _mount_sites(row)
        keys = _site_keys(row)
        for i in mount_state:
            if _place(limitations[i]) in keys:
                flags[i] = True
        mounts[_row_key(row)] = mount_phrase(state, sites, conditions)
    for i, state in mount_state.items():
        place = _place(limitations[i])
        if state in states and (place is None or place not in scope.claimed):
            flags[i] = True
    phrases = {
        i: f"mounted only when {c}"
        for i in mount_state
        if flags[i] and (c := conditions.get(_place(limitations[i]) or ("", 0)))
    }
    return Relevance(tuple(limitations), tuple(flags), mounts, phrases)


def path_under_prefix(path: str, prefix: str) -> bool:
    """Whether a route at ``path`` could come from an include mounted at ``prefix``. FastAPI joins the
    prefix and a route path as text, and accepts a route path with no leading ``/``, so the last prefix
    segment only has to start the path segment (``/api`` and a route ``s/x`` serve ``/apis/x``); the segments
    before it must match whole. A parameter on either side matches any segment, and a path with a part the
    analysis could not evaluate may be anywhere.
    """
    if not prefix or UNRESOLVED_PATH_PART in path:
        return True
    wanted, found = route_paths.split_segments(prefix), route_paths.split_segments(path)
    if len(found) < len(wanted):
        return False
    *whole, last = wanted
    return all(a == b or "{" in a or "{" in b for a, b in zip(found, whole, strict=False)) and (
        "{" in last or "{" in found[len(whole)] or found[len(whole)].startswith(last)
    )


def _could_add_route(lim: Mapping[str, object], paths: Sequence[str]) -> bool:
    """Whether an unresolved include may add a route at one of ``paths``; any other limitation may."""
    prefix = cast("str | None", lim.get("prefix")) if lim.get("kind") == "unresolved_include" else None
    return prefix is None or any(path_under_prefix(path, prefix) for path in paths)


def mount_phrase(state: str, sites: Sequence[MountSiteRow], conditions: Conditions) -> str:
    """What a route's places say about why it may not run, in the words of a route row.

    A condition is named only when every place the route lists was read; a
    place that was not read may hold another branch, so the phrase then says no
    more than that the mount is conditional.
    """
    if state == "deferred":
        why = next((s["why"] for s in sites if s.get("why")), None)
        return f"deferred: {_short(why)}" if why else "deferred, so it may run later or never"
    named: list[str] = []
    for site in sites:
        key = (site["file"], site["line"])
        if key not in conditions:
            return "mounted conditionally"
        if (condition := conditions[key]) and condition not in named:
            named.append(condition)
    return f"mounted only when {_short(' and '.join(named), _CONDITIONS_CHARS)}" if named else "mounted conditionally"


_CONDITIONS_CHARS = 100
_WHY_CHARS = 140


def _short(text: str, limit: int = _WHY_CHARS) -> str:
    text = printable(text)
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def relevant_limitations(
    scope: AnswerScope, limitations: Sequence[Mapping[str, object]], conditions: Conditions | None = None
) -> list[Mapping[str, object]]:
    return relevance_of(scope, limitations, conditions).relevant


def report_limitations(
    data: Mapping[str, object], types: Iterable[str], rows: Iterable[RouteRow]
) -> list[Mapping[str, object]]:
    """The limitations of a whole-map report (``dump``) that can affect it, given the routes it lists."""
    limitations = cast("Sequence[Mapping[str, object]]", data["analysis_limitations"])
    return relevance_of(route_scope(data, types, rows), limitations).relevant


def _listed(data: Mapping[str, object], key: str) -> Sequence[RouteRow]:
    return cast("Sequence[RouteRow]", data.get(key, ()))


def route_scope(
    data: Mapping[str, object],
    types: Iterable[str],
    rows: Iterable[RouteRow],
    files: Iterable[str] = (),
    paths: Iterable[str] | None = None,
) -> AnswerScope:
    """An `AnswerScope` over ``rows``, with the route and router positions ``data`` (DI or routes JSON) holds."""
    lines: dict[str, list[int]] = {}
    for r in [*_listed(data, "routes"), *_listed(data, "backend_routes"), *_listed(data, "library_routes")]:
        lines.setdefault(r["file"], []).append(r["line"])
    return AnswerScope(
        types=frozenset(types),
        routes=tuple(rows),
        files=frozenset(files),
        route_lines={f: tuple(sorted(set(n))) for f, n in lines.items()},
        routers={r["id"]: (r["file"], r["line"]) for r in cast("Sequence[DiRouter]", data.get("routers", ()))},
        claimed=frozenset(key for r in every_route(data) for key in _site_keys(r)),
        paths=None if paths is None else tuple(paths),
    )


def condition_places(data: Mapping[str, object]) -> set[tuple[str, int]]:
    """The places whose branch a reply may name (``limitation_sites.read_conditions``): the mount sites of
    ``data``'s conditional and deferred routes, and its limitations of a conditional or deferred mount.
    """
    places = {
        (site["file"], site["line"])
        for row in every_route(data)
        if row.get("mount") in ("conditional", "deferred")
        for site in _mount_sites(row)
    }
    for lim in cast("Sequence[Mapping[str, object]]", data.get("analysis_limitations") or ()):
        place = _place(lim)
        if place is not None and lim.get("kind") in problems.MOUNT_STATE_KINDS:
            places.add(place)
    return places


def every_route(data: Mapping[str, object]) -> list[RouteRow]:
    """The rows of every list of routes ``data`` (DI or routes JSON) holds."""
    return [
        *_listed(data, "routes"),
        *_listed(data, "backend_routes"),
        *_listed(data, "library_routes"),
        *_listed(data, "unmounted_routes"),
    ]


def scoped(data: Mapping[str, object], scope: AnswerScope, conditions: Conditions | None) -> Relevance:
    limitations = cast("Sequence[Mapping[str, object]]", data.get("analysis_limitations") or ())
    return relevance_of(scope, limitations, conditions)


def _backend_rows(
    data: Mapping[str, object], sides: Iterable[MatchBackendSide]
) -> list[BackendRouteRow | MatchBackendSide]:
    """The routes JSON rows (they carry ``mount``) behind the backend sides of pairs."""
    known = {_row_key(r): r for r in _live_routes(data)}
    return [known.get(_row_key(side), side) for side in sides]


def _params_blank(text: str) -> str:
    return route_paths.PARAM_RE.sub("{}", text)


def canon(path: str) -> str:
    """Parameter-agnostic path: `/articles/{id}` and `/articles/{article_id}` agree."""
    return route_paths.path_key(path)


def path_matches(query: str, *candidates: str, match: str = "exact") -> bool:
    """Match a query path against candidate paths.

    - exact: equal ``path_key`` (query dropped, parameters as ``{}``, trailing
      slash significant).
    - suffix: exact, or the candidate's last segments equal the query's segments
      (so `/users` matches `/admin/audit/users` but not `/superusers`).
    - contains: substring of a candidate once every parameter in both is
      ``{}``, so parameter names are ignored here too; the query string is kept
      because a substring query may be about it.
    - auto: exact or suffix.
    """
    if match == "contains":
        needle = _params_blank(query)
        return any(needle in _params_blank(c) for c in candidates if c)
    query_key = canon(query)
    keys = [canon(c) for c in candidates if c]
    if match == "exact":
        return query_key in keys
    if match in ("suffix", "auto"):
        query_segments = route_paths.split_segments(query_key)
        n = len(query_segments)
        return any(k == query_key or route_paths.split_segments(k)[-n:] == query_segments for k in keys)
    raise ValueError(f"match {match!r} is not one of {MATCH_MODES}")


def dep_labels(dependency_functions: Mapping[str, DiDependencyFunction]) -> dict[str, str]:
    """id -> short name, or the full id where two targets share a name."""  # noqa: D403 -- the first word is a command or an identifier
    counts: dict[str, int] = {}
    for info in dependency_functions.values():
        counts[info["name"]] = counts.get(info["name"], 0) + 1
    return {
        dep_id: (info["name"] if counts[info["name"]] == 1 else dep_id) for dep_id, info in dependency_functions.items()
    }


def _labels_for(ids: Iterable[str], labels: Mapping[str, str]) -> list[str]:
    return [labels.get(i, i) for i in ids]


class DependencyRow(DiDependencyFunction):
    label: str
    sub_dep_labels: list[str]


class DiRouteRow(DiRoute):
    all_dep_labels: list[str]


class UsedRoute(TypedDict):
    """A route using one dependency target: how it gets there."""

    method: str
    path: str
    handler: str
    handler_id: str
    file: str
    line: int
    via: str
    via_dep: str | None
    via_alias: str | None
    via_path: list[str]
    router: str | None


@dataclass(frozen=True)
class DependencyListing:
    """Every dependency target (no handler or path given), sorted by (name, module)."""

    functions: Page[DependencyRow]
    route_count: int
    relevance: Relevance = field(default_factory=Relevance)


@dataclass(frozen=True)
class DiRouteQuery:
    handler: str | None
    path: str | None
    method: str | None
    match: str

    def as_dict(self) -> dict[str, Any]:
        return {"handler": self.handler, "path": self.path, "method": self.method, "match": self.match}


@dataclass(frozen=True)
class DiRouteSelection:
    """Routes matching a handler/path/method query. ``hints`` explain an empty or
    method-filtered result.
    """

    query: DiRouteQuery
    routes: Page[DiRouteRow]
    hints: list[str]
    relevance: Relevance = field(default_factory=Relevance)


def _handler_matches(route: DiRoute, handler: str) -> bool:
    """A handler is named by its short name or its exact ``module:qualname`` id."""
    return route["handler"] == handler or route["handler_id"] == handler


def di_deps(
    data: Mapping[str, object],
    *,
    handler: str | None,
    path: str | None,
    method: str | None,
    match: str,
    limit: int | None,
    conditions: Conditions | None = None,
) -> DependencyListing | DiRouteSelection:
    routes = cast("DiResult", data)["routes"]
    functions = cast("DiResult", data)["dependency_functions"]
    labels = dep_labels(functions)
    if not handler and not path:
        rows = cast(
            "list[DependencyRow]",
            [
                {**info, "label": labels[dep_id], "sub_dep_labels": _labels_for(info["sub_deps"], labels)}
                for dep_id, info in functions.items()
            ],
        )
        rows.sort(key=lambda r: (r["name"], r["module"], r["id"]))
        limitations = cast("DiResult", data)["analysis_limitations"]
        found = relevance_of(route_scope(data, {REVERSE_DEPENDENCY}, ()), limitations, conditions)
        return DependencyListing(functions=page(rows, limit), route_count=len(routes), relevance=found)

    query = DiRouteQuery(handler=handler, path=path, method=method, match=match)
    candidates = [
        r
        for r in routes
        if (not handler or _handler_matches(r, handler)) and (not path or path_matches(path, r["path"], match=match))
    ]
    matches = [r for r in candidates if not method or r["method"] == method]

    if not matches:
        hints: list[str] = []
        if candidates:
            # The route exists, only the method is wrong: say which methods exist.
            subject = handler or path
            methods = ", ".join(sorted({r["method"] for r in candidates}))
            hints.append(f"{subject} exists for {methods}; none for {method}.")
        else:
            hints = no_match_hints(
                path,
                match,
                [
                    unknown_name_hint("handler", handler, (r["handler"] for r in routes)),
                    slash_hint(path, match, (r["path"] for r in routes)),
                ],
            )
        missing = scoped(data, route_scope(data, {ROUTE_MISSING}, ()), conditions)
        return DiRouteSelection(query=query, routes=Page([], 0, 0), hints=hints, relevance=missing)

    visible, omitted = bounded(matches, limit)
    labelled = cast("list[DiRouteRow]", [{**r, "all_dep_labels": _labels_for(r["all_deps"], labels)} for r in visible])
    files = {functions[d]["file"] for r in visible for d in r["all_deps"] if functions.get(d, {}).get("file")}
    found = scoped(data, route_scope(data, {DEPENDENCY}, visible, cast("set[str]", files)), conditions)
    return DiRouteSelection(query=query, routes=Page(labelled, len(matches), omitted), hints=[], relevance=found)


@dataclass(frozen=True)
class UnknownDependency:
    dep_function: str
    suggestions: list[str]
    known_count: int
    relevance: Relevance = field(default_factory=Relevance)


@dataclass(frozen=True)
class DependencyGroup:
    """Routes using one dependency target, each labelled with how it gets there."""

    target: DiDependencyFunction
    sub_dep_labels: list[str]
    transitive_labels: list[str]
    routes: list[UsedRoute]  # the visible rows after the shared limit
    route_count: int
    omitted: int
    via_counts: dict[str, int]


@dataclass(frozen=True)
class DependencyUsage:
    dep_function: str  # as given
    query_name: str  # what was matched: the id, or the text before "("
    matched_on: str  # "id" | "name" | "alias"
    groups: list[DependencyGroup]
    relevance: Relevance = field(default_factory=Relevance)

    @property
    def route_count(self) -> int:
        """Rows across every group: the limit that shows them all, since the limit is shared."""
        return sum(g.route_count for g in self.groups)


# A factory call as written in a route: the callable's name, then its arguments
# in one balanced pair of parentheses that ends the text.
_FACTORY_CALL_RE = re.compile(r"(?P<name>[^\s()]+)\((?P<args>.*)\)", re.DOTALL)


def is_dep_id(dep: str) -> bool:
    """Whether ``dep`` is a ``module:qualname`` id as `di_deps` prints
    it: a ``:`` before any ``(``, so ``pkg:C()`` and ``pkg:Svc().get`` are ids
    while a factory call with a ``:`` in its arguments is not.
    """
    return ":" in dep.partition("(")[0]


def bare_dep_name(dep: str) -> str | None:
    """The name a ``dep_function`` query matches on.

    `require_global_permission(AUDIT_VIEW)` gives `require_global_permission`;
    text without `(` is the name as given, untrimmed. Text with a `(` that is
    not ``name(arguments)`` gives None, so a malformed call is rejected instead
    of matching on whatever precedes the parenthesis.
    """
    if "(" not in dep and ")" not in dep:
        return dep
    call = _FACTORY_CALL_RE.fullmatch(dep)
    return call.group("name") if call else None


def find_dependency_targets(
    functions: Mapping[str, DiDependencyFunction], dep_function: str
) -> tuple[str, str, list[str]]:
    """``(matched_on, query_name, ids)`` by exact id, then exact name, then exact alias.

    ``dep_function`` must be an id or pass `bare_dep_name`; the tool validates
    it before any analysis runs. An id matches only itself, never a name.
    """
    if dep_function in functions:
        return "id", dep_function, [dep_function]
    if is_dep_id(dep_function):
        return "id", dep_function, []
    name = bare_dep_name(dep_function)
    if name is None:
        raise ValueError(f"dep_function {dep_function!r} is not a name or a name(arguments) factory call")
    by_name = [dep_id for dep_id, info in functions.items() if info["name"] == name]
    if by_name:
        return "name", name, sorted(by_name)
    by_alias = [dep_id for dep_id, info in functions.items() if name in info.get("aliases", [])]
    return "alias", name, sorted(by_alias)


def dep_via(route: DiRoute, dep_id: str) -> tuple[str, DiDepRow | None]:
    """(label, the dep row that gives it) for how ``route`` gets ``dep_id``."""
    rows = [d for d in route["deps"] if d["id"] == dep_id]
    for via in VIA_ORDER:
        for row in rows:
            if row["via"] == via:
                return via, row
    return "transitive", None


def dependency_path(functions: Mapping[str, DiDependencyFunction], route: DiRoute, dep_id: str) -> list[str]:
    """The dependency ids from one a route declares to ``dep_id``, the target excluded: the way a
    transitive use goes. Empty for a use the route declares itself.
    """
    declared = [d["id"] for d in route["deps"]]
    if dep_id in declared:
        return []
    paths: dict[str, list[str]] = {d: [d] for d in declared}
    queue = list(declared)
    for current in queue:
        for sub in functions.get(current, {}).get("sub_deps", ()):
            if sub == dep_id:
                return paths[current]
            if sub not in paths:
                paths[sub] = [*paths[current], sub]
                queue.append(sub)
    return []


def di_reverse(
    data: Mapping[str, object], dep_function: str, *, limit: int | None, conditions: Conditions | None = None
) -> DependencyUsage | UnknownDependency:
    functions = cast("DiResult", data)["dependency_functions"]
    matched_on, query_name, ids = find_dependency_targets(functions, dep_function)
    if not ids:
        if matched_on == "id":
            known = set(functions)
        else:
            known = {info["name"] for info in functions.values()}
            known.update(alias for info in functions.values() for alias in info.get("aliases", []))
        return UnknownDependency(
            dep_function=dep_function,
            suggestions=close_names(query_name, known),
            known_count=len(functions),
            relevance=scoped(data, route_scope(data, {REVERSE_DEPENDENCY}, ()), conditions),
        )

    labels = dep_labels(functions)
    remaining = limit
    groups = []
    shown: list[DiRoute] = []
    for dep_id in ids:
        using: list[tuple[DiRoute, str, DiDepRow | None]] = []
        via_counts: dict[str, int] = {}
        for r in cast("DiResult", data)["routes"]:
            if dep_id not in r["all_deps"]:
                continue
            via, row = dep_via(r, dep_id)
            via_counts[via] = via_counts.get(via, 0) + 1
            using.append((r, via, row))
        visible, omitted = bounded(using, remaining)
        if remaining is not None:
            remaining -= len(visible)
        shown.extend(r for r, _via, _row in visible)
        info = functions[dep_id]
        groups.append(
            DependencyGroup(
                target=cast("DiDependencyFunction", dict(info)),
                sub_dep_labels=_labels_for(info["sub_deps"], labels),
                transitive_labels=_labels_for(info["transitive_deps"], labels),
                routes=[
                    {
                        "method": r["method"],
                        "path": r["path"],
                        "handler": r["handler"],
                        "handler_id": r["handler_id"],
                        "file": r["file"],
                        "line": r["line"],
                        "via": via,
                        "via_dep": row["display"] if row else None,
                        "via_alias": row.get("alias") if row else None,
                        "via_path": _labels_for(dependency_path(functions, r, dep_id), labels),
                        "router": r["chain"][-1] if r["chain"] else None,
                    }
                    for r, via, row in visible
                ],
                route_count=len(using),
                omitted=omitted,
                via_counts=via_counts,
            )
        )
    files = {functions[i]["file"] for i in ids if functions[i].get("file")}
    found = scoped(data, route_scope(data, {REVERSE_DEPENDENCY}, shown, cast("set[str]", files)), conditions)
    return DependencyUsage(
        dep_function=dep_function, query_name=query_name, matched_on=matched_on, groups=groups, relevance=found
    )


def frontend_unavailable_diagnostic(data: Mapping[str, object]) -> Mapping[str, object] | None:
    for diag in cast("Sequence[DiagnosticDict]", data.get("diagnostics", [])):
        if diag.get("kind") == "frontend_unavailable":
            return diag
    return None


def frontend_problem_text(diag: Mapping[str, object]) -> str:
    """``"<message> (missing: <path>). Fix: <fix>"`` for a `frontend_unavailable`
    diagnostic, naming the missing path when the message does not already.
    """
    fix = cast("str | None", diag.get("fix"))
    message = problems.strip_fix(
        str(diag.get("message") or f"frontend_unavailable diagnostic for {diag.get('file')!r} has no message"), fix
    )
    missing = cast("str | None", diag.get("missing"))
    if missing and missing not in message:
        message = f"{message} (missing: {missing})"
    return f"{message}. Fix: {fix}" if fix else message


# Summary counts that only mean something once the frontend was analyzed.
FRONTEND_SUMMARY_KEYS = (
    "frontend_calls",
    "test_calls_skipped",
    "matched_routes",
    "matched_library_routes",
    "matched_calls",
    "match_rows",
    "backend_only",
    "backend_only_string_referenced",
    "frontend_only",
    "coverage_pct",
)


# `route_map.STAGE`: every finding of the frontend routes scan carries it; the
# backend model's findings carry their own stages.
FRONTEND_ROUTES_STAGE = "frontend routes"

# What a finding can make the analysis get wrong about the app.
CALLS_MISSED = "calls_missed"  # a call is not in the scan
VARIANTS_DROPPED = "variants_dropped"  # a call is, but some of its URL variants are not
CALLS_MISREAD = "calls_misread"  # a call's URL may be read wrong
ROUTES_MISSED = "routes_missed"  # a route is not in the model
ROUTES_MISPLACED = "routes_misplaced"  # a route is, at a path with an unresolved part that matches no call
ROUTES_CHANGED = "routes_changed"  # counted routes may also be moved or removed
CALLS_CAUGHT = "calls_caught"  # a mount it misses may catch requests for routes after it
CALLS_UNPLACED = "calls_unplaced"  # a frontend-only call's hole may hold "/" and reach a route
STRINGS_UNREAD = "strings_unread"  # a file the route string search covers was not read
NAMED_APART = "named_apart"  # routes some string names are listed apart, and some may be unused
CALLERS_UNREAD = "callers_unread"  # a file outside the frontend may call a route listed as backend-only
CLIENTS_UNREAD = "clients_unread"  # the calls of a client [[frontend.unread]] lists are not in the scan

# Frontend findings by effect. Not listed: `unresolved_http_method` (an UNKNOWN
# method matches any route) and `unresolved_prop_value` (a non-literal prop is
# kept as a possible variant). A `decode_failed` file is read with replaced
# bytes, which may sit in a URL or in a client's name; TypeScript's recovered tree after a
# `typescript_syntax_error` can swallow the rest of a file (an unclosed comment
# hides every later call) or misread a literal.
FRONTEND_CALL_GAPS: Mapping[str, frozenset[str]] = {
    **dict.fromkeys(
        (
            "list_failed",
            "stat_failed",
            "read_failed",
            "parse_failed",
            "analysis_failed",
            "frontend_client_module_missing",
            "unparsed_frontend_callsite",
            "unresolved_frontend_path",
        ),
        frozenset({CALLS_MISSED}),
    ),
    "decode_failed": frozenset({CALLS_MISSED, CALLS_MISREAD}),
    "typescript_syntax_error": frozenset({CALLS_MISSED, CALLS_MISREAD}),
    "url_variants_truncated": frozenset({VARIANTS_DROPPED}),
}

# Backend findings by effect. A file that is not analyzed is not imported
# either (Python cannot read it), and `router_include_cycle` cuts an edge whose
# routes are served. Code the analysis does not follow that is handed a router
# (`opaque_router_call`) is taken to use FastAPI's registration API, which only
# adds routes. An unresolved path part keeps the route under a placeholder
# that matches no call. Changing a router in place, a router class that
# overrides registration, a call chain the analysis stops following, a change
# from a module nothing imports (it may still be imported another way) and an
# import that may or may not be lazy can move or remove routes it counted. A
# mount catches every request under its path, so one the analysis misses (any
# finding that may hide code, an ASGI app, `host`, `routes=`) or misplaces
# may take the calls of routes registered after it and answer 404;
# `mount_shadows_route` names a route a modeled mount takes. Not listed:
# routes the analysis judges not live (`unmounted_router`, `deferred_*`),
# routes it keeps although they may not run (`conditional_*`), findings that
# widen matching (`unresolved_route_methods` is ANY,
# `unresolved_redirect_slashes` is True) and DI-only findings.
BACKEND_ROUTE_GAPS: Mapping[str, frozenset[str]] = {
    **dict.fromkeys(("unresolved_route_router", "router_include_cycle"), frozenset({ROUTES_MISSED})),
    **dict.fromkeys(
        (
            "list_failed",
            "stat_failed",
            "read_failed",
            "decode_failed",
            "parse_failed",
            "oversized_code_file",
            "analysis_failed",
            "unresolved_app",
            "routes_capture_stale",
            "unresolved_include",
            "unread_router_change",
            "opaque_router_call",
            "asgi_mount",
            "unsupported_route_registration",
            "unsupported_router_argument",
        ),
        frozenset({ROUTES_MISSED, CALLS_CAUGHT}),
    ),
    **dict.fromkeys(
        ("unresolved_route_path", "unresolved_route_prefix", "unresolved_include_prefix"),
        frozenset({ROUTES_MISPLACED}),
    ),
    "unresolved_mount_path": frozenset({ROUTES_MISPLACED, CALLS_CAUGHT}),
    "mount_shadows_route": frozenset({CALLS_CAUGHT}),
    **dict.fromkeys(
        (
            "opaque_router_change",
            "custom_router_class",
            "recursive_router_call",
            "router_call_limit",
            "unimported_router_change",
            "unresolved_lazy_modules",
            "library_capture_stale",
        ),
        frozenset({ROUTES_CHANGED}),
    ),
}
FRONTEND_CALL_GAP_KINDS = frozenset(FRONTEND_CALL_GAPS)
# Kept in `problems`, which the runtime can import; a test pins it to the keys above.
BACKEND_ROUTE_GAP_KINDS = problems.BACKEND_ROUTE_GAP_KINDS
# Findings of the route string search (`route_strings.name_orphans`), by effect.
# An import of a file the routes scan does not read hides that file's calls.
ROUTE_STRING_GAPS: Mapping[str, frozenset[str]] = {
    route_strings.UNREAD: frozenset({STRINGS_UNREAD}),
    route_strings.UNSCANNED_IMPORT: frozenset({CALLS_MISSED}),
    route_strings.UNPLACED_HOLE_CALL: frozenset({CALLS_UNPLACED}),
    "unread_caller": frozenset({CALLERS_UNREAD}),
    "unread_client": frozenset({CLIENTS_UNREAD}),
}

UP, DOWN = "up", "down"
_RISES, _FALLS, _EITHER = frozenset({UP}), frozenset({DOWN}), frozenset({UP, DOWN})
_ROUTE_FIGURES = ("matched_routes", "matched_calls", "match_rows", "backend_only", "frontend_only", "coverage_pct")
_ALL_FIGURES = ("backend_routes", *_ROUTE_FIGURES)

# What calls the scan does not hold can move.
_CALLS_ADDED = {
    "frontend_calls": _RISES,
    "matched_routes": _RISES,
    "matched_calls": _RISES,
    "match_rows": _RISES,
    "backend_only": _FALLS,
    "frontend_only": _RISES,
    "coverage_pct": _RISES,
}

# Which way each effect can move each summary figure from the analysis to the
# app. Starlette serves a request from the first route that matches, so a route
# the analysis misses or misplaces may also take a counted route's callers;
# coverage is matched routes over routes, so a missed route moves it either way.
FIGURE_MOVES: Mapping[str, Mapping[str, frozenset[str]]] = {
    CALLS_MISSED: _CALLS_ADDED,
    VARIANTS_DROPPED: {
        "matched_routes": _RISES,
        "matched_calls": _RISES,
        "match_rows": _RISES,
        "backend_only": _FALLS,
        "frontend_only": _RISES,
        "coverage_pct": _RISES,
    },
    CALLS_MISREAD: dict.fromkeys(_ROUTE_FIGURES, _EITHER),
    ROUTES_MISSED: {
        "backend_routes": _RISES,
        "matched_routes": _EITHER,
        "matched_calls": _RISES,
        "match_rows": _EITHER,
        "backend_only": _RISES,
        "frontend_only": _FALLS,
        "coverage_pct": _EITHER,
    },
    ROUTES_MISPLACED: {
        "matched_routes": _EITHER,
        "matched_calls": _RISES,
        "match_rows": _EITHER,
        "backend_only": _EITHER,
        "frontend_only": _FALLS,
        "coverage_pct": _EITHER,
    },
    ROUTES_CHANGED: dict.fromkeys(("backend_routes", *_ROUTE_FIGURES), _EITHER),
    CALLS_CAUGHT: {
        "matched_routes": _FALLS,
        "matched_calls": _FALLS,
        "match_rows": _FALLS,
        "backend_only": _RISES,
        "frontend_only": _RISES,
        "coverage_pct": _FALLS,
    },
    CALLS_UNPLACED: {
        "matched_routes": _RISES,
        "matched_calls": _RISES,
        "match_rows": _RISES,
        "backend_only": _FALLS,
        "frontend_only": _FALLS,
        "coverage_pct": _RISES,
    },
    STRINGS_UNREAD: {"backend_only": _FALLS},
    NAMED_APART: {"backend_only": _RISES},
    CALLERS_UNREAD: {
        "matched_routes": _RISES,
        "backend_only": _FALLS,
        "coverage_pct": _RISES,
    },
    CLIENTS_UNREAD: _CALLS_ADDED,
}

SUMMARY_FIGURES = (
    "backend_routes",
    "frontend_calls",
    "matched_routes",
    "matched_calls",
    "match_rows",
    "backend_only",
    "frontend_only",
    "coverage_pct",
)


class GapRow(TypedDict):
    kind: str | None
    file: str | None
    line: int | None
    message: str | None


def _gap_row(problem: ProblemDict) -> GapRow:
    return {
        "kind": problem.get("kind"),
        "file": problem.get("file"),
        "line": problem.get("line"),
        "message": problem.get("message"),
    }


@dataclass(frozen=True)
class Gap:
    row: GapRow
    effects: frozenset[str]
    prefix: str | None = None

    def moves(self, figure: str) -> frozenset[str]:
        return frozenset().union(*(FIGURE_MOVES[e].get(figure, frozenset()) for e in self.effects))


@dataclass(frozen=True)
class OrphanGaps:
    """The findings after which a route figure may differ from the app's.

    An orphan list is confirmed when no finding can take an entry off it, and
    complete when none can add one. A backend route named by a string that can send a request is
    never on the backend-only list (`route_strings.name_orphans`).

    A finding with a ``prefix`` (an unresolved include) only moves what lies
    under it. For a figure, ``down_paths`` are the paths of the entries the
    finding could take off the list and ``up_paths`` the paths it could add;
    a finding whose prefix covers none of them is left out of that direction.
    A figure with no paths is not narrowed.
    """

    found: tuple[Gap, ...] = ()
    down_paths: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    up_paths: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def about(self, paths: Iterable[str] | None) -> OrphanGaps:
        """These findings for an answer about ``paths`` (None: about no path), in every figure."""
        if paths is None:
            return self
        every = dict.fromkeys(_ALL_FIGURES, tuple(paths))
        return replace(self, down_paths=every, up_paths=every)

    def narrowed(self, down: Mapping[str, Iterable[str]], up: Mapping[str, Iterable[str]]) -> OrphanGaps:
        return replace(
            self,
            down_paths={f: tuple(p) for f, p in down.items()},
            up_paths={f: tuple(p) for f, p in up.items()},
        )

    def _moves_of(self, gap: Gap, figure: str) -> frozenset[str]:
        moves = gap.moves(figure)
        if gap.prefix is None:
            return moves
        for direction, by_figure in ((DOWN, self.down_paths), (UP, self.up_paths)):
            paths = by_figure.get(figure)
            if paths is not None and not any(path_under_prefix(p, gap.prefix) for p in paths):
                moves -= {direction}
        return moves

    def moves(self, figure: str) -> frozenset[str]:
        return frozenset().union(*(self._moves_of(g, figure) for g in self.found))

    def rows(self, figure: str, direction: str | None = None) -> list[GapRow]:
        """The findings that can move ``figure`` (in ``direction``, if given)."""
        rows = []
        for gap in self.found:
            moves = self._moves_of(gap, figure)
            if direction in moves if direction else moves:
                rows.append(gap.row)
        return rows

    def effects(self, figures: Iterable[str]) -> dict[str, list[GapRow]]:
        """The findings that can move any of ``figures``, by effect, in `FIGURE_MOVES` order."""
        wanted = tuple(figures)
        return {
            effect: rows
            for effect, moves in FIGURE_MOVES.items()
            if any(moves.get(f) for f in wanted) and (rows := [g.row for g in self.found if effect in g.effects])
        }

    def confirmed(self, figure: str, count: int | None) -> bool | None:
        return None if count is None else (count == 0 or DOWN not in self.moves(figure))

    def bound(self, figure: str, count: int | None) -> str | None:
        return direction_bound(count, self.moves(figure))

    def summary_bounds(self, summary: Mapping[str, object]) -> dict[str, str | None]:
        """How each summary figure bounds the app's figure."""
        moves = {f: set(self.moves(f)) for f in SUMMARY_FIGURES}
        # A count cannot pass the count it is part of.
        for part, whole in (("matched_routes", "backend_routes"), ("matched_calls", "frontend_calls")):
            value, total = summary.get(part), summary.get(whole)
            if value is not None and value == total and UP not in moves[whole]:
                moves[part].discard(UP)
        coverage = cast("float | None", summary.get("coverage_pct"))
        if coverage is not None and coverage >= 100:
            moves["coverage_pct"].discard(UP)
        return {f: direction_bound(cast("float | None", summary.get(f)), frozenset(moves[f])) for f in SUMMARY_FIGURES}


# Text for each bound but `exact`.
BOUND_WORDS = {"at_least": "at least", "at_most": "at most", "unbounded": "not bounded"}


def direction_bound(count: float | None, moves: frozenset[str] | set[str]) -> str | None:
    """`exact`, `at_least`, `at_most` or `unbounded`: what a figure taken despite
    findings that can move it says about the app's figure; null for a figure
    not taken. Nothing falls below 0.
    """
    if count is None:
        return None
    up, down = UP in moves, DOWN in moves and count > 0
    if up and down:
        return "unbounded"
    return "at_least" if up else "at_most" if down else "exact"


_GAPS_BY_STAGE: Mapping[str, Mapping[str, frozenset[str]]] = {
    FRONTEND_ROUTES_STAGE: FRONTEND_CALL_GAPS,
    route_strings.STAGE: ROUTE_STRING_GAPS,
}


def orphan_gaps(data: Mapping[str, object]) -> OrphanGaps:
    """`OrphanGaps` from a routes result's diagnostics and limitations, plus
    one for the backend-only routes listed apart because a string names them.
    """
    found: list[Gap] = []
    reported = [
        *cast("Sequence[ProblemDict]", data.get("diagnostics", [])),
        *cast("Sequence[ProblemDict]", data.get("analysis_limitations", [])),
    ]
    for problem in reported:
        kind = problem.get("kind")
        side = _GAPS_BY_STAGE.get(problem.get("stage") or "", BACKEND_ROUTE_GAPS)
        if kind in side:
            prefix = cast("str | None", problem.get("prefix")) if kind == "unresolved_include" else None
            found.append(Gap(_gap_row(problem), side[kind], prefix))
    if named := len(cast("Sequence[object]", data.get("backend_only_string_referenced") or ())):
        row: GapRow = {
            "kind": "backend_only_string_referenced",
            "file": None,
            "line": None,
            "message": f"{named} route(s) with no caller are listed apart because a string names them",
        }
        found.append(Gap(row, frozenset({NAMED_APART})))
    return OrphanGaps(tuple(found))


@dataclass(frozen=True)
class RouteQuery:
    path: str | None
    handler: str | None
    frontend_func: str | None
    match: str

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "handler": self.handler, "frontend_func": self.frontend_func, "match": self.match}


class ShownSummary(TypedDict):
    """``RoutesSummary`` as `route_match` shows it: a count taken from a frontend that was not analyzed is None."""

    backend_routes: int
    library_routes: int
    matched_library_routes: int | None
    frontend_calls: int | None
    matched_routes: int | None
    matched_calls: int | None
    match_rows: int | None
    backend_only: int | None
    backend_only_string_referenced: int | None
    frontend_only: int | None
    test_calls_skipped: int | None
    coverage_pct: float | None


@dataclass(frozen=True)
class RouteSummary:
    """Coverage summary (no query given)."""

    summary: ShownSummary
    complete: bool
    frontend_problem: str | None
    gaps: OrphanGaps = field(default_factory=OrphanGaps)
    relevance: Relevance = field(default_factory=Relevance)


@dataclass(frozen=True)
class RouteMatches:
    query: RouteQuery
    matches: Page[MatchRow]
    gaps: OrphanGaps = field(default_factory=OrphanGaps)
    relevance: Relevance = field(default_factory=Relevance)


@dataclass(frozen=True)
class RouteOrphans:
    """No matched pair, but unmatched routes or calls fit the query."""

    query: RouteQuery
    backend: Page[MatchBackendSide]
    frontend: Page[MatchFrontendSide]
    gaps: OrphanGaps = field(default_factory=OrphanGaps)
    string_referenced: Page[StringReferencedRow] = field(
        default_factory=lambda: Page(cast("list[StringReferencedRow]", []), 0, 0)
    )
    relevance: Relevance = field(default_factory=Relevance)


@dataclass(frozen=True)
class RouteNoMatch:
    query: RouteQuery
    hints: list[str]
    gaps: OrphanGaps = field(default_factory=OrphanGaps)
    relevance: Relevance = field(default_factory=Relevance)


@dataclass(frozen=True)
class RouteFrontendMissing:
    """A query when the frontend was not analyzed: the backend routes that fit
    it, with no claim either way about their frontend consumers.
    """

    query: RouteQuery
    backend: Page[MatchBackendSide]
    frontend_problem: str
    gaps: OrphanGaps = field(default_factory=OrphanGaps)
    relevance: Relevance = field(default_factory=Relevance)


def _frontend_paths(f: MatchFrontendSide, match: str) -> tuple[str, ...]:
    # The raw source text only makes sense for a substring search.
    return (f["path"], f["raw_path"]) if match == "contains" else (f["path"],)


def _orphan_matches_backend(r: MatchBackendSide | BackendRouteRow, query: RouteQuery) -> bool:
    # Filters combine with AND, like the matched-pair filter; an orphan list is
    # only consulted for a filter that names its side.
    if query.handler is None and query.path is None:
        return False
    if query.handler is not None and r["handler"] != query.handler:
        return False
    return query.path is None or path_matches(query.path, r["path"], match=query.match)


def _orphan_matches_frontend(c: MatchFrontendSide, query: RouteQuery) -> bool:
    if query.frontend_func is None and query.path is None:
        return False
    if query.frontend_func is not None and c["function"] != query.frontend_func:
        return False
    return query.path is None or path_matches(query.path, *_frontend_paths(c, query.match), match=query.match)


RouteMatchResult = RouteSummary | RouteMatches | RouteOrphans | RouteNoMatch | RouteFrontendMissing


def route_match(
    data: Mapping[str, object],
    *,
    path: str | None,
    handler: str | None,
    frontend_func: str | None,
    match: str,
    limit: int | None,
    conditions: Conditions | None = None,
) -> RouteMatchResult:
    """Pairs that fit the query, else the orphans that fit it, else hints.

    Without an analyzed frontend there are no pairs and every backend route
    would look like an orphan, so the backend routes that fit are returned as
    such and every frontend-derived count is None.
    """
    unavailable = frontend_unavailable_diagnostic(data)
    if not path and not handler and not frontend_func:
        return _route_summary(data, unavailable, conditions)
    query = RouteQuery(path=path, handler=handler, frontend_func=frontend_func, match=match)
    gaps = orphan_gaps(data)
    if unavailable is not None:
        backend = [cast("MatchBackendSide", r) for r in _live_routes(data) if _orphan_matches_backend(r, query)]
        shown = page(backend, limit)
        kinds = {ROUTE_LIST} if shown.items else {ROUTE_LIST, ROUTE_MISSING}
        paths = _asked(query, [r["path"] for r in backend])
        return RouteFrontendMissing(
            query=query,
            backend=shown,
            frontend_problem=frontend_problem_text(unavailable),
            gaps=gaps.about(paths),
            relevance=scoped(data, route_scope(data, kinds, shown.items, paths=paths), conditions),
        )
    pairs = [m for m in cast("RoutesResult", data)["matches"] if _pair_matches(m, query)]
    if pairs:
        shown = page(pairs, limit)
        rows = _backend_rows(data, (m["backend"] for m in shown.items))
        frontend_files = {m["frontend"]["file"] for m in shown.items}
        paths = _asked(query, [m["backend"]["path"] for m in pairs])
        found = scoped(data, route_scope(data, {ROUTE}, rows, frontend_files, paths), conditions)
        return RouteMatches(query=query, matches=shown, gaps=gaps.about(paths), relevance=found)
    lists = cast("RoutesResult", data)
    backend_orphans = [r for r in lists["backend_only"] if _orphan_matches_backend(r, query)]
    named_orphans = [r for r in lists["backend_only_string_referenced"] if _orphan_matches_backend(r, query)]
    frontend_orphans = [c for c in lists["frontend_only"] if _orphan_matches_frontend(c, query)]
    if backend_orphans or named_orphans or frontend_orphans:
        backend_page, named_page = page(backend_orphans, limit), page(named_orphans, limit)
        frontend_page = page(frontend_orphans, limit)
        rows = _backend_rows(data, [*backend_page.items, *named_page.items])
        files = {c["file"] for c in frontend_page.items}
        paths = _asked(query, [r["path"] for r in (*backend_orphans, *named_orphans, *frontend_orphans)])
        return RouteOrphans(
            query=query,
            backend=backend_page,
            frontend=frontend_page,
            gaps=gaps.about(paths),
            string_referenced=named_page,
            relevance=scoped(data, route_scope(data, {ROUTE_LIST}, rows, files, paths), conditions),
        )
    paths = _asked(query, [])
    missing = scoped(data, route_scope(data, {ROUTE_MISSING}, (), paths=paths), conditions)
    return RouteNoMatch(
        query=query, hints=_route_no_match_hints(data, query), gaps=gaps.about(paths), relevance=missing
    )


def _asked(query: RouteQuery, found: Sequence[str]) -> list[str] | None:
    """The paths a path query is about, for an unresolved include's prefix to be checked against: the paths
    found, or the asked path itself when nothing was found and it is exact. None for a query that names no
    path, and for a loose one, whose path may be any part of a route's, so that a route the analysis does not
    see could fit the query whatever the routes found say.
    """
    if query.path is None or query.match != "exact":
        return None
    return list(found) or [query.path]


def _route_summary(
    data: Mapping[str, object], unavailable: Mapping[str, object] | None, conditions: Conditions | None = None
) -> RouteSummary:
    summary: dict[str, object] = dict(cast("RoutesResult", data)["summary"])
    if unavailable is not None:
        summary.update(dict.fromkeys(FRONTEND_SUMMARY_KEYS))
    return RouteSummary(
        summary=cast("ShownSummary", summary),
        complete=cast("RoutesResult", data)["complete"],
        frontend_problem=frontend_problem_text(unavailable) if unavailable else None,
        gaps=orphan_gaps(data),
        relevance=scoped(data, route_scope(data, {ROUTE_LIST}, ()), conditions),
    )


def _pair_matches(m: MatchRow, query: RouteQuery) -> bool:
    """Every given filter must fit the pair (AND)."""
    b, f = m["backend"], m["frontend"]
    if query.path and not path_matches(query.path, b["path"], *_frontend_paths(f, query.match), match=query.match):
        return False
    if query.handler and b["handler"] != query.handler:
        return False
    return not query.frontend_func or f["function"] == query.frontend_func


def _live_routes(data: Mapping[str, object]) -> list[BackendRouteRow]:
    """The routes the repository defines and the ones installed code adds."""
    routes = cast("RoutesResult", data)
    return [*routes["backend_routes"], *routes.get("library_routes", ())]


def _route_no_match_hints(data: Mapping[str, object], query: RouteQuery) -> list[str]:
    known_handlers = [r["handler"] for r in _live_routes(data)]
    known_funcs = [c["function"] for c in cast("RoutesResult", data)["frontend_calls"] if c["function"]]
    return no_match_hints(
        query.path,
        query.match,
        [
            unknown_name_hint("handler", query.handler, known_handlers),
            unknown_name_hint("frontend function", query.frontend_func, known_funcs),
            slash_hint(query.path, query.match, (r["path"] for r in _live_routes(data))),
        ],
    )


@dataclass(frozen=True)
class UnmatchedRoutes:
    """Orphans per requested side; a side that was not requested is None.
    ``string_referenced`` holds the backend-only routes some string names.
    """

    side: str
    backend: Page[MatchBackendSide] | None
    frontend: Page[MatchFrontendSide] | None
    gaps: OrphanGaps = field(default_factory=OrphanGaps)
    string_referenced: Page[StringReferencedRow] | None = None
    relevance: Relevance = field(default_factory=Relevance)


def route_unmatched(
    data: Mapping[str, object], *, side: str, limit: int | None, conditions: Conditions | None = None
) -> UnmatchedRoutes:
    backend = named = None
    if side in ("backend", "both"):
        backend = page(list(cast("RoutesResult", data)["backend_only"]), limit)
        named = page(list(cast("RoutesResult", data)["backend_only_string_referenced"]), limit)
    frontend = page(list(cast("RoutesResult", data)["frontend_only"]), limit) if side in ("frontend", "both") else None
    shown = [*(backend.items if backend else ()), *(named.items if named else ())]
    files = {c["file"] for c in frontend.items} if frontend else set()
    calls = [c["path"] for c in cast("RoutesResult", data)["frontend_only"]] if side in ("frontend", "both") else []
    scope = route_scope(data, {ROUTE_LIST}, _backend_rows(data, shown), files, calls if side == "frontend" else None)
    return UnmatchedRoutes(
        side=side,
        backend=backend,
        frontend=frontend,
        gaps=orphan_gaps(data).narrowed(
            {"frontend_only": calls},
            {"frontend_only": [c["path"] for c in cast("RoutesResult", data)["frontend_calls"]]},
        ),
        string_referenced=named,
        relevance=scoped(data, scope, conditions),
    )


@dataclass(frozen=True)
class JsxUsageResult:
    component: str
    usages: Page[Any]
    file_count: int
    root: str
    include_self_close: bool
    include_tests: bool
    problems: list[ProblemDict]
    complete: bool

    @property
    def analysis(self) -> dict[str, Any]:
        diagnostics = [p for p in self.problems if p.get("category")]
        limitations = [p for p in self.problems if not p.get("category")]
        return {"complete": self.complete, "diagnostics": diagnostics, "analysis_limitations": limitations}

    @property
    def relevance(self) -> Relevance:
        scope = AnswerScope(frozenset({JSX_USAGE}), files=frozenset(u.file for u in self.usages.items))
        return relevance_of(scope, self.analysis["analysis_limitations"])


def problem_dicts(items: Iterable[Any]) -> list[ProblemDict]:
    """Problems as JSON dicts; analyzer JSON already holds dicts."""
    return cast("list[ProblemDict]", [dict(p.as_dict()) if isinstance(p, problems.Problem) else dict(p) for p in items])


def jsx_usages(
    component_name: str,
    usages: Sequence[Any],
    *,
    limit: int | None,
    root: str,
    include_self_close: bool,
    include_tests: bool,
    found_problems: Iterable[Any] = (),
) -> JsxUsageResult:
    rows = problem_dicts(found_problems)
    return JsxUsageResult(
        component=component_name,
        usages=page(list(usages), limit),
        file_count=len({u.file for u in usages}),
        root=root,
        include_self_close=include_self_close,
        include_tests=include_tests,
        problems=rows,
        complete=not any(p.get("category") for p in rows),
    )


@dataclass(frozen=True)
class SymbolRow:
    candidate: Any  # symbol_resolve.SymbolCandidate
    file_hint_match: bool


@dataclass(frozen=True)
class SymbolResolution:
    name: str
    side: str
    kind: str | None
    file_hint: str | None
    candidates: Page[SymbolRow]
    complete: bool
    problems: list[ProblemDict] = field(default_factory=list)
    frontend_problem: str | None = None

    @property
    def analysis(self) -> dict[str, Any]:
        diagnostics = [p for p in self.problems if p.get("category")]
        limitations = [p for p in self.problems if not p.get("category")]
        return {"complete": self.complete, "diagnostics": diagnostics, "analysis_limitations": limitations}

    @property
    def relevance(self) -> Relevance:
        scope = AnswerScope(frozenset({SYMBOL}), files=frozenset(row.candidate.file for row in self.candidates.items))
        return relevance_of(scope, self.analysis["analysis_limitations"])


def _problem_text(problem: object) -> str | None:
    if problem is None:
        return None
    if isinstance(problem, str):
        return problem
    message = getattr(problem, "message", None)
    fix = getattr(problem, "fix", None)
    if message and fix:
        return f"{message}. Fix: {fix}"
    return str(message or problem)


class FoundSymbols(Protocol):
    """What `symbol_resolution` reads of a `symbol_resolve.SymbolResult`."""

    @property
    def candidates(self) -> Sequence[SymbolCandidate]: ...
    @property
    def complete(self) -> object: ...
    @property
    def problems(self) -> Sequence[object]: ...
    @property
    def frontend_problem(self) -> object: ...


def symbol_resolution(
    name: str,
    result: FoundSymbols,
    *,
    side: str,
    kind: str | None,
    file_hint: str | None,
    limit: int | None,
) -> SymbolResolution:
    """``result`` is a `symbol_resolve.SymbolResult`: candidates, complete,
    problems and frontend_problem (set when ``side="both"`` lost the frontend).
    """
    candidates = list(result.candidates)
    visible, omitted = bounded(candidates, limit)
    rows = [SymbolRow(c, bool(file_hint) and file_hint_matches(c.file, file_hint)) for c in visible]
    frontend_problem = _problem_text(result.frontend_problem)
    return SymbolResolution(
        name=name,
        side=side,
        kind=kind,
        file_hint=file_hint,
        candidates=Page(rows, len(candidates), omitted),
        complete=bool(result.complete) and frontend_problem is None,
        problems=problem_dicts(result.problems),
        frontend_problem=frontend_problem,
    )


@dataclass(frozen=True)
class ProtocolEntry:
    """A Protocol with its members (``protocol_match.ProtocolMember``, nearest declaration first). ``open``
    says why its members may be more than these, as ``ProtocolSpec.open`` does.
    """

    rec: Any  # protocol_match.ClassRec
    type_params: tuple[str, ...]
    members: tuple[Any, ...]
    open: str = ""


@dataclass(frozen=True)
class ProtocolFound:
    """What the runtime found for a `protocol_implementers` question. ``status`` is ``listing`` (no
    Protocol named), ``found``, ``ambiguous``, ``not_found`` or ``not_a_protocol``; ``candidates`` are the
    classes the name picks for the last two of those that list any.
    """

    status: str
    protocol: ProtocolEntry | None = None
    candidates: tuple[Any, ...] = ()
    suggestions: tuple[str, ...] = ()
    implementers: Any = None  # protocol_match.Implementers
    listing: tuple[ProtocolEntry, ...] = ()
    problems: tuple[Any, ...] = ()


def class_order(rec: ClassRec) -> tuple[bool, str, int]:
    """Repository classes before test classes, then by file and line."""
    return (is_test_path(rec.file), rec.file, rec.line)


def listed_protocols(records: Iterable[Any], file_hint: str | None) -> list[Any]:
    """Every Protocol of ``records`` (``protocol_match.ClassRec``) in a file ``file_hint`` matches."""
    found = [rec for rec in records if rec.protocol and (not file_hint or file_hint_matches(rec.file, file_hint))]
    return sorted(found, key=class_order)


def named_classes(records: Iterable[Any], name: str, file_hint: str | None) -> tuple[list[Any], list[Any]]:
    """The Protocols and the other classes ``name`` names, as a bare name, a qualname or a
    ``module:qualname`` id, in files ``file_hint`` matches.
    """
    named = sorted(
        (
            rec
            for rec in records
            if name in (rec.name, rec.qualname, rec.id) and (not file_hint or file_hint_matches(rec.file, file_hint))
        ),
        key=class_order,
    )
    # A skill's example class of the same name does not make the application's ambiguous.
    named = [rec for rec in named if not in_dot_dir(rec.file)] or named
    return [rec for rec in named if rec.protocol], [rec for rec in named if not rec.protocol]


def protocol_suggestions(records: Iterable[Any], name: str) -> list[str]:
    return close_names(name.rpartition(":")[2], (rec.name for rec in records if rec.protocol))


@dataclass(frozen=True)
class ProtocolListing:
    protocols: Page[ProtocolEntry]
    file_hint: str | None
    problems: list[ProblemDict] = field(default_factory=list)

    @property
    def analysis(self) -> dict[str, Any]:
        return _protocol_analysis(self.problems)

    @property
    def relevance(self) -> Relevance:
        files = frozenset(entry.rec.file for entry in self.protocols.items)
        return relevance_of(AnswerScope(frozenset({PROTOCOL}), files=files), self.analysis["analysis_limitations"])


@dataclass(frozen=True)
class ProtocolAnswer:
    """One Protocol's answer, each list paged by the same ``limit``. ``need`` is the listing threshold:
    how many of its members a class must define to be listed as a near miss or undecided; ``explicit``
    counts the explicit implementers among all of them.
    """

    query: str
    file_hint: str | None
    status: str
    protocol: ProtocolEntry | None
    candidates: list[Any]
    suggestions: list[str]
    implementers: Page[Any]
    extending: Page[Any]
    undecided: Page[Any]
    near_misses: Page[Any]
    need: int
    explicit: int = 0
    problems: list[ProblemDict] = field(default_factory=list)

    @property
    def analysis(self) -> dict[str, Any]:
        return _protocol_analysis(self.problems)

    @property
    def omitted(self) -> int:
        return sum(p.omitted for p in (self.implementers, self.extending, self.undecided, self.near_misses))

    @property
    def relevance(self) -> Relevance:
        rows = [*self.implementers.items, *self.extending.items, *self.undecided.items, *self.near_misses.items]
        files = {verdict.cls.file for verdict in rows}
        if self.protocol is not None:
            files.add(self.protocol.rec.file)
        scope = AnswerScope(frozenset({PROTOCOL}), files=frozenset(files))
        return relevance_of(scope, self.analysis["analysis_limitations"])


def _protocol_analysis(found: list[ProblemDict]) -> dict[str, Any]:
    diagnostics = [p for p in found if p.get("category")]
    limitations = [p for p in found if not p.get("category")]
    return {"complete": not diagnostics, "diagnostics": diagnostics, "analysis_limitations": limitations}


def protocol_implementers(
    query: str | None, found: ProtocolFound, *, file_hint: str | None, limit: int | None
) -> ProtocolListing | ProtocolAnswer:
    """``found`` paged by ``limit``, which applies to each list on its own."""
    found_problems = problem_dicts(found.problems)
    if query is None:
        return ProtocolListing(page(list(found.listing), limit), file_hint, found_problems)
    lists = found.implementers
    members = len(found.protocol.members) if found.protocol is not None else 0
    return ProtocolAnswer(
        query=query,
        file_hint=file_hint,
        status=found.status,
        protocol=found.protocol,
        candidates=list(found.candidates),
        suggestions=list(found.suggestions),
        implementers=page(list(lists.implementers) if lists else [], limit),
        extending=page(list(lists.extending) if lists else [], limit),
        undecided=page(list(lists.undecided) if lists else [], limit),
        near_misses=page(list(lists.near_misses) if lists else [], limit),
        need=listing_threshold(members),
        explicit=sum(1 for verdict in (lists.implementers if lists else ()) if verdict.match == "explicit"),
        problems=found_problems,
    )


@dataclass(frozen=True)
class NavResult:
    """A navigation answer and how much of it to list. ``limit`` counts files (callers in the
    callers view); None lists everything.
    """

    answer: Any  # nav.NavAnswer
    limit: int | None
    framework: Framework | None = None

    @property
    def analysis(self) -> dict[str, Any]:
        """``complete`` is true only when every place that spells the name is a proven reference:
        false with any site not proven, not checked or of another definition, with a file that was
        not read, with anything else the engine could not look at, and for an engine failure. The
        limitations are the symbol index's and those that can change the framework lines.
        """
        found = problem_dicts(self.answer.problems)
        diagnostics = [p for p in found if p.get("category")]
        answer = self.answer
        complete = not (
            diagnostics or answer.residuals or answer.unread or answer.unchecked or answer.status == "not_proven"
        )
        limitations = [p for p in found if not p.get("category")]
        if self.framework is not None:
            limitations.extend(cast("ProblemDict", dict(lim)) for lim in self.framework.limitations)
        return {"complete": complete, "diagnostics": diagnostics, "analysis_limitations": limitations}


def symbol_refs(answer: nav.NavAnswer, *, limit: int | None, framework: Framework | None = None) -> NavResult:
    """``answer`` is a `nav.NavAnswer`."""
    return NavResult(answer, limit, framework)


def sites_by_file(sites: Iterable[Any]) -> list[tuple[str, list[int]]]:
    """``nav.Site`` rows as (file, lines), the file with the most sites first."""
    by_file: dict[str, list[int]] = {}
    for site in sites:
        by_file.setdefault(site.file, []).append(site.line)
    return sorted(((file, sorted(lines)) for file, lines in by_file.items()), key=lambda row: (-len(row[1]), row[0]))


PYTHON_SUFFIXES = (".py", ".pyi")
# The most functions around matched calls `route_match consumers=true` follows, earlier pairs included.
CONSUMER_WRAPPERS = 10


@dataclass(frozen=True)
class Guarded:
    """A dependency and the routes it guards, as `di_reverse` counts them: ``via`` is its breakdown
    of how the routes get the dependency (``direct``, ``route decorator``, ``router``, ``app``,
    ``transitive``), sorted by label.
    """

    dep_id: str
    label: str
    file: str | None
    line: int | None
    routes: int
    via: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class DependencyLines:
    """A dependency target and its proven sites by what they are: in a route handler's ``Depends`` or
    its decorator's ``dependencies=[…]`` (the DI model's direct and route-decorator uses), in the
    signature of a dependency that has it as a sub-dependency (each with the sites in it), in a
    router or app ``dependencies=[…]`` list, or a module-level alias (``_space = target``, with the
    routes of its file that use it through the alias).
    """

    guarded: Guarded
    handler_sites: int
    handler_routes: int
    through: tuple[tuple[Guarded, int], ...]
    router_sites: tuple[tuple[str, int], ...]
    aliases: tuple[tuple[str, str, int, int], ...] = ()


@dataclass(frozen=True)
class RouteLine:
    """A route the target handles or calls. ``calls``: the frontend calls matched exactly to a route
    the target handles, None when they were not counted; ``more_possible``: the calls that may reach
    it besides (possible pairs, and those a hole holding its literal sends to it,
    `CompiledRoutes.readings`).
    """

    method: str
    path: str
    handler: str
    file: str
    line: int
    mount: str | None = None
    possible: str | None = None
    calls: int | None = None
    more_possible: int = 0


@dataclass(frozen=True)
class Framework:
    """The framework lines of a proven navigation answer. ``not_checked`` names each side that could
    not be joined, with its cause; ``limitations`` are the analysis limitations that can change these
    lines, by U17's relevance rule.
    """

    dependencies: tuple[DependencyLines, ...] = ()
    handles: tuple[RouteLine, ...] = ()
    calls: tuple[RouteLine, ...] = ()
    not_checked: tuple[str, ...] = ()
    limitations: tuple[Mapping[str, object], ...] = ()
    phrases: tuple[str | None, ...] = ()


# A model, the text of why it could not be read, or None when the config has no such analysis.
Model = Mapping[str, object] | str | None


def is_python(target: nav.Target) -> bool:
    return target.file.endswith(PYTHON_SUFFIXES)


def dependency_ids(di: Mapping[str, object], target: nav.Target) -> list[str]:
    """The DI model's dependency targets defined where ``target`` is."""
    return sorted(
        dep_id
        for dep_id, info in cast("DiResult", di)["dependency_functions"].items()
        if (info.get("file"), info.get("line")) == (target.file, target.line)
    )


def handled_routes(di: Mapping[str, object], target: nav.Target) -> list[DiRoute]:
    """The live routes whose handler ``target`` is."""
    return [r for r in cast("DiResult", di)["routes"] if (r["file"], r["line"]) == (target.file, target.line)]


def _guarded(
    di: Mapping[str, object], dep_id: str, labels: Mapping[str, str], conditions: Conditions
) -> tuple[Guarded, Relevance]:
    usage = di_reverse(di, dep_id, limit=0, conditions=conditions)
    assert isinstance(usage, DependencyUsage)
    group = usage.groups[0]
    info = cast("DiResult", di)["dependency_functions"][dep_id]
    guarded = Guarded(
        dep_id,
        labels.get(dep_id, dep_id),
        info.get("file"),
        info.get("line"),
        group.route_count,
        tuple(sorted(group.via_counts.items())),
    )
    return guarded, usage.relevance


_HANDLER_VIAS = ("direct", "route decorator")
_LAYER_VIAS = ("router", "app")


def _dependency_lines(
    di: Mapping[str, object],
    dep_id: str,
    sites: Sequence[nav.Site],
    enclosing: Mapping[tuple[str, int, int], nav.Enclosing],
    conditions: Conditions,
) -> tuple[DependencyLines, Relevance]:
    """``enclosing``: where each site (file, line, column) sits, a `nav.Enclosing`; a site of a file
    that was not read is absent, and nothing is said about it.
    """
    functions = cast("DiResult", di)["dependency_functions"]
    labels = dep_labels(functions)
    guarded, relevance = _guarded(di, dep_id, labels, conditions)
    declared: dict[tuple[str, int], set[tuple[object, ...]]] = {}
    layers: set[tuple[str, int]] = set()
    aliased: dict[tuple[str, str], set[tuple[object, ...]]] = {}
    for r in cast("DiResult", di)["routes"]:
        for d in r["deps"]:
            if d["id"] != dep_id:
                continue
            if d["via"] in _HANDLER_VIAS:
                declared.setdefault((d["file"], d["line"]), set()).add(_row_key(r))
            elif d["via"] in _LAYER_VIAS:
                layers.add((d["file"], d["line"]))
            if d.get("alias"):
                aliased.setdefault((d["file"], d["alias"]), set()).add(_row_key(r))
    holders = {
        (info["file"], info["line"]): other
        for other, info in functions.items()
        if info.get("file") and info.get("line") and dep_id in info.get("sub_deps", ())
    }
    handler_sites = 0
    handled: set[tuple[object, ...]] = set()
    through: dict[str, int] = {}
    router_sites: set[tuple[str, int]] = set()
    aliases: set[tuple[str, str, int, int]] = set()
    for site in sites:
        where = enclosing.get((site.file, site.line, site.column))
        if where is None:
            continue
        place = (site.file, site.line)
        if place in declared:
            handler_sites += 1
            handled.update(declared[place])
        elif not where.definitions:
            if place in layers:
                router_sites.add(place)
            elif where.binds is not None and (using := aliased.get((site.file, where.binds))):
                aliases.add((where.binds, site.file, site.line, len(using)))
        elif where.header:
            holder = next((h for line in where.definitions if (h := holders.get((site.file, line)))), None)
            if holder is not None:
                through[holder] = through.get(holder, 0) + 1
    via = [(_guarded(di, other, labels, conditions)[0], count) for other, count in through.items()]
    via.sort(key=lambda item: (-item[0].routes, item[0].label))
    lines = DependencyLines(
        guarded, handler_sites, len(handled), tuple(via), tuple(sorted(router_sites)), tuple(sorted(aliases))
    )
    return lines, relevance


def _frontend_problem(routes: Mapping[str, object]) -> str | None:
    diag = frontend_unavailable_diagnostic(routes)
    return None if diag is None else frontend_problem_text(diag)


def _same_route(a: MatchBackendSide, b: DiRoute) -> bool:
    return (a["method"], a["path"], a["file"], a["line"]) == (b["method"], b["path"], b["file"], b["line"])


@dataclass(frozen=True)
class Wrapper:
    """A frontend function that holds matched calls, by where its name is written."""

    function: str
    file: str
    line: int
    column: int


class CallIndex:
    """The frontend calls behind the routes JSON's pairs. A pair names its call by file, line, method
    and path, so calls that share all four (`{ a: () => api.get("/x"), b: () => api.get("/x") }`)
    are one pair's calls together.
    """

    def __init__(self, routes: Mapping[str, object]) -> None:
        self._calls: dict[tuple[str, int, str, str], list[FrontendCallRow]] = {}
        for c in cast("RoutesResult", routes)["frontend_calls"]:
            self._calls.setdefault((c["file"], c["line"], c["method"], c["path"]), []).append(c)

    def _of(self, m: MatchRow) -> list[FrontendCallRow]:
        f = m["frontend"]
        return self._calls.get((f["file"], f["line"], f["method"], f["path"]), [])

    def keys(self, m: MatchRow) -> set[tuple[str, int, int]]:
        return {(c["file"], c["line"], c["column"]) for c in self._of(m)}

    def holder(self, m: MatchRow) -> Wrapper | str:
        """The function that holds pair ``m``'s call, or why there is none to name."""
        held = {(c["function"], c["file"], c.get("name_line"), c.get("name_column")) for c in self._of(m)}
        if len(held) != 1:
            return "calls in two functions share this line and path, so they cannot be told apart"
        function, file, line, column = held.pop()
        if not function:
            return "the call is not inside a named function"
        if line is None or column is None:
            if function == "default":
                return "the function's name is not written in the source (`export default`)"
            if "." in function or "[" in function:
                return "the function is assigned to a member, which the checker cannot name"
            return "the function is assigned to a name declared elsewhere, which the checker cannot name"
        return Wrapper(function, file, line, column)


def _holds(target: nav.Target, m: MatchRow, calls: CallIndex) -> bool:
    """Whether the frontend call of pair ``m`` is in the body of ``target``: the
    function that holds it has its name where the target's is.
    """
    held = calls.holder(m)
    return isinstance(held, Wrapper) and (held.file, held.line, held.column) == (
        target.file,
        target.line,
        target.column,
    )


def framework(
    answer: nav.NavAnswer,
    *,
    di: Model,
    routes: Model,
    enclosing: Mapping[tuple[str, int, int], nav.Enclosing],
    conditions: Conditions,
) -> Framework:
    """The framework lines of ``answer``, a proven `nav.NavAnswer`: for a Python target the DI model
    knows as a dependency, the routes it guards and what its sites are; for a route handler, its
    routes and their matched frontend calls; for a TypeScript target, the routes of the matched calls
    in its body. Each line joins the answer's proven sites with a model's own answer.
    """
    target = answer.target
    if target is None:
        return Framework()
    dependencies: list[DependencyLines] = []
    handles: list[RouteLine] = []
    calls: list[RouteLine] = []
    notes: list[str] = []
    relevances: list[Relevance] = []
    if is_python(target):
        if isinstance(di, str):
            return Framework(not_checked=(f"FastAPI lines: {di}",))
        if di is None:
            return Framework()
        for dep_id in dependency_ids(di, target):
            lines, relevance = _dependency_lines(di, dep_id, answer.sites, enclosing, conditions)
            dependencies.append(lines)
            relevances.append(relevance)
        handled = handled_routes(di, target)
        if handled:
            found = scoped(di, route_scope(di, {ROUTE}, handled, paths=[r["path"] for r in handled]), conditions)
            relevances.append(found)
            unread = routes if isinstance(routes, str) else (_frontend_problem(routes) if routes is not None else None)
            if unread is not None:
                notes.append(f"frontend calls: {unread}")
            index = CallIndex(routes) if isinstance(routes, Mapping) and unread is None else None
            for route in handled:
                exact: set[tuple[str, int, int]] | None = None
                maybe: set[tuple[str, int, int]] = set()
                if index is not None and isinstance(routes, Mapping):
                    exact = set()
                    for m in cast("RoutesResult", routes)["matches"]:
                        if _same_route(m["backend"], route):
                            (exact if m["confidence"] == "exact" else maybe).update(index.keys(m))
                    for m in cast("RoutesResult", routes)["earlier_matches"]:
                        if _same_route(m["backend"], route):
                            maybe.update(index.keys(m))
                handles.append(
                    RouteLine(
                        route["method"],
                        route["path"],
                        route["handler"],
                        route["file"],
                        route["line"],
                        mount=found.mount_text(route),
                        calls=None if exact is None else len(exact),
                        more_possible=len(maybe - (exact or set())),
                    )
                )
    elif isinstance(routes, str):
        notes.append(f"route lines: {routes}")
    elif routes is not None:
        if (unread := _frontend_problem(routes)) is not None:
            notes.append(f"route lines: {unread}")
        else:
            index = CallIndex(routes)
            pairs = cast("RoutesResult", routes)
            inside = [m for m in pairs["matches"] if _holds(target, m, index)]
            inside += [{**m, "confidence": "possible"} for m in pairs["earlier_matches"] if _holds(target, m, index)]
            backends = _backend_rows(routes, [m["backend"] for m in inside])
            paths = [b["path"] for b in backends]
            found = scoped(routes, route_scope(routes, {ROUTE}, backends, {target.file}, paths), conditions)
            relevances.append(found)
            seen: set[tuple[object, ...]] = set()
            for m, row in zip(inside, backends, strict=True):
                b = m["backend"]
                key = (b["method"], b["path"], b["file"], b["line"], m["confidence"])
                if key in seen:
                    continue
                seen.add(key)
                possible = m["reason"] if m["confidence"] == "possible" else None
                calls.append(
                    RouteLine(
                        b["method"], b["path"], b["handler"], b["file"], b["line"], found.mount_text(row), possible
                    )
                )
    limitations: dict[tuple[object, ...], tuple[Mapping[str, object], str | None]] = {}
    for relevance in relevances:
        for i, (lim, flag) in enumerate(zip(relevance.limitations, relevance.flags, strict=True)):
            if flag:
                limitations.setdefault(
                    (lim.get("kind"), lim.get("file"), lim.get("line")), (lim, relevance.phrases.get(i))
                )
    return Framework(
        tuple(dependencies),
        tuple(handles),
        tuple(calls),
        tuple(notes),
        tuple(lim for lim, _ in limitations.values()),
        tuple(phrase for _, phrase in limitations.values()),
    )


@dataclass(frozen=True)
class Consumers:
    """Who uses the functions around a `route_match` answer's pairs. ``earlier``: the pairs that fit
    the query and that the answer leaves out for an exact one, although a hole holding the route's
    literal reaches it (`CompiledRoutes.readings`), with ``relevance`` for their routes; ``calls``
    names the function of each pair; ``answers``: the functions followed (the first
    `CONSUMER_WRAPPERS` the pairs name, in order), each with its `nav.NavAnswer` in the callers view;
    ``not_checked``: why none was followed.
    """

    earlier: tuple[MatchRow, ...] = ()
    relevance: Relevance = field(default_factory=Relevance)
    calls: CallIndex | None = None
    answers: Mapping[Wrapper, Any] = field(default_factory=dict)
    not_checked: str | None = None
    # How many pairs and earlier pairs the reply shows, decided before following (`presenters.followed_functions`).
    fits: tuple[int, int] | None = None

    def holder(self, m: MatchRow) -> Wrapper | str | None:
        return None if self.calls is None else self.calls.holder(m)


def consumers_plan(
    result: RouteMatchResult, data: Mapping[str, object], conditions: Conditions | None = None
) -> Consumers:
    """The consumers of ``result`` before any function is followed."""
    query = getattr(result, "query", None)
    if query is None:
        return Consumers()
    earlier = [m for m in cast("RoutesResult", data)["earlier_matches"] if _pair_matches(m, query)]
    rows = _backend_rows(data, (m["backend"] for m in earlier))
    files = {m["frontend"]["file"] for m in earlier}
    relevance = scoped(data, route_scope(data, {ROUTE}, rows, files, [b["path"] for b in rows]), conditions)
    return Consumers(tuple(earlier), relevance, CallIndex(data))


@dataclass(frozen=True)
class RegistryMatch:
    """A registry entry (`registries.Entry`) and how it matched the key asked: ``exact``, ``pattern``, or None
    in a listing.
    """

    entry: Any
    match: str | None


@dataclass(frozen=True)
class KeySuggestion:
    """A close key; ``undecided`` when only a class that may not implement the Protocol holds it."""

    key: str
    undecided: bool


@dataclass(frozen=True)
class RegistryAnswer:
    """A `registry_lookup` answer. ``status`` is ``summary`` (no key, no registry: ``registries`` only),
    ``listing`` (a registry and no key: its entries and unresolved bindings), ``found`` (an entry's key is the
    key asked), ``pattern_only`` (only patterns can spell it) or ``not_found``. ``registries`` are the
    `registries.Resolved` in scope, each with every binding; ``entries`` and ``unresolved`` are paged by the
    same ``limit``, test files last.
    """

    status: str
    query: str | None
    registry: str | None
    registries: list[Any]
    entries: Page[RegistryMatch]
    unresolved: Page[Any]
    suggestions: list[KeySuggestion] = field(default_factory=list)
    problems: list[ProblemDict] = field(default_factory=list)

    @property
    def not_searched(self) -> list[Any]:
        """The registries in scope whose entry names nothing usable, so nothing of theirs is listed."""
        return [found for found in self.registries if found.checked.error is not None]

    @property
    def analysis(self) -> dict[str, Any]:
        diagnostics = [p for p in self.problems if p.get("category")]
        limitations = [p for p in self.problems if not p.get("category")]
        complete = not diagnostics and not self.not_searched
        return {"complete": complete, "diagnostics": diagnostics, "analysis_limitations": limitations}

    @property
    def omitted(self) -> int:
        return self.entries.omitted + self.unresolved.omitted

    @property
    def relevance(self) -> Relevance:
        files = {m.entry.provider.file for m in self.entries.items} | {u.file for u in self.unresolved.items}
        scope = AnswerScope(frozenset({REGISTRY}), files=frozenset(files))
        return relevance_of(scope, self.analysis["analysis_limitations"])


def registry_lookup(
    key: str | None, registry: str | None, found: registries.Answer, *, limit: int | None
) -> RegistryAnswer:
    """``found`` (a `registries.Answer`) narrowed to ``registry`` and ``key``. An entry holds ``key`` when its key
    equals it or its pattern can spell it; an unresolved binding may hold it unless its key is proven to be
    another.
    """
    from stack_intel.registries import key_match

    scope = [r for r in found.registries if registry is None or r.checked.registry.name == registry]
    found_problems = problem_dicts(found.problems)
    if key is None and registry is None:
        return RegistryAnswer("summary", None, None, scope, page([], 0), page([], 0), problems=found_problems)
    matches: list[RegistryMatch] = []
    unresolved: list[Any] = []
    for resolved in scope:
        for entry in resolved.entries:
            match = key_match(entry, key) if key is not None else None
            if key is None or match is not None:
                matches.append(RegistryMatch(entry, match))
        unresolved.extend(u for u in resolved.unresolved if key is None or u.key in (None, key))
    matches.sort(key=lambda m: m.entry.is_test)
    unresolved.sort(key=lambda u: u.is_test)
    suggestions: list[KeySuggestion] = []
    if key is None:
        status = "listing"
    elif any(m.match == "exact" for m in matches):
        status = "found"
    elif matches:
        status = "pattern_only"
    else:
        status = "not_found"
        proven = {e.key for r in scope for e in r.entries if e.key is not None}
        undecided = {u.key for r in scope for u in r.unresolved if u.key is not None} - proven
        suggestions = [KeySuggestion(k, k in undecided) for k in close_names(key, proven | undecided)]
    return RegistryAnswer(
        status, key, registry, scope, page(matches, limit), page(unresolved, limit), suggestions, found_problems
    )
