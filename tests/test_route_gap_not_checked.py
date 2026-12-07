"""A route mention that no route matches is `not_checked`, not `missing`, when a route the static
analysis cannot see (an unresolved include, an opaque mount) could serve its path."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from test_doc_refs import BASE_FILES, PAGES, ROUTES, SYMBOLS, UNMOUNTED, make_repo

from stack_intel import app_routes
from stack_intel.doc_generate import Sources, generate
from stack_intel.doc_refs import DocIndex, Reference
from stack_intel.doc_regions import Region, Unavailable
from stack_intel.doc_report import route_rows
from stack_intel.doc_rules import DocRefsConfig
from stack_intel.problems import BACKEND_ROUTE_GAP_KINDS, ROUTES_CAPTURE_STALE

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


def verdict(
    tmp_path: Path,
    mention: str,
    *gaps: dict[str, Any],
    diagnostics: Sequence[dict[str, Any]] = (),
    routes: list[dict[str, Any]] | None = None,
    cfg: DocRefsConfig | None = None,
) -> Reference:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/a.md": f"# A\n\n`{mention}`\n"})
    report = DocIndex(repo.repo_root).report(
        repo,
        ROUTES if routes is None else routes,
        UNMOUNTED,
        list(gaps),
        SYMBOLS,
        True,
        cfg or doc_config(),
        pages=PAGES,
        route_diagnostics=diagnostics,
    )
    (route,) = [r for r in report.docs["docs/a.md"].references if r.kind == "route"]
    return route


def not_checked(found: Reference, *named: str) -> None:
    assert (found.status, found.checked) == ("not_checked", False), found
    assert found.target is None and found.defined_in == ()
    assert found.detail is not None and FIX in found.detail and ".stack-intel/config.toml" in found.detail
    for text in named:
        assert text in found.detail


def test_a_mention_under_an_unresolved_include_prefix_is_not_checked_and_names_the_gap(tmp_path: Path) -> None:
    under = gap(prefix="/billing")
    not_checked(verdict(tmp_path, "GET /billing/invoices", under), "unresolved_include at backend/main.py:7")
    not_checked(verdict(tmp_path / "at", "GET /billing", under))
    elsewhere = verdict(tmp_path / "elsewhere", "GET /reports/daily", under)
    assert (elsewhere.status, elsewhere.detail) == ("missing", "not in the analyzed backend routes")


def test_a_gap_never_turns_a_passing_route_or_a_page_into_not_checked(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /health", gap("opaque_router_call")).status == "ok"
    assert verdict(tmp_path / "page", "/settings", gap("opaque_router_call")).status == "frontend"


def test_a_non_static_asgi_mount_covers_its_prefix_in_static_mode(tmp_path: Path) -> None:
    mount = gap("asgi_mount", "/admin")
    not_checked(verdict(tmp_path, "GET /admin/users", mount), "asgi_mount at backend/main.py:7")
    assert verdict(tmp_path / "other", "GET /users", mount).status == "missing"


def test_a_gap_without_a_prefix_covers_every_unmatched_mention(tmp_path: Path) -> None:
    for number, mention in enumerate(("GET /anything/at/all", "DELETE /health", "POST .../refund", "GET /api/zzz")):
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


def test_a_method_that_differs_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path, "DELETE /health").status == "method_differs"
    not_checked(verdict(tmp_path / "under", "DELETE /health", gap(prefix="/health")))
    assert verdict(tmp_path / "elsewhere", "DELETE /health", gap(prefix="/billing")).status == "method_differs"


def test_a_word_in_a_parameter_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /articles/camo-types").status == "weak_param"
    not_checked(verdict(tmp_path / "under", "GET /articles/camo-types", gap(prefix="/articles")))
    assert verdict(tmp_path / "elsewhere", "GET /articles/camo-types", gap(prefix="/billing")).status == "weak_param"


def test_the_catch_all_verdict_that_names_another_method_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    routes = [*ROUTES, CATCH_ALL]
    found = verdict(tmp_path, "POST /zzz", routes=routes)
    assert (found.status, found.detail) == (
        "missing",
        "no route but the catch-all GET /{rest:path} takes this path, and it serves only GET",
    )
    not_checked(verdict(tmp_path / "under", "POST /zzz", gap(prefix="/zzz"), routes=routes))
    assert verdict(tmp_path / "elsewhere", "POST /zzz", gap(prefix="/billing"), routes=routes).status == "missing"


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
        assert verdict(tmp_path / f"no{number}", mention, tenant).status == "missing"


def test_a_mention_above_the_gap_prefix_is_still_missing(tmp_path: Path) -> None:
    deep = gap("asgi_mount", "/api/v1/x")
    for number, mention in enumerate(("GET /api", "GET /api/v1", "GET /api/v2", "GET /api/v1/xy", "GET /api/v1/other")):
        assert verdict(tmp_path / str(number), mention, deep).status == "missing", mention
    not_checked(verdict(tmp_path / "at", "GET /api/v1/x", deep))
    not_checked(verdict(tmp_path / "below", "GET /api/v1/x/y", deep))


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
    assert verdict(tmp_path / "elsewhere", "GET /users", mount).status == "missing"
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
    checked = verdict(tmp_path, f"POST {region_prefix}/x", row)
    assert blocked == (checked.status == "not_checked"), (kind, static_files, prefix)


# ── StaticFiles: GET and HEAD ────────────────────────────────────────────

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
        f"the StaticFiles mount at {where} serves any file in its directory to GET and HEAD, and its files are not checked"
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
    assert served.detail is not None and served.detail.startswith("served only by the catch-all GET")
    word = verdict(tmp_path / "word", "GET /articles/camo-types", static(""), routes=routes)
    assert word.detail is not None and word.detail.startswith("served by the catch-all GET")
    stale = gap(
        ROUTES_CAPTURE_STALE, stage=app_routes.STAGE, file=None, line=None, message="the table is old: recapture"
    )
    found = verdict(tmp_path / "stale", "GET /zzz", static("", stage=app_routes.STAGE), stale)
    assert (found.status, found.detail) == ("not_checked", "the table is old: recapture")


# ── unmounted and ambiguous ──────────────────────────────────────────────

TAILS = [
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/a/run", "handler": "a", "line": 1},
    {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/b/run", "handler": "b", "line": 2},
]


def test_a_router_that_is_not_mounted_is_not_checked_under_a_covering_gap(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /legacy/thing").status == "unmounted"
    not_checked(verdict(tmp_path / "under", "GET /legacy/thing", gap(prefix="/legacy")), "unresolved_include")
    not_checked(verdict(tmp_path / "all", "GET /legacy/thing", gap("opaque_router_call")))
    assert verdict(tmp_path / "elsewhere", "GET /legacy/thing", gap(prefix="/billing")).status == "unmounted"
    assert verdict(tmp_path / "kept", "GET /legacy/thing", gap("mount_shadows_route")).status == "unmounted"


def test_a_router_that_is_not_mounted_stays_failing_under_a_static_files_mount(tmp_path: Path) -> None:
    assert verdict(tmp_path, "GET /legacy/thing", static("")).status == "unmounted"


def test_an_ambiguous_tail_stays_failing_under_a_gap_and_a_static_files_mount(tmp_path: Path) -> None:
    assert verdict(tmp_path / "plain", "GET .../run", routes=TAILS).status == "ambiguous"
    assert verdict(tmp_path / "gap", "GET .../run", gap("opaque_router_call"), routes=TAILS).status == "ambiguous"
    assert verdict(tmp_path / "static", "GET .../run", static(""), routes=TAILS).status == "ambiguous"
