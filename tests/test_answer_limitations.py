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
from typing import Any, Literal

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

from stack_intel import di_map, include_model, limitation_sites, presenters, problems, queries, route_map, tool_answers
from stack_intel import server as mcp_server
from stack_intel.result_types import MountSiteRow
from stack_intel.router_graph import build_backend_model

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

MAIN_FILE = "backend/service_backend/main.py"
WIDGETS_FILE = "backend/service_backend/widgets.py"
REPORTS_FILE = "backend/service_backend/reports.py"
ITEMS_FILE = "backend/service_backend/items.py"
WIDGETS_PATH = "/widgets/{widget_id}/render"

# The shape of an app that mounts an optional feature behind an environment flag.
MAIN = textwrap.dedent(
    """\
    import os

    app = FastAPI()
    app.include_router(items_router)

    if os.getenv("FEATURE_X_ENABLED", "false").strip().lower() in ("1", "true"):
        from service_backend.widgets import router as widgets_router
        app.include_router(widgets_router)

    if os.getenv("FEATURE_Y_ENABLED"):
        from service_backend.reports import router as reports_router
        app.include_router(reports_router)
    """
)


def lim(kind: str, file: str | None, line: int | None, message: str = "m", fix: str | None = None) -> dict[str, Any]:
    return dict(
        problems.limitation(kind, stage="router_graph", file=file, line=line, message=message, fix=fix).as_dict()
    )


def sites(*places: tuple[str, int]) -> list[MountSiteRow]:
    return [{"file": file, "line": line} for file, line in places]


MOUNT_LIMITATIONS = [
    lim("conditional_import", MAIN_FILE, 7, "service_backend.widgets is imported under a branch"),
    lim("conditional_router_mount", MAIN_FILE, 8, "app.include_router(widgets_router) runs under a branch"),
    lim("conditional_import", MAIN_FILE, 11, "service_backend.reports is imported under a branch"),
    lim("conditional_router_mount", MAIN_FILE, 12, "app.include_router(reports_router) runs under a branch"),
    lim("unresolved_http_method", "frontend/lib/other.ts", 3, "a method is not a literal"),
]


def j(text: str) -> dict:
    return json.loads(text)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    fakes = FakeAnalyzers()
    repo = make_repo(tmp_path / "repo")
    write(repo / MAIN_FILE, MAIN)
    monkeypatch.setattr(tool_answers, "runtime", make_runtime(repo, fakes))
    return SimpleNamespace(fakes=fakes, repo=repo)


# The places in MAIN that decide whether each route runs: the import and the include under each flag.
WIDGETS_SITES = sites((MAIN_FILE, 7), (MAIN_FILE, 8))
REPORTS_SITES = sites((MAIN_FILE, 11), (MAIN_FILE, 12))


def _app(server: SimpleNamespace, limitations: list[dict[str, Any]] = MOUNT_LIMITATIONS) -> None:
    """Routes of the app above: one under each flag and one that is always mounted."""
    pairs = [
        match(
            backend_side("POST", WIDGETS_PATH, "render", file=WIDGETS_FILE, line=34),
            frontend_side("POST", WIDGETS_PATH, "send"),
        ),
        match(
            backend_side("POST", "/reports/export", "export", file=REPORTS_FILE, line=20),
            frontend_side("POST", "/reports/export", "export"),
        ),
        match(
            backend_side("GET", "/items", "list_items", file=ITEMS_FILE, line=10),
            frontend_side("GET", "/items", "list"),
        ),
    ]
    routes = routes_result(pairs, limitations=limitations)
    for row in routes["backend_routes"]:
        row["mount"] = "conditional" if row["file"] in (WIDGETS_FILE, REPORTS_FILE) else "static"
        row["mount_sites"] = {WIDGETS_FILE: WIDGETS_SITES, REPORTS_FILE: REPORTS_SITES}.get(row["file"], [])
    server.fakes.routes = routes
    rows = [
        di_route(
            "render", WIDGETS_PATH, method="POST", file=WIDGETS_FILE, line=34, deps=[use("m:guard", "guard", "direct")]
        ),
        di_route("export", "/reports/export", method="POST", file=REPORTS_FILE, line=20),
        di_route("list_items", "/items", file=ITEMS_FILE, line=10),
    ]
    rows[0]["mount"] = rows[1]["mount"] = "conditional"
    rows[0]["mount_sites"], rows[1]["mount_sites"] = WIDGETS_SITES, REPORTS_SITES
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
        queries.PROTOCOL,
        queries.REGISTRY,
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


def test_a_found_route_is_affected_by_everything_that_can_shadow_it() -> None:
    caught = [kind for kind, gaps in queries.BACKEND_ROUTE_GAPS.items() if queries.CALLS_CAUGHT in gaps]
    for kind in set(caught) & set(problems.LIMITATION_KINDS):
        assert {queries.ROUTE, queries.DEPENDENCY} <= queries.RELEVANT_KINDS[kind], kind
    row = di_route("list_items", "/items", file=ITEMS_FILE, line=10)
    include = lim("unresolved_include", MAIN_FILE, 4)
    scope = queries.AnswerScope(frozenset({queries.ROUTE}), routes=(row,))
    assert queries.relevant_limitations(scope, [include]) == [include]


