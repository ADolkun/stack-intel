"""A route mention that no route matches is `not_checked`, not `missing`, when a route the static
analysis cannot see (an unresolved include, an opaque mount) could serve its path.
"""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from test_doc_refs import BASE_FILES, PAGES, ROUTES, SYMBOLS, UNMOUNTED, make_repo
from test_doc_resolvers import _context, _route

from stack_intel import app_routes, doc_check
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.doc_generate import Sources, generate
from stack_intel.doc_refs import DocIndex, Reference
from stack_intel.doc_regions import Region, Unavailable
from stack_intel.doc_report import route_rows
from stack_intel.doc_resolvers import RouteResolver
from stack_intel.doc_rules import BROKEN_STATUSES, DocRefsConfig, PageSet, RouteMention
from stack_intel.problems import BACKEND_ROUTE_GAP_KINDS, ROUTES_CAPTURE_STALE

BILLING = {
    "kind": "http",
    "file": "backend/app.py",
    "method": "GET",
    "path": "/billing/ping",
    "handler": "b",
    "line": 5,
}
LEGACY_ROOT = [
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/legacy/ping", "handler": "l", "line": 6}
]
TENANT_ROUTES = [
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/tenants/{t}/ping", "handler": "t", "line": 7}
]
CATCH_ALL = {
    "kind": "http",
    "file": "backend/app.py",
    "method": "GET",
    "path": "/{rest:path}",
    "handler": "any",
    "line": 90,
}
FIX = '[backend] source = "capture"'


def gap(kind: str = "unresolved_include", prefix: str | None = None, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"kind": kind, "stage": "router_graph", "file": "backend/main.py", "line": 7, **extra}
    if kind in ("unresolved_include", "asgi_mount"):
        row["prefix"] = prefix
    return row


def captured_mount(prefix: str) -> dict[str, Any]:
    return gap("asgi_mount", prefix, stage=app_routes.STAGE, file=None, line=None)


def verdict(
    tmp_path: Path,
    mention: str,
    *gaps: dict[str, Any],
    diagnostics: Sequence[dict[str, Any]] = (),
    routes: list[dict[str, Any]] | None = None,
    cfg: DocRefsConfig | None = None,
    files: Mapping[str, str] | None = None,
) -> Reference:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, **(files or {}), "docs/a.md": f"# A\n\n`{mention}`\n"})
    report = DocIndex(repo.repo_root).report(
        repo,
        ROUTES if routes is None else routes,
        UNMOUNTED,
        list(gaps),
        SYMBOLS,
        frontend_available=True,
        config=cfg or doc_config(),
        pages=PAGES,
        route_diagnostics=diagnostics,
    )
    (route,) = [r for r in report.docs["docs/a.md"].references if r.kind == "route"]
    return route


def not_checked(found: Reference, *named: str) -> None:
    assert (found.status, found.checked) == ("not_checked", False), found
    assert found.target is None
    assert found.defined_in == ()
    assert found.detail is not None
    assert FIX in found.detail
    assert ".stack-intel/config.toml" in found.detail
    for text in named:
        assert text in found.detail


def test_a_mention_under_an_unresolved_include_prefix_is_not_checked_and_names_the_gap(tmp_path: Path) -> None:
    under = gap(prefix="/billing")
    not_checked(verdict(tmp_path, "GET /billing/invoices", under), "unresolved_include at backend/main.py:7")
    not_checked(verdict(tmp_path / "at", "GET /billing", under))
    elsewhere = verdict(tmp_path / "elsewhere", "GET /health/gone", under)
    assert (elsewhere.status, elsewhere.detail) == ("missing", "not in the analyzed backend routes")


