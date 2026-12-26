"""Route matching with Starlette semantics on synthetic ``LiveRoute`` lists."""

from __future__ import annotations

import ast
import importlib.metadata
import itertools
import re
from typing import Unpack

import pytest
import starlette.routing
from typing_extensions import TypedDict

from stack_intel import route_matching as rmatch
from stack_intel.backend_model import LiveRoute, Located, RouteKind
from stack_intel.result_types import Confidence
from stack_intel.route_paths import path_key

_ENDPOINT = Located("case", ast.Pass())


def route(method: str, path: str, order: int, *, kind: RouteKind = "http", handler: str | None = None) -> LiveRoute:
    return LiveRoute(
        method=method,
        path=path,
        kind=kind,
        handler=handler or f"h{order}",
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


def routes(*specs: tuple[str, str], kind: RouteKind = "http") -> list[LiveRoute]:
    return [route(m, p, i, kind=kind) for i, (m, p) in enumerate(specs)]


def text(t: str) -> dict[str, str]:
    return {"text": t}


def hole(expr: str, kind: str = "param") -> dict[str, str]:
    return {"hole": kind, "expr": expr}


def url(
    *parts: dict[str, str], method: str = "GET", kind: str = "http", confidence: Confidence = "exact"
) -> rmatch.FrontendUrl:
    return rmatch.prepare_url(list(parts), method, kind, confidence)


class UrlFields(TypedDict, total=False, closed=True):
    kind: str
    confidence: Confidence


def lit(path: str, method: str = "GET", **kw: Unpack[UrlFields]) -> rmatch.FrontendUrl:
    return url(text(path), method=method, **kw)


def found(compiled: rmatch.CompiledRoutes, u: rmatch.FrontendUrl) -> list[tuple[str, str, str, str]]:
    return [(m.route.method, m.route.path, m.confidence, m.reason) for m in compiled.match(u)]


def compile_(rs: list[LiveRoute], *, redirect_slashes: bool = False) -> rmatch.CompiledRoutes:
    return rmatch.compile_backend(rs, redirect_slashes=redirect_slashes)


def test_literal_url_takes_the_first_route_in_dispatch_order() -> None:
    # Starlette tries routes in order: a param route registered first shadows the literal sibling.
    shadowing = compile_(routes(("GET", "/squads/{squad_id}"), ("GET", "/squads/options")))
    assert found(shadowing, lit("/squads/options")) == [("GET", "/squads/{squad_id}", "exact", "literal_on_param")]

    literal_first = compile_(routes(("GET", "/squads/options"), ("GET", "/squads/{squad_id}")))
    assert found(literal_first, lit("/squads/options")) == [("GET", "/squads/options", "exact", "literal")]


def test_literal_url_matches_a_param_route_exactly() -> None:
    compiled = compile_(routes(("GET", "/squads/{squad_id}/articles")))
    assert found(compiled, lit("/squads/default/articles")) == [
        ("GET", "/squads/{squad_id}/articles", "exact", "literal_on_param")
    ]


def test_literal_url_needs_the_same_method() -> None:
    compiled = compile_(routes(("POST", "/squads"), ("GET", "/squads")))
    assert found(compiled, lit("/squads", "GET")) == [("GET", "/squads", "exact", "literal")]
    assert found(compiled, lit("/squads", "DELETE")) == []


@pytest.mark.parametrize(
    ("backend", "frontend", "matches"),
    [
        ("/items/{item_id:int}", "/items/12", True),
        ("/items/{item_id:int}", "/items/abc", False),
        ("/items/{price:float}", "/items/1.5", True),
        ("/items/{price:float}", "/items/x1", False),
        ("/items/{key:uuid}", "/items/123e4567-e89b-12d3-a456-426614174000", True),
        ("/items/{key:uuid}", "/items/not-a-uuid", False),
        ("/files/{rest:path}", "/files/a/b/c.txt", True),
        ("/files/{rest:path}", "/files/", True),
        ("/items/{name:str}", "/items/a", True),
        ("/items/{name:bogus}", "/items/a", False),  # Starlette rejects an unknown convertor
    ],
)
def test_convertors_follow_starlette(backend: str, frontend: str, matches: bool) -> None:
    compiled = compile_(routes(("GET", backend)))
    assert bool(compiled.match(lit(frontend))) is matches


def test_path_convertor_absorbs_hole_segments() -> None:
    compiled = compile_(routes(("GET", "/files/{rest:path}")))
    assert found(compiled, url(text("/files/"), hole("dir"), text("/"), hole("name"))) == [
        ("GET", "/files/{rest:path}", "exact", "param")
    ]


def test_a_path_convertor_before_more_segments_needs_them_at_the_end_of_the_url() -> None:
    compiled = compile_(routes(("GET", "/files/{p:path}/meta")))
    assert found(compiled, url(text("/files/"), hole("id"))) == []
    assert found(compiled, url(text("/files/"), hole("id"), text("/meta"))) == [
        ("GET", "/files/{p:path}/meta", "exact", "param")
    ]
    assert found(compiled, url(text("/files/"), hole("dir"), text("/"), hole("name"), text("/meta"))) == [
        ("GET", "/files/{p:path}/meta", "exact", "param")
    ]
    assert found(compiled, url(text("/files/a/b/meta"))) == [
        ("GET", "/files/{p:path}/meta", "exact", "literal_on_param")
    ]
    assert found(compiled, url(text("/files/"), hole("id"), text("/other"))) == []
    # The path param must absorb at least one segment.
    assert found(compiled, url(text("/files/meta"))) == []


def test_trailing_slash_is_significant_without_redirect_slashes() -> None:
    compiled = compile_(routes(("GET", "/appointments")), redirect_slashes=False)
    assert found(compiled, lit("/appointments/")) == []
    assert found(compiled, lit("/appointments")) == [("GET", "/appointments", "exact", "literal")]
    with_slash = compile_(routes(("GET", "/appointments/")), redirect_slashes=False)
    assert found(with_slash, lit("/appointments")) == []
    assert found(with_slash, url(text("/squads/"), hole("id"), text("/"))) == []


def test_redirect_slashes_turns_a_slash_variant_into_a_possible_redirect() -> None:
    compiled = compile_(routes(("GET", "/appointments")), redirect_slashes=True)
    assert found(compiled, lit("/appointments/")) == [("GET", "/appointments", "possible", "redirect")]
    reverse = compile_(routes(("GET", "/appointments/")), redirect_slashes=True)
    assert found(reverse, lit("/appointments")) == [("GET", "/appointments/", "possible", "redirect")]


def test_query_holes_and_literal_query_text_are_stripped() -> None:
    compiled = compile_(routes(("GET", "/squads")))
    assert found(compiled, url(text("/squads?"), hole("qs", "query"))) == [("GET", "/squads", "exact", "literal")]
    assert found(compiled, url(text("/squads?status=active&x="), hole("x", "query"))) == [
        ("GET", "/squads", "exact", "literal")
    ]


def test_param_hole_prefers_param_routes_over_literal_siblings() -> None:
    compiled = compile_(routes(("GET", "/squads/options"), ("GET", "/squads/{squad_id}")))
    assert found(compiled, url(text("/squads/"), hole("id"))) == [("GET", "/squads/{squad_id}", "exact", "param")]


def test_param_hole_on_a_backend_literal_is_possible() -> None:
    compiled = compile_(routes(("GET", "/squads/options")))
    assert found(compiled, url(text("/squads/"), hole("id"))) == [
        ("GET", "/squads/options", "possible", "hole_on_literal")
    ]


def test_an_earlier_route_that_always_matches_shadows_every_later_route() -> None:
    compiled = compile_(routes(("GET", "/squads/default/{item}"), ("GET", "/squads/{squad_id}/{item}")))
    assert found(compiled, url(text("/squads/default/"), hole("x"))) == [
        ("GET", "/squads/default/{item}", "exact", "param")
    ]
    # Registered first, the param route takes every request the URL can make:
    # Starlette never reaches the literal sibling.
    later = compile_(routes(("GET", "/squads/{squad_id}/{item}"), ("GET", "/squads/default/{item}")))
    assert found(later, url(text("/squads/default/"), hole("x"))) == [
        ("GET", "/squads/{squad_id}/{item}", "exact", "literal_on_param")
    ]
    param_first = compile_(routes(("GET", "/v/{x}/{y}"), ("GET", "/v/export/{id}")))
    assert found(param_first, url(text("/v/export/"), hole("id"))) == [
        ("GET", "/v/{x}/{y}", "exact", "literal_on_param")
    ]


def test_a_possible_earlier_match_never_hides_the_route_starlette_dispatches_to() -> None:
    # `/a/export/${id}` reaches `/a/export/special` only when id is "special";
    # every other value goes to `/a/{x}/{id}`.
    compiled = compile_(routes(("GET", "/a/export/special"), ("GET", "/a/{x}/{id}")))
    assert found(compiled, url(text("/a/export/"), hole("id"))) == [("GET", "/a/{x}/{id}", "exact", "literal_on_param")]


def test_only_routes_that_accept_every_hole_value_shadow() -> None:
    # An int convertor rejects most values, so the str route after it stays reachable.
    compiled = compile_(routes(("GET", "/items/{n:int}"), ("GET", "/items/{name}")))
    assert found(compiled, url(text("/items/"), hole("id"))) == [
        ("GET", "/items/{n:int}", "exact", "param"),
        ("GET", "/items/{name}", "exact", "param"),
    ]
    # A route for another method never shadows: Starlette keeps looking.
    methods = compile_(routes(("POST", "/items/{name}"), ("GET", "/items/{name}")))
    assert found(methods, url(text("/items/"), hole("id"))) == [("GET", "/items/{name}", "exact", "param")]


def test_mixed_segments() -> None:
    # `${m}` is glued to the "-" before it, so it may be empty or hold "/":
    # every route it can reach is possible.
    ym = url(text("/reports/"), hole("y"), text("-"), hole("m"), text("/x"))
    compiled = compile_(routes(("GET", "/reports/{year}-{month}/x")))
    assert found(compiled, ym) == [("GET", "/reports/{year}-{month}/x", "possible", "mixed_segment")]
    whole = compile_(routes(("GET", "/reports/{period}/x")))
    assert found(whole, ym) == [("GET", "/reports/{period}/x", "possible", "mixed_segment")]
    literal = compile_(routes(("GET", "/reports/2024-05/x")))
    assert found(literal, ym) == [("GET", "/reports/2024-05/x", "possible", "mixed_segment")]
    assert found(literal, url(text("/reports/"), hole("y"), text("_"), hole("m"), text("/x"))) == []
    suffix = compile_(routes(("GET", "/files/{file_id}.csv")))
    assert found(suffix, url(text("/files/"), hole("id"), text(".csv"))) == [
        ("GET", "/files/{file_id}.csv", "exact", "mixed_segment")
    ]
    assert found(suffix, lit("/files/abc.csv")) == [("GET", "/files/{file_id}.csv", "exact", "literal_on_param")]


def test_a_hole_glued_mid_path_may_be_empty_or_span_segments() -> None:
    """`/articles${suffix}/files` reaches `/articles/{id}/files` when the
    suffix is "/1" and `/articlesX/files` when it is "X"; neither shadows.
    """
    compiled = compile_(
        routes(
            ("GET", "/articles/{id}/files"),
            ("GET", "/articlesX/files"),
            ("GET", "/articles/files"),
            ("GET", "/articles/{id:int}/files/{n:int}"),
            ("GET", "/squads/{id}/files"),
            ("POST", "/articles/{id}/files"),
        )
    )
    glued = url(text("/articles"), hole("suffix"), text("/files"))
    assert found(compiled, glued) == [
        ("GET", "/articles/{id}/files", "possible", "mixed_segment"),
        ("GET", "/articlesX/files", "possible", "mixed_segment"),
        ("GET", "/articles/files", "possible", "mixed_segment"),
    ]
    longer = url(text("/articlesX"), hole("suffix"), text("/files"))
    assert found(compiled, longer) == [("GET", "/articlesX/files", "possible", "mixed_segment")]
    assert found(compiled, url(text("/articles"), hole("suffix"), text("/files"), method="UNKNOWN"))[-1] == (
        "POST",
        "/articles/{id}/files",
        "possible",
        "method_unknown",
    )
    # A hole that fills its segment is not glued: the usual segment rules apply.
    assert found(compiled, url(text("/articles/"), hole("id"), text("/files"))) == [
        ("GET", "/articles/{id}/files", "exact", "param")
    ]


@pytest.mark.parametrize(
    "path", ["/a/{x}", "/a/{x:int}/b", "/a/{x:float}", "/a/{x:path}", "/a1/{x}-{y}", "/a/b", "/a/{x:nope}"]
)
@pytest.mark.parametrize(
    "parts",
    [
        [text("/a"), hole("g")],
        [text("/a"), hole("g"), text("/b")],
        [text("/a/"), hole("p"), text("-"), hole("g")],
        [text("/a/"), hole("p"), text("1"), hole("g"), text(".5")],
        [text("/a/"), hole("p"), text("/"), hole("q", "unknown")],
    ],
)
def test_character_matching_agrees_with_starlettes_regex(path: str, parts: list[dict[str, str]]) -> None:
    """Brute force over every string of "/a" plus up to 5 characters from a
    small alphabet: the token search finds a common string exactly when one
    exists.
    """
    u = url(*parts)
    front = "".join(
        re.escape(p) if isinstance(p, str) else (".*" if p.glued else "[^/]+")
        for seg in u.segments
        for p in ("/", *seg)
    ) + (".*" if u.trailing is not None else "")
    regex = rmatch.compile_path(path)
    candidates = ("/a" + "".join(t) for n in range(6) for t in itertools.product("/ab15-.", repeat=n))
    expected = any(regex.fullmatch(c) and re.fullmatch(front, c) for c in candidates)
    got = any(rmatch._intersects(rmatch._url_tokens(u), alt) for alt in rmatch._path_tokens(path))
    assert got == expected


def test_character_matching_reads_uuid_and_float_convertors() -> None:
    compiled = compile_(routes(("GET", "/a/{x:uuid}/b"), ("GET", "/a/{x:float}/c")))
    assert found(compiled, url(text("/a"), hole("g"), text("/b"))) == [
        ("GET", "/a/{x:uuid}/b", "possible", "mixed_segment")
    ]
    assert found(compiled, url(text("/a/1"), hole("g"), text("z/c"))) == []
    assert found(compiled, url(text("/a/1"), hole("g"), text("5/c"))) == [
        ("GET", "/a/{x:float}/c", "possible", "mixed_segment")
    ]


def test_trailing_unknown_hole_may_absorb_zero_or_more_segments() -> None:
    compiled = compile_(
        routes(("GET", "/squads/{squad_id}"), ("GET", "/squads/{squad_id}/articles"), ("GET", "/squads"))
    )
    u = url(text("/squads/"), hole("id"), hole("sub", "unknown"))
    assert found(compiled, u) == [
        ("GET", "/squads/{squad_id}", "possible", "trailing_hole"),
        ("GET", "/squads/{squad_id}/articles", "possible", "trailing_hole"),
    ]
    glued = compile_(routes(("GET", "/admin/export"), ("GET", "/admin/exports/all"), ("GET", "/admin/other")))
    assert found(glued, url(text("/admin/export"), hole("suffix", "unknown"))) == [
        ("GET", "/admin/export", "possible", "trailing_hole"),
        ("GET", "/admin/exports/all", "possible", "trailing_hole"),
    ]


def test_a_glued_trailing_hole_still_meets_the_convertors() -> None:
    compiled = compile_(
        routes(("GET", "/items/{id:int}"), ("GET", "/v/{id:uuid}"), ("GET", "/w/{id:uuid}/files"), ("GET", "/s/{x}"))
    )
    assert found(compiled, url(text("/items/n"), hole("n", "unknown"))) == []
    assert found(compiled, url(text("/v/x"), hole("id", "unknown"))) == []
    assert found(compiled, url(text("/w/a"), hole("id", "unknown"))) == [
        ("GET", "/w/{id:uuid}/files", "possible", "trailing_hole")
    ]
    assert found(compiled, url(text("/s/ab"), hole("id", "unknown"))) == [
        ("GET", "/s/{x}", "possible", "trailing_hole")
    ]


def test_unknown_method_matches_every_method_as_possible() -> None:
    compiled = compile_(routes(("GET", "/squads/{squad_id}"), ("PATCH", "/squads/{squad_id}"), ("POST", "/squads")))
    assert found(compiled, url(text("/squads/"), hole("id"), method="UNKNOWN")) == [
        ("GET", "/squads/{squad_id}", "possible", "method_unknown"),
        ("PATCH", "/squads/{squad_id}", "possible", "method_unknown"),
    ]
    assert found(compiled, lit("/squads", "UNKNOWN")) == [("POST", "/squads", "possible", "method_unknown")]


def test_backend_any_method_is_possible() -> None:
    compiled = compile_(routes(("ANY", "/dynamic")))
    assert found(compiled, lit("/dynamic", "DELETE")) == [("ANY", "/dynamic", "possible", "method_unknown")]


def test_websocket_calls_match_only_websocket_routes() -> None:
    rs = [
        route("GET", "/ws/articles/{article_id}/heartbeat", 0),
        route("WS", "/ws/articles/{article_id}/heartbeat", 1, kind="websocket"),
    ]
    compiled = compile_(rs)
    ws = url(text("/ws/articles/"), hole("id"), text("/heartbeat"), method="WS", kind="websocket")
    assert found(compiled, ws) == [("WS", "/ws/articles/{article_id}/heartbeat", "exact", "param")]
    http = url(text("/ws/articles/"), hole("id"), text("/heartbeat"))
    assert found(compiled, http) == [("GET", "/ws/articles/{article_id}/heartbeat", "exact", "param")]


def test_a_prop_flow_variant_caps_the_match_with_reason_prop_flow() -> None:
    compiled = compile_(routes(("GET", "/admin/changes/export"), ("GET", "/admin/options")))
    assert found(compiled, lit("/admin/changes/export", confidence="possible")) == [
        ("GET", "/admin/changes/export", "possible", "prop_flow")
    ]
    # A match that is already possible keeps its own, more specific reason.
    assert found(compiled, url(text("/admin/"), hole("x"), confidence="possible")) == [
        ("GET", "/admin/options", "possible", "hole_on_literal")
    ]


def test_display_path_names_holes_so_path_key_reads_them_as_params() -> None:
    u = url(text("/squads/"), hole("params.squadId"), text("/files/"), hole("encodeURIComponent(id)"))
    shown = rmatch.display_path(u)
    assert shown == "/squads/{params_squadId}/files/{encodeURIComponent_id}"
    assert path_key(shown) == "/squads/{}/files/{}"
    trailing = url(text("/squads/"), hole("id"), hole("sub", "unknown"))
    assert rmatch.display_path(trailing) == "/squads/{id}{sub}"
    assert rmatch.display_path(lit("/appointments/")) == "/appointments/"
    assert rmatch.display_path(url(text("/x?"), hole("q", "query"))) == "/x"


_GUARDED_PATHS = (
    "/a/{x}-{y}",
    "/a/{x}.{y}",
    "/a/{x}--{y}/{z}",
    "/a/{x}{y}",
    "/a/{x:int}-{y}-{z}",
    "/a/{p:path}/b/{q:path}",
    "/a/{p:path}{q:path}",
)
_REQUESTS = (
    "/a/a--",
    "/a/a-b",
    "/a/a-b-c",
    "/a/a..",
    "/a/ab",
    "/a/abc",
    "/a/a",
    "/a/1-a-b",
    "/a/a----/c",
    "/a/a--b/c",
    "/a/x/b/y",
    "/a/x/b/y/b/z",
    "/a/x",
)


@pytest.mark.parametrize("path", _GUARDED_PATHS)
def test_a_path_matches_as_the_installed_starlette_matches_it(path: str) -> None:
    installed = tuple(int(n) for n in importlib.metadata.version("starlette").split(".")[:3])
    ours = rmatch.compile_path(path, era=sum(installed >= change for change in ((0, 43, 0), (1, 11, 2))))
    theirs = starlette.routing.compile_path(path)[0]

    assert [bool(ours.fullmatch(r)) for r in _REQUESTS] == [bool(theirs.match(r)) for r in _REQUESTS]


# CI installs one Starlette, so the other way's answers are written out. Loose first, then from 1.11.2.
@pytest.mark.parametrize(
    ("path", "request_path", "reaches"),
    [
        ("/a/{x}-{y}", "/a/a-b", (True, True)),
        ("/a/{x}-{y}", "/a/a--", (True, False)),
        ("/a/{p:path}-{q}", "/a/x--", (True, False)),
        ("/a/{x:int}-{y}-{z}", "/a/1-a--", (True, False)),
        ("/a/{x}-{y}{z}", "/a/a-b--", (True, False)),
        ("/a/{p:path}/b/{q:path}/c", "/a/x/b/y/b/c", (True, False)),
    ],
)
def test_each_way_of_matching_reaches(path: str, request_path: str, reaches: tuple[bool, bool]) -> None:
    both = (rmatch.compile_path(path), rmatch.compile_path(path, era=2))

    assert tuple(bool(pattern.fullmatch(request_path)) for pattern in both) == reaches


@pytest.mark.parametrize(
    ("versions", "key", "confidence"),
    [
        (("0.42.0",), "123e4567-e89b-12d3-a456-426614174000", "exact"),
        (("0.42.0",), "123E4567-E89B-12D3-A456-426614174000", None),
        (("0.43.0",), "123E4567-E89B-12D3-A456-426614174000", "exact"),
        (("1.11.2",), "123e4567e89b12d3a456426614174000", "exact"),
        ((), "123E4567-E89B-12D3-A456-426614174000", "possible"),
        (("0.42.0", "1.10.0"), "123e4567e89b12d3a456426614174000", "possible"),
    ],
    ids=["strict", "strict-upper", "wide-upper", "wide-undashed", "unknown", "forked"],
)
def test_the_starlette_version_decides_which_uuids_a_route_takes(
    versions: tuple[str, ...], key: str, confidence: str | None
) -> None:
    compiled = rmatch.compile_backend(routes(("GET", "/a/{x:uuid}")), redirect_slashes=True, starlette=versions)

    assert [m[2] for m in found(compiled, lit(f"/a/{key}"))] == ([confidence] if confidence else [])


_GLUED = "/f/{p:path}-{q}"


# Each row: the routes, the URL, and what it reaches before and from the guarded Starlette.
@pytest.mark.parametrize(
    ("paths", "parts", "before", "guarded"),
    [
        ((_GLUED, "/f/{rest}"), [text("/f/"), hole("h"), text("-")], [("/f/{rest}", "exact")], None),
        ((_GLUED, "/f/{rest}"), [text("/f/"), hole("h")], [("/f/{rest}", "exact")], None),
        ((_GLUED,), [text("/f/"), hole("h")], [(_GLUED, "possible")], None),
        ((_GLUED,), [text("/f/"), hole("h"), text("-")], [(_GLUED, "possible")], []),
        (
            ("/f/{p:path}.json", "/f/{rest}"),
            [text("/f/"), hole("h"), text(".json")],
            [("/f/{p:path}.json", "exact")],
            None,
        ),
    ],
    ids=["before-a-later-route", "whole-hole", "alone", "separator-after", "same-shape"],
)
def test_a_path_param_with_more_beside_it_is_not_matched_by_any_hole(
    paths: tuple[str, ...],
    parts: list[dict[str, str]],
    before: list[tuple[str, str]],
    guarded: list[tuple[str, str]] | None,
) -> None:
    for version, reached in (("1.10.0", before), ("1.11.2", before if guarded is None else guarded)):
        rs = routes(*(("GET", path) for path in paths))
        compiled = rmatch.compile_backend(rs, redirect_slashes=True, starlette=(version,))

        assert [(m[1], m[2]) for m in found(compiled, url(*parts))] == reached, version


@pytest.mark.parametrize(
    ("paths", "parts", "reached"),
    [
        (
            ("/f/{p:path}.json", "/f/{rest:path}"),
            [text("/f/a/"), hole("n"), text(".json")],
            [("/f/{p:path}.json", "exact")],
        ),
        (("/f/{p:path}-{q}",), [text("/f/"), hole("d"), text("/x-y")], [("/f/{p:path}-{q}", "exact")]),
        (
            ("/f/{p:path}.json/meta",),
            [text("/f/a/"), hole("n"), text(".json/meta")],
            [("/f/{p:path}.json/meta", "exact")],
        ),
        (("/f/{p:path}.json",), [text("/f/a/"), hole("n")], [("/f/{p:path}.json", "possible")]),
        (("/f/{a}-{p:path}",), [text("/f/x-y/"), hole("n")], [("/f/{a}-{p:path}", "possible")]),
        (("/f/{p:path}.json",), [text("/f/"), hole("d"), text("/report")], []),
        (("/f/{p:path}.json",), [text("/f/a/"), hole("n"), text(".json/")], []),
        (
            ("/{repo:path}.git/{rest:path}", "/{owner}/{name}/{rest:path}"),
            [text("/"), hole("r"), text(".git/info/refs")],
            [("/{repo:path}.git/{rest:path}", "exact")],
        ),
        (
            ("/{repo:path}.git/{rest:path}",),
            [text("/a/"), hole("r"), text(".git/info/refs")],
            [("/{repo:path}.git/{rest:path}", "exact")],
        ),
        (
            ("/f/{p:path}.zip/{m:path}",),
            [text("/f/"), hole("n"), text(".zip/a/"), hole("x")],
            [("/f/{p:path}.zip/{m:path}", "exact")],
        ),
        (
            ("/f/v{p:path}/{q:path}", "/f/{r:path}"),
            [text("/f/v1/"), hole("a"), text("/"), hole("b")],
            [("/f/v{p:path}/{q:path}", "exact")],
        ),
        (
            ("/f/{p:path}/b/{q:path}.json",),
            [text("/f/x/b/c/"), hole("n"), text(".json")],
            [("/f/{p:path}/b/{q:path}.json", "exact")],
        ),
        (
            ("/f/{p:path}.json/{a}/{b}",),
            [text("/f/"), hole("n"), text(".json/"), hole("ab")],
            [("/f/{p:path}.json/{a}/{b}", "possible")],
        ),
        (("/f/v{p:path}/{a}/{b}",), [text("/f/v1/"), hole("ab")], [("/f/v{p:path}/{a}/{b}", "possible")]),
        (("/v{p:path}", "/v{p:path}/{y}"), [text("/v1/"), hole("n")], [("/v{p:path}", "exact")]),
        (
            ("/repos/{repo:path}.git/{a}/{b}",),
            [text("/repos/"), hole("r"), text(".git/"), hole("a"), text("/"), hole("b")],
            [("/repos/{repo:path}.git/{a}/{b}", "exact")],
        ),
        (
            ("/f/v{p:path}/{a}/{b}",),
            [text("/f/v1/"), hole("a"), text("/"), hole("b")],
            [("/f/v{p:path}/{a}/{b}", "exact")],
        ),
        (
            ("/r/{p:path}/blob/{q:path}/raw", "/r/{o:path}"),
            [text("/r/"), hole("h"), text("/blob/a/blob/raw")],
            [("/r/{o:path}", "exact")],
        ),
        (
            ("/r/{p:path}/blob/{q:path}/{n:int}", "/r/{o:path}"),
            [text("/r/"), hole("h"), text("/blob/a/blob/"), hole("n")],
            [("/r/{o:path}", "exact")],
        ),
        (
            ("/{w}/{x}/{y}/{z}", "/{p:path}.json/{a}/{b}/{r:path}"),
            [text("/x.json/"), hole("h"), text("/y/z")],
            [("/{w}/{x}/{y}/{z}", "possible"), ("/{p:path}.json/{a}/{b}/{r:path}", "possible")],
        ),
        (("/items/{x:slug}",), [text("/items/"), hole("s")], [("/items/{x:slug}", "exact")]),
        (
            ("/items/{x:slug}", "/items/{y}"),
            [text("/items/"), hole("s")],
            [("/items/{x:slug}", "exact"), ("/items/{y}", "exact")],
        ),
        (
            ("/{p:path}.j/{q:path}/{x}",),
            [text("/x.j/"), hole("h"), text(".j/"), hole("g")],
            [("/{p:path}.j/{q:path}/{x}", "possible")],
        ),
    ],
    ids=[
        "suffix",
        "literal-last",
        "rest-after",
        "last-hole",
        "str-opens",
        "cannot-end-so",
        "trailing-slash",
        "two-paths",
        "two-paths-wide-first",
        "two-paths-hole-after",
        "two-paths-shadow",
        "second-path-wide",
        "hole-spans-after",
        "hole-spans-after-glued",
        "takes-the-rest",
        "own-sure-match",
        "own-sure-match-opened-by-text",
        "second-path-guarded",
        "second-path-guarded-int",
        "shadowed-span",
        "own-convertor",
        "own-convertor-before-a-param",
        "second-path-guarded-alone",
    ],
)
def test_a_path_param_with_more_beside_it_spans_segments_of_a_url_with_holes(
    paths: tuple[str, ...], parts: list[dict[str, str]], reached: list[tuple[str, str]]
) -> None:
    rs = routes(*(("GET", path) for path in paths))
    compiled = rmatch.compile_backend(rs, redirect_slashes=False, starlette=("1.11.2",))

    assert [(m[1], m[2]) for m in found(compiled, url(*parts))] == reached


def test_a_hole_on_a_literal_after_a_path_param_with_more_beside_it_reaches_that_route() -> None:
    rs = routes(("GET", "/f/{p:path}.json/meta"), ("GET", "/f/{rest:path}"))
    compiled = rmatch.compile_backend(rs, redirect_slashes=False, starlette=("1.11.2",))

    found_, earlier = compiled.readings(url(text("/f/a/"), hole("n"), text(".json/"), hole("x")))

    assert [m.route.path for m in found_] == ["/f/{rest:path}"]
    assert [m.route.path for m in earlier] == ["/f/{p:path}.json/meta"]


@pytest.mark.parametrize(
    ("path", "tail"),
    [
        (_GLUED, ".json"),
        ("/f/v-{p:path}", ".json"),
        ("/f/{p:path}.tar.json", ".json"),
        ("/f/{id:uuid}-{p:path}", "-notes"),
        ("/f/{a}@{p:path}", ".json"),
        ("/f/{p:path}.{ext}", "-notes"),
        ("/f/{a}-{b}", ".json"),
    ],
)
def test_a_hole_that_holds_the_start_of_what_a_segment_takes_reaches_it(path: str, tail: str) -> None:
    for version in ("0.42.0", "1.11.2"):
        compiled = rmatch.compile_backend(routes(("GET", path)), redirect_slashes=True, starlette=(version,))

        assert [m[1:3] for m in found(compiled, url(text("/f/"), hole("h"), text(tail)))] == [(path, "possible")]


@pytest.mark.parametrize(
    ("versions", "path", "reached"),
    [
        (("1.11.1",), "/files/a--", [("/files/{name}-{ver}", "exact", "literal_on_param")]),
        (("1.11.2",), "/files/a--", [("/files/{rest}", "exact", "literal_on_param")]),
        (
            (),
            "/files/a--",
            [
                ("/files/{name}-{ver}", "possible", "starlette_version"),
                ("/files/{rest}", "possible", "starlette_version"),
            ],
        ),
        (("0.49.3", "1.10.0"), "/files/a--", [("/files/{name}-{ver}", "exact", "literal_on_param")]),
        (("1.11.2", "1.12.0"), "/files/a--", [("/files/{rest}", "exact", "literal_on_param")]),
        (
            ("1.10.0", "1.11.2"),
            "/files/a--",
            [
                ("/files/{name}-{ver}", "possible", "starlette_version"),
                ("/files/{rest}", "possible", "starlette_version"),
            ],
        ),
        (("2.0.0",), "/files/a--", [("/files/{rest}", "exact", "literal_on_param")]),
        (("not a version",), "/files/a-b", [("/files/{name}-{ver}", "exact", "literal_on_param")]),
        ((), "/files/a-b", [("/files/{name}-{ver}", "exact", "literal_on_param")]),
    ],
    ids=[
        "before",
        "from",
        "unknown-differs",
        "forked-before",
        "forked-from",
        "forked-across",
        "later",
        "unreadable-agrees",
        "unknown-agrees",
    ],
)
def test_the_starlette_version_decides_what_a_url_reaches(
    versions: tuple[str, ...], path: str, reached: list[tuple[str, str, str]]
) -> None:
    rs = routes(("GET", "/files/{name}-{ver}"), ("GET", "/files/{rest}"))
    compiled = rmatch.compile_backend(rs, redirect_slashes=True, starlette=versions)

    assert [m[1:] for m in found(compiled, lit(path))] == reached
