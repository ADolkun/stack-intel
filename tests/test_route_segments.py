"""A template hole that fills its segment may hold "/", so it may stand for
several consecutive param segments, never for a literal one.
"""

from __future__ import annotations

import ast
from typing import Any

from stack_intel import route_matching as rmatch
from stack_intel.backend_model import LiveRoute, Located

_ENDPOINT = Located("case", ast.Pass())


def compiled(*specs: tuple[str, str]) -> rmatch.CompiledRoutes:
    routes = [
        LiveRoute(
            method=method,
            path=path,
            kind="http",
            handler=f"h{order}",
            handler_id=f"case:h{order}",
            file="backend/case.py",
            line=order + 1,
            registered_file="backend/case.py",
            registered_line=order + 1,
            chain=("case:app",),
            mount="static",
            layers=(),
            order=order,
            endpoint=_ENDPOINT,
        )
        for order, (method, path) in enumerate(specs)
    ]
    return rmatch.compile_backend(routes, redirect_slashes=False)


def template(*parts: str | dict[str, Any], method: str = "GET") -> rmatch.FrontendUrl:
    """Text parts and holes; a hole is ``{"hole": "param", "expr": ...}``."""
    return rmatch.prepare_url([{"text": p} if isinstance(p, str) else p for p in parts], method, "http")


def hole(expr: str, **extra: object) -> dict[str, Any]:
    return {"hole": "param", "expr": expr, **extra}


def found(routes: rmatch.CompiledRoutes, url: rmatch.FrontendUrl) -> list[tuple[str, str, str, str]]:
    return [(m.route.method, m.route.path, m.confidence, m.reason) for m in routes.match(url)]


PLUGINS = compiled(
    ("GET", "/api/plugins/{owner}/{name}"),
    ("GET", "/api/plugins/{owner}/{name}/plan"),
    ("POST", "/api/plugins/{owner}/{name}/apply"),
)


def test_a_hole_over_two_params_lists_every_route_it_may_reach() -> None:
    # Single-segment reading: `plan` lands on `{name}` (exact, literal_on_param).
    # With pluginId = "owner/name" the request is the `/plan` route instead.
    assert found(PLUGINS, template("/api/plugins/", hole("pluginId"), "/plan")) == [
        ("GET", "/api/plugins/{owner}/{name}", "possible", "multi_segment_hole"),
        ("GET", "/api/plugins/{owner}/{name}/plan", "possible", "multi_segment_hole"),
    ]


def test_a_call_with_no_single_segment_reading_matches_through_the_spanning_one() -> None:
    assert found(PLUGINS, template("/api/plugins/", hole("pluginId"), "/apply", method="POST")) == [
        ("POST", "/api/plugins/{owner}/{name}/apply", "possible", "multi_segment_hole"),
    ]
    assert found(PLUGINS, template("/api/plugins/", hole("pluginId"))) == [
        ("GET", "/api/plugins/{owner}/{name}", "possible", "multi_segment_hole"),
    ]


def test_a_hole_never_swallows_a_literal_segment() -> None:
    routes = compiled(("GET", "/accounts/{id}"), ("GET", "/accounts/{id}/transactions"))
    assert found(routes, template("/accounts/", hole("id"))) == [("GET", "/accounts/{id}", "exact", "param")]
    logos = compiled(("GET", "/plugins/logos/{sha}"), ("GET", "/plugins/{owner}/{name}"))
    assert found(logos, template("/plugins/", hole("id"))) == [
        ("GET", "/plugins/{owner}/{name}", "possible", "multi_segment_hole")
    ]


def test_a_slash_free_hole_stays_in_one_segment() -> None:
    assert found(PLUGINS, template("/api/plugins/", hole("n", slash_free=True), "/plan")) == [
        ("GET", "/api/plugins/{owner}/{name}", "exact", "literal_on_param")
    ]
    assert found(PLUGINS, template("/api/plugins/", hole("n", slash_free=True))) == []


def test_a_hole_may_span_more_than_two_params() -> None:
    routes = compiled(("GET", "/f/{a}/{b}/{c}/raw"))
    assert found(routes, template("/f/", hole("key"), "/raw")) == [
        ("GET", "/f/{a}/{b}/{c}/raw", "possible", "multi_segment_hole")
    ]


def test_a_spanning_hole_before_a_path_param() -> None:
    routes = compiled(("GET", "/files/{a}/{b}/{rest:path}"))
    assert found(routes, template("/files/", hole("key"), "/x")) == [
        ("GET", "/files/{a}/{b}/{rest:path}", "possible", "multi_segment_hole")
    ]


def test_a_spanning_reading_still_needs_the_method() -> None:
    # A GET can only be the single-segment reading; the POST route stays out.
    assert found(PLUGINS, template("/api/plugins/", hole("pluginId"), "/apply")) == [
        ("GET", "/api/plugins/{owner}/{name}", "exact", "literal_on_param")
    ]


def test_a_possible_reading_keeps_its_reason() -> None:
    routes = compiled(("GET", "/api/plugins/catalog/{name}"), ("GET", "/api/plugins/{owner}/{name}/plan"))
    assert found(routes, template("/api/plugins/", hole("pluginId"), "/plan")) == [
        ("GET", "/api/plugins/catalog/{name}", "possible", "hole_on_literal"),
        ("GET", "/api/plugins/{owner}/{name}/plan", "possible", "multi_segment_hole"),
    ]
    unknown = template("/api/plugins/", hole("pluginId"), "/plan", method="UNKNOWN")
    assert found(PLUGINS, unknown) == [
        ("GET", "/api/plugins/{owner}/{name}", "possible", "method_unknown"),
        ("GET", "/api/plugins/{owner}/{name}/plan", "possible", "method_unknown"),
    ]