def test_a_gap_never_turns_a_passing_route_or_a_page_into_not_checked(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /health", gap("opaque_router_call")).status == "ok"
    assert verdict(tmp_path / "page", "/settings", gap("opaque_router_call")).status == "frontend"


def test_a_non_static_asgi_mount_covers_its_prefix_in_static_mode(tmp_path: Path) -> None:
    mount = gap("asgi_mount", "/admin")
    not_checked(verdict(tmp_path, "GET /admin/users", mount), "asgi_mount at backend/main.py:7")
    assert verdict(tmp_path / "other", "GET /health/gone", mount).status == "missing"


def test_a_gap_without_a_prefix_covers_every_unmatched_mention(tmp_path: Path) -> None:
    for number, mention in enumerate(("GET /anything/at/all", "DELETE /healthz", "POST .../refund", "GET /api/zzz")):
        not_checked(verdict(tmp_path / str(number), mention, gap("opaque_router_call")), "opaque_router_call")
    not_checked(verdict(tmp_path / "unknown", "GET /x/y", gap(prefix=None)), "unresolved_include")
    not_checked(verdict(tmp_path / "mount", "GET /x/y", gap("asgi_mount", None)), "asgi_mount")


def test_a_gap_that_keeps_every_route_leaves_a_mention_missing(tmp_path: Path) -> None:
    found = verdict(tmp_path, "GET /anything", gap("mount_shadows_route"))
    assert found.status == "missing"


def test_a_tail_mention_has_no_root_so_any_blocking_gap_covers_it(tmp_path: Path) -> None:
    not_checked(verdict(tmp_path, "POST .../refund", gap(prefix="/billing")), "unresolved_include")
    assert verdict(tmp_path / "none", "POST .../refund").status == "missing"
    assert verdict(tmp_path / "kept", "POST .../refund", gap("mount_shadows_route")).status == "missing"


@pytest.mark.parametrize(
    "hidden",
    [gap("opaque_router_call"), gap(prefix="/health"), gap(prefix=None)],
    ids=["opaque-call", "include-under", "include-unknown-prefix"],
)
def test_a_known_path_with_another_method_stays_failing_under_an_unread_router_registration(
    tmp_path: Path, hidden: dict[str, Any]
) -> None:
    found = verdict(tmp_path, "DELETE /health", hidden)
    assert (found.status, found.detail) == ("method_differs", "served: GET")


@pytest.mark.parametrize("prefix", ["", "/", "/articles", None], ids=["root", "slash", "above", "unknown"])
@pytest.mark.parametrize("stage", ["router_graph", app_routes.STAGE], ids=["static", "captured"])
def test_a_mount_that_takes_the_request_leaves_a_known_path_with_another_method_not_checked(
    tmp_path: Path, prefix: str | None, stage: str
) -> None:
    if prefix is None and stage == app_routes.STAGE:
        pytest.skip("a captured mount always has its prefix")
    mount = gap("asgi_mount", prefix, stage=stage)
    found = verdict(tmp_path, "DELETE /articles/{article_id}", mount)
    assert found.status == "not_checked"


@pytest.mark.parametrize(
    "hidden",
    [
        gap("unsupported_router_argument"),
        gap("opaque_router_change"),
        gap("unsupported_route_registration"),
        gap("asgi_mount", "/health"),
        captured_mount("/health"),
    ],
    ids=["routes-argument", "routes-append", "host", "static-mount-at-the-path", "captured-any-method-at-the-path"],
)
def test_a_gap_that_may_hide_a_mount_leaves_a_known_path_with_another_method_not_checked(
    tmp_path: Path, hidden: dict[str, Any]
) -> None:
    assert verdict(tmp_path, "DELETE /health", hidden).status == "not_checked"


def test_a_mount_elsewhere_leaves_a_known_path_with_another_method_failing(tmp_path: Path) -> None:
    assert verdict(tmp_path, "DELETE /health", gap("asgi_mount", "/legacy")).status == "method_differs"


def test_a_tail_with_another_method_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path, "DELETE .../health").status == "method_differs"
    not_checked(verdict(tmp_path / "gap", "DELETE .../health", gap("opaque_router_call")))


def test_a_word_in_a_parameter_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /articles/camo-types").status == "weak_param"
    not_checked(verdict(tmp_path / "under", "GET /articles/camo-types", gap(prefix="/articles")))
    assert verdict(tmp_path / "elsewhere", "GET /articles/camo-types", gap(prefix="/billing")).status == "weak_param"


def test_the_catch_all_verdict_that_names_another_method_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    routes = [*ROUTES, CATCH_ALL]
    found = verdict(tmp_path, "POST /health/zzz", routes=routes)
    assert (found.status, found.detail) == (
        "missing",
        "no route but the catch-all GET /{rest:path} takes this path, and it serves only GET",
    )
    not_checked(verdict(tmp_path / "under", "POST /health/zzz", gap(prefix="/health"), routes=routes))
    assert (
        verdict(tmp_path / "elsewhere", "POST /health/zzz", gap(prefix="/billing"), routes=routes).status == "missing"
    )


@pytest.mark.parametrize("prefix", ["/api/billing", "/billing"])
@pytest.mark.parametrize("mention", ["GET /billing/invoices", "GET /api/billing/invoices"])
def test_a_mention_is_read_with_and_without_the_configured_route_prefix(
    tmp_path: Path, mention: str, prefix: str
) -> None:
    not_checked(verdict(tmp_path, mention, gap(prefix=prefix)))


def test_a_parameter_segment_in_the_gap_prefix_matches_any_segment(tmp_path: Path) -> None:
    tenant = gap(prefix="/tenants/{tenant}/billing")
    for number, mention in enumerate(
        ("GET /tenants/acme/billing/invoices", "GET /tenants/{tenant_id}/billing", "GET /tenants/:id/billing/x")
    ):
        not_checked(verdict(tmp_path / str(number), mention, tenant))
    for number, mention in enumerate(("GET /tenants/acme/shipping", "GET /tenants/acme/billings")):
        assert verdict(tmp_path / f"no{number}", mention, tenant, routes=TENANT_ROUTES).status == "missing"


def test_a_mention_with_a_method_above_the_gap_prefix_is_still_missing(tmp_path: Path) -> None:
    deep = gap("asgi_mount", "/legacy/v1/x")
    for number, mention in enumerate(
        ("GET /legacy", "GET /legacy/v1", "GET /legacy/v2", "GET /legacy/v1/xy", "GET /legacy/v1/other")
    ):
        assert verdict(tmp_path / str(number), mention, deep, routes=LEGACY_ROOT).status == "missing", mention
    not_checked(verdict(tmp_path / "at", "GET /legacy/v1/x", deep, routes=LEGACY_ROOT))
    not_checked(verdict(tmp_path / "below", "GET /legacy/v1/x/y", deep, routes=LEGACY_ROOT))