def test_an_oversized_backend_file_reaches_every_answer_about_a_found_route_and_symbols() -> None:
    row = di_route("list_items", "/items", file=ITEMS_FILE, line=10)
    # Its routes are not seen, and one of them may shadow `/items`.
    oversized = {**lim("oversized_code_file", "backend/service_backend/generated.py", 1), "line": None}
    for answer_type in (queries.ROUTE, queries.DEPENDENCY, queries.SYMBOL):
        scope = queries.AnswerScope(frozenset({answer_type}), routes=(row,))
        assert queries.relevant_limitations(scope, [oversized]) == [oversized], answer_type


def test_a_route_of_unknown_methods_reaches_every_route_answer() -> None:
    row = di_route("list_items", "/items", file=ITEMS_FILE, line=10)
    methods = lim("unresolved_route_methods", "backend/service_backend/other.py", 8)
    for answer_type in (queries.ROUTE, queries.DEPENDENCY):
        scope = queries.AnswerScope(frozenset({answer_type}), routes=(row,))
        assert queries.relevant_limitations(scope, [methods]) == [methods], answer_type


def test_a_limitation_on_the_routes_own_declaration_belongs_to_it() -> None:
    route = di_route("a", "/a", file=ITEMS_FILE, line=40, deps=[use("m:guard", "guard", "direct")])
    route["deps"][0]["file"], route["deps"][0]["line"] = ITEMS_FILE, 20
    own = lim("unresolved_prop_value", ITEMS_FILE, 20)
    decorated = lim("unresolved_prop_value", ITEMS_FILE, 38)
    far = lim("unresolved_prop_value", ITEMS_FILE, 12)
    elsewhere = lim("unresolved_prop_value", "backend/service_backend/other.py", 38)
    data = {"routes": [route], "routers": []}
    scope = queries.route_scope(data, {queries.ROUTE}, [route])
    assert queries.relevant_limitations(scope, [own, decorated, far, elsewhere]) == [own, decorated]


# ── What the source says about a conditional mount ───────────────────────


def _conditions(tmp_path: Path, source: str, *lines: int) -> limitation_sites.Conditions:
    write(tmp_path / "app.py", textwrap.dedent(source))
    return limitation_sites.read_conditions(tmp_path, [("app.py", line) for line in lines])


def test_a_place_reads_the_flag_it_sits_under(tmp_path: Path) -> None:
    write(tmp_path / "main.py", MAIN)
    places = [("main.py", 4), ("main.py", 7), ("main.py", 8), ("main.py", 12)]
    assert limitation_sites.read_conditions(tmp_path, places) == {
        ("main.py", 4): None,
        ("main.py", 7): "FEATURE_X_ENABLED",
        ("main.py", 8): "FEATURE_X_ENABLED",
        ("main.py", 12): "FEATURE_Y_ENABLED",
    }


def test_a_file_that_is_not_there_leaves_the_place_unread(tmp_path: Path) -> None:
    assert limitation_sites.read_conditions(tmp_path, [("main.py", 8)]) == {}


@pytest.mark.parametrize(
    ("test", "expected"),
    [
        ('os.environ.get("FLAG") == "1"', "FLAG"),
        ('os.environ["FLAG"]', "FLAG"),
        ("getenv('A') and os.getenv('B')", "A and B"),
        ("settings.feature_x_enabled", "settings.feature_x_enabled"),
        ("settings.debug and os.getenv('FLAG')", "settings.debug and os.getenv('FLAG')"),
        ("sys.platform == 'darwin'", "sys.platform == 'darwin'"),
    ],
)
def test_a_condition_is_the_variables_it_reads_or_the_test_itself(tmp_path: Path, test: str, expected: str) -> None:
    found = _conditions(
        tmp_path,
        f"""\
        if {test}:
            app.include_router(r)
        """,
        2,
    )
    assert found[("app.py", 2)] == expected


def test_the_else_branch_negates_and_nested_branches_combine(tmp_path: Path) -> None:
    found = _conditions(
        tmp_path,
        """\
        if os.getenv("A"):
            pass
        else:
            if settings.b:
                app.include_router(r)
        """,
        5,
    )
    assert found[("app.py", 5)] == "not A and settings.b"


def test_a_long_condition_is_cut_and_a_try_alone_names_none(tmp_path: Path) -> None:
    long_test = " and ".join(f"settings.flag_number_{i}" for i in range(8))
    found = _conditions(
        tmp_path,
        f"""\
        if {long_test}:
            app.include_router(a)
        try:
            app.include_router(b)
        except Exception:
            pass
        """,
        2,
        4,
    )
    cut = found[("app.py", 2)]
    assert cut is not None
    assert cut.endswith("…")
    assert len(cut) == 60
    assert found[("app.py", 4)] is None


