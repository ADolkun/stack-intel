"""A limitation is shown with an answer only when it can affect that answer.

Covers the relevance table (`queries.RELEVANT_KINDS`), what the source says
about a conditional mount (`limitation_sites`), the limitations line, the
not-found wording, the JSON `relevant` flag, `status` and the CLI banners.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp_fixtures import (
    FakeAnalyzers,
    backend_side,
    dep,
    di_result,
    di_route,
    frontend_side,
    make_repo,
    make_runtime,
    match,
    routes_result,
    use,
    write,
)

from stack_intel import di_map, limitation_sites, presenters, problems, queries, route_map
from stack_intel import server as mcp_server

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

MAIN_FILE = "backend/service_backend/main.py"
AGENTS_FILE = "backend/service_backend/agents.py"
BILLING_FILE = "backend/service_backend/billing.py"
ITEMS_FILE = "backend/service_backend/items.py"
AGENTS_PATH = "/agents/{agent_id}/chat"

# The shape of an app that mounts an optional feature behind an environment flag.
MAIN = textwrap.dedent(
    """\
    import os

    app = FastAPI()
    app.include_router(items_router)

    if os.getenv("AGENTS_ENABLED", "false").strip().lower() in ("1", "true"):
        from service_backend.agents import router as agents_router
        app.include_router(agents_router)

    if os.getenv("BILLING_ENABLED"):
        from service_backend.billing import router as billing_router
        app.include_router(billing_router)
    """
)


def lim(kind: str, file: str | None, line: int | None, message: str = "m") -> dict[str, Any]:
    return dict(problems.limitation(kind, stage="router_graph", file=file, line=line, message=message).as_dict())


MOUNT_LIMITATIONS = [
    lim("conditional_import", MAIN_FILE, 7, "service_backend.agents is imported under a branch"),
    lim("conditional_router_mount", MAIN_FILE, 8, "app.include_router(agents_router) runs under a branch"),
    lim("conditional_import", MAIN_FILE, 11, "service_backend.billing is imported under a branch"),
    lim("conditional_router_mount", MAIN_FILE, 12, "app.include_router(billing_router) runs under a branch"),
    lim("unresolved_http_method", "frontend/lib/other.ts", 3, "a method is not a literal"),
]


def j(text: str) -> dict:
    return json.loads(text)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    fakes = FakeAnalyzers()
    repo = make_repo(tmp_path / "repo")
    write(repo / MAIN_FILE, MAIN)
    monkeypatch.setattr(mcp_server, "runtime", make_runtime(repo, fakes))
    return SimpleNamespace(fakes=fakes, repo=repo)


def _app(server: SimpleNamespace, limitations: list[dict[str, Any]] = MOUNT_LIMITATIONS) -> None:
    """Routes of the app above: one under each flag and one that is always mounted."""
    pairs = [
        match(
            backend_side("POST", AGENTS_PATH, "chat", file=AGENTS_FILE, line=34),
            frontend_side("POST", AGENTS_PATH, "send"),
        ),
        match(
            backend_side("POST", "/billing/pay", "pay", file=BILLING_FILE, line=20),
            frontend_side("POST", "/billing/pay", "pay"),
        ),
        match(
            backend_side("GET", "/items", "list_items", file=ITEMS_FILE, line=10),
            frontend_side("GET", "/items", "list"),
        ),
    ]
    routes = routes_result(pairs, limitations=limitations)
    for row in routes["backend_routes"]:
        row["mount"] = "conditional" if row["file"] in (AGENTS_FILE, BILLING_FILE) else "static"
    server.fakes.routes = routes
    rows = [
        di_route(
            "chat", AGENTS_PATH, method="POST", file=AGENTS_FILE, line=34, deps=[use("m:guard", "guard", "direct")]
        ),
        di_route("pay", "/billing/pay", method="POST", file=BILLING_FILE, line=20),
        di_route("list_items", "/items", file=ITEMS_FILE, line=10),
    ]
    rows[0]["mount"] = rows[1]["mount"] = "conditional"
    rows[0]["chain"] = ["service_backend.main:app", "service_backend.agents:router"]
    rows[1]["chain"] = ["service_backend.main:app", "service_backend.billing:router"]
    server.fakes.di = di_result([dep("m:guard")], rows, limitations=limitations)


# ── The table ────────────────────────────────────────────────────────────


def test_every_limitation_kind_has_a_row_and_every_row_a_kind() -> None:
    assert set(queries.RELEVANT_KINDS) == set(problems.LIMITATION_KINDS)
    types = {
        queries.ROUTE,
        queries.ROUTE_LIST,
        queries.ROUTE_MISSING,
        queries.DEPENDENCY,
        queries.REVERSE_DEPENDENCY,
        queries.SYMBOL,
        queries.JSX_USAGE,
        queries.DOCS,
    }
    assert all(row <= types for row in queries.RELEVANT_KINDS.values())


def test_every_finding_that_moves_a_route_figure_is_shown_with_route_lists() -> None:
    gap_kinds = {*queries.BACKEND_ROUTE_GAPS, *queries.FRONTEND_CALL_GAPS, *queries.ROUTE_STRING_GAPS}
    for kind in gap_kinds & set(problems.LIMITATION_KINDS):
        assert queries.ROUTE_LIST in queries.RELEVANT_KINDS[kind], kind


def test_a_kind_missing_from_the_table_is_shown_with_every_answer() -> None:
    unknown = {"kind": "a_kind_added_later", "stage": "x", "file": "backend/x.py", "line": 3, "message": "m"}
    for answer_type in (queries.ROUTE, queries.ROUTE_LIST, queries.SYMBOL, queries.JSX_USAGE, queries.DOCS):
        shown = queries.relevant_limitations(queries.AnswerScope(frozenset({answer_type})), [unknown])
        assert shown == [unknown], answer_type


def test_an_unknown_kind_is_flagged_relevant_in_the_json(server: SimpleNamespace) -> None:
    server.fakes.di = di_result(
        [dep("m:guard")],
        limitations=[{"kind": "a_kind_added_later", "stage": "x", "file": None, "line": None, "message": "m"}],
    )
    payload = j(mcp_server.di_deps(output_format="json"))
    assert [(x["kind"], x["relevant"]) for x in payload["analysis_limitations"]] == [("a_kind_added_later", True)]


def test_a_found_route_is_not_affected_by_includes_it_is_not_under() -> None:
    row = di_route("list_items", "/items", file=ITEMS_FILE, line=10)
    include = lim("unresolved_include", MAIN_FILE, 4)
    scope = queries.AnswerScope(frozenset({queries.ROUTE}), routes=(row,))
    assert queries.relevant_limitations(scope, [include]) == []
    missing = queries.AnswerScope(frozenset({queries.ROUTE_MISSING}))
    assert queries.relevant_limitations(missing, [include]) == [include]


def test_a_limitation_on_the_routes_own_declaration_belongs_to_it() -> None:
    route = di_route("a", "/a", file=ITEMS_FILE, line=40, deps=[use("m:guard", "guard", "direct")])
    route["deps"][0]["file"], route["deps"][0]["line"] = ITEMS_FILE, 20
    own = lim("unresolved_route_methods", ITEMS_FILE, 20)
    decorated = lim("unresolved_route_methods", ITEMS_FILE, 38)
    far = lim("unresolved_route_methods", ITEMS_FILE, 12)
    elsewhere = lim("unresolved_route_methods", "backend/service_backend/other.py", 38)
    data = {"routes": [route], "routers": []}
    scope = queries.route_scope(data, {queries.ROUTE}, [route])
    assert queries.relevant_limitations(scope, [own, decorated, far, elsewhere]) == [own, decorated]


# ── What the source says about a conditional mount ───────────────────────


def _sites(tmp_path: Path, source: str, *limitations: dict[str, Any]) -> limitation_sites.Sites:
    write(tmp_path / "app.py", textwrap.dedent(source))
    return limitation_sites.read_sites(tmp_path, limitations)


def test_a_mount_reads_its_flag_and_its_module_from_the_source(tmp_path: Path) -> None:
    write(tmp_path / "main.py", MAIN)
    wanted = [lim("conditional_router_mount", "main.py", 8), lim("conditional_import", "main.py", 7)]
    sites = limitation_sites.read_sites(tmp_path, wanted)
    assert sites[("main.py", 8)] == limitation_sites.Site(
        "AGENTS_ENABLED", ("service_backend.agents", "service_backend.agents.router")
    )
    assert sites[("main.py", 7)].modules == ("service_backend.agents", "service_backend.agents.router")


def test_a_file_that_is_not_there_leaves_the_limitation_without_detail(tmp_path: Path) -> None:
    assert limitation_sites.read_sites(tmp_path, [lim("conditional_router_mount", "main.py", 8)]) == {}


@pytest.mark.parametrize(
    ("test", "expected"),
    [
        ('os.environ.get("FLAG") == "1"', "FLAG"),
        ('os.environ["FLAG"]', "FLAG"),
        ("getenv('A') and os.getenv('B')", "A and B"),
        ("settings.agents_enabled", "settings.agents_enabled"),
        ("settings.debug and os.getenv('FLAG')", "settings.debug and os.getenv('FLAG')"),
        ("sys.platform == 'darwin'", "sys.platform == 'darwin'"),
    ],
)
def test_a_condition_is_the_variables_it_reads_or_the_test_itself(tmp_path: Path, test: str, expected: str) -> None:
    sites = _sites(
        tmp_path,
        f"""\
        if {test}:
            app.include_router(r)
        """,
        lim("conditional_router_mount", "app.py", 2),
    )
    assert sites[("app.py", 2)].condition == expected


def test_the_else_branch_negates_and_nested_branches_combine(tmp_path: Path) -> None:
    sites = _sites(
        tmp_path,
        """\
        if os.getenv("A"):
            pass
        else:
            if settings.b:
                app.include_router(r)
        """,
        lim("conditional_router_mount", "app.py", 5),
    )
    assert sites[("app.py", 5)].condition == "not A and settings.b"


def test_a_long_condition_is_cut_and_a_try_alone_names_none(tmp_path: Path) -> None:
    long_test = " and ".join(f"settings.flag_number_{i}" for i in range(8))
    sites = _sites(
        tmp_path,
        f"""\
        if {long_test}:
            app.include_router(a)
        try:
            app.include_router(b)
        except Exception:
            pass
        """,
        lim("conditional_router_mount", "app.py", 2),
        lim("conditional_router_mount", "app.py", 4),
    )
    cut = sites[("app.py", 2)].condition
    assert cut is not None and cut.endswith("…") and len(cut) == 60
    assert sites[("app.py", 4)].condition is None


def test_an_included_name_resolves_to_the_module_it_was_imported_from(tmp_path: Path) -> None:
    sites = _sites(
        tmp_path,
        """\
        from pkg import api
        from pkg.web import router as web_router
        import pkg.admin as admin
        if flag:
            app.include_router(api.router)
            app.include_router(router=web_router)
            app.include_router(admin.router)
            app.include_router(unknown_router)
            app.include_router(make_router())
        """,
        *(lim("conditional_router_mount", "app.py", n) for n in (5, 6, 7, 8, 9)),
    )
    assert sites[("app.py", 5)].modules == ("pkg", "pkg.api")
    assert sites[("app.py", 6)].modules == ("pkg.web", "pkg.web.router")
    assert sites[("app.py", 7)].modules == ("pkg.admin",)
    assert sites[("app.py", 8)].modules == () and sites[("app.py", 9)].modules == ()


def test_a_file_that_does_not_parse_leaves_no_site(tmp_path: Path) -> None:
    assert _sites(tmp_path, "def (:\n", lim("conditional_router_mount", "app.py", 1)) == {}


# ── The reply ────────────────────────────────────────────────────────────


def test_a_route_under_a_conditional_mount_names_its_condition(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.route_match(path=AGENTS_PATH)
    first = text.splitlines()[0]
    assert first.startswith(f"ⓘ may affect this answer: conditional_router_mount at {MAIN_FILE}:8")
    assert "(mounted only when AGENTS_ENABLED)" in first
    assert "BILLING_ENABLED" not in text, "the other flag's mount is not this route's"
    assert len(first) <= presenters.NOTE_CHARS
    assert f"[{AGENTS_FILE}:34]  (mounted only when AGENTS_ENABLED)" in text


def test_the_other_flags_route_names_the_other_condition(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.route_match(path="/billing/pay")
    assert "(mounted only when BILLING_ENABLED)" in text and "AGENTS_ENABLED" not in text


def test_a_route_that_is_always_mounted_has_no_limitation_line(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.route_match(path="/items")
    assert "ⓘ" not in text and "limitation" not in text
    assert text.splitlines()[0] == "GET /items"


def test_a_dependency_chain_names_the_condition_too(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.di_deps(path=AGENTS_PATH)
    assert "(mounted only when AGENTS_ENABLED)" in text.splitlines()[0]
    assert "ⓘ" not in mcp_server.di_deps(path="/items")


def test_a_conditional_route_that_cannot_be_tied_to_a_mount_lists_every_conditional_one(
    server: SimpleNamespace,
) -> None:
    _app(server)
    for data in (server.fakes.di, server.fakes.routes):
        for row in data.get("routes", data.get("backend_routes")):
            if row["path"] == AGENTS_PATH:
                row["file"] = "backend/service_backend/elsewhere.py"
                row["chain"] = ["service_backend.main:app"]
    server.fakes.routes["matches"][0]["backend"]["file"] = "backend/service_backend/elsewhere.py"
    text = mcp_server.route_match(path=AGENTS_PATH)
    first = text.splitlines()[0]
    assert "conditional_router_mount ×2" in first and "conditional_import ×2" in first
    assert "(mounted only when" not in text, "two conditions apply, so none is claimed"
    assert f"[{AGENTS_FILE}" not in text or "mounted conditionally" in text


def test_json_keeps_every_limitation_and_flags_the_relevant_ones(server: SimpleNamespace) -> None:
    _app(server)
    payload = j(mcp_server.route_match(path=AGENTS_PATH, output_format="json"))
    flags = [(x["kind"], x["line"], x["relevant"]) for x in payload["analysis_limitations"]]
    assert flags == [
        ("conditional_import", 7, True),
        ("conditional_router_mount", 8, True),
        ("conditional_import", 11, False),
        ("conditional_router_mount", 12, False),
        ("unresolved_http_method", 3, False),
    ]
    assert payload["complete"] is True


def test_the_line_is_one_line_of_at_most_two_hundred_characters() -> None:
    many = [
        lim(kind, "backend/service_backend/" + "d" * 30 + ".py", n) for n, kind in enumerate(queries.RELEVANT_KINDS)
    ]
    note = presenters.limitations_note(many)
    assert "\n" not in note and len(note) <= presenters.NOTE_CHARS
    assert note.startswith("ⓘ may affect this answer: ") and note.endswith("more in status")
    single = presenters.limitations_note([lim("unresolved_include", "a.py", 1)] * 3, in_status=False)
    assert single == "ⓘ may affect this answer: unresolved_include ×3 at a.py:1, :1, :1"


def test_several_includes_are_one_kind_with_their_places() -> None:
    includes = [lim("unresolved_include", MAIN_FILE, n) for n in (177, 187, 197, 207)]
    note = presenters.limitations_note(includes)
    assert note == f"ⓘ may affect this answer: unresolved_include ×4 at {MAIN_FILE}:177, :187, :197, +1"


# ── Not found ────────────────────────────────────────────────────────────

INCLUDES = [
    lim("unresolved_include", MAIN_FILE, n, "the included router could not be resolved") for n in (177, 187, 197)
]


def test_a_route_that_is_not_found_names_the_includes_that_may_hide_it(server: SimpleNamespace) -> None:
    server.fakes.routes = routes_result([], limitations=[*INCLUDES, lim("unresolved_http_method", "f.ts", 1)])
    text = mcp_server.route_match(handler="me")
    assert text.startswith("No match found for handler=me (match=exact). 3 includes are unresolved")
    assert f"({MAIN_FILE}:177, :187, :197)" in text
    assert "Fix: run stack-intel capture, or set [backend.capture] file to the committed capture." in text
    assert "ⓘ" not in text, "the reply names them already"
    assert [
        x["relevant"] for x in j(mcp_server.route_match(handler="me", output_format="json"))["analysis_limitations"]
    ] == [
        True,
        True,
        True,
        False,
    ]


def test_a_handler_without_a_dependency_chain_names_them_too(server: SimpleNamespace) -> None:
    server.fakes.di = di_result([dep("m:guard")], [di_route("a", "/a")], limitations=INCLUDES[:1])
    text = mcp_server.di_deps(handler="me")
    assert text.startswith("No route found matching handler=me (match=exact). 1 include is unresolved")
    assert "Fix: run stack-intel capture" in text


def test_a_route_that_is_not_found_without_a_hiding_limitation_says_only_that(server: SimpleNamespace) -> None:
    server.fakes.routes = routes_result([], limitations=[lim("unresolved_http_method", "f.ts", 1)])
    text = mcp_server.route_match(handler="me")
    assert "Fix:" not in text and "ⓘ" not in text


# ── Other tools ──────────────────────────────────────────────────────────


def test_di_reverse_shows_what_can_hide_a_user_of_the_dependency(server: SimpleNamespace) -> None:
    server.fakes.di = di_result(
        [dep("m:guard")],
        [di_route("a", "/a", deps=[use("m:guard", "guard", "direct")])],
        limitations=[*INCLUDES, lim("unresolved_dependency", ITEMS_FILE, 4), lim("unresolved_http_method", "f.ts", 1)],
    )
    first = mcp_server.di_reverse("guard").splitlines()[0]
    assert first.startswith("ⓘ may affect this answer: unresolved_include ×3")
    assert "unresolved_dependency" in first and "unresolved_http_method" not in first


def test_symbol_and_jsx_replies_keep_only_what_concerns_them(server: SimpleNamespace) -> None:
    from mcp_fixtures import FakeCandidate, FakeSymbolResult, FakeUsage

    others = [lim("unresolved_include", MAIN_FILE, 4), lim("unresolved_http_method", "frontend/f.ts", 2)]
    server.fakes.symbols = FakeSymbolResult(
        [FakeCandidate("div", "frontend/f.ts", 1, 1, "const", "const div", "typescript")],
        problems=[*others, lim("not_configured", "config.toml", None, "no [backend] table")],
    )
    text = mcp_server.symbol_resolve("div")
    assert text.startswith("ⓘ may affect this answer: unresolved_http_method at frontend/f.ts:2; not_configured")
    server.fakes.usages = [FakeUsage("frontend/f.ts", 5)]
    server.fakes.jsx_problems = others
    jsx = mcp_server.jsx_usage("Widget")
    assert jsx.startswith("ⓘ may affect this answer: unresolved_http_method at frontend/f.ts:2")
    assert "unresolved_include" not in jsx


# ── status ───────────────────────────────────────────────────────────────


def test_status_lists_every_limitation_by_kind(server: SimpleNamespace) -> None:
    _app(server)
    mcp_server.di_deps()
    text = mcp_server.status()
    assert "ⓘ 5 analysis limitation(s), all listed here" in text
    assert f"conditional_import ×2: {MAIN_FILE}:7, :11" in text
    assert f"conditional_router_mount ×2: {MAIN_FILE}:8, :12" in text
    assert "unresolved_http_method ×1: frontend/lib/other.ts:3" in text
    payload = j(mcp_server.status(output_format="json"))
    assert len(payload["analysis_limitations"]) == 5
    assert all(x["relevant"] for x in payload["analysis_limitations"])


# ── The CLI banners ──────────────────────────────────────────────────────


def test_the_dump_banner_leaves_out_what_cannot_affect_the_map() -> None:
    kept = lim("unresolved_include", MAIN_FILE, 4)
    left = lim("frontend_pages_unavailable", None, None, "pages were not read")
    result = di_result([dep("m:guard")], [di_route("a", "/a")], limitations=[kept, left])
    text = di_map.format_text(result)
    assert text.startswith("ⓘ 1 of 2 analysis limitation(s)")
    assert "unresolved_include" in text and "frontend_pages_unavailable" not in text


def test_the_dump_banner_names_a_conditional_mount_only_when_a_route_sits_under_one() -> None:
    mount = lim("conditional_router_mount", MAIN_FILE, 8)
    static = di_result([], [di_route("a", "/a")], limitations=[mount])
    assert "ⓘ" not in di_map.format_text(static)
    row = di_route("a", "/a")
    row["mount"] = "conditional"
    assert "conditional_router_mount" in di_map.format_text(di_result([], [row], limitations=[mount]))


def test_the_routes_dump_banner_uses_the_same_rule(capsys: pytest.CaptureFixture[str]) -> None:
    mount = lim("conditional_router_mount", MAIN_FILE, 8)
    route_map.print_report(routes_result([], limitations=[mount]))
    assert "ⓘ" not in capsys.readouterr().out
    route_map.print_report(routes_result([], limitations=[lim("unplaced_hole_call", "f.ts", 3)]))
    assert "ⓘ 1 analysis limitation(s)" in capsys.readouterr().out