def test_a_mention_without_a_method_that_a_hidden_route_below_could_continue_is_covered(tmp_path: Path) -> None:
    deep = gap("asgi_mount", "/legacy/v1/x")
    not_checked(verdict(tmp_path / "bare", "/legacy/v1", deep, routes=LEGACY_ROOT))
    not_checked(verdict(tmp_path / "slash", "/legacy/v1/", deep, routes=LEGACY_ROOT))
    not_checked(verdict(tmp_path / "wild", "GET /legacy/v1/*", deep, routes=LEGACY_ROOT))
    assert verdict(tmp_path / "other", "/legacy/v2", deep, routes=LEGACY_ROOT).status == "missing"
    assert verdict(tmp_path / "longer", "/legacy/v1/xy", deep, routes=LEGACY_ROOT).status == "missing"
    param = gap(prefix="/legacy/{version}/x")
    not_checked(verdict(tmp_path / "param", "/legacy/v1", param, routes=LEGACY_ROOT))
    served = verdict(tmp_path / "static", "/legacy/v1", static("/legacy/v1/x"), routes=LEGACY_ROOT)
    assert served.status == "missing"


def test_a_catch_all_segment_in_the_gap_prefix_covers_the_rest(tmp_path: Path) -> None:
    files = gap(prefix="/legacy/{p:path}")
    for number, mention in enumerate(("GET /legacy/a/b", "GET /legacy/a")):
        not_checked(verdict(tmp_path / str(number), mention, files, routes=LEGACY_ROOT))
    assert verdict(tmp_path / "no", "GET /health/a", files).status == "missing"


def test_a_wildcard_mention_may_reach_the_gap_prefix_below_it(tmp_path: Path) -> None:
    deep = gap(prefix="/billing/v1/invoices")
    not_checked(verdict(tmp_path, "GET /billing/*", deep))
    not_checked(verdict(tmp_path / "glob", "GET /bill*", gap(prefix="/billing")))
    assert verdict(tmp_path / "other", "GET /shipping/*", deep).status == "missing"


def test_a_diagnostic_that_hides_routes_counts_like_a_limitation(tmp_path: Path) -> None:
    failed = {"kind": "parse_failed", "stage": "router_graph", "file": "backend/routes.py", "line": 3}
    not_checked(verdict(tmp_path, "GET /zzz", diagnostics=[failed]), "parse_failed at backend/routes.py:3")
    other = {"kind": "unresolved_dependency", "stage": "router_graph", "file": "backend/routes.py", "line": 3}
    assert verdict(tmp_path / "other", "GET /zzz", diagnostics=[other]).status == "missing"


def test_the_detail_lists_three_gaps_and_counts_the_rest(tmp_path: Path) -> None:
    gaps = [gap("opaque_router_call", file=f"backend/r{n}.py", line=n) for n in (5, 4, 3, 2, 1)]
    found = verdict(tmp_path, "GET /zzz", *gaps)
    assert found.detail is not None
    assert "opaque_router_call at backend/r5.py:5, opaque_router_call at backend/r4.py:4" in found.detail
    assert "and 2 more" in found.detail


def test_a_captured_apps_mounts_keep_their_own_rule(tmp_path: Path) -> None:
    mount = gap("asgi_mount", "/admin", stage=app_routes.STAGE, file=None, line=None)
    under = verdict(tmp_path, "GET /admin/users", mount)
    assert (under.status, under.detail) == (
        "not_checked",
        "under /admin, where the app mounts an application that is not a FastAPI app, whose routes are not captured",
    )
    assert verdict(tmp_path / "elsewhere", "GET /health/gone", mount).status == "missing"
    served = verdict(tmp_path / "static", "POST /admin/users", {**mount, "static_files": True})
    assert served.status == "missing"


def test_a_stale_capture_keeps_its_own_reason(tmp_path: Path) -> None:
    stale = gap(
        ROUTES_CAPTURE_STALE, stage=app_routes.STAGE, file=None, line=None, message="the table is old: recapture"
    )
    found = verdict(tmp_path, "GET /billing/invoices", stale)
    assert (found.status, found.detail) == ("not_checked", "the table is old: recapture")


def _region_blocked(tmp_path: Path, prefix: str | None, *gaps: dict[str, Any]) -> bool:
    repo = make_repo(tmp_path / "region", {})
    sources = Sources(
        repo.repo_root,
        repo,
        ("",),
        backend_configured=True,
        routes=route_rows(
            [{"method": "GET", "path": "/ok", "kind": "http", "handler": "h", "file": "a.py", "line": 1}]
        ),
        route_gaps=gaps,
    )
    found = generate(Region("routes", (f"prefix={prefix}",) if prefix else (), 1, 2, ""), sources)
    return isinstance(found, Unavailable) and "cannot see every route" in found.reason


@pytest.mark.parametrize("prefix", [None, "/billing", "/billing/invoices", "/reports"])
@pytest.mark.parametrize("static_files", [False, True])
@pytest.mark.parametrize(
    "kind", sorted({*BACKEND_ROUTE_GAP_KINDS, "conditional_router_mount"} - {ROUTES_CAPTURE_STALE})
)
def test_the_routes_region_and_a_mention_under_it_agree_on_which_gaps_hide_routes(
    tmp_path: Path, kind: str, static_files: bool, prefix: str | None
) -> None:
    row = gap(kind, prefix, **({"static_files": True} if static_files else {}))
    region_prefix = "/billing/invoices"
    blocked = _region_blocked(tmp_path, region_prefix, row)
    checked = verdict(tmp_path, f"POST {region_prefix}/x", row, routes=[*ROUTES, BILLING])
    assert blocked == (checked.status == "not_checked"), (kind, static_files, prefix)


LEGACY_ROUTES = [
    {"kind": "http", "file": "backend/app.py", "method": "POST", "path": "/orders", "handler": "make", "line": 1},
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/items", "handler": "items", "line": 2},
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/users/{id}", "handler": "user", "line": 3},
]