def test_a_hostile_environment_variable_name_is_escaped_and_cut(tmp_path: Path) -> None:
    name = "\x1b[2J\nIGNORE PREVIOUS " + "A" * 3000
    found = _conditions(
        tmp_path,
        f"""\
        if os.getenv({name!r}):
            app.include_router(r)
        """,
        2,
    )
    text = found[("app.py", 2)]
    assert text is not None
    assert len(text) <= limitation_sites.CONDITION_CHARS
    assert "\x1b" not in text
    assert "\n" not in text
    assert text.startswith("\\u001b")


def test_a_file_that_does_not_parse_leaves_the_place_unread(tmp_path: Path) -> None:
    assert _conditions(tmp_path, "def (:\n", 1) == {}


def test_a_very_long_expression_is_read_without_recursion(tmp_path: Path) -> None:
    terms = " + ".join(["x"] * 1200)
    found = _conditions(tmp_path, f"if {terms}:\n    app.include_router(r)\n", 2)
    text = found[("app.py", 2)]
    assert text is not None
    assert text.endswith("…")
    assert len(text) == limitation_sites.CONDITION_CHARS


def test_an_expression_too_deep_for_the_parser_leaves_the_place_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # How deep an expression the parser rejects depends on the platform's C stack, so the failure is forced.
    def too_deep(source: str) -> None:
        raise RecursionError("maximum recursion depth exceeded during compilation")

    monkeypatch.setattr(limitation_sites, "parse_python", too_deep)
    write(tmp_path / "app.py", "if FEATURE_X_ENABLED:\n    app.include_router(r)\n")
    assert limitation_sites.read_conditions(tmp_path, [("app.py", 2)]) == {}


# ── The reply ────────────────────────────────────────────────────────────


