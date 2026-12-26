"""Every tool's default reply stays within its text budget, says what it left out, and `limit=null` still returns
everything.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent
from mcp_fixtures import (
    DOC_LOOKUP_SYMBOLS,
    FakeAnalyzers,
    FakeCandidate,
    FakeSymbolResult,
    FakeUsage,
    backend_side,
    dep,
    di_result,
    di_route,
    doc_lookup_repo,
    doc_lookup_route,
    frontend_side,
    make_repo,
    make_runtime,
    pair,
    routes_result,
    use,
    write,
)

from stack_intel import doc_presenters, doc_queries, nav, presenters, problems, queries, tool_answers
from stack_intel import server as mcp_server

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

GUARD = "service_backend.core.auth:require_user"
MID = "service_backend.core.auth:require_org"
ROUTES = 200
# A long snippet and long names, so that fifty rows are well past every budget.
LONG = "x" * 90


def j(text: str) -> dict[str, Any]:
    return json.loads(text)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    fakes = FakeAnalyzers()
    repo = make_repo(tmp_path / "repo")
    doc_lookup_repo(repo)
    write(repo / "docs" / "many.md", "# Many\n\n" + "".join(f"`Holder` appears here ({i}).\n" for i in range(150)))
    monkeypatch.setattr(tool_answers, "runtime", make_runtime(repo, fakes))
    fakes.py_symbols = list(DOC_LOOKUP_SYMBOLS)
    return SimpleNamespace(fakes=fakes, repo=repo)


def _guarded_app(server: SimpleNamespace, count: int = ROUTES) -> None:
    """``count`` routes under ten routers: half declare the guard, half reach it through another dependency."""
    rows = []
    for i in range(count):
        via = use(GUARD, "require_user", "direct") if i % 2 else use(MID, "require_org", "direct")
        row = di_route(f"handler_{i}", f"/api/area{i % 10}/items/{i}", deps=[via], line=10 + i)
        row["chain"] = ["service_backend.main:app", f"service_backend.area{i % 10}:router"]
        row["all_deps"] = [GUARD] if i % 2 else [MID, GUARD]
        rows.append(row)
    functions = [dep(GUARD), dep(MID, sub=[GUARD], trans=[GUARD])]
    server.fakes.di = di_result(functions, rows)


def _pairs(server: SimpleNamespace, count: int = 80) -> None:
    server.fakes.routes = routes_result(
        [
            pair(f"/api/m{i}/{LONG}", f"handler_{i}", f"fn{i}", line=i, raw_path=f"/api/m{i}/{LONG}")
            for i in range(count)
        ],
        backend_only=[backend_side("GET", f"/api/b{i}/{LONG}", f"b{i}", line=i) for i in range(count)],
        frontend_only=[frontend_side("GET", f"/api/f{i}/{LONG}", f"f{i}", line=i) for i in range(count)],
    )


def _usages(server: SimpleNamespace, count: int = 120) -> None:
    server.fakes.usages = [
        FakeUsage(f"frontend/components/f{i}.tsx", i, snippet=f"<Widget title='{LONG}' />") for i in range(count)
    ]


def _symbols(server: SimpleNamespace, count: int = 60) -> None:
    server.fakes.symbols = FakeSymbolResult(
        [
            FakeCandidate("div", f"frontend/{LONG}/f{i}.ts", 1, 9, "const", f"const div = {LONG}", "typescript")
            for i in range(count)
        ]
    )


def _crowded_status(server: SimpleNamespace) -> None:
    kinds = [k for k in problems.LIMITATION_KINDS if k not in problems.DIAGNOSTIC_KINDS]
    lims = [
        dict(
            problems.limitation(
                kind, stage="router_graph", file=f"backend/{LONG}/f{n}.py", line=n, message="m"
            ).as_dict()
        )
        for n in range(8)
        for kind in kinds
    ]
    server.fakes.di = di_result(limitations=lims)
    server.fakes.routes = routes_result(limitations=lims)


# One entry per tool: how to fill the fakes, and the call that gets the default reply.
REPLIES: dict[str, tuple[Callable[[SimpleNamespace], None], Callable[..., str]]] = {
    "route_match": (_pairs, lambda **k: mcp_server.route_match(path="/api", match="contains", **k)),
    "route_unmatched": (_pairs, mcp_server.route_unmatched),
    "di_deps": (_guarded_app, lambda **k: mcp_server.di_deps(path="/api", match="contains", **k)),
    "di_reverse": (_guarded_app, lambda **k: mcp_server.di_reverse("require_user", **k)),
    "jsx_usage": (_usages, lambda **k: mcp_server.jsx_usage("Widget", **k)),
    "symbol_resolve": (_symbols, lambda **k: mcp_server.symbol_resolve("div", **k)),
    "doc_refs": (lambda s: None, lambda **k: mcp_server.doc_refs(symbol="Holder", **k)),
    "status": (_crowded_status, mcp_server.status),
}


def test_the_budgets_and_default_limits_are_the_documented_ones() -> None:
    assert dict(mcp_server.TEXT_BUDGETS) == {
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
    assert dict(tool_answers.DEFAULT_LIMITS) == {
        "route_match": 50,
        "route_unmatched": 50,
        "di_deps": 50,
        "di_reverse": 50,
        "jsx_usage": 50,
        "symbol_resolve": 20,
        "symbol_refs": 12,
        "protocol_implementers": 20,
        "registry_lookup": 50,
        "doc_refs": 50,
    }
    assert dict(nav.TEXT_BUDGET) == {"references": 2_000, "callers": 1_500}


@pytest.mark.parametrize("tool", sorted(REPLIES))
def test_a_default_reply_is_within_its_budget(server: SimpleNamespace, tool: str) -> None:
    fill, call = REPLIES[tool]
    fill(server)
    text = call()
    assert len(text) <= mcp_server.TEXT_BUDGETS[tool], f"{tool}: {len(text)} characters"


@pytest.mark.parametrize("tool", sorted(set(REPLIES) - {"status", "doc_refs"}))
def test_a_reply_cut_by_its_budget_says_how_many_rows_are_left_and_how_to_get_them(
    server: SimpleNamespace, tool: str
) -> None:
    fill, call = REPLIES[tool]
    fill(server)
    text = call()
    note = next(line for line in text.splitlines() if "more " in line and "pass limit=" in line)
    assert note.lstrip().startswith("… ")
    assert "(or null) to see all" in note
    assert "narrow with" in note or tool == "di_deps"


def test_the_json_is_capped_by_limit_and_not_by_the_text_budget(server: SimpleNamespace) -> None:
    _usages(server)
    payload = j(mcp_server.jsx_usage("Widget", output_format="json"))
    assert (len(payload["usages"]), payload["usage_count"], payload["omitted"]) == (50, 120, 70)
    text = mcp_server.jsx_usage("Widget")
    shown = text.count("<Widget")
    assert shown < 50, "the text cuts earlier than the limit"


@pytest.mark.parametrize("tool", ["route_match", "di_deps", "jsx_usage", "symbol_resolve"])
def test_an_explicit_limit_gets_exactly_that_many_rows(server: SimpleNamespace, tool: str) -> None:
    fill, call = REPLIES[tool]
    fill(server)
    payload = j(call(limit=45, output_format="json"))
    rows = next(v for k, v in payload.items() if isinstance(v, list) and k in ("matches", "usages", "candidates"))
    assert len(rows) == 45
    text = call(limit=45)
    assert len(text) > mcp_server.TEXT_BUDGETS[tool], "an explicit limit is not cut by the budget"


@pytest.mark.parametrize(
    "tool", ["route_match", "route_unmatched", "di_deps", "di_reverse", "jsx_usage", "symbol_resolve"]
)
def test_limit_null_returns_every_row(server: SimpleNamespace, tool: str) -> None:
    fill, call = REPLIES[tool]
    fill(server)
    full = call(limit=None)
    assert "pass limit=" not in full
    payload = j(call(limit=None, output_format="json"))
    assert payload["omitted"] == 0


def test_di_reverse_on_200_guarded_routes_stays_within_6000_characters(server: SimpleNamespace) -> None:
    _guarded_app(server)
    text = mcp_server.di_reverse("require_user")
    assert len(text) <= 6_000
    assert f"Routes using it ({ROUTES}: " in text
    assert "… 150 more routes; pass limit=200 (or null) to see all, or narrow with dep_function" in text


def test_di_reverse_rows_are_compact_and_grouped_by_router(server: SimpleNamespace) -> None:
    _guarded_app(server, 20)
    lines = mcp_server.di_reverse("require_user").splitlines()
    assert "      GET /api/area1/items/1  ← direct" in lines
    assert "      GET /api/area0/items/0  ← via require_org" in lines
    assert "    /api/area0/items  (2)" in lines, "a router's routes share a header with their common prefix"
    assert not any("handler_1()" in line for line in lines), "handlers are in the detail view"


def test_di_reverse_detail_gives_one_full_line_per_route(server: SimpleNamespace) -> None:
    _guarded_app(server, 20)
    text = mcp_server.di_reverse("require_user", detail=True)
    f = "backend/service_backend/api/routes/r.py"
    assert f"    GET /api/area1/items/1  →  handler_1()  [{f}:11]  (direct)" in text
    assert "    GET /api/area0/items/0  →  handler_0()  [" in text
    assert "(transitive)" in text


def test_di_reverse_limit_null_returns_every_route_and_still_compact(server: SimpleNamespace) -> None:
    _guarded_app(server)
    text = mcp_server.di_reverse("require_user", limit=None)
    assert sum(1 for line in text.splitlines() if " ← " in line) == ROUTES
    assert "more routes" not in text
    payload = j(mcp_server.di_reverse("require_user", limit=None, output_format="json"))
    assert [len(g["routes"]) for g in payload["groups"]] == [ROUTES]


def test_di_reverse_json_rows_say_which_dependencies_a_transitive_use_goes_through(server: SimpleNamespace) -> None:
    _guarded_app(server, 4)
    rows = j(mcp_server.di_reverse("require_user", output_format="json"))["groups"][0]["routes"]
    by_path = {r["path"]: r for r in rows}
    assert by_path["/api/area0/items/0"]["via_path"] == ["require_org"]
    assert by_path["/api/area1/items/1"]["via_path"] == []


def test_status_in_a_crowded_repository_still_names_every_kind(server: SimpleNamespace) -> None:
    _crowded_status(server)
    mcp_server.di_deps()
    text = mcp_server.status()
    assert len(text) <= 3_000
    kinds = {k for k in problems.LIMITATION_KINDS if k not in problems.DIAGNOSTIC_KINDS}
    assert all(f"    {kind} ×8:" in text for kind in kinds), "every kind is listed, with the places that fit"
    assert len(j(mcp_server.status(output_format="json"))["analysis_limitations"]) == 8 * len(kinds)


def test_the_omitted_note_names_what_selects_fewer_rows() -> None:
    assert presenters.omitted_note(10, 12, "routes", "  ", narrow_with="path") == (
        "  … 2 more routes; pass limit=12 (or null) to see all, or narrow with path"
    )
    assert presenters.omitted_note(10, 12, "routes") == "… 2 more routes; pass limit=12 (or null) to see all"


def test_doc_refs_budget_applies_to_its_default_reply(server: SimpleNamespace) -> None:
    server.fakes.di = di_result(routes=[doc_lookup_route()])
    text = mcp_server.doc_refs(symbol="Holder")
    assert len(text) <= mcp_server.TEXT_BUDGETS["doc_refs"]
    assert j(mcp_server.doc_refs(symbol="Holder", limit=None, output_format="json"))["mention_count"] >= 150


def test_a_budget_never_cuts_below_one_row() -> None:
    rows = ["x" * 5_000, "y" * 5_000]
    assert presenters.fit_rows(rows, 1_000) == rows[:1]
    assert presenters.fit_rows(rows, None) == rows
    assert presenters.fit_rows([], 10) == []


@pytest.mark.parametrize("tool", ["route_match", "di_deps", "jsx_usage", "symbol_resolve"])
def test_a_limit_equal_to_the_default_is_explicit_and_gets_every_row_it_asks_for(
    server: SimpleNamespace, tool: str
) -> None:
    fill, call = REPLIES[tool]
    fill(server)
    asked = int(tool_answers.DEFAULT_LIMITS[tool])
    rows = {"route_match": "matches", "di_deps": "matches", "jsx_usage": "usages", "symbol_resolve": "candidates"}[tool]
    assert len(j(call(limit=asked, output_format="json"))[rows]) == asked
    explicit = call(limit=asked)
    assert len(explicit) > mcp_server.TEXT_BUDGETS[tool], "the budget applies only to a limit nobody gave"
    assert len(explicit) > len(call())


def test_a_limit_a_client_sends_is_explicit_even_when_it_is_the_default(server: SimpleNamespace) -> None:
    _usages(server)

    def reply(**arguments: object) -> str:
        result = asyncio.run(mcp_server.mcp.call_tool("jsx_usage", {"component_name": "Widget", **arguments}))
        assert isinstance(result, CallToolResult)
        return "".join(part.text for part in result.content if isinstance(part, TextContent))

    assert reply().count("<Widget title") < 50
    assert reply(limit=50).count("<Widget title") == 50
    assert reply(limit=None).count("<Widget title") == 120


def test_the_cut_note_asks_for_a_limit_that_returns_the_rest(server: SimpleNamespace) -> None:
    _usages(server)
    note = next(line for line in mcp_server.jsx_usage("Widget").splitlines() if "pass limit=" in line)
    asked = int(note.partition("pass limit=")[2].split()[0])
    assert mcp_server.jsx_usage("Widget", limit=asked).count("<Widget title") == asked


def test_the_cut_note_counts_in_the_singular_for_one_row() -> None:
    assert presenters.omitted_note(4, 5, "routes") == "… 1 more route; pass limit=5 (or null) to see all"
    assert presenters.omitted_note(4, 5, "matches", "  ").endswith("1 more match; pass limit=5 (or null) to see all")
    assert presenters.omitted_note(3, 5, "candidates").startswith("… 2 more candidates;")


@pytest.mark.parametrize(("own", "symbols"), [(61, 60), (1, 200), (200, 1)])
def test_a_file_s_rows_and_its_symbol_counts_share_one_budget(own: int, symbols: int) -> None:
    budget = mcp_server.TEXT_BUDGETS["doc_refs"]
    row = doc_queries.MentionRow(
        file="docs/reference/a-long-page-name-here.md",
        line=100,
        kind="path",
        text="backend/app/services/items.py",
        target=None,
        status="ok",
        detail=None,
        message=None,
        fix=None,
        checked=True,
        defined_in=[],
        ambiguous=None,
    )
    named = [row] * own
    counts = [
        doc_queries.SymbolDocRow(file=f"docs/reference/a-long-page-name-{i:03}.md", count=3, line=7)
        for i in range(symbols)
    ]
    result = doc_queries.DocRefs(
        "file",
        "backend/app/services/items.py",
        None,
        complete=True,
        diagnostics=(),
        limitations=(),
        mentions=queries.Page(named, own + 3 * symbols, 0),
        doc_count=symbols,
        symbol_docs=queries.Page(counts, symbols, 0),
        symbol_count=3 * symbols,
    )
    text = doc_presenters.doc_refs(result, budget=budget).text
    assert len(text) <= budget
    assert "items.py  ok" in text
    assert "first at line 7" in text