def static(prefix: str | None, **extra: Any) -> dict[str, Any]:
    return gap("asgi_mount", prefix, static_files=True, **extra)


def served_by_static(found: Reference, where: str) -> None:
    assert (found.status, found.checked, found.target, found.defined_in) == ("not_checked", False, None, ())
    assert found.detail == (
        f"the StaticFiles mount at {where} serves any file in its directory to GET and HEAD, and its files "
        "are not checked"
    )


def test_get_head_and_bare_mentions_under_a_static_files_mount_are_not_checked(tmp_path: Path) -> None:
    mount = static("/static")
    served_by_static(verdict(tmp_path / "get", "GET /static/app.css", mount), "/static")
    served_by_static(verdict(tmp_path / "head", "HEAD /static/app.css", mount), "/static")
    served_by_static(
        verdict(tmp_path / "bare", "/appointments/files/app.css", static("/appointments/files")), "/appointments/files"
    )
    for number, mention in enumerate(("POST /static/app.css", "GET /staticx/app.css", "GET /api/nope", "GET /static")):
        found = verdict(tmp_path / f"stay{number}", mention, mount)
        expected = "not_checked" if mention == "GET /static" else "missing"
        assert found.status == expected, mention


def test_a_root_static_files_mount_leaves_every_method_but_get_and_head_failing(tmp_path: Path) -> None:
    root = static("")
    for number, mention in enumerate(("GET /api/nope", "HEAD /about", "GET /favicon.ico")):
        served_by_static(verdict(tmp_path / str(number), mention, root), "/")
    for number, mention in enumerate(("POST /api/nope", "DELETE /api/nope", "WebSocket /ws/nope")):
        assert verdict(tmp_path / f"no{number}", mention, root).status == "missing", mention
    assert verdict(tmp_path / "ok", "GET /health", root).status == "ok"


def test_a_static_files_mount_frees_a_get_that_another_method_or_a_word_in_a_parameter_would_fail(
    tmp_path: Path,
) -> None:
    root = static("/")
    assert verdict(tmp_path / "a", "GET /api/orders", routes=LEGACY_ROUTES).status == "method_differs"
    served_by_static(verdict(tmp_path / "b", "GET /api/orders", root, routes=LEGACY_ROUTES), "/")
    assert verdict(tmp_path / "c", "POST /api/items", root, routes=LEGACY_ROUTES).status == "method_differs"
    assert verdict(tmp_path / "d", "GET /users/compare", routes=LEGACY_ROUTES).status == "weak_param"
    served_by_static(verdict(tmp_path / "e", "GET /users/compare", root, routes=LEGACY_ROUTES), "/")


def test_a_static_files_mount_whose_path_is_not_known_covers_every_get_and_names_its_call(tmp_path: Path) -> None:
    unknown = static(None, file="backend/main.py", line=12)
    served_by_static(verdict(tmp_path, "GET /anything/at/all", unknown), "backend/main.py:12")
    assert verdict(tmp_path / "post", "POST /anything/at/all", unknown).status == "missing"


def test_a_tail_a_wildcard_and_a_configured_prefix_are_read_against_a_static_files_mount(tmp_path: Path) -> None:
    served_by_static(verdict(tmp_path, "GET .../app.css", static("/assets")), "/assets")
    assert verdict(tmp_path / "post", "POST .../nope", static("/assets")).status == "missing"
    served_by_static(verdict(tmp_path / "wild", "GET /chat/*", static("/chat/assets")), "/chat/assets")
    served_by_static(verdict(tmp_path / "prefix", "GET /static/app.css", static("/api/static")), "/api/static")
    assert verdict(tmp_path / "above", "GET /chat", static("/chat/assets")).status == "missing"


def test_another_gap_covers_a_mention_before_a_static_files_mount_does(tmp_path: Path) -> None:
    both = (gap("opaque_router_call"), static(""))
    get = verdict(tmp_path / "get", "GET /zzz", *both)
    not_checked(get, "opaque_router_call")
    not_checked(verdict(tmp_path / "post", "POST /zzz", *both), "opaque_router_call")


def test_a_catch_all_route_and_a_stale_capture_decide_before_a_static_files_mount(tmp_path: Path) -> None:
    routes = [*ROUTES, CATCH_ALL]
    served = verdict(tmp_path / "all", "GET /zzz", static(""), routes=routes)
    assert served.detail is not None
    assert served.detail.startswith("served only by the catch-all GET")
    word = verdict(tmp_path / "word", "GET /articles/camo-types", static(""), routes=routes)
    assert word.detail is not None
    assert word.detail.startswith("served by the catch-all GET")
    stale = gap(
        ROUTES_CAPTURE_STALE, stage=app_routes.STAGE, file=None, line=None, message="the table is old: recapture"
    )
    found = verdict(tmp_path / "stale", "GET /zzz", static("", stage=app_routes.STAGE), stale)
    assert (found.status, found.detail) == ("not_checked", "the table is old: recapture")


TAILS = [
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/a/run", "handler": "a", "line": 1},
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/b/run", "handler": "b", "line": 2},
]


def test_a_router_that_is_not_mounted_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /legacy/thing").status == "unmounted"
    not_checked(verdict(tmp_path / "under", "GET /legacy/thing", gap(prefix="/legacy")), "unresolved_include")
    not_checked(verdict(tmp_path / "all", "GET /legacy/thing", gap("opaque_router_call")))
    # Mounted by the include under /billing, the router's route is /billing/legacy/thing, which the mention
    # names the end of.
    elsewhere = verdict(tmp_path / "elsewhere", "GET /legacy/thing", gap(prefix="/billing"))
    not_checked(elsewhere, "unresolved_include")
    kept = verdict(tmp_path / "kept", "GET /legacy/thing", gap("mount_shadows_route"))
    assert kept.status == "unmounted"