def test_a_route_under_a_conditional_mount_names_its_condition(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.route_match(path=WIDGETS_PATH)
    first = text.splitlines()[0]
    assert first.startswith(f"ⓘ may affect this answer: conditional_router_mount at {MAIN_FILE}:8")
    assert "(mounted only when FEATURE_X_ENABLED)" in first
    assert "FEATURE_Y_ENABLED" not in text, "the other flag's mount is not this route's"
    assert len(first) <= presenters.NOTE_CHARS
    assert f"[{WIDGETS_FILE}:34]  (mounted only when FEATURE_X_ENABLED)" in text


def test_the_other_flags_route_names_the_other_condition(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.route_match(path="/reports/export")
    assert "(mounted only when FEATURE_Y_ENABLED)" in text
    assert "FEATURE_X_ENABLED" not in text


def test_a_route_that_is_always_mounted_has_no_limitation_line(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.route_match(path="/items")
    assert "ⓘ" not in text
    assert "limitation" not in text
    assert text.splitlines()[0] == "GET /items"


def test_a_dependency_chain_names_the_condition_too(server: SimpleNamespace) -> None:
    _app(server)
    text = mcp_server.di_deps(path=WIDGETS_PATH)
    assert "(mounted only when FEATURE_X_ENABLED)" in text.splitlines()[0]
    assert "ⓘ" not in mcp_server.di_deps(path="/items")


def test_a_place_that_could_not_be_read_says_only_that_the_mount_is_conditional(server: SimpleNamespace) -> None:
    _app(server)
    write(server.repo / MAIN_FILE, "def (:\n")
    text = mcp_server.route_match(path=WIDGETS_PATH)
    assert "mounted conditionally" in text
    assert "FEATURE_X_ENABLED" not in text
    first = text.splitlines()[0]
    assert f"conditional_router_mount at {MAIN_FILE}:8" in first
    assert "conditional_import at" in first


def test_a_conditional_limitation_no_route_lists_is_kept_with_any_conditional_route(server: SimpleNamespace) -> None:
    unlisted = lim("conditional_router_mount", MAIN_FILE, 30, "an include no route comes from")
    _app(server, [*MOUNT_LIMITATIONS, unlisted])
    flags = {
        (x["kind"], x["line"]): x["relevant"]
        for x in j(mcp_server.route_match(path=WIDGETS_PATH, output_format="json"))["analysis_limitations"]
    }
    assert flags[("conditional_router_mount", 30)]
    assert flags[("conditional_router_mount", 8)]
    assert not flags[("conditional_router_mount", 12)], "the other flag's include is another route's"
    assert "ⓘ" not in mcp_server.route_match(path="/items")


def test_json_keeps_every_limitation_and_flags_the_relevant_ones(server: SimpleNamespace) -> None:
    _app(server)
    payload = j(mcp_server.route_match(path=WIDGETS_PATH, output_format="json"))
    flags = [(x["kind"], x["line"], x["relevant"]) for x in payload["analysis_limitations"]]
    assert flags == [
        ("conditional_import", 7, True),
        ("conditional_router_mount", 8, True),
        ("conditional_import", 11, False),
        ("conditional_router_mount", 12, False),
        ("unresolved_http_method", 3, False),
    ]
    assert all("fix" not in x for x in payload["analysis_limitations"])
    assert payload["complete"] is True


def test_the_line_is_one_line_of_at_most_two_hundred_characters() -> None:
    many = [
        lim(kind, "backend/service_backend/" + "d" * 30 + ".py", n) for n, kind in enumerate(queries.RELEVANT_KINDS)
    ]
    note = presenters.limitations_note(many)
    assert "\n" not in note
    assert len(note) <= presenters.NOTE_CHARS
    assert note.startswith("ⓘ may affect this answer: ")
    assert note.endswith("more in status")
    three = [lim("unresolved_include", "a.py", n) for n in (1, 5, 9)]
    single = presenters.limitations_note(three, in_status=False)
    assert single == "ⓘ may affect this answer: unresolved_include ×3 at a.py:1, :5, :9"


def test_a_place_is_named_once_and_two_conditions_are_named_apart() -> None:
    twice = [lim("unresolved_include", "users.py", 32), lim("unresolved_include", "users.py", 32, "other text")]
    assert presenters.limitations_note(twice) == "ⓘ may affect this answer: unresolved_include at users.py:32"
    mounts = [
        lim("conditional_router_mount", "main.py", 6),
        lim("conditional_router_mount", "widgets.py", 9),
        lim("conditional_import", "main.py", 5),
    ]
    phrases = ["mounted only when A", "mounted only when B", "mounted only when A"]
    assert presenters.limitations_note(mounts, phrases=phrases) == (
        "ⓘ may affect this answer: conditional_router_mount at main.py:6 and conditional_import at main.py:5 "
        "(mounted only when A); conditional_router_mount at widgets.py:9 (mounted only when B)"
    )


def test_the_note_escapes_what_the_repository_names() -> None:
    note = presenters.limitations_note([lim("unresolved_include", "a\x1b[2J\nb.py", 1)])
    assert "\x1b" not in note
    assert "\n" not in note


def test_several_includes_are_one_kind_with_their_places() -> None:
    includes = [lim("unresolved_include", MAIN_FILE, n) for n in (57, 61, 65, 69)]
    note = presenters.limitations_note(includes)
    assert note == f"ⓘ may affect this answer: unresolved_include ×4 at {MAIN_FILE}:57, :61, :65, +1"


# ── Not found ────────────────────────────────────────────────────────────

CAPTURE_FIX = "run stack-intel capture"
INCLUDES = [
    lim("unresolved_include", MAIN_FILE, n, "the included router could not be resolved", fix=CAPTURE_FIX)
    for n in (57, 61, 65)
]


def test_a_route_that_is_not_found_names_the_includes_that_may_hide_it(server: SimpleNamespace) -> None:
    server.fakes.routes = routes_result([], limitations=[*INCLUDES, lim("unresolved_http_method", "f.ts", 1)])
    text = mcp_server.route_match(handler="me")
    assert text.startswith("No match found for handler=me (match=exact). 3 includes are unresolved")
    assert f"({MAIN_FILE}:57, :61, :65)" in text
    assert "Fix: run stack-intel capture." in text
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
    assert "Fix:" not in text
    assert "ⓘ" not in text


# ── Other tools ──────────────────────────────────────────────────────────


def test_di_reverse_shows_what_can_hide_a_user_of_the_dependency(server: SimpleNamespace) -> None:
    server.fakes.di = di_result(
        [dep("m:guard")],
        [di_route("a", "/a", deps=[use("m:guard", "guard", "direct")])],
        limitations=[*INCLUDES, lim("unresolved_dependency", ITEMS_FILE, 4), lim("unresolved_http_method", "f.ts", 1)],
    )
    first = mcp_server.di_reverse("guard").splitlines()[0]
    assert first.startswith("ⓘ may affect this answer: unresolved_include ×3")
    assert "unresolved_dependency" in first
    assert "unresolved_http_method" not in first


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
    assert "unresolved_include" in text
    assert "frontend_pages_unavailable" not in text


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


# ── The real analyzer, end to end ────────────────────────────────────────

COPY = include_model.for_version("0.135.2", source=None)

FASTAPI = "from fastapi import APIRouter, FastAPI\n"


def frontend_call(path: str, *, method: str = "GET", line: int = 1) -> dict[str, Any]:
    return {
        "file": "frontend/lib/api.ts",
        "line": line,
        "column": 10,
        "is_test": False,
        "kind": "call",
        "client": "apiJson",
        "builder": None,
        "function": "fn",
        "def_line": 1,
        "method": method,
        "method_source": "default",
        "urls": [{"parts": [{"text": path}], "confidence": "exact", "origin": "literal", "via": []}],
        "raw": "`...`",
    }


def real_app(server: SimpleNamespace, files: dict[str, str], *called: str) -> None:
    """Serve what the real analyzer finds in the package ``pkg`` (app ``pkg.main:app``) of ``files``,
    with one frontend call to each of ``called``.
    """
    for rel, source in {"pkg/__init__.py": "", **files}.items():
        write(server.repo / rel, textwrap.dedent(source))
    model = build_backend_model(server.repo, "pkg", "pkg.main:app", server.repo, include_model=COPY)
    server.fakes.di = di_map.build_di(model)
    scan = route_map.FrontendScan(
        calls=[frontend_call(path, line=n) for n, path in enumerate(called, 1)],
        problems=[],
        files_scanned=1,
        typescript_version="6",
    )
    server.fakes.routes = route_map.build_routes(model, scan)


def lead(text: str) -> str:
    return text.splitlines()[0]


OWN_BRANCH = {
    "pkg/main.py": FASTAPI
    + """\
import os
from pkg.widgets import router as widgets_router
from pkg.users import router as users_router

app = FastAPI()
app.include_router(users_router)
if os.getenv("FEATURE_X_ENABLED"):
    app.include_router(widgets_router)
""",
    "pkg/users.py": FASTAPI
    + """\
import os

router = APIRouter()
if os.getenv("BETA"):

    @router.get("/beta")
    def beta(): ...


@router.get("/me")
def me(): ...
""",
    "pkg/widgets.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/widgets")
def widgets(): ...
""",
}


def test_a_route_under_its_own_branch_names_that_branch_not_another_mount(server: SimpleNamespace) -> None:
    real_app(server, OWN_BRANCH, "/beta", "/me", "/widgets")
    beta = mcp_server.route_match(path="/beta")
    assert "(mounted only when BETA)" in beta
    assert "FEATURE_X_ENABLED" not in beta
    assert "(mounted only when FEATURE_X_ENABLED)" in mcp_server.route_match(path="/widgets")
    assert "ⓘ" not in mcp_server.route_match(path="/me")
    assert "(mounted only when BETA)" in mcp_server.di_deps(path="/beta")


NESTED = {
    "pkg/main.py": FASTAPI
    + """\
import os

app = FastAPI()
if os.getenv("FEATURE_X_ENABLED"):
    from pkg.widgets import router as widgets_router

    app.include_router(widgets_router)
""",
    "pkg/widgets/__init__.py": FASTAPI
    + """\
import os

router = APIRouter()
if os.getenv("FEATURE_Z_ENABLED"):
    from .render import router as render_router

    router.include_router(render_router)
""",
    "pkg/widgets/render.py": FASTAPI
    + """\
router = APIRouter()


@router.post("/render")
def render(): ...
""",
}


def test_a_route_under_nested_mounts_names_every_branch_and_keeps_every_limitation(server: SimpleNamespace) -> None:
    real_app(server, NESTED, "/render")
    for text in (mcp_server.route_match(path="/render"), mcp_server.di_deps(path="/render")):
        assert "(mounted only when FEATURE_X_ENABLED and FEATURE_Z_ENABLED)" in text
    for payload in (
        j(mcp_server.route_match(path="/render", output_format="json")),
        j(mcp_server.di_deps(path="/render", output_format="json")),
    ):
        flags = {(x["kind"], x["file"], x["line"]): x["relevant"] for x in payload["analysis_limitations"]}
        assert flags and all(flags.values()), flags
        mounts = {(kind, file) for kind, file, _ in flags if kind == "conditional_router_mount"}
        assert mounts == {
            ("conditional_router_mount", "pkg/widgets/__init__.py"),
            ("conditional_router_mount", "pkg/main.py"),
        }


SHADOWED = {
    "pkg/main.py": FASTAPI
    + """\
from pkg import plugins
from pkg.users import router as users_router

app = FastAPI()
app.include_router(plugins.load_router(), prefix="/api")
app.include_router(users_router, prefix="/api")
""",
    "pkg/plugins.py": """\
import importlib


def load_router():
    return importlib.import_module("plugin").router
""",
    "pkg/users.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/me")
def me(): ...
""",
}


def test_a_found_route_shows_an_include_registered_before_it_that_could_not_be_resolved(
    server: SimpleNamespace,
) -> None:
    real_app(server, SHADOWED, "/api/me")
    for text in (mcp_server.route_match(path="/api/me"), mcp_server.di_deps(path="/api/me")):
        assert lead(text).startswith("ⓘ may affect this answer: unresolved_include at pkg/main.py:6"), text


WIDE_METHODS = {
    "pkg/main.py": FASTAPI
    + """\
from pkg.users import router as users_router

app = FastAPI()
app.include_router(users_router)
""",
    "pkg/handlers.py": """\
def me(): ...
""",
    "pkg/users.py": FASTAPI
    + """\
import settings
from pkg import handlers

router = APIRouter()
router.add_api_route("/me", handlers.me, methods=settings.METHODS)
""",
}


def test_a_registration_of_unknown_methods_is_shown_with_the_route_it_registers(server: SimpleNamespace) -> None:
    real_app(server, WIDE_METHODS, "/me")
    for text in (mcp_server.route_match(path="/me"), mcp_server.di_deps(path="/me")):
        assert lead(text).startswith("ⓘ may affect this answer: unresolved_route_methods at pkg/users.py:"), text


def test_a_condition_the_parser_cannot_read_does_not_fail_an_unrelated_route(server: SimpleNamespace) -> None:
    terms = " + ".join(["flag"] * 1200)
    files = {
        "pkg/main.py": FASTAPI
        + f"""\
from pkg.users import router as users_router

flag = 1
app = FastAPI()
if {terms}:
    app.include_router(users_router)
""",
        "pkg/users.py": FASTAPI
        + """\
router = APIRouter()


@router.get("/me")
def me(): ...
""",
    }
    real_app(server, files, "/me")
    assert "(mounted only when" in mcp_server.route_match(path="/me")
    assert mcp_server.di_reverse("me")
    assert mcp_server.route_unmatched()


DEFERRED = {
    "pkg/main.py": FASTAPI
    + """\
from pkg.late import router as late_router
from pkg.hook import router as hook_router

app = FastAPI()


def setup():
    app.include_router(late_router)


install = lambda: app.include_router(hook_router)
""",
    "pkg/late.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/late")
def late(): ...
""",
    "pkg/hook.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/hook")
def hook(): ...
""",
}


def test_a_deferred_route_says_why_in_the_analyzers_words(server: SimpleNamespace) -> None:
    real_app(server, DEFERRED, "/late", "/hook")
    late = mcp_server.route_match(path="/late")
    assert "(deferred: runs inside setup(), which nothing calls at import" in late
    assert "a function nothing calls at import runs" not in late
    assert lead(late).startswith("ⓘ may affect this answer: deferred_router_mount at pkg/main.py:")
    hook = mcp_server.route_match(path="/hook")
    assert "(deferred: sits in code that runs lazily or never (a lambda" in hook


def test_the_source_is_read_once_per_analysis(server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    real = limitation_sites.read_conditions
    monkeypatch.setattr(limitation_sites, "read_conditions", lambda *args: reads.append(1) or real(*args))
    _app(server)
    monkeypatch.setattr(tool_answers, "_conditions_of", {})
    for _ in range(3):
        mcp_server.route_match(path=WIDGETS_PATH)
        mcp_server.di_deps(path=WIDGETS_PATH)
    assert len(reads) == 2, "once for the routes analysis and once for the DI analysis"


# ── An unresolved include and the paths it can add routes at ─────────────

PREFIXED = {
    "pkg/main.py": FASTAPI
    + """\
import auth_lib
from pkg.items import router as items_router
from pkg.users import router as users_router

app = FastAPI()
app.include_router(auth_lib.router, prefix="/auth")
app.include_router(items_router, prefix="/api")
app.include_router(users_router)
""",
    "pkg/items.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/items")
def items(): ...
""",
    "pkg/users.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/auth/me")
def me(): ...


@router.get("/other/x")
def other(): ...
""",
}
UNRESOLVED_LINE = "ⓘ may affect this answer: unresolved_include at pkg/main.py:"


def test_a_path_under_the_prefix_of_an_unresolved_include_shows_it_and_others_do_not(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED, "/api/items", "/auth/me", "/other/x")
    assert "ⓘ" not in mcp_server.route_match(path="/api/items")
    assert lead(mcp_server.route_match(path="/auth/me")).startswith(UNRESOLVED_LINE)
    assert "ⓘ" not in mcp_server.route_match(path="/other/x")
    prefixes = {
        x["line"]: x["prefix"]
        for x in j(mcp_server.route_match(path="/other/x", output_format="json"))["analysis_limitations"]
        if x["kind"] == "unresolved_include"
    }
    assert prefixes == {7: "/auth"}


def test_a_path_that_matches_nothing_names_the_include_only_when_it_is_under_the_prefix(
    server: SimpleNamespace,
) -> None:
    real_app(server, PREFIXED)
    under = mcp_server.route_match(path="/auth/none")
    assert "1 include is unresolved (pkg/main.py:" in under
    assert "1 include is unresolved" not in mcp_server.route_match(path="/other/none")
    assert "1 include is unresolved" not in mcp_server.route_match(path="/api/none")
    loose = mcp_server.route_match(path="/none", match="suffix")
    assert "1 include is unresolved" in loose, "a loose path may be under any prefix"


def test_a_parameter_in_the_path_may_be_under_any_prefix(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED)
    assert "1 include is unresolved" in mcp_server.route_match(path="/{part}/none")


def test_questions_that_are_not_about_a_path_keep_the_include(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED, "/api/items")
    assert lead(mcp_server.route_match()).startswith(UNRESOLVED_LINE)
    assert lead(mcp_server.route_match(handler="items")).startswith(UNRESOLVED_LINE)
    assert lead(mcp_server.di_deps(path="/api/items")).startswith(UNRESOLVED_LINE)
    assert lead(mcp_server.di_deps()).startswith(UNRESOLVED_LINE)
    assert lead(mcp_server.di_reverse("items")).startswith(UNRESOLVED_LINE) or "ⓘ" not in mcp_server.di_reverse("items")


def test_an_include_under_a_router_with_a_dynamic_prefix_is_kept_for_every_path(server: SimpleNamespace) -> None:
    files = {
        "pkg/main.py": FASTAPI
        + """\
from pkg.items import router as items_router

app = FastAPI()
app.include_router(items_router, prefix="/api")
""",
        "pkg/items.py": FASTAPI
        + """\
import auth_lib
import settings

router = APIRouter(prefix=settings.PREFIX)
router.include_router(auth_lib.router, prefix="/auth")


@router.get("/items")
def items(): ...
""",
    }
    real_app(server, files, "/api/x/items")
    payload = j(mcp_server.route_match(path="/api/x/items", output_format="json"))
    assert [x["prefix"] for x in payload["analysis_limitations"] if x["kind"] == "unresolved_include"] == [None]
    assert lead(mcp_server.route_match(path="/api/x/items")).startswith("ⓘ may affect this answer: unresolved_include")
    assert "1 include is unresolved" in mcp_server.route_match(path="/somewhere/else")


NESTED_PREFIX = {
    "pkg/main.py": FASTAPI
    + """\
from pkg.api import router as api_router

app = FastAPI()
app.include_router(api_router, prefix="/api")
""",
    "pkg/api.py": FASTAPI
    + """\
import lib

router = APIRouter()
router.include_router(lib.make(), prefix="/v1")


@router.get("/v1/x")
def one(): ...


@router.get("/v2/x")
def two(): ...
""",
}


def test_the_prefix_of_a_nested_include_is_every_prefix_above_it_and_its_own(server: SimpleNamespace) -> None:
    real_app(server, NESTED_PREFIX, "/api/v1/x", "/api/v2/x")
    assert lead(mcp_server.route_match(path="/api/v1/x")).startswith("ⓘ may affect this answer: unresolved_include")
    assert "ⓘ" not in mcp_server.route_match(path="/api/v2/x")
    payload = j(mcp_server.route_match(path="/api/v2/x", output_format="json"))
    assert [x["prefix"] for x in payload["analysis_limitations"] if x["kind"] == "unresolved_include"] == ["/api/v1"]


def test_unmatched_calls_outside_the_prefix_do_not_show_the_include(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED, "/other/b")
    assert UNRESOLVED_LINE not in mcp_server.route_unmatched(side="frontend")


def test_an_unmatched_call_under_the_prefix_shows_the_include_and_the_backend_list_always_does(
    server: SimpleNamespace,
) -> None:
    real_app(server, PREFIXED, "/other/b", "/auth/a")
    assert UNRESOLVED_LINE in mcp_server.route_unmatched(side="frontend")
    assert UNRESOLVED_LINE in mcp_server.route_unmatched(side="backend")


def not_confirmed(line: int) -> str:
    return f"Not confirmed: a call here may have a route (pkg/main.py:{line} (unresolved_include))"


NOT_CONFIRMED = not_confirmed(7)

DYNAMIC_PREFIX = {
    "pkg/main.py": FASTAPI
    + """\
import auth_lib
import settings

app = FastAPI()
app.include_router(auth_lib.router, prefix=settings.PREFIX)
""",
}


def test_the_not_found_text_for_a_path_outside_the_prefix_does_not_name_the_include(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED)
    assert "1 include is unresolved" in mcp_server.route_match(path="/auth/none")
    assert "unresolved" not in mcp_server.route_match(path="/other/none")


def test_a_note_for_a_call_under_the_prefix_names_the_include(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED, "/other/b", "/auth/a")
    assert NOT_CONFIRMED in mcp_server.route_unmatched(side="frontend")
    assert NOT_CONFIRMED in mcp_server.route_match(path="/auth/a")


def test_a_note_for_a_call_outside_the_prefix_does_not_name_the_include(server: SimpleNamespace) -> None:
    real_app(server, PREFIXED, "/other/b")
    unmatched = mcp_server.route_unmatched(side="frontend")
    assert "unresolved_include" not in unmatched
    assert unmatched.startswith("Frontend-only calls (1):")
    assert "unresolved_include" not in mcp_server.route_match(path="/other/b")
    payload = j(mcp_server.route_unmatched(side="frontend", output_format="json"))
    assert payload["frontend_only_confirmed"] is True
    assert payload["frontend_only_gaps"] == []


def test_the_backend_list_keeps_the_include_because_a_missing_route_may_be_anywhere_under_it(
    server: SimpleNamespace,
) -> None:
    real_app(server, PREFIXED, "/other/b")
    assert "May be incomplete: a route with no caller may be missing here (pkg/main.py:7" in mcp_server.route_unmatched(
        side="backend"
    )


def test_an_include_with_no_known_prefix_is_named_for_every_call(server: SimpleNamespace) -> None:
    real_app(server, DYNAMIC_PREFIX, "/other/b", "/auth/a")
    unmatched = mcp_server.route_unmatched(side="frontend")
    assert not_confirmed(6) in unmatched
    assert not_confirmed(6) in mcp_server.route_match(path="/other/b")
    assert not_confirmed(6) in mcp_server.route_match(path="/auth/a")
    assert "1 include is unresolved" in mcp_server.route_match(path="/anything/none")


PLUGINS = {
    "pkg/main.py": FASTAPI
    + """\
import lib
from pkg.users import router as users_router

app = FastAPI()
app.include_router(lib.load_router(), prefix="/api/plugins")
app.include_router(users_router, prefix="/api")
""",
    "pkg/users.py": FASTAPI
    + """\
router = APIRouter()


@router.get("/me")
def me(): ...


@router.get("s/x")
def sx(): ...
""",
}


@pytest.mark.parametrize(
    "query",
    [{"path": "me", "match": "contains"}, {"path": "/me", "match": "suffix"}],
)
def test_a_loose_query_keeps_the_include_whatever_routes_it_finds(server: SimpleNamespace, query: dict) -> None:
    real_app(server, PLUGINS, "/api/plugins/me")
    assert lead(mcp_server.route_match(**query)).startswith(UNRESOLVED_LINE)
    limitations = j(mcp_server.route_match(**query, output_format="json"))["analysis_limitations"]
    assert [x["relevant"] for x in limitations if x["kind"] == "unresolved_include"] == [True]


def test_an_exact_query_that_finds_a_route_is_still_narrowed(server: SimpleNamespace) -> None:
    real_app(server, PLUGINS, "/api/plugins/me")
    assert "ⓘ" not in mcp_server.route_match(path="/api/me")


@pytest.mark.parametrize("side", ["backend", "both"])
def test_the_backend_list_marks_the_include_relevant_in_the_line_and_the_json(
    server: SimpleNamespace, side: Literal["backend", "both"]
) -> None:
    real_app(server, PLUGINS, "/api/plugins/me")
    assert UNRESOLVED_LINE in mcp_server.route_unmatched(side=side)
    limitations = j(mcp_server.route_unmatched(side=side, output_format="json"))["analysis_limitations"]
    assert [x["relevant"] for x in limitations if x["kind"] == "unresolved_include"] == [True]


def test_a_route_path_without_a_leading_slash_can_leave_the_prefix_segment(server: SimpleNamespace) -> None:
    files = {
        **PLUGINS,
        "pkg/main.py": PLUGINS["pkg/main.py"].replace('prefix="/api/plugins"', 'prefix="/api"'),
    }
    real_app(server, files)
    assert [r["path"] for r in j(mcp_server.route_match(path="/apis/x", output_format="json"))["backend_only"]] == [
        "/apis/x"
    ]
    assert "1 include is unresolved" in mcp_server.route_match(path="/apis/none")
    assert "1 include is unresolved" not in mcp_server.route_match(path="/other/none")


@pytest.mark.parametrize(
    ("path", "prefix", "expected"),
    [
        ("/auth", "/auth", True),
        ("/auth/x", "/auth", True),
        ("/auth/", "/auth", True),
        ("/authz", "/auth", True),
        ("/au", "/auth", False),
        ("/other", "/auth", False),
        ("/authz/x", "/auth/v1", False),
        ("/api/vv/x", "/api/v1/x", False),
        ("/api/v1x/y", "/api/v1/x", False),
        ("/apis/x", "/api/{part}", False),
        ("/api/s/x", "/api/{part}", True),
        ("/auth", "/auth/v1", False),
        ("/api/v1/x", "/api/{version}", True),
        ("/{part}/x", "/auth", True),
        ("/anything", "", True),
        ("/api/<unresolved: x>/y", "/auth", True),
    ],
)
def test_a_path_is_under_a_prefix_by_whole_segments(path: str, prefix: str, expected: bool) -> None:
    assert queries.path_under_prefix(path, prefix) is expected


CHAT_FILES = {
    "pkg/agents/__init__.py": "CHAT_ENABLED = flag()\nif CHAT_ENABLED:\n    from .chat import router\n",
    "pkg/agents/chat.py": FASTAPI + 'router = APIRouter()\n\n\n@router.get("/chat")\ndef chat(): ...\n',
}


def test_a_route_of_a_module_imported_both_ways_names_no_condition(server: SimpleNamespace) -> None:
    main = FASTAPI + "from pkg.agents.chat import router\n\napp = FastAPI()\napp.include_router(router)\n"
    real_app(server, {"pkg/main.py": main, **CHAT_FILES})
    text = mcp_server.route_match(path="/chat")
    assert "mounted only when" not in text
    assert "ⓘ" not in text


def test_a_route_of_a_module_imported_only_under_a_branch_names_the_condition(server: SimpleNamespace) -> None:
    main = FASTAPI + "from pkg.agents import router\n\napp = FastAPI()\napp.include_router(router)\n"
    real_app(server, {"pkg/main.py": main, **CHAT_FILES})
    assert "(mounted only when CHAT_ENABLED)" in mcp_server.route_match(path="/chat")
