"""JSON shapes shared by producers and consumers.

- DI JSON v3 (``di_map.build_di``) and routes JSON v3 (``route_map.build_routes``);
- the error codes and fields of the body every MCP tool returns on failure;
- the TypeScript helper's ``facts`` and ``routes`` protocol messages.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from stack_intel.backend_model import (
    DepKind,
    DepMarker,
    DepVia,
    IncludeModelKind,
    Library,
    MountSite,
    MountState,
    RouteKind,
)

SCHEMA_VERSION = 3
FACTS_SCHEMA = 1


class DiagnosticBase(TypedDict):
    kind: str
    category: Literal["content_lost", "resolver"]
    stage: str
    step: str | None
    file: str | None
    line: int | None
    message: str


class DiagnosticDict(DiagnosticBase, total=False):
    exception: str  # exception type name
    likely_cause: str
    missing: str  # frontend_unavailable: the missing path, when one is known
    fix: str  # frontend_unavailable: what to do about it
    problem: str  # frontend_unavailable: the cause code (helper_failed, frontend_not_found, no_clients, a probe code)


class LimitationDict(TypedDict):
    kind: str
    stage: str
    file: str | None
    line: int | None
    message: str
    fix: NotRequired[str]  # what removes the limitation, when one thing does
    # unresolved_include: the full path prefix of the routes it would add; asgi_mount: the path it is mounted at;
    # None when any part is not known
    prefix: NotRequired[str | None]
    static_files: NotRequired[bool]  # asgi_mount: the mounted app is StaticFiles, which adds no route
    may_mount: NotRequired[bool]  # opaque_router_call: the code calls mount or a Starlette registration


ErrorCode = Literal[
    "invalid_argument",
    "invalid_root",
    "runtime_incompatible",
    "analysis_failed",
    "frontend_unavailable",
    "not_configured",
    "not_analysed",
    "internal_error",
]

# Extra fields per error code; a trailing "?" marks an optional field.
# `presenters.error_body` builds every error body from this table.
ERROR_FIELDS: dict[ErrorCode, tuple[str, ...]] = {
    "invalid_argument": ("argument", "value", "allowed?"),
    "invalid_root": ("root",),
    "runtime_incompatible": ("running", "required"),
    "analysis_failed": ("analyzer", "step", "missing?"),
    "frontend_unavailable": ("missing", "fix", "problem"),
    "not_configured": ("tables", "config", "fix"),
    "not_analysed": (),
    "internal_error": ("tool",),
}


ProblemDict = DiagnosticDict | LimitationDict


class DiApp(TypedDict):
    id: str
    redirect_slashes: bool
    # The FastAPI version the configured ``backend.lock`` locks, and the include_router model it
    # gives: "copy" (up to 0.136, an include copies the router's routes when it
    # runs), "live" (0.137 and later, it serves routes added later too) or
    # "unknown" (``include_model_reason`` says why).
    fastapi_version: str | None
    include_model: IncludeModelKind
    include_model_reason: str | None


class LibraryRow(TypedDict):
    """Where installed code defines a callable, from the library capture."""

    dist: str
    version: str
    file: str  # relative to the distribution's install directory
    line: int


class MountSiteRow(TypedDict):
    """A place that decides whether a conditional or deferred route runs (``backend_model.MountSite``)."""

    file: str
    line: int
    why: NotRequired[str]  # a site that defers the route: why the code there may run later or never


def mount_site_rows(sites: tuple[MountSite, ...]) -> list[MountSiteRow]:
    return [
        {"file": s.file, "line": s.line, "why": s.why} if s.why else {"file": s.file, "line": s.line} for s in sites
    ]


def library_row(library: Library | None) -> LibraryRow | None:
    if library is None:
        return None
    return {"dist": library.dist, "version": library.version, "file": library.file, "line": library.line}


def library_text(library: LibraryRow) -> str:
    return f"{library['dist']} {library['version']} {library['file']}:{library['line']}"


def target_where(entry: Mapping[str, Any]) -> str | None:
    """Where a dependency target is defined: its file and line, the definition a library capture
    recorded, or for an installed callable the analysis knows without a capture (an instance of a
    FastAPI security class), the module that defines it. None when the target is unresolved.
    """
    if entry.get("file"):
        return f"{entry['file']}:{entry['line']}"
    if entry.get("library"):
        return library_text(entry["library"])
    if entry.get("kind") == "library":
        return f"installed {entry['module']}"
    return None


def route_where(row: Mapping[str, Any]) -> str:
    """``file:line`` of a route row, and for a route installed code defines, where it does:
    ``backend/app/main.py:170 · fastapi-users 15.0.5 fastapi_users/router/users.py:46``.
    """
    where = f"{row['file']}:{row['line']}"
    library = row.get("library")
    return f"{where} · {library_text(library)}" if library else where


class DiDependencyFunction(TypedDict):
    id: str
    name: str
    module: str
    qualname: str
    kind: DepKind
    file: str | None
    line: int | None
    sub_deps: list[str]
    transitive_deps: list[str]
    aliases: list[str]
    # Only for an ``external`` kind: the expression the module-level name is assigned.
    bound_to: NotRequired[str]
    # An ``external`` the library capture fills: the id FastAPI reports for what it is bound to.
    runtime_id: NotRequired[str]
    # An ``unresolved`` target that names a callable of installed code: its dotted name.
    external: NotRequired[str]
    # A ``library`` target, or an ``external`` the capture fills: the definition of the installed callable.
    library: NotRequired[LibraryRow]


class DiDepRow(TypedDict):
    id: str
    display: str
    via: DepVia
    param: str | None
    alias: str | None
    marker: DepMarker
    file: str
    line: int


class DiRoute(TypedDict):
    method: str
    path: str
    kind: RouteKind
    handler: str
    handler_id: str
    file: str
    line: int
    mount: MountState
    # Empty for a static route; see ``backend_model.LiveRoute.sites``.
    mount_sites: list[MountSiteRow]
    order: int
    # Installed code defines the handler: ``file``/``line`` are then the include_router call that mounts it.
    library: LibraryRow | None
    chain: list[str]
    app_deps: list[str]
    router_deps: list[str]
    decorator_deps: list[str]
    direct_deps: list[str]
    deps: list[DiDepRow]
    all_deps: list[str]


class DiRouter(TypedDict):
    id: str
    file: str
    line: int
    kind: Literal["APIRouter", "FastAPI"]
    prefix: str | None
    prefix_resolved: bool
    deps: list[str]
    mounted: bool


class DiSummary(TypedDict):
    routes: int
    http: int
    websocket: int
    dependency_functions: int
    files_scanned: int


class DiLibrary(TypedDict):
    """What of the library capture the analysis applied."""

    file: str
    includes: int
    routes: int
    dependencies: int


class DiResult(TypedDict):
    schema_version: Literal[3]
    complete: bool
    diagnostics: list[DiagnosticDict]
    analysis_limitations: list[LimitationDict]
    app: DiApp
    library: DiLibrary | None
    dependency_functions: dict[str, DiDependencyFunction]
    routes: list[DiRoute]
    unmounted_routes: list[DiRoute]
    routers: list[DiRouter]
    reverse_index: dict[str, list[str]]
    summary: DiSummary


FrontendCallKind = Literal["call", "options", "instance", "global", "method", "websocket", "builder"]
FrontendMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "WS", "UNKNOWN"]
Confidence = Literal["exact", "possible"]
UrlOrigin = Literal["literal", "const", "builder", "conditional", "prop_flow"]
MatchReason = Literal[
    "literal",
    "param",
    "literal_on_param",
    "hole_on_literal",
    "mixed_segment",
    "trailing_hole",
    "multi_segment_hole",
    "method_unknown",
    "redirect",
    "prop_flow",
    "starlette_version",
]


class BackendRouteRow(TypedDict):
    method: str
    path: str
    kind: RouteKind
    handler: str
    handler_id: str
    file: str
    line: int
    mount: MountState
    mount_sites: list[MountSiteRow]  # as in ``DiRoute``
    order: int
    library: LibraryRow | None  # as in ``DiRoute``


class FrontendCallRow(TypedDict):
    method: FrontendMethod
    path: str
    raw_path: str
    kind: FrontendCallKind
    client: str | None
    builder: str | None
    function: str | None
    file: str
    line: int
    def_line: int | None
    # Where `function`'s name is written (1-based, code points); None without a name node.
    name_line: int | None
    name_column: int | None
    column: int
    confidence: Confidence
    origin: UrlOrigin
    is_test: bool
    # The name the call is made by, as written (`rawFetch`, `api.apiJson`'s
    # `apiJson`, `"apiJson"`), else the first name in the callee (`axios` of
    # `axios[method]`), and where it starts: a member call split over lines puts
    # it below `line`. None for WebSocket strings, whose `column` is the URL
    # expression's start.
    callee: str | None
    callee_line: int | None
    callee_column: int | None  # 1-based, in code points, on `callee_line`


class MatchBackendSide(TypedDict):
    method: str
    path: str
    handler: str
    file: str
    line: int
    library: LibraryRow | None
    # On an uncalled route: the places that name it without requesting it.
    mentions: NotRequired[list[StringSiteDict]]


class MatchFrontendSide(TypedDict):
    method: FrontendMethod
    path: str
    raw_path: str
    function: str | None
    file: str
    line: int
    def_line: int | None
    client: str | None


class MatchRow(TypedDict):
    backend: MatchBackendSide
    frontend: MatchFrontendSide
    confidence: Confidence
    reason: MatchReason


BackendOnlyRow = MatchBackendSide
FrontendOnlyRow = MatchFrontendSide
# A route in any of the lists DI and routes JSON hold.
RouteRow = DiRoute | BackendRouteRow | MatchBackendSide


class StringSiteDict(TypedDict):
    file: str
    line: int
    kind: Literal["path", "prefix", "name"]  # whole path, static prefix, or url_for(<handler>)


class StringReferencedRow(MatchBackendSide):
    """A backend-only route some string names (`route_strings`): a candidate, never a confirmed orphan."""

    strings: list[StringSiteDict]


class RoutesSummary(TypedDict):
    # Routes the repository defines; the ones installed code adds are counted apart
    # (``library_routes``), and neither coverage nor ``backend_only`` involves them.
    backend_routes: int
    library_routes: int
    matched_library_routes: int
    frontend_calls: int
    matched_routes: int
    matched_calls: int
    match_rows: int
    backend_only: int  # no caller and no string that could send a request
    backend_only_string_referenced: int
    frontend_only: int
    test_calls_skipped: int
    coverage_pct: float | None  # None whenever complete is False


class RoutesResult(TypedDict):
    schema_version: Literal[3]
    complete: bool
    app: DiApp
    diagnostics: list[DiagnosticDict]
    analysis_limitations: list[LimitationDict]
    backend_routes: list[BackendRouteRow]
    library_routes: list[BackendRouteRow]
    frontend_calls: list[FrontendCallRow]
    matches: list[MatchRow]
    # Possible pairs `matches` leaves out for an exact one at a route registered after theirs.
    earlier_matches: list[MatchRow]
    backend_only: list[BackendOnlyRow]
    backend_only_string_referenced: list[StringReferencedRow]
    frontend_only: list[FrontendOnlyRow]
    unmounted_routes: list[BackendRouteRow]
    summary: RoutesSummary


FileStatus = Literal[
    "ok",
    "read_failed",
    "decode_failed",
    "parse_failed",
    "extract_failed",
]
TsDeclKind = Literal[
    "function",
    "component",
    "const",
    "variable",
    "class",
    "method",
    "interface",
    "type_alias",
    "enum",
    "namespace",
]
TsDeclScope = Literal["module", "namespace", "class", "object", "local"]


class FactsRequest(TypedDict):
    protocol: Literal[1]
    mode: Literal["facts"]
    typescript_dir: str
    files: list[str]  # absolute paths
    snippet_max: int
    signature_max: int


class SyntaxErrorJson(TypedDict):
    line: int
    column: int  # 1-based, in code points
    message: str


class JsxElementJson(TypedDict):
    tag: str
    line: int
    column: int
    kind: Literal["open", "self_close"]
    parent: str | None
    snippet: str


class TsDeclJson(TypedDict):
    name: str
    kind: TsDeclKind
    line: int
    end_line: int
    column: int
    scope: TsDeclScope
    container: str | None
    exported: bool
    signature: str


class FactsFileJson(TypedDict):
    """One file of a ``facts`` response.

    ``status`` is ``read_failed`` when the file could not be read, ``parse_failed``
    when the TypeScript parser itself threw (no tree, so no facts), and
    ``extract_failed`` when an extractor threw on the parsed tree; ``error`` then
    holds the message. ``decode_failed`` means bytes that are not UTF-8 were
    read as U+FFFD; the facts come from that text and ``error`` names the byte.
    Syntax errors leave ``status`` at ``ok``: the facts come from TypeScript's
    recovered tree and ``syntax_errors`` counts them.
    """

    path: str  # as given in the request
    status: FileStatus
    error: str | None
    syntax_errors: int
    first_syntax_error: SyntaxErrorJson | None
    elements: list[JsxElementJson]
    decls: list[TsDeclJson]


class FactsResponse(TypedDict):
    protocol: Literal[1]
    mode: Literal["facts"]
    typescript_version: str
    facts_schema: Literal[1]
    files: list[FactsFileJson]


class RoutesRequestFile(TypedDict):
    path: str
    is_test: bool


class RoutesLimits(TypedDict):
    max_url_variants: int
    max_eval_depth: int


class RoutesRequest(TypedDict):
    protocol: Literal[1]
    mode: Literal["routes"]
    typescript_dir: str
    frontend_root: str
    tsconfig: str | None
    files: list[RoutesRequestFile]
    clients: list[dict[str, object]]  # config.ClientSpec.as_request()
    builder_modules: list[str]
    packages: list[str]
    websocket_marker: str
    limits: RoutesLimits


class UrlTextPart(TypedDict):
    text: str


class UrlHolePart(TypedDict):
    hole: Literal["param", "query", "unknown"]
    expr: str


class UrlVariantJson(TypedDict):
    parts: list[UrlTextPart | UrlHolePart]
    confidence: Confidence
    origin: UrlOrigin
    via: list[str]


class RoutesCallJson(TypedDict):
    file: str
    line: int
    column: int
    is_test: bool
    kind: FrontendCallKind
    client: str | None
    builder: str | None
    function: str | None
    def_line: int | None
    name_line: int | None
    name_column: int | None
    method: FrontendMethod
    method_source: Literal["default", "init", "member", "unresolved"]
    urls: list[UrlVariantJson]
    raw: str
    callee: str | None  # the callee name as written; None for WebSocket strings
    callee_line: int | None
    callee_column: int | None  # 1-based, in code points, on `callee_line`


class RoutesWriteJson(TypedDict):
    member: str
    file: str
    line: int
    how: NotRequired[Literal["unrun", "late"]]


class RoutesUnresolvedJson(TypedDict):
    file: str
    line: int
    column: int
    client: str
    reason: Literal[
        "url_not_static",
        "url_not_path",
        "url_written",
        "url_assigned",
        "url_behind_path",
        "client_reference_not_called",
        "fetch_uncertain",
        "instance_base_unknown",
        "spread_arguments",
        "options_not_object",
        "client_not_resolved",
        "client_ambiguous",
        "client_subclassed",
        "dynamic_member",
        "base_path_missing",
    ]
    text: str
    written: NotRequired[RoutesWriteJson]
    base_path: NotRequired[str]  # base_path_missing: the value to add, where all of it is known
    paths_differ: NotRequired[bool]  # base_path_missing: the client's ways put different paths, so none fits


class RoutesLimitationJson(TypedDict):
    kind: str
    file: str
    line: int
    message: str


class RoutesFileFailedJson(TypedDict):
    """A file whose calls were lost, or only partly read.

    ``step`` is ``read file`` (unreadable), ``read tsconfig`` (the tsconfig
    could not be read or parsed; ``file`` is the tsconfig), ``decode file``
    (bytes that are not UTF-8, read as U+FFFD), ``parse file`` (TypeScript
    syntax errors; the file is still analyzed from the recovered tree) or
    ``extract calls`` (an exception while reading the file's calls).
    """

    file: str
    step: str
    message: str


class RoutesParseFailedJson(RoutesFileFailedJson, total=False):
    # "parse_failed": the parser or binder threw on the file, so it was left
    # out of the program entirely (step "parse file").
    kind: Literal["parse_failed"]


class RoutesConfigFileJson(TypedDict):
    path: str
    sha256: str | None  # null: not found or unreadable


class RoutesConfigProbeJson(TypedDict):
    path: str
    kind: Literal["file", "directory"]
    exists: bool


class RoutesConfigLinkJson(TypedDict):
    path: str
    target: str  # `path` itself where no link leads elsewhere, or nothing is there


class RoutesConfigReadsJson(TypedDict):
    files: list[RoutesConfigFileJson]
    probes: list[RoutesConfigProbeJson]
    links: NotRequired[list[RoutesConfigLinkJson]]


class RoutesWrapperJson(TypedDict):
    """A wrapper of a client the helper proved, answered to ``propose_wrappers``."""

    file: str
    export: str
    member: str | None
    kind: str
    url_arg: int
    init_arg: int | None
    default_method: str
    base_path: str
    url_property: str | None  # the property of the object at ``url_arg`` the URL is read from
    method_property: str | None
    nested_method: bool  # ``method_property`` holds the init, not the method
    via: list[str]
    inners: list[tuple[str, str, str | None]]  # file, export and member of each wrapper it goes through
    line: int
    endpoint_calls: int
    where_missing: bool  # ``base_path`` is added only to a URL that lacks it
    based_lines: list[int]  # of its requests whose URL starts with the server's address
    server_env: str | None  # the environment variable the server's address is read from
    server_origin: str | None  # written as its fallback; "" for the page's own, None where nothing says it


class RoutesServerJson(TypedDict):
    """What the ``baseURL`` of a configured instance names, answered to ``propose_wrappers``."""

    path: str
    variables: list[str]
    hosts: list[str]


class RoutesTemplateJson(TypedDict):
    export: str
    member: str
    url_arg: int
    init_arg: int
    default_method: str
    field: str


class RoutesRefusedJson(TypedDict):
    file: str
    line: int
    name: str
    why: str
    hand: NotRequired[bool]
    template: NotRequired[RoutesTemplateJson]
    replaced: NotRequired[bool]


class RoutesSiteJson(TypedDict):
    file: str
    line: int


class RoutesFetchSiteJson(RoutesSiteJson):
    unsure: bool  # what is called may also be something else


class RoutesResponse(TypedDict):
    """The ``routes`` response.

    ``missing_client_modules`` holds ``"<module>"`` for a configured client
    module that is not in the program, or ``"<module>#<export>"`` when the
    module exists but does not declare that client (``"lib/api.ts#apiJson"``).
    Calls in files sent with ``is_test: true`` are returned with ``is_test``
    set; the consumer leaves them out of matching. ``config_reads`` records what
    the compiler looked up to build the options and the program and to resolve
    the modules (the tsconfig, its ``extends`` chain, ``package.json`` files,
    every file or directory lookup and where each link led), or is null
    when the TypeScript package has no host filesystem API. ``program_reads`` holds
    every file of the program, a listed one by the path of the request, with a
    digest only where its bytes on disk are the text the compiler holds.
    """

    protocol: Literal[1]
    mode: Literal["routes"]
    typescript_version: str
    calls: list[RoutesCallJson]
    unresolved: list[RoutesUnresolvedJson]
    limitations: list[RoutesLimitationJson]
    missing_client_modules: list[str]
    client_names: list[str]
    # Each call that is or may be of the configured global ``fetch``, where it is written.
    fetch_sites: list[RoutesFetchSiteJson]
    files_failed: list[RoutesFileFailedJson | RoutesParseFailedJson]
    config_reads: RoutesConfigReadsJson | None
    program_reads: RoutesConfigReadsJson
    timings_ms: dict[str, int]
    # Only in the answer to ``propose_wrappers``.
    wrappers: NotRequired[list[RoutesWrapperJson]]
    refused_wrappers: NotRequired[list[RoutesRefusedJson]]
    unproven_patches: NotRequired[list[RoutesSiteJson]]
    # For each entry of ``clients``, in the request's order.
    instance_servers: NotRequired[list[RoutesServerJson | None]]