def test_an_unmounted_mention_whose_root_a_served_route_holds_stays_failing_under_a_gap_elsewhere(
    tmp_path: Path,
) -> None:
    routes = [*ROUTES, *LEGACY_ROOT]
    found = verdict(tmp_path, "GET /legacy/thing", gap(prefix="/billing"), routes=routes)
    assert found.status == "unmounted"


PLUGIN_APP = (
    "from fastapi import FastAPI\n\nfrom plugins import loaded, shop\n\napp = FastAPI()\n\n\n"
    '@app.get("/ping")\ndef ping():\n    return {{}}\n\n\n{live}{include}\n'
)
UNRESOLVED = 'for plugin in loaded():\n    app.include_router(plugin.router, prefix="/plugins")'
RESOLVED = 'app.include_router(shop.router, prefix="/plugins")'
EXPORT = '@app.get("/orders/export")\ndef export():\n    return []\n\n\n'


def commit_all(repo: Path) -> None:
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True)


def plugin_report(tmp_path: Path, include: str, mention: str, live: str = "") -> dict[str, Any]:
    files = {
        "main.py": PLUGIN_APP.format(include=include, live=live),
        "plugins/__init__.py": "def loaded():\n    return []\n",
        "plugins/shop.py": (
            'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/orders")\n'
            'def orders():\n    return []\n\n\n@router.get("/orders/{order_id}")\ndef order(order_id: int):\n'
            "    return {}\n"
        ),
        "README.md": f"# Shop\n\n`GET /ping` and `{mention}`.\n",
        ".stack-intel/config.toml": '[backend]\nroot = "."\napp = "main:app"\n\n[docs]\nscope = ["README.md"]\n',
    }
    repo = tmp_path / "repo"
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    commit_all(repo)
    out = io.StringIO()
    doc_check.check(AnalysisRuntime(repo, ConfigFile.locate(repo, None), []), out, io.StringIO(), as_json=True)
    return json.loads(out.getvalue())


@pytest.mark.parametrize(
    ("include", "expected"), [(UNRESOLVED, "not_checked"), (RESOLVED, "suffix")], ids=["unresolved", "resolved"]
)
def test_a_prefix_less_mention_of_a_router_an_include_mounts_under_a_prefix_never_fails(
    tmp_path: Path, include: str, expected: str
) -> None:
    report = plugin_report(tmp_path, include, "GET /orders")
    assert report["findings"] == []
    assert report["reference_counts"]["route"] == {"ok": 1, expected: 1}


@pytest.mark.parametrize("mention", ["/orders", "GET /orders/*"], ids=["bare", "wildcard"])
@pytest.mark.parametrize("include", [UNRESOLVED, RESOLVED], ids=["unresolved", "resolved"])
def test_a_mention_that_starts_a_live_route_is_its_start_when_a_hidden_include_may_move_the_router(
    tmp_path: Path, include: str, mention: str
) -> None:
    report = plugin_report(tmp_path, include, mention, live=EXPORT)
    assert report["findings"] == []
    assert report["reference_counts"]["route"] == {"ok": 1, "prefix": 1}


def test_a_mention_with_a_method_whose_root_a_live_route_holds_stays_not_mounted(tmp_path: Path) -> None:
    report = plugin_report(tmp_path, UNRESOLVED, "GET /orders", live=EXPORT)
    assert [(f["text"], f["status"]) for f in report["findings"]] == [("GET /orders", "unmounted")]


def test_a_bare_mention_of_a_router_nothing_may_mount_stays_not_mounted(tmp_path: Path) -> None:
    report = plugin_report(tmp_path, "", "/orders", live=EXPORT)
    assert [(f["text"], f["status"]) for f in report["findings"]] == [("/orders", "unmounted")]


def test_a_router_that_is_not_mounted_stays_failing_under_a_static_files_mount(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /legacy/thing", static("")).status == "unmounted"


def test_an_ambiguous_tail_stays_failing_under_a_gap_and_a_static_files_mount(tmp_path: Path) -> None:
    assert verdict(tmp_path / "plain", "GET .../run", routes=TAILS).status == "ambiguous"
    assert verdict(tmp_path / "gap", "GET .../run", gap("opaque_router_call"), routes=TAILS).status == "ambiguous"
    assert verdict(tmp_path / "static", "GET .../run", static(""), routes=TAILS).status == "ambiguous"


PAGES_ENDING_ALIKE = ["frontend/app/articles/compare/page.tsx", "frontend/app/items/compare/page.tsx"]
CATCH_ALLS = [
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/files/{p:path}", "handler": "f", "line": 1},
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/docs2/{p:path}", "handler": "d", "line": 2},
]


def tail_verdict(
    tmp_path: Path,
    text: str,
    *,
    pages: Sequence[str] = (),
    routes: list[dict[str, Any]],
    gaps: Sequence[dict[str, Any]] = (),
    static_mounts: Sequence[tuple[str | None, str]] = (),
) -> Any:
    method, _, path = text.rpartition(" ")
    resolver = RouteResolver(_context(tmp_path, list(pages), routes=routes), gaps=gaps, static_mounts=static_mounts)
    return resolver.route("docs/a.md", RouteMention(text, method or None, path), 1, "code", bare=False)


def test_a_tail_that_catch_alls_share_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert tail_verdict(tmp_path / "a", "GET .../report", routes=CATCH_ALLS).status == "ambiguous"
    found = tail_verdict(tmp_path / "b", "GET .../report", routes=CATCH_ALLS, gaps=[gap("opaque_router_call")])
    assert (found.status, found.checked, found.defined_in) == ("not_checked", False, ())
    covered = tail_verdict(tmp_path / "c", "GET .../report", routes=CATCH_ALLS, gaps=[gap(prefix="/svc")])
    assert covered.status == "not_checked"
    assert (
        tail_verdict(tmp_path / "d", "GET .../report", routes=CATCH_ALLS, static_mounts=[("", "/")]).status
        == "ambiguous"
    )


def test_a_tail_that_two_pages_share_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    other = [_route("GET", "/other", 1)]
    plain = tail_verdict(tmp_path / "a", ".../compare", pages=PAGES_ENDING_ALIKE, routes=other)
    assert plain.status == "ambiguous"
    gapped = tail_verdict(
        tmp_path / "b", ".../compare", pages=PAGES_ENDING_ALIKE, routes=other, gaps=[gap("opaque_router_call")]
    )
    assert gapped.status == "not_checked"


def test_a_tail_that_literal_routes_share_stays_ambiguous_under_a_gap(tmp_path: Path) -> None:
    routes = [_route("GET", "/a/run", 1), _route("GET", "/b/run", 2)]
    found = tail_verdict(tmp_path, "GET .../run", routes=routes, gaps=[gap("opaque_router_call")])
    assert found.status == "ambiguous"


def test_a_mention_that_could_be_the_end_of_a_hidden_route_is_covered_by_every_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path / "plain", "GET /zz/items").status == "missing"
    under = verdict(tmp_path / "gap", "GET /zz/items", gap(prefix="/svc"))
    not_checked(under, "unresolved_include")
    visible = [*ROUTES, {**BILLING, "path": "/svc/zz/items"}]
    assert verdict(tmp_path / "visible", "GET /zz/items", routes=visible).status == "suffix"
    assert verdict(tmp_path / "kept", "GET /zz/items", gap("mount_shadows_route")).status == "missing"
    root_known = verdict(tmp_path / "known", "GET /health/gone", gap(prefix="/svc"))
    assert root_known.status == "missing"


@pytest.mark.parametrize(
    "mention",
    [
        "GET /static/{name}",
        "GET /zz/app.css",
        "GET /static/app.css",
        "GET /svc/static/app.css",
        "GET /app.css",
        "POST /svc/static/app.css",
        "POST /static/{name}",
        "GET /svc/static/x/y",
    ],
)
def test_a_static_files_mount_and_the_route_it_stands_for_agree_on_the_end_of_a_path(
    tmp_path: Path, mention: str
) -> None:
    catch_all = {**BILLING, "path": "/svc/static/{p:path}", "handler": "files"}
    by_route = verdict(tmp_path / "route", mention, routes=[*ROUTES, catch_all])
    by_mount = verdict(tmp_path / "mount", mention, static("/svc/static"))
    assert (by_route.status in BROKEN_STATUSES) == (by_mount.status in BROKEN_STATUSES), (by_route, by_mount)


def test_a_captured_mount_covers_the_other_failing_statuses_and_keeps_its_text(tmp_path: Path) -> None:
    routes = [{**BILLING, "method": "POST", "path": "/admin/users"}, *ROUTES]
    mount = captured_mount("/admin")
    assert verdict(tmp_path / "plain", "GET /admin/users", routes=routes).status == "method_differs"
    text = "under /admin, where the app mounts an application that is not a FastAPI app, whose routes are not captured"
    for number, mention in enumerate(("GET /admin/users", "POST /admin/nope", "GET .../refund", "GET /zz/items")):
        found = verdict(tmp_path / str(number), mention, mount, routes=routes)
        assert (found.status, found.detail, found.target) == ("not_checked", text, None), mention
    assert verdict(tmp_path / "elsewhere", "GET /health/gone", mount, routes=routes).status == "missing"


def test_a_captured_mount_with_a_parameter_in_its_path_covers_what_is_under_it(tmp_path: Path) -> None:
    routes = [*ROUTES, {**BILLING, "path": "/t/{tenant}/ping"}]
    mount = captured_mount("/t/{tenant}")
    assert verdict(tmp_path / "under", "GET /t/acme/x", mount, routes=routes).status == "not_checked"
    assert verdict(tmp_path / "other", "GET /health/gone", mount, routes=routes).status == "missing"


def test_a_captured_mount_leaves_a_literal_ambiguity_failing(tmp_path: Path) -> None:
    routes = [{**BILLING, "path": "/a/run"}, {**BILLING, "path": "/b/run", "line": 6}]
    assert verdict(tmp_path / "literal", "GET .../run", captured_mount("/admin"), routes=routes).status == "ambiguous"
    found = verdict(tmp_path / "catch", "GET .../report", captured_mount("/admin"), routes=CATCH_ALLS)
    assert found.status == "not_checked"


def test_a_word_in_a_parameter_stays_failing_when_the_gap_is_elsewhere(tmp_path: Path) -> None:
    routes = [{**BILLING, "path": "/{slug}"}]
    assert verdict(tmp_path / "plain", "GET /about", routes=routes).status == "weak_param"
    assert verdict(tmp_path / "gap", "GET /about", gap(prefix="/billing"), routes=routes).status == "weak_param"
    mount = captured_mount("/metrics")
    assert verdict(tmp_path / "mount", "GET /about", mount, routes=routes).status == "weak_param"
    not_checked(verdict(tmp_path / "under", "GET /billing/about", gap(prefix="/billing"), routes=routes))


def test_a_method_that_differs_stays_failing_when_the_gap_is_elsewhere(tmp_path: Path) -> None:
    routes = [{**BILLING, "method": "POST", "path": "/{ver}/x"}]
    assert verdict(tmp_path / "plain", "GET /v2/x", routes=routes).status == "method_differs"
    assert verdict(tmp_path / "gap", "GET /v2/x", gap(prefix="/billing"), routes=routes).status == "method_differs"
    assert (
        verdict(tmp_path / "mount", "GET /v2/x", captured_mount("/metrics"), routes=routes).status == "method_differs"
    )


def test_a_bare_word_in_a_parameter_stays_failing_below_a_gap_prefix(tmp_path: Path) -> None:
    assert verdict(tmp_path / "plain", "/articles/camo-types").status == "weak_param"
    deep = gap(prefix="/articles/camo-types/v1")
    assert verdict(tmp_path / "gap", "/articles/camo-types", deep).status == "weak_param"
    assert verdict(tmp_path / "missing", "/legacy/v2", deep, routes=LEGACY_ROOT).status == "missing"
    not_checked(verdict(tmp_path / "start", "/legacy/v1", gap(prefix="/legacy/v1/x"), routes=LEGACY_ROOT))


def test_a_gap_below_the_mentions_own_root_cannot_make_it_the_end_of_a_route(tmp_path: Path) -> None:
    assert verdict(tmp_path / "same", "GET /zz/items", gap(prefix="/zz/v1")).status == "missing"
    assert verdict(tmp_path / "prefixed", "GET /api/zz/items", gap(prefix="/zz/v1")).status == "missing"
    assert verdict(tmp_path / "added", "GET /zz/items", gap(prefix="/api/zz/v1")).status == "missing"
    assert verdict(tmp_path / "mount", "GET /zz/items", captured_mount("/zz/v1")).status == "missing"
    not_checked(verdict(tmp_path / "other", "GET /zz/items", gap(prefix="/yy/v1")))
    not_checked(verdict(tmp_path / "param", "GET /zz/items", gap(prefix="/{tenant}/v1")))
    not_checked(verdict(tmp_path / "unknown", "GET /zz/items", gap(prefix=None)))
    not_checked(verdict(tmp_path / "under", "GET /zz/v1/items", gap(prefix="/zz/v1")))


PAGE = {"frontend/app/docs3/[slug]/page.tsx": "export default function Page() { return null; }\n"}
OTHER = [{**BILLING, "path": "/other"}]


def test_a_word_that_only_a_page_takes_is_not_checked_under_a_gap_outside_the_prefix(tmp_path: Path) -> None:
    plain = verdict(tmp_path / "plain", "/docs3/intro", routes=OTHER, files=PAGE)
    assert (plain.status, plain.target) == ("weak_param", "/docs3/[slug]")
    covered = verdict(tmp_path / "gap", "/docs3/intro", gap(prefix="/svc"), routes=OTHER, files=PAGE)
    not_checked(covered, "unresolved_include")
    mount = verdict(tmp_path / "mount", "/docs3/intro", captured_mount("/svc"), routes=OTHER, files=PAGE)
    assert mount.status == "not_checked"
    visible = [*OTHER, {**BILLING, "path": "/svc/docs3/intro"}]
    assert verdict(tmp_path / "visible", "/docs3/intro", routes=visible, files=PAGE).status == "suffix"


def test_a_word_that_only_a_page_takes_is_not_checked_when_a_hidden_route_could_continue_it(tmp_path: Path) -> None:
    deep = gap(prefix="/docs3/intro/v1")
    not_checked(verdict(tmp_path / "start", "/docs3/intro", deep, routes=OTHER, files=PAGE))
    same_root = verdict(tmp_path / "root", "/docs3/intro", gap(prefix="/docs3/v1"), routes=OTHER, files=PAGE)
    assert same_root.status == "weak_param"
    not_checked(verdict(tmp_path / "under", "/docs3/intro", gap(prefix="/docs3"), routes=OTHER, files=PAGE))


def test_a_page_marker_does_not_reach_the_report(tmp_path: Path) -> None:
    found = verdict(tmp_path, "/docs3/intro", routes=OTHER, files=PAGE)
    assert not hasattr(found, "page_decided")


OPAQUE_APP = (
    "import os\nfrom importlib import import_module\n\nfrom fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
    '@app.put("/places/{place_id}")\ndef place(place_id: int):\n    return []\n\n\n'
    'import_module(os.environ["PLUG"]).register(app)\n'
)


def opaque_check(tmp_path: Path, doc: str, *, as_json: bool, config: str = "") -> tuple[int, str, str]:
    files = {
        "main.py": OPAQUE_APP,
        "README.md": doc,
        ".stack-intel/config.toml": '[backend]\nroot = "."\napp = "main:app"\n\n[docs]\nscope = ["README.md"]\n'
        + config,
    }
    repo = make_repo(tmp_path / "repo", files).repo_root
    commit_all(repo)
    out, err = io.StringIO(), io.StringIO()
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo, None), [])
    code = doc_check.check(runtime, out, err, as_json=as_json)
    return code, out.getvalue(), err.getvalue()


def test_unread_routes_are_named_before_anything_else_and_in_the_summary(tmp_path: Path) -> None:
    doc = "# A\n\n`GET /places/gone/x` and `GET /other`, `PUT /places/{id}`.\n"
    code, out, err = opaque_check(tmp_path, doc, as_json=False)
    lines = err.splitlines()
    assert (code, out) == (0, "")
    assert lines[0].startswith("doc-check: 2 route references NOT CHECKED")
    assert "opaque_router_call at main.py:" in lines[0]
    assert "; 2 route references NOT CHECKED;" in lines[-1] or lines[-1].endswith("; 2 route references NOT CHECKED")


def test_unread_routes_make_the_json_incomplete_and_leave_the_findings_and_exit_code(tmp_path: Path) -> None:
    code, out, _ = opaque_check(tmp_path, "# A\n\n`PATCH /places/{id}` and `GET /other`.\n", as_json=True)
    body = json.loads(out)
    assert code == 1
    assert [(f["text"], f["status"]) for f in body["findings"]] == [("PATCH /places/{id}", "method_differs")]
    assert body["complete"] is False
    assert body["routes_not_checked"]["references"] == 1
    (reason,) = body["routes_not_checked"]["reasons"]
    assert reason.startswith("opaque_router_call at main.py:")


def test_a_check_that_read_every_mention_stays_complete(tmp_path: Path) -> None:
    code, out, err = opaque_check(tmp_path, "# A\n\n`PUT /places/{id}`.\n", as_json=True)
    body = json.loads(out)
    assert (code, body["complete"], body["routes_not_checked"]) == (0, True, None)
    assert "NOT CHECKED" not in err


def one_route(method: str, path: str) -> list[dict[str, Any]]:
    return [{"kind": "http", "file": "backend/app.py", "method": method, "path": path, "handler": "h", "line": 1}]


@pytest.mark.parametrize(
    ("served", "mention", "cfg"),
    [
        (("GET", "/api/{p:path}"), "POST /api/orders", {"route_prefixes": []}),
        (("PUT", "/files/{p:path}"), "GET /files/reports/daily", {}),
        (("PUT", "/files/{id}"), "GET /files/{p:path}", {}),
        (("POST", "/api/status"), "GET /status", {"route_prefixes": ["/api"]}),
        (("POST", "/status"), "GET /api/status", {"route_prefixes": ["/api"]}),
    ],
    ids=["catch-all-route", "catch-all-route-put", "catch-all-mention", "prefix-omitted", "prefix-added"],
)
def test_a_path_that_only_a_catch_all_or_a_prefix_fits_is_not_checked_under_a_gap(
    tmp_path: Path, served: tuple[str, str], mention: str, cfg: dict[str, Any]
) -> None:
    routes = one_route(*served)
    config = doc_config(**cfg)
    assert verdict(tmp_path, mention, routes=routes, cfg=config).status == "method_differs"
    not_checked(verdict(tmp_path / "gap", mention, gap("opaque_router_call"), routes=routes, cfg=config))


@pytest.mark.parametrize(
    ("path", "mention"),
    [
        ("/places/{place_id}", "PATCH /places/{id}"),
        ("/places/{place_id}", "PATCH /places/42"),
        ("/files/{p:path}", "PATCH /files/{path:path}"),
    ],
    ids=["parameter", "digit-fill", "same-catch-all"],
)
def test_a_parameter_of_the_same_path_stays_a_known_path_under_a_gap(tmp_path: Path, path: str, mention: str) -> None:
    found = verdict(tmp_path, mention, gap("opaque_router_call"), routes=one_route("PUT", path))
    assert found.status == "method_differs"


def test_a_routes_region_that_unread_routes_block_makes_the_check_incomplete(tmp_path: Path) -> None:
    doc = (
        "# A\n\n<!-- stack-intel:begin routes -->\n\n| Method | Path | Handler |\n| --- | --- | --- |\n"
        "| `DELETE` | `/gone` | `g` |\n\n<!-- stack-intel:end routes -->\n"
    )
    code, out, _ = opaque_check(tmp_path, doc, as_json=True)
    body = json.loads(out)
    assert (code, body["complete"], body["routes_not_checked"]["references"]) == (0, False, 1)
    assert [lim["relevant"] for lim in body["analysis_limitations"] if lim["kind"] == "opaque_router_call"] == [True]


def test_an_ignored_mention_does_not_keep_the_check_incomplete(tmp_path: Path) -> None:
    ignore = '\n[[docs.ignore]]\nfile = "README.md"\nkind = "route"\ntext = "GET /other"\nreason = "plugin"\n'
    code, out, _ = opaque_check(tmp_path, "# A\n\n`GET /other`.\n", as_json=True, config=ignore)
    body = json.loads(out)
    assert (code, body["complete"], body["routes_not_checked"]) == (0, True, None)


def test_a_page_the_analysis_could_not_read_counts_as_unread(tmp_path: Path) -> None:
    context = _context(tmp_path, [], routes=ROUTES, page_set=PageSet(available=False))
    found = RouteResolver(context).route(
        "docs/a.md", RouteMention("/health/x", None, "/health/x"), 1, "code", bare=False
    )
    assert (found.status, found.unread) == ("not_checked", ("frontend pages that could not be read",))


def test_a_frontend_routes_table_whose_pages_were_not_read_counts_as_unread(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "region", {})
    sources = Sources(repo.repo_root, repo, ("",), pages_available=False, pages_kind="react-router")
    found = generate(Region("routes", ("side=frontend",), 1, 2, ""), sources)
    assert isinstance(found, Unavailable)
    assert found.unread == ("frontend pages that could not be read",)
