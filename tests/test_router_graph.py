"""Tests for router_graph: nodes, include edges, Starlette order, snapshot
semantics, factories, mounts, escapes, limitations, the prefilter and the
per-module cache. Scenarios FastAPI can import also run as oracle cases
(test_fastapi_routes_oracle.py); these pin the analyzer's own rules.
"""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Unpack

import pytest
from typing_extensions import TypedDict

from stack_intel import di_map, include_model, router_bases, router_graph
from stack_intel.backend_model import BackendModel, IncludeModel, LiveRoute, Located, PyModule, Unknown
from stack_intel.oracles.fastapi_cases import CASES
from stack_intel.py_sources import PySources
from stack_intel.router_graph import BackendBuilder, build_backend_model

MAIN = "pkg.main:app"


def write(root: Path, files: dict[str, str]) -> None:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


# The include model of the FastAPI version the backend locks (0.135.2), unless a test sets another.
COPY = include_model.for_version("0.135.2", source=None)
LIVE = include_model.for_version("0.143.0", source=None)
UNKNOWN = include_model.for_version(None, source=None, reason="no lock in this test")


class ModelOptions(TypedDict, total=False, closed=True):
    include_model: IncludeModel | None
    python_version_file: str | None
    lock: str | None


def build(tmp_path: Path, files: dict[str, str], app: str = MAIN, **kwargs: Unpack[ModelOptions]) -> BackendModel:
    write(tmp_path, {"pkg/__init__.py": "", **files})
    kwargs.setdefault("include_model", COPY)
    return build_backend_model(tmp_path, "pkg", app, tmp_path, **kwargs)


def guards(route: LiveRoute) -> list[str]:
    """Route-level dependency targets as written (``Depends(x)`` -> ``x``), in order."""
    out: list[str] = []
    for layer in route.layers:
        assert not isinstance(layer.dependencies, Unknown), layer
        for loc in layer.dependencies:
            node = loc.node
            out.append(ast.unparse(node.args[0]) if isinstance(node, ast.Call) and node.args else ast.unparse(node))
    return out


def rows(model: BackendModel) -> list[tuple[str, str, str, list[str]]]:
    return [(r.method, r.path, r.handler, guards(r)) for r in model.routes]


def limits(model: BackendModel) -> list[tuple[str, str | None, int | None]]:
    return [(p.kind, p.file, p.line) for p in model.limitations]


DEPS = """
def verify_key(): ...
def audit(): ...
"""


def test_two_routers_in_one_file_keep_their_own_mounts(tmp_path: Path) -> None:
    """With ``router`` and ``open_router`` in one file, ``/public`` stays under
    ``/open`` without the ``verify_key`` guard: each route follows its own
    router's include, never a mount inferred per file.
    """
    model = build(
        tmp_path,
        {
            "pkg/deps.py": DEPS,
            "pkg/routes/__init__.py": "",
            "pkg/routes/a.py": """
                from fastapi import APIRouter
                router = APIRouter()
                open_router = APIRouter()
                @router.get("/guarded")
                def guarded(): ...
                @open_router.get("/public")
                def public(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI, Depends
                from pkg.routes import a as a_mod
                from pkg.routes.a import router as a_router
                from pkg.deps import verify_key
                app = FastAPI()
                app.include_router(a_router, prefix="/admin", dependencies=[Depends(verify_key)])
                app.include_router(a_mod.open_router, prefix="/open")
                """,
        },
    )
    assert rows(model) == [
        ("GET", "/admin/guarded", "guarded", ["verify_key"]),
        ("GET", "/open/public", "public", []),
    ]
    assert model.limitations == ()
    assert model.diagnostics == ()
    assert [r.chain for r in model.routes] == [
        ("pkg.main:app", "pkg.routes.a:router"),
        ("pkg.main:app", "pkg.routes.a:open_router"),
    ]


def test_a_router_nested_in_the_same_file_gets_both_includes(tmp_path: Path) -> None:
    """``sub`` included into ``router`` in the same file gets the
    app's include guard, then the inner include's guard, in FastAPI's order.
    """
    model = build(
        tmp_path,
        {
            "pkg/deps.py": DEPS,
            "pkg/a.py": """
                from fastapi import APIRouter, Depends
                from pkg.deps import audit
                router = APIRouter()
                sub = APIRouter()
                @sub.get("/s")
                def s(): ...
                router.include_router(sub, prefix="/sub", dependencies=[Depends(audit)])
                """,
            "pkg/main.py": """
                from fastapi import FastAPI, Depends
                from pkg.a import router as a_router
                from pkg.deps import verify_key
                app = FastAPI()
                app.include_router(a_router, prefix="/a", dependencies=[Depends(verify_key)])
                """,
        },
    )
    assert rows(model) == [("GET", "/a/sub/s", "s", ["verify_key", "audit"])]
    [route] = model.routes
    assert [layer.via for layer in route.layers] == ["app", "router", "router", "router", "router", "route decorator"]
    assert [e.parent for e in model.edges] == ["pkg.a:router", "pkg.main:app"]


def test_no_mount_is_inferred_per_file(tmp_path: Path) -> None:
    """A router nobody includes is not live, even when a sibling router in the
    same file is: its routes are listed as unmounted with a limitation.
    """
    model = build(
        tmp_path,
        {
            "pkg/a.py": """
                from fastapi import APIRouter
                router = APIRouter(prefix="/live")
                orphan = APIRouter(prefix="/orphan")
                @router.get("/x")
                def x(): ...
                @orphan.get("/y")
                def y(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.a import router
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert rows(model) == [("GET", "/live/x", "x", [])]
    assert [(r.method, r.path) for r in model.unmounted_routes] == [("GET", "/orphan/y")]
    assert limits(model) == [("unmounted_router", "pkg/a.py", 3)]
    assert (
        "router pkg.a:orphan has 1 route(s), but no include_router or mount the analysis can follow reaches it "
        "from pkg.main:app" in model.limitations[0].message
    )


def test_same_module_include_copies_only_earlier_registrations(tmp_path: Path) -> None:
    """FastAPI copies a child's routes when include_router runs: in the child's
    own module, registrations after the include are not part of it.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI, APIRouter
                app = FastAPI()
                sub = APIRouter(prefix="/sub")
                @sub.get("/early")
                def early(): ...
                app.include_router(sub)
                @sub.get("/late")
                def late(): ...
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/sub/early"]


def test_routes_follow_starlette_registration_order(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/r.py": """
                from fastapi import APIRouter
                router = APIRouter()
                @router.get("/{item_id}")
                def by_id(): ...
                @router.get("/static")
                def static(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.r import router
                app = FastAPI()
                @app.get("/first")
                def first(): ...
                app.include_router(router, prefix="/items")
                @app.get("/last")
                def last(): ...
                """,
        },
    )
    assert [(r.order, r.path) for r in model.routes] == [
        (0, "/first"),
        (1, "/items/{item_id}"),
        (2, "/items/static"),
        (3, "/last"),
    ]


def test_a_router_included_twice_gives_two_route_sets(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/deps.py": DEPS,
            "pkg/v.py": """
                from fastapi import APIRouter
                router = APIRouter()
                @router.get("/items")
                def items(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI, Depends
                from pkg.v import router as v1
                from pkg.v import router as v2
                from pkg.deps import verify_key
                app = FastAPI()
                app.include_router(v1, prefix="/v1")
                app.include_router(v2, prefix="/v2", dependencies=[Depends(verify_key)])
                """,
        },
    )
    assert rows(model) == [("GET", "/v1/items", "items", []), ("GET", "/v2/items", "items", ["verify_key"])]
    assert model.limitations == ()


def test_stacked_decorators_register_bottom_up(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                app = FastAPI()
                @app.get("/top")
                @app.post("/bottom")
                def both(): ...
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("POST", "/bottom"), ("GET", "/top")]
    assert {r.line for r in model.routes} == {5}


CLASS_APP = """
from dataclasses import dataclass
from functools import cache

from fastapi import APIRouter, Depends, FastAPI
from third_party import store

app = FastAPI()
router = APIRouter()


def make_router():
    return APIRouter()


made = make_router()


class Registry:
    def get(self, name): return lambda cls: cls


registry = Registry()


def other(cls): return cls


def dep(): ...
"""

# A decorator that registers a route, and returns the class as it is.
ROUTE_DECORATORS_ON_A_CLASS = [
    '@app.get("/q")',
    '@router.post("/q")',
    '@made.put("/q")',
    '@app.api_route("/q", methods=["PATCH"])',
    '@app.websocket("/q")',
    '@app.get("/q")\n@router.delete("/q")',
]
# Any other one may replace the constructor, a route decorator's name on something that is no router included.
OTHER_DECORATORS_ON_A_CLASS = ["@other", '@registry.get("q")', '@store.get("q")', "@cache"]
# Where the decorated class's constructor is read; ``{}`` is the decorator.
DECORATED_CLASS_PLACES = {
    "the endpoint, constructor inherited": """
class Base:
    def __init__(self, x=Depends(dep)): ...
{}
class Q(Base): ...
app.add_api_route("/use", Q)
""",
    "the endpoint, a dataclass below": """
{}
@dataclass
class Q:
    x: str = Depends(dep)
app.add_api_route("/use", Q)
""",
    "a base of the dependency": """
{}
@dataclass
class Base:
    x: str = Depends(dep)
class Q(Base): ...
app.add_api_route("/use", Q)
""",
    "a dataclass base of a dataclass": """
{}
@dataclass
class Base:
    x: str = Depends(dep)
@dataclass
class Q(Base): ...
app.add_api_route("/use", Q)
""",
    "a router parameter": """
class Base:
    def __init__(self, x=Depends(dep)): ...
def register(target):
    @target.get("/inner")
    {}
    class Q(Base): ...
    target.add_api_route("/use", Q)
register(app)
""",
}


@pytest.mark.parametrize("place", sorted(DECORATED_CLASS_PLACES))
def test_only_a_decorator_that_registers_no_route_hides_a_class_constructor(tmp_path: Path, place: str) -> None:
    template = DECORATED_CLASS_PLACES[place]
    indent = "    " if place == "a router parameter" else ""
    for number, decorator in enumerate([*ROUTE_DECORATORS_ON_A_CLASS, *OTHER_DECORATORS_ON_A_CLASS]):
        source = CLASS_APP + template.format(decorator.replace("\n", f"\n{indent}"))
        model = build(tmp_path / str(number), {"pkg/main.py": source})
        di = di_map.build_di(model)
        [use] = [route for route in di["routes"] if route["path"] == "/use"]
        hidden = [p.message for p in model.dependencies.problems if "may change its constructor" in p.message]
        read = [d["id"] for d in use["deps"]] == ["pkg.main:dep"] and hidden == []
        assert read == (decorator in ROUTE_DECORATORS_ON_A_CLASS), (decorator, use["deps"], hidden)


def test_a_router_factory_makes_one_router_per_call_site(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/f.py": """
                from fastapi import APIRouter
                def make(prefix, **kw):
                    r = APIRouter(prefix=prefix, **kw)
                    @r.get("/ping")
                    def ping(): ...
                    return r
                one = make("/one")
                two = make(prefix="/two", tags=["t"])
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.f import one, two
                app = FastAPI()
                app.include_router(one)
                app.include_router(two)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/one/ping", "/two/ping"]
    assert sorted(n.id for n in model.routers) == ["pkg.f:one", "pkg.f:two", "pkg.main:app"]
    assert {r.handler_id for r in model.routes} == {"pkg.f:make.<locals>.ping"}


def test_a_factory_parameter_reassigned_in_its_body_has_no_known_value(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/f.py": """
                from fastapi import APIRouter
                def make(prefix):
                    prefix = "/v1" + prefix
                    r = APIRouter(prefix=prefix)
                    @r.get("/ping")
                    def ping(): ...
                    return r
                one = make("/one")
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.f import one
                app = FastAPI()
                app.include_router(one)
                """,
        },
    )
    assert "/one/ping" not in [r.path for r in model.routes]
    assert any("assigned in its body" in str(n.prefix) for n in model.routers if n.id == "pkg.f:one")


def test_an_app_factory_runs_its_includes(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/items.py": """
                from fastapi import APIRouter
                router = APIRouter()
                @router.get("/i")
                def i(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.items import router as items_router
                def create_app() -> FastAPI:
                    application = FastAPI(redirect_slashes=False)
                    application.include_router(items_router, prefix="/items")
                    return application
                app = create_app()
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/items/i"]
    assert model.app_id == "pkg.main:app"
    assert model.redirect_slashes is False
    assert model.limitations == ()


def test_programmatic_registration_and_app_router_alias(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI, APIRouter, WebSocket
                VERBS = ["PUT", "DELETE"]
                app = FastAPI()
                r = APIRouter(prefix="/p")
                def handler(): ...
                async def ws(websocket: WebSocket): ...
                r.add_api_route("/h", handler, methods=VERBS)
                r.add_api_websocket_route("/ws", ws)
                r.get("/manual")(handler)
                app.router.include_router(r)
                """,
        },
    )
    assert [(r.method, r.path, r.kind, r.handler) for r in model.routes] == [
        ("DELETE", "/p/h", "http", "handler"),
        ("PUT", "/p/h", "http", "handler"),
        ("WS", "/p/ws", "websocket", "ws"),
        ("GET", "/p/manual", "http", "handler"),
    ]
    assert {r.line for r in model.routes if r.handler == "handler"} == {5}
    assert model.routes[0].registered_line == 7


def test_a_lambda_endpoint_is_located_at_its_own_line(tmp_path: Path) -> None:
    """The id's ``@L`` number and the route's line are both the lambda's line,
    even when the registration call starts on an earlier line.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                app = FastAPI()
                app.add_api_route(
                    "/ping",
                    lambda: {"ok": True},
                    methods=["GET"],
                )
                """,
        },
    )
    [route] = model.routes
    assert (route.handler, route.handler_id, route.line, route.registered_line) == (
        "<lambda>",
        "pkg.main:<lambda>@L5",
        5,
        3,
    )


def test_mounted_fastapi_app_starts_its_own_layers_and_sees_later_routes(tmp_path: Path) -> None:
    """``mount`` keeps a reference to the sub-app (unlike include_router's copy),
    so routes added to it later are live too.
    """
    model = build(
        tmp_path,
        {
            "pkg/deps.py": DEPS,
            "pkg/main.py": """
                from fastapi import FastAPI, Depends
                from fastapi.staticfiles import StaticFiles
                from pkg.deps import verify_key, audit
                app = FastAPI(dependencies=[Depends(verify_key)])
                sub = FastAPI(dependencies=[Depends(audit)])
                app.mount("/sub", sub)
                @sub.get("/ping")
                def ping(): ...
                app.mount("/static", StaticFiles(directory="/tmp"))
                """,
        },
    )
    assert rows(model) == [("GET", "/sub/ping", "ping", ["audit"])]
    assert limits(model) == [("asgi_mount", "pkg/main.py", 9)]
    assert model.routes[0].chain == ("pkg.main:app", "pkg.main:sub")


def test_paths_and_prefixes_evaluate_constants_and_kwargs(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/paths.py": 'API = "/api"\nITEMS = "/items"\n',
            "pkg/k.py": """
                from fastapi import APIRouter
                from pkg.paths import ITEMS
                _PREFIX = "/k"
                router = APIRouter(prefix=_PREFIX)
                @router.get(ITEMS)
                def a(): ...
                @router.get(path=f"{ITEMS}/{{item_id}}")
                def b(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg import paths
                from pkg.k import router
                VERSION = "v9"
                MOUNT = dict(prefix=paths.API + f"/{VERSION}")
                app = FastAPI()
                app.include_router(router, **MOUNT)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/api/v9/k/items", "/api/v9/k/items/{item_id}"]
    assert model.limitations == ()


def test_values_that_cannot_be_evaluated_are_reported_not_guessed(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                import os
                from fastapi import FastAPI, APIRouter
                from pkg.extra import COMMON
                app = FastAPI()
                r = APIRouter(prefix=os.environ["P"], dependencies=COMMON)
                @r.get(os.environ["PATH_X"])
                def x(): ...
                app.include_router(r, prefix=compute())
                """,
            "pkg/extra.py": "COMMON = build()\n",
        },
    )
    assert [r.path for r in model.routes] == [
        '<unresolved: compute()><unresolved: os.environ["P"]><unresolved: os.environ["PATH_X"]>'
    ]
    assert sorted(p.kind for p in model.limitations) == [
        "unresolved_dependencies",
        "unresolved_include_prefix",
        "unresolved_route_path",
        "unresolved_route_prefix",
    ]
    [route] = model.routes
    router_layer = route.layers[2]
    assert isinstance(router_layer.dependencies, Unknown)


def test_conditional_and_deferred_includes_are_marked(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/r.py": """
                from fastapi import APIRouter
                cond = APIRouter(prefix="/cond")
                later = APIRouter(prefix="/later")
                lazy = APIRouter(prefix="/lazy")
                for r in (cond, later, lazy):
                    pass
                @cond.get("/a")
                def a(): ...
                @later.get("/b")
                def b(): ...
                @lazy.get("/c")
                def c(): ...
                """,
            "pkg/main.py": """
                import os
                from fastapi import FastAPI
                from pkg.r import cond, later, lazy
                app = FastAPI()
                if os.environ.get("X"):
                    app.include_router(cond)
                def setup():
                    app.include_router(later)
                hook = lambda: app.include_router(lazy)
                """,
        },
    )
    # Code that may never run is ordered after everything that runs at import.
    assert [(r.path, r.mount) for r in model.routes] == [
        ("/cond/a", "conditional"),
        ("/lazy/c", "deferred"),
        ("/later/b", "deferred"),
    ]
    assert limits(model) == [
        ("conditional_router_mount", "pkg/main.py", 6),
        ("deferred_router_mount", "pkg/main.py", 8),
        ("deferred_router_mount", "pkg/main.py", 9),
    ]
    assert "inside setup()" in model.limitations[1].message
    assert "lambda" in model.limitations[2].message


def test_a_local_flag_name_guards_nothing_in_its_function(tmp_path: Path) -> None:
    """A parameter named ``TYPE_CHECKING`` is that function's own value: its
    block may run. The module-level block still never does.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from typing import TYPE_CHECKING
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                def add(TYPE_CHECKING):
                    if TYPE_CHECKING:
                        @router.get("/f")
                        def f(): ...
                add(True)
                if TYPE_CHECKING:
                    @router.get("/t")
                    def t(): ...
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/f"]


def test_routes_registered_in_code_that_may_never_run_are_reported(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                app = FastAPI()
                @app.get("/now")
                def now(): ...
                def register():
                    @app.get("/later")
                    def later(): ...
                hook = lambda: app.add_api_route("/lazy", now)
                """,
        },
    )
    assert [(r.path, r.mount) for r in model.routes] == [
        ("/now", "static"),
        ("/lazy", "deferred"),
        ("/later", "deferred"),
    ]
    assert limits(model) == [
        ("deferred_route_registration", "pkg/main.py", 6),
        ("deferred_route_registration", "pkg/main.py", 8),
    ]
    assert "inside register()" in model.limitations[0].message
    assert "lambda" in model.limitations[1].message


def test_branch_routers_merge_only_when_neither_was_used_on_its_branch(tmp_path: Path) -> None:
    """Two branches building equally configured routers were merged into one of
    them, so routes registered on the other on its own branch vanished from the
    include (listed as an unmounted router). The merge now stands only while the
    dropped router has no use of its own; otherwise the name is unresolved and
    the include and later routes are reported.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                import os
                from fastapi import APIRouter, FastAPI
                app = FastAPI()
                if os.environ.get("X"):
                    router = APIRouter(prefix="/p")
                    @router.get("/a")
                    def a(): ...
                else:
                    router = APIRouter(prefix="/p")
                    @router.get("/b")
                    def b(): ...
                @router.get("/c")
                def c(): ...
                app.include_router(router)
                """,
        },
    )
    assert model.routes == ()
    assert [(k, line) for k, _, line in limits(model) if k != "unmounted_router"] == [
        ("unresolved_route_router", 12),
        ("unresolved_include", 14),
    ]

    same = build(
        tmp_path / "same",
        {
            "pkg/main.py": """
                import os
                from fastapi import APIRouter, FastAPI
                app = FastAPI()
                if os.environ.get("X"):
                    router = APIRouter(prefix="/p")
                else:
                    router = APIRouter(prefix="/p")
                @router.get("/c")
                def c(): ...
                app.include_router(router)
                """,
        },
    )
    assert [(r.path, r.mount) for r in same.routes] == [("/p/c", "static")]
    assert limits(same) == []


def test_an_unresolvable_include_is_reported(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.plugins import load
                app = FastAPI()
                app.include_router(load())
                app.include_router(missing_name)
                """,
            "pkg/plugins.py": "import importlib\ndef load():\n    return importlib.import_module('x').router\n",
        },
    )
    assert model.routes == ()
    assert [k for k, _, _ in limits(model)] == ["unresolved_include", "unresolved_include"]
    assert "load()" in model.limitations[0].message


def test_include_cycles_are_cut(tmp_path: Path) -> None:
    """Includes across modules copy every registration, so two routers that
    include each other would recurse; the closing edge is cut and reported.
    (In one module the copy-at-include snapshot already ends the recursion.)
    """
    model = build(
        tmp_path,
        {
            "pkg/a.py": """
                from fastapi import APIRouter
                from pkg.b import b
                a = APIRouter(prefix="/a")
                a.include_router(b)
                """,
            "pkg/b.py": """
                from fastapi import APIRouter
                from pkg.a import a
                b = APIRouter(prefix="/b")
                @b.get("/x")
                def x(): ...
                b.include_router(a)
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.a import a
                app = FastAPI()
                app.include_router(a)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/a/b/x"]
    assert limits(model) == [("router_include_cycle", "pkg/b.py", 6)]
    assert "pkg.b:b.include_router(pkg.a:a) closes an include cycle" in model.limitations[0].message


def test_a_same_module_mutual_include_is_no_cycle(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI, APIRouter
                app = FastAPI()
                a = APIRouter(prefix="/a")
                b = APIRouter(prefix="/b")
                @b.get("/x")
                def x(): ...
                a.include_router(b)
                b.include_router(a)
                app.include_router(a)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/a/b/x"]
    assert model.limitations == ()


ESCAPES = {
    "pkg/helpers.py": """
        import external_lib
        def read_state(app, origins):
            return [*origins, *app.state.allowed]
        def register(app):
            app.include_router(object())
        def forward(app):
            external_lib.configure(app)
        def chain(app):
            read_state(app, [])
        def strip(app):
            app.router.routes.clear()
        def setup(app):
            external_lib.configure(app)
            app.router.routes.clear()
        def ident(app):
            return app
        def alias(app):
            routes = app.router.routes
            routes.clear()
        def count(app):
            return len(app.router.routes)
        """,
}


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("read_state(app, ORIGINS)", []),
        ("chain(app)", []),
        ("isinstance(app, FastAPI)", []),
        ("register(app)", ["unresolved_include"]),
        ("forward(app)", ["opaque_router_call"]),
        ("external_lib.wire(app)", ["opaque_router_call"]),
        ("strip(app)", ["opaque_router_change"]),
        ("setup(app)", ["opaque_router_change"]),
        ("ident(app)", ["opaque_router_change"]),
        ("alias(app)", ["opaque_router_change"]),
        ("count(app)", []),
    ],
)
def test_a_router_passed_to_other_code_is_followed(tmp_path: Path, call: str, expected: list[str]) -> None:
    model = build(
        tmp_path,
        {
            **ESCAPES,
            "pkg/main.py": f"""
                import external_lib
                from fastapi import FastAPI
                from pkg.helpers import alias, chain, count, forward, ident, read_state, register, setup, strip
                ORIGINS = ["x"]
                app = FastAPI()
                {call}
                """,
        },
    )
    assert [k for k, _, _ in limits(model)] == expected
    if expected == ["opaque_router_call"]:
        assert model.limitations[0].line == 6
        assert "pkg.main:app is passed to" in model.limitations[0].message
    if expected == ["unresolved_include"]:
        # register() runs at import with `app`, so its include is read, and its child is not a router.
        assert "pkg.main:app.include_router(object())" in model.limitations[0].message


def test_the_instrumentation_allowlist_is_not_an_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "pkg/main.py": """
            from fastapi import FastAPI
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
            app = FastAPI()
            FastAPIInstrumentor.instrument_app(app)
            """,
    }
    assert build(tmp_path, files).limitations == ()
    monkeypatch.setattr(router_graph, "ROUTER_SAFE_EXTERNAL_CALLS", frozenset())
    assert [k for k, _, _ in limits(build(tmp_path, files))] == ["opaque_router_call"]


def test_mutations_and_starlette_registrations_are_reported(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI, Depends
                app = FastAPI()
                app.dependencies = []
                app.router.routes.append(object())
                app.add_route("/raw", lambda request: None)
                app.state.flag = True
                app.openapi = lambda: {}
                """,
        },
    )
    assert limits(model) == [
        ("opaque_router_change", "pkg/main.py", 3),
        ("opaque_router_change", "pkg/main.py", 4),
        ("unsupported_route_registration", "pkg/main.py", 5),
    ]


def test_a_broken_module_is_a_diagnostic_and_the_rest_is_analyzed(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/broken.py": "def (:\n",
            "pkg/main.py": """
                from fastapi import FastAPI
                app = FastAPI()
                @app.get("/ok")
                def ok(): ...
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/ok"]
    assert [(d.kind, d.step, d.file) for d in model.diagnostics] == [("parse_failed", "parse file", "pkg/broken.py")]


def test_a_router_replay_failure_is_named_per_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "pkg/r.py": "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/a')\ndef a(): ...\n",
        "pkg/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/ok')\ndef ok(): ...\n",
    }
    real = router_bases.RouterBases.__init__

    def fail(self: router_bases.RouterBases, module: PyModule) -> None:
        if module.name == "pkg.r":
            raise RecursionError("maximum recursion depth exceeded")
        real(self, module)

    monkeypatch.setattr(router_bases.RouterBases, "__init__", fail)
    model = build(tmp_path, files)
    assert [r.path for r in model.routes] == ["/ok"]
    assert [(d.kind, d.step, d.file) for d in model.diagnostics] == [("analysis_failed", "analyze module", "pkg/r.py")]
    assert "pkg/r.py: could not analyze module (RecursionError" in model.diagnostics[0].message


def test_an_app_that_cannot_be_resolved_is_a_diagnostic(tmp_path: Path) -> None:
    model = build(tmp_path, {"pkg/main.py": "app = make_app()\n"})
    assert model.routes == ()
    assert [(d.kind, d.step) for d in model.diagnostics] == [("unresolved_app", "resolve app")]
    assert model.diagnostics[0].message.startswith("pkg.main:app: could not resolve the app")
    assert model.diagnostics[0].fix == "set backend.app to the module:attribute that binds the FastAPI app"


FACTORY = """\
from fastapi import FastAPI


def create_app():
    app = FastAPI()

    @app.get("/ok")
    def ok(): ...

    return app
"""


def test_a_factory_app_names_the_configurations_that_give_routes(tmp_path: Path) -> None:
    model = build(tmp_path, {"pkg/main.py": FACTORY}, app="pkg.main:create_app()")
    assert model.routes == ()
    [diagnostic] = model.diagnostics
    assert diagnostic.kind == "unresolved_app"
    assert diagnostic.fix == (
        'bind the factory\'s app at module level (app = create_app()) and set app = "pkg.main:app" (or the module '
        'that binds it), or set source = "capture" and lock in [backend] with a [backend.capture] table'
    )


def test_a_factory_bound_at_module_level_resolves_as_the_fix_says(tmp_path: Path) -> None:
    model = build(tmp_path, {"pkg/main.py": FACTORY + "\n\napp = create_app()\n"}, app="pkg.main:app")
    assert [r.path for r in model.routes] == ["/ok"]
    assert model.diagnostics == ()


def _signature(model: BackendModel) -> tuple[object, ...]:
    def route(r: LiveRoute) -> tuple[object, ...]:
        layers = tuple(
            (layer.via, layer.owner, "?" if isinstance(layer.dependencies, Unknown) else len(layer.dependencies))
            for layer in r.layers
        )
        return (r.method, r.path, r.kind, r.handler_id, r.file, r.line, r.chain, r.mount, r.order, layers)

    return (
        model.app_id,
        model.redirect_slashes,
        tuple(route(r) for r in model.routes),
        tuple(route(r) for r in model.unmounted_routes),
        tuple((n.id, n.file, n.line, n.kind, str(n.prefix), n.redirect_slashes) for n in model.routers),
        tuple((e.parent, e.child, str(e.prefix), e.file, e.line, e.mount) for e in model.edges),
        tuple(p.as_dict().items() for p in model.diagnostics),
        tuple(tuple(p.as_dict().items()) for p in model.limitations),
        model.files_scanned,
    )


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_the_prefilter_never_changes_the_model(tmp_path: Path, case_id: str) -> None:
    case = CASES[case_id]
    write(tmp_path, case.files)
    package = case.app.split(".", 1)[0]
    filtered = build_backend_model(tmp_path, package, case.app, tmp_path)
    everything = build_backend_model(tmp_path, package, case.app, tmp_path, prefilter=False)
    assert _signature(filtered) == _signature(everything)


def test_the_prefilter_reaches_modules_that_only_import_a_router(tmp_path: Path) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/r.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
        "pkg/uses.py": "from pkg.r import router\nfrom pkg.hooks import attach\nattach(router)\n",
        "pkg/plain.py": "VALUE = 1\n",
    }
    write(tmp_path, files)
    sources = router_graph.PySources(tmp_path, "pkg", tmp_path).load()
    uses_module, plain_module = sources.module("pkg.uses"), sources.module("pkg.plain")
    assert uses_module is not None
    assert plain_module is not None
    uses = router_bases.prefilter_facts(uses_module)
    assert not uses.direct
    assert uses.touches(frozenset({("pkg.r", "router")}))
    assert not router_bases.prefilter_facts(plain_module).touches(frozenset({("pkg.r", "router")}))


def test_a_one_file_edit_rebuilds_to_the_same_model_as_a_cold_build(tmp_path: Path) -> None:
    case = CASES["c07"]
    write(tmp_path, case.files)
    package = case.app.split(".", 1)[0]
    builder = BackendBuilder(tmp_path, package, case.app, tmp_path, clock=lambda: 10**20)
    builder.build()
    leaf = tmp_path / package / "api" / "routes" / "pkg" / "leaf.py"
    leaf.write_text(leaf.read_text(encoding="utf-8") + "@router.get('/y')\ndef leaf_y(): ...\n", encoding="utf-8")
    warm = builder.build()
    assert builder.sources.changed == {f"{package}.api.routes.pkg.leaf"}
    cold = build_backend_model(tmp_path, package, case.app, tmp_path)
    assert _signature(warm) == _signature(cold)
    assert [r.path for r in warm.routes][:2] == ["/api/v1/c/items/x", "/api/v1/c/items/y"]


def test_the_model_carries_its_sources_and_resolver(tmp_path: Path) -> None:
    model = build(tmp_path, {"pkg/main.py": "from fastapi import FastAPI\nNAME = '/n'\napp = FastAPI()\n"})
    assert model.files_scanned == 2
    assert model.resolver.string(Located("pkg.main", ast.Name("NAME"), None)) == "/n"
    assert model.sources.module("pkg.main") is not None


_TWO_ROUTERS = "".join(
    f"from fastapi import APIRouter\n{n} = APIRouter(prefix='/{n}')\n@{n}.get('/x')\ndef h_{n}(): ...\n"
    for n in ("orig", "other")
)
_HEAD = "from fastapi import FastAPI\nfrom pkg.r import orig as child, other\napp = FastAPI()\n"


def _include_site(tmp_path: Path, main: str) -> tuple[list[tuple[str, str]], list[str]]:
    model = build(tmp_path, {"pkg/r.py": _TWO_ROUTERS, "pkg/main.py": main})
    assert model.diagnostics == ()
    kinds = [p.kind for p in model.limitations if p.kind != "unmounted_router"]
    return [(r.path, r.mount) for r in model.routes], kinds


# Scenarios FastAPI cannot import (or whose branch it cannot take both ways)
# are pinned here; the rest run under the runtime as cases g02-g05.
@pytest.mark.parametrize(
    ("main", "routes", "kinds"),
    [
        # Two reaching bindings, or one the analysis cannot read: reported, never guessed.
        (_HEAD + "if FLAG:\n    child = other\napp.include_router(child)\n", [], ["unresolved_include"]),
        (
            _HEAD + "match other:\n    case child:\n        pass\napp.include_router(child)\n",
            [],
            ["unresolved_include"],
        ),
        (
            _HEAD + "def rebind():\n    global child\n    child = other\nrebind()\napp.include_router(child)\n",
            [],
            ["unresolved_include"],
        ),
        (_HEAD + "type child = other\napp.include_router(child)\n", [], ["unresolved_include"]),
        (
            (
                "from fastapi import FastAPI\nfrom .......r import orig as child\napp = FastAPI()\n"
                "app.include_router(child)\n"
            ),
            [],
            ["unresolved_include"],
        ),
        # A later import does not reach an include that already ran.
        (
            (
                "from fastapi import FastAPI\napp = FastAPI()\napp.include_router(child)\n"
                "from pkg.r import orig as child\n"
            ),
            [],
            ["unresolved_include"],
        ),
        # If the only binding is skipped, the include fails with NameError, so an
        # app that imports at all took it; the module it imports is still one
        # imported under a branch, so what that module registers is conditional.
        (
            (
                "from fastapi import FastAPI\nimport os\nif os.environ.get('X') is None:\n"
                "    from pkg.r import orig as child\n"
                "app = FastAPI()\napp.include_router(child)\n"
            ),
            [("/orig/x", "conditional")],
            ["conditional_import"],
        ),
        # The last unconditional import wins.
        (
            (
                "from fastapi import FastAPI\nfrom pkg.r import orig as child\nfrom pkg.r import other as child\n"
                "app = FastAPI()\napp.include_router(child)\n"
            ),
            [("/other/x", "static")],
            [],
        ),
        # Local names hide the module's: parameters, assignments, lambda
        # parameters, comprehension targets and `del`.
        (_HEAD + "def install(child):\n    app.include_router(child)\n", [], ["unresolved_include"]),
        (_HEAD + "def install():\n    child = make()\n    app.include_router(child)\n", [], ["unresolved_include"]),
        (_HEAD + "hook = lambda child: app.include_router(child)\n", [], ["unresolved_include"]),
        (_HEAD + "def install[child]():\n    app.include_router(child)\n", [], ["unresolved_include"]),
        (_HEAD + "class C[child]:\n    app.include_router(child)\n", [], ["unresolved_include"]),
        (_HEAD + "_ = [app.include_router(child) for child in [other]]\n", [], ["unresolved_include"]),
        (_HEAD + "def install():\n    app.include_router(child)\n    del child\n", [], ["unresolved_include"]),
        # A function called at import runs with the caller's router.
        (_HEAD + "def mount(r):\n    app.include_router(r)\nmount(other)\n", [("/other/x", "static")], []),
        # A function body sees the module binding, even one made below the def.
        (
            _HEAD + "def install():\n    app.include_router(child)\n",
            [("/orig/x", "deferred")],
            ["deferred_router_mount"],
        ),
        (
            (
                "from fastapi import FastAPI\napp = FastAPI()\ndef install():\n    app.include_router(child)\n"
                "from pkg.r import orig as child\n"
            ),
            [("/orig/x", "deferred")],
            ["deferred_router_mount"],
        ),
        (
            _HEAD + "def outer():\n    def inner():\n        global child\n        app.include_router(child)\n",
            [("/orig/x", "deferred")],
            ["deferred_router_mount"],
        ),
        # A function's own import is what its include sees; other functions'
        # imports and deeper scopes do not touch it.
        (
            (
                "from fastapi import FastAPI\nfrom pkg.r import other as child\napp = FastAPI()\n"
                "def a():\n    from pkg.r import orig as child\n    app.include_router(child)\n"
                "def b():\n    from pkg.r import other as child\n"
            ),
            [("/orig/x", "deferred")],
            ["deferred_router_mount"],
        ),
        (
            _HEAD + "def other_fn():\n    from pkg.r import other as child\n    return child\n"
            "def install():\n    app.include_router(child)\n",
            [("/orig/x", "deferred")],
            ["deferred_router_mount"],
        ),
        (
            _HEAD + "def install():\n    def inner():\n        child = other\n    app.include_router(child)\n",
            [("/orig/x", "deferred")],
            ["deferred_router_mount"],
        ),
        # A function body may run after a later module binding.
        (
            _HEAD + "def assemble():\n    app.include_router(child)\nchild = other\nassemble()\n",
            [],
            ["unresolved_include"],
        ),
        # Bindings in other scopes, or after the include, leave the module name alone.
        (
            _HEAD
            + "def _seed(x=(z := 1)):\n    child = other\nclass _C:\n    child = 'attr'\napp.include_router(child)\n",
            [("/orig/x", "static")],
            [],
        ),
        (_HEAD + "app.include_router(child)\ntype child = other\n", [("/orig/x", "static")], []),
        (
            _HEAD + "def f(x):\n    match x:\n        case child:\n            pass\napp.include_router(child)\n",
            [("/orig/x", "static")],
            [],
        ),
        # Any function or method that rebinds the name through `global` may have run.
        (
            _HEAD + "def deco(fn):\n    global child\n    child = other\n    return fn\n@deco\ndef g(): ...\n"
            "app.include_router(child)\n",
            [],
            ["unresolved_include"],
        ),
        (
            _HEAD
            + "class C:\n    def m(self):\n        global child\n        child = other\napp.include_router(child)\n",
            [],
            ["unresolved_include"],
        ),
    ],
    ids=[
        "conditional-rebind",
        "match-capture",
        "global-helper",
        "type-alias",
        "relative-import-too-deep",
        "include-before-import",
        "conditional-only-import",
        "two-imports",
        "parameter",
        "local-assignment",
        "lambda-parameter",
        "function-type-parameter",
        "class-type-parameter",
        "comprehension-target",
        "del",
        "parameter-from-caller",
        "function-body",
        "function-above-import",
        "nested-global",
        "own-local-import",
        "sibling-function-import",
        "deeper-scope-binding",
        "later-module-binding",
        "inert-default-and-class-bindings",
        "type-alias-after-include",
        "match-in-function",
        "decorator-global",
        "method-global",
    ],
)
def test_an_include_sees_only_the_binding_live_when_it_runs(
    tmp_path: Path, main: str, routes: list[tuple[str, str]], kinds: list[str]
) -> None:
    assert _include_site(tmp_path, main) == (routes, kinds)


@pytest.mark.parametrize(
    ("statement", "mount"),
    [
        ("try:\n    pass\nexcept ValueError:\n    app.include_router(child)\n", "conditional"),
        ("match 1:\n    case 1:\n        app.include_router(child)\n", "conditional"),
        ("try:\n    pass\nexcept ValueError:\n    pass\nelse:\n    app.include_router(child)\n", "conditional"),
        ("x = app.include_router(child) if FLAG else None\n", "conditional"),
        ("x = FLAG and app.include_router(child)\n", "conditional"),
        ("x = [app.include_router(child) for _ in range(1)]\n", "conditional"),
        ("x = 1 < 2 < app.include_router(child)\n", "conditional"),
        ("x = (app.include_router(child) for _ in range(1))\n", "deferred"),
        ("def f(x: app.include_router(child)): ...\n", "deferred"),
        ("x: app.include_router(child)\n", "deferred"),
        ("def f[T: app.include_router(child)](): ...\n", "deferred"),
        ("type X = app.include_router(child)\n", "deferred"),
        ("async def install():\n    app.include_router(child)\n", "deferred"),
        ("def install():\n    if FLAG:\n        app.include_router(child)\n", "deferred"),
        ("if FLAG:\n    hook = lambda: app.include_router(child)\n", "deferred"),
        ("hook = lambda x=app.include_router(child): x\n", "static"),
        ("try:\n    app.include_router(child)\nexcept ValueError:\n    pass\n", "static"),
        ("with ctx():\n    app.include_router(child)\n", "static"),
    ],
    ids=[
        "except",
        "match-case",
        "try-else",
        "ternary",
        "short-circuit",
        "comprehension-element",
        "chained-comparison",
        "generator",
        "annotation",
        "variable-annotation",
        "type-parameter-bound",
        "type-alias-value",
        "async-def",
        "branch-in-def",
        "lambda-under-if",
        "lambda-default",
        "try-body",
        "with-body",
    ],
)
def test_an_include_is_marked_by_when_it_may_run(tmp_path: Path, statement: str, mount: str) -> None:
    """Code that may be skipped is conditional; code that runs later or never
    (a function or lambda body, a generator, an annotation) is deferred; an
    include that may not run is listed and reported, never dropped.
    """
    routes, kinds = _include_site(tmp_path, _HEAD + statement)
    assert routes == [("/orig/x", mount)]
    expected: dict[str, object] = {
        "static": [],
        "conditional": ["conditional_router_mount"],
        "deferred": ["deferred_router_mount"],
    }
    assert kinds == expected[mount]


def test_a_registration_that_can_only_run_after_an_include_is_left_out_of_it(tmp_path: Path) -> None:
    """A function nothing calls at import registers on a router the app included
    at import: if it ever runs, FastAPI has already copied the router's routes,
    so the route is not the app's. It is left out and reported, naming the include.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                app = FastAPI()
                app.include_router(router)
                def later():
                    @router.get("/f")
                    def f(): ...
                """,
        },
    )
    assert model.routes == ()
    assert [(k, line) for k, _, line in limits(model)] == [("deferred_route_registration", 6)]
    message = model.limitations[0].message
    assert "runs inside later(), which nothing calls at import" in message
    assert "pkg.main:app.include_router(pkg.main:router) ran at import (pkg/main.py:4)" in message
    assert "not served through that include" in message


def test_a_registration_whose_order_is_unknown_is_listed_as_deferred(tmp_path: Path) -> None:
    """A lambda may run at import before or after the include, and a function
    nothing calls registers on a router included in another function nothing
    calls: the analysis cannot order them, so the routes are listed as deferred
    and reported.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                other = APIRouter()
                def handler(): ...
                hook = lambda: router.add_api_route("/hooked", handler)
                app = FastAPI()
                app.include_router(router)
                def install():
                    app.include_router(other)
                def later():
                    other.add_api_route("/late", handler)
                """,
        },
    )
    assert sorted((r.path, r.mount) for r in model.routes) == [("/hooked", "deferred"), ("/late", "deferred")]
    assert sorted(k for k, _, _ in limits(model)) == [
        "deferred_route_registration",
        "deferred_route_registration",
        "deferred_router_mount",
    ]


def test_a_recursive_factory_is_reported_not_followed(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                def make(n):
                    r = APIRouter()
                    r.include_router(make(n - 1))
                    return r
                app = FastAPI()
                app.include_router(make(3))
                """,
        },
    )
    assert model.routes == ()
    assert [(p.kind, p.line) for p in model.limitations if p.kind == "recursive_router_call"] == [
        ("recursive_router_call", 4)
    ]
    messages = [p.message for p in model.limitations if p.kind == "unresolved_include"]
    assert any("recursive call: make() is already running in this call chain" in m for m in messages)


def test_mutually_recursive_functions_run_once_per_call_chain(tmp_path: Path) -> None:
    """FastAPI registers /done once; following ping -> pong -> ping again would
    register it once per round.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                def ping(n):
                    if n <= 0:
                        @router.get("/done")
                        def done(): ...
                        return
                    pong(n - 1)
                def pong(n):
                    ping(n)
                ping(3)
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/done"]
    [problem] = [p for p in model.limitations if p.kind == "recursive_router_call"]
    assert (problem.line, "ping() is already running in this call chain" in problem.message) == (10, True)


def test_a_call_chain_past_the_depth_limit_is_reported(tmp_path: Path) -> None:
    depth = router_graph.FRAME_MAX_DEPTH + 1
    chain = "".join(f"def f{i}():\n    f{i + 1}()\n" for i in range(depth))
    main = (
        "from fastapi import APIRouter, FastAPI\nrouter = APIRouter()\n"
        + chain
        + f"def f{depth}():\n    router.add_api_route('/deep', lambda: 1)\n"
        + "f0()\napp = FastAPI()\napp.include_router(router)\n"
    )
    model = build(tmp_path, {"pkg/main.py": main})
    # The innermost body still runs as code nothing is known to call.
    assert [(r.path, r.mount) for r in model.routes] == [("/deep", "deferred")]
    [problem] = [p for p in model.limitations if p.kind == "router_call_limit"]
    assert f"more than {router_graph.FRAME_MAX_DEPTH} function calls deep" in problem.message


def _fan_out(root: Path, calls: int, levels: int = 5) -> Path:
    """Functions f0..f{levels} where each calls the next ``calls`` times: the
    call chains grow as ``calls ** levels``.
    """
    body = "".join(f"def f{i}():\n" + "".join(f"    f{i + 1}()\n" for _ in range(calls)) for i in range(levels))
    write(
        root,
        {
            "pkg/__init__.py": "",
            "pkg/main.py": "from fastapi import APIRouter, FastAPI\nrouter = APIRouter()\n"
            + body
            + f"def f{levels}():\n    router.add_api_route('/x', lambda: 1)\n"
            + "f0()\napp = FastAPI()\napp.include_router(router)\n",
        },
    )
    return root


def _recursive(root: Path, calls: int) -> Path:
    """One function calling itself ``calls`` times."""
    body = "".join(f"    build(n - 1, path + '/{k}')\n" for k in range(calls))
    write(
        root,
        {
            "pkg/__init__.py": "",
            "pkg/main.py": "from fastapi import APIRouter, FastAPI\nrouter = APIRouter()\n"
            "def build(n, path):\n    if n <= 0:\n        router.add_api_route(path, lambda: 1)\n        return\n"
            + body
            + "build(1, '')\napp = FastAPI()\napp.include_router(router)\n",
        },
    )
    return root


def test_fan_out_past_the_call_chain_budget_is_reported(tmp_path: Path) -> None:
    model = build_backend_model(_fan_out(tmp_path, 6), "pkg", "pkg.main:app", tmp_path)
    assert any(
        p.kind == "router_call_limit" and f"past the {router_graph.FRAME_BUDGET} call chains" in p.message
        for p in model.limitations
    )


@pytest.mark.scaling
@pytest.mark.parametrize("make", [_fan_out, _recursive], ids=["fan-out", "recursion"])
def test_the_work_of_running_functions_at_import_is_bounded(tmp_path: Path, make: Callable[[Path, int], Path]) -> None:
    """Each call chain runs its function's body again: without the recursion
    check and the call chain budget, doubling the calls per body multiplies the
    work by 2 ** depth.
    """
    import scaling_check

    def made(n: int) -> Path:
        return make(tmp_path / f"n{n}", n)

    def run(root: Path) -> None:
        build_backend_model(root, "pkg", "pkg.main:app", root)

    scaling_check.assert_scales_linearly(made, run, 8)


@pytest.mark.scaling
def test_the_work_per_route_registration_does_not_grow_with_the_routes(tmp_path: Path) -> None:
    """Each registration asks whether the functions on its call chain are used
    only through followed calls: that lookup is kept up to date as call chains
    are added, not rebuilt over every call chain for each registration.
    """
    import scaling_check

    def made(routes: int) -> Path:
        return _fan_out(tmp_path / f"n{routes}", 2, routes.bit_length() - 1)

    def run(root: Path) -> None:
        build_backend_model(root, "pkg", MAIN, root, include_model=LIVE)

    scaling_check.assert_scales_linearly(made, run, 256)


def _many_calls(root: Path, calls: int) -> Path:
    """``calls`` top-level calls in one module to a function that registers a route."""
    write(
        root,
        {
            "pkg/__init__.py": "",
            "pkg/main.py": "from fastapi import APIRouter, FastAPI\nrouter = APIRouter()\n"
            "def add(path):\n    router.add_api_route(path, lambda: 1)\n"
            + "".join(f"add('/r{k}')\n" for k in range(calls))
            + "app = FastAPI()\napp.include_router(router)\n",
        },
    )
    return root


def test_calls_past_the_budget_are_one_limitation(tmp_path: Path) -> None:
    calls = router_graph.FRAME_BUDGET + 50
    model = build_backend_model(_many_calls(tmp_path, calls), "pkg", MAIN, tmp_path)
    [limit] = [p for p in model.limitations if p.kind == "router_call_limit"]
    assert limit.message.startswith("50 call(s) are past the")


@pytest.mark.scaling
def test_calls_past_the_budget_cost_no_more_than_the_ones_within_it(tmp_path: Path) -> None:
    """Three times the calls, most of them past the budget, take at most about
    three times as long: a skipped call is not re-read or reported on its own.
    """
    import scaling_check

    small, large = _many_calls(tmp_path / "small", 4000), _many_calls(tmp_path / "large", 12000)

    def run(root: Path) -> None:
        build_backend_model(root, "pkg", MAIN, root)

    ratio = scaling_check.best_ratio(run, large, small, repeats=2)
    assert ratio < 6, f"three times the calls took {ratio:.2f}x as long"


def test_a_deferred_route_reached_by_several_chains_is_listed_once(tmp_path: Path) -> None:
    from stack_intel.oracles.fastapi_cases import _chain

    model = build(tmp_path, {"pkg/main.py": _chain(20)})
    assert [(r.path, r.mount) for r in model.routes] == [("/leaf", "deferred")]
    assert [p.kind for p in model.limitations] == ["deferred_route_registration", "router_call_limit"]


@pytest.mark.parametrize(
    "imports",
    [
        (
            "if os.environ.get('X'):\n    from . import b  # noqa\napp = FastAPI()\napp.include_router(router)\n"
            "from . import b as b2  # noqa\n"
        ),
        "if os.environ.get('X'): from . import b  # noqa\napp = FastAPI()\napp.include_router(router)\n",
    ],
    ids=["imported-again-after-the-include", "one-line-if"],
)
def test_a_module_first_imported_under_a_branch_is_conditional(tmp_path: Path, imports: str) -> None:
    """Whether its routes exist when the include runs depends on the branch,
    so they are conditional even if the module is imported again later.
    """
    model = build(
        tmp_path,
        {
            "pkg/a.py": "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/a')\ndef a(): ...\n",
            "pkg/b.py": "from .a import router\n@router.get('/b')\ndef b(): ...\n",
            "pkg/main.py": "import os\nfrom fastapi import FastAPI\nfrom .a import router\n" + imports,
        },
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/a", "static"), ("/b", "conditional")]
    line = 5 if "\n    from" in imports else 4
    assert limits(model) == [("conditional_import", "pkg/main.py", line)]


def build_lazy(
    tmp_path: Path, files: dict[str, str], lazy: dict[str, set[int]], **kwargs: Unpack[ModelOptions]
) -> BackendModel:
    """``build`` with the imports on the given lines of each module marked lazy,
    as Python 3.15 parses ``lazy import`` (PEP 810).
    """
    write(tmp_path, {"pkg/__init__.py": "", **files})
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    for name, lines in lazy.items():
        mod = sources.module(name)
        assert mod is not None, name
        for node in ast.walk(mod.tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)) and node.lineno in lines:
                vars(node)["is_lazy"] = 1
    kwargs.setdefault("include_model", COPY)
    return build_backend_model(tmp_path, "pkg", MAIN, tmp_path, sources=sources, **kwargs)


_LAZY_ROUTER = "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/a')\ndef a(): ...\n"


@pytest.mark.parametrize("model", [COPY, LIVE], ids=["copy", "live"])
def test_a_lazy_import_nothing_uses_at_import_is_deferred(tmp_path: Path, model: IncludeModel) -> None:
    """The module, and what it imports first, runs at the first use of the name,
    later or never: its routes are deferred, and the message names the import.
    """
    built = build_lazy(
        tmp_path,
        {
            "pkg/a.py": _LAZY_ROUTER,
            "pkg/b.py": "from .a import router\nfrom . import c  # noqa\n@router.get('/b')\ndef b(): ...\n",
            "pkg/c.py": "from .a import router\n@router.get('/c')\ndef c(): ...\n",
            "pkg/main.py": "from fastapi import FastAPI\nfrom .a import router\nfrom . import b\n"
            "app = FastAPI()\napp.include_router(router)\ndef later():\n    return b\n",
        },
        {"pkg.main": {3}},
        include_model=model,
    )
    assert [(r.path, r.mount) for r in built.routes] == [("/a", "static"), ("/b", "deferred"), ("/c", "deferred")]
    assert limits(built) == [
        ("deferred_route_registration", "pkg/b.py", 3),
        ("deferred_route_registration", "pkg/c.py", 2),
    ]
    messages = [p.message for p in built.limitations]
    assert "the lazy import at pkg/main.py:3 imports it at the first use of the name it binds" in messages[0]
    assert "the lazy import at pkg/main.py:3 imports pkg.b, which imports it, at the first use" in messages[1]


def test_a_lazy_import_used_at_import_runs_its_module_there(tmp_path: Path) -> None:
    """Used before the include, its routes are copied; used after it, FastAPI before
    0.137 never copies them, and a live include serves them.
    """
    files = {
        "pkg/a.py": _LAZY_ROUTER,
        "pkg/admin.py": (
            "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/panel')\ndef panel(): ...\n"
        ),
        "pkg/late.py": "from .a import router\n@router.get('/late')\ndef late(): ...\n",
        "pkg/main.py": "from fastapi import FastAPI\nfrom .a import router\nfrom . import admin, late\n"
        "app = FastAPI()\napp.include_router(admin.router, prefix='/admin')\napp.include_router(router)\n"
        "late.late\n",
    }
    copied = build_lazy(tmp_path, files, {"pkg.main": {3}})
    assert [(r.path, r.mount) for r in copied.routes] == [("/admin/panel", "static"), ("/a", "static")]
    assert limits(copied) == []
    live = build_lazy(tmp_path, files, {"pkg.main": {3}}, include_model=LIVE)
    assert [(r.path, r.mount) for r in live.routes] == [
        ("/admin/panel", "static"),
        ("/a", "static"),
        ("/late", "static"),
    ]


def test_a_lazy_import_first_used_under_a_branch_is_conditional(tmp_path: Path) -> None:
    model = build_lazy(
        tmp_path,
        {
            "pkg/a.py": _LAZY_ROUTER,
            "pkg/b.py": "from .a import router\n@router.get('/b')\ndef b(): ...\n",
            "pkg/main.py": "import os\nfrom fastapi import FastAPI\nfrom .a import router\nfrom . import b\n"
            "if os.environ.get('X'):\n    b.b\napp = FastAPI()\napp.include_router(router)\nb.b\n",
        },
        {"pkg.main": {4}},
        include_model=LIVE,
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/a", "static"), ("/b", "conditional")]
    assert limits(model) == [("conditional_import", "pkg/main.py", 4)]
    assert model.limitations[0].message.startswith(
        "pkg.b is imported at the first use of the name the lazy import at pkg/main.py:4 binds, at "
        "pkg/main.py:6, in code that may not run"
    )


def test_a_lazy_modules_the_analysis_cannot_read_is_reported_at_each_package_import(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/a.py": _LAZY_ROUTER,
            "pkg/b.py": "from .a import router\n@router.get('/b')\ndef b(): ...\n",
            "pkg/main.py": "import os\n__lazy_modules__ = os.environ.get('LAZY', '').split()\n"
            "from fastapi import FastAPI\nfrom .a import router\nimport pkg.b\n"
            "app = FastAPI()\napp.include_router(router)\n",
        },
        include_model=LIVE,
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/a", "static"), ("/b", "deferred")]
    assert limits(model) == [
        ("deferred_route_registration", "pkg/b.py", 2),
        ("unresolved_lazy_modules", "pkg/main.py", 4),
        ("unresolved_lazy_modules", "pkg/main.py", 5),
    ]


_USERS = "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/users')\ndef users(): ...\n"


@pytest.mark.parametrize(
    ("barrel", "main"),
    [
        ("from .users import router as users_router\n", "from .routers import users_router as r\n"),
        ("from . import users\n", "from .routers import users\nr = users.router\n"),
        ("from .users import router as r\n__all__ = ['r']\n", "from .routers import *\n"),
        ("from . import users\n", "from . import routers\nr = routers.users.router\n"),
        ("from . import users\n", "import pkg.routers\nr = pkg.routers.users.router\n"),
        ("from .users import router\n", "from .again import router as r\n"),
    ],
    ids=["from-import", "from-import-then-read", "star", "attribute", "dotted-attribute", "chain"],
)
def test_reading_a_lazy_binding_from_another_module_runs_its_import(tmp_path: Path, barrel: str, main: str) -> None:
    """A from-import of the name, a star import that binds it, or an attribute
    read of it at import runs the lazy import there, through barrels of barrels.
    """
    model = build_lazy(
        tmp_path,
        {
            "pkg/routers/__init__.py": barrel,
            "pkg/routers/users.py": _USERS,
            "pkg/again.py": "from .routers import router\n",
            "pkg/main.py": "from fastapi import FastAPI\n" + main + "app = FastAPI()\napp.include_router(r)\n",
        },
        {"pkg.routers": {1}, "pkg.again": {1}},
        include_model=LIVE,
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/users", "static")]
    assert limits(model) == []


@pytest.mark.parametrize(("version", "mount"), [("3.14", "static"), ("3.15", "deferred"), (None, "deferred")])
def test_lazy_modules_follow_the_python_the_backend_declares(tmp_path: Path, version: str | None, mount: str) -> None:
    files = {
        "pkg/a.py": _LAZY_ROUTER,
        "pkg/b.py": "from .a import router\n@router.get('/b')\ndef b(): ...\n",
        "pkg/main.py": "__lazy_modules__ = ['pkg.b']\nfrom fastapi import FastAPI\nfrom .a import router\n"
        "import pkg.b\napp = FastAPI()\napp.include_router(router)\n",
    }
    if version is not None:
        files[".python-version"] = version + "\n"
    model = build(tmp_path, files, include_model=LIVE, python_version_file=".python-version" if version else None)
    assert [(r.path, r.mount) for r in model.routes] == [("/a", "static"), ("/b", mount)]


def test_a_lazy_read_inside_a_statement_runs_after_what_the_statement_did_before_it(tmp_path: Path) -> None:
    """FastAPI before 0.137 copies at the include, so a module the with-body runs
    after it adds nothing to that include.
    """
    model = build_lazy(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": "from .api import api\n@api.get('/admin')\ndef admin(): ...\nX = 1\n",
            "pkg/main.py": "import contextlib\nfrom fastapi import FastAPI\nfrom .api import api\nfrom . import admin\n"
            "app = FastAPI()\nwith contextlib.nullcontext():\n    app.include_router(api)\n    admin.X\n",
        },
        {"pkg.main": {4}},
    )
    assert [r.path for r in model.routes] == []
    assert limits(model) == []


def test_an_eager_import_inside_a_statement_after_an_include_is_not_copied(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": "from .api import api\n@api.get('/admin')\ndef admin(): ...\n",
            "pkg/main.py": "import contextlib\nfrom fastapi import FastAPI\nfrom .api import api\napp = FastAPI()\n"
            "with contextlib.nullcontext():\n    app.include_router(api)\n    from . import admin  # noqa\n",
        },
    )
    assert [r.path for r in model.routes] == []
    assert limits(model) == []


@pytest.mark.parametrize(
    "loop",
    [
        "for prefix in ('/v1', '/v2'):\n",
        "while os.environ.get('MORE'):\n",
        "with contextlib.nullcontext():\n    for prefix in ('/v1', '/v2'):\n",
    ],
    ids=["for", "while", "for-in-with"],
)
def test_an_import_inside_a_loop_body_runs_before_the_loop(tmp_path: Path, loop: str) -> None:
    """The next pass runs the code before the import again, after the import:
    FastAPI before 0.137 copies the module's routes on that pass.
    """
    indent = "        " if loop.startswith("with") else "    "
    model = build(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": "from .api import api\n@api.get('/admin/me')\ndef me(): ...\n",
            "pkg/main.py": "import contextlib\nimport os\nfrom fastapi import FastAPI\nfrom .api import api\n"
            "app = FastAPI()\n"
            + loop
            + indent
            + "app.include_router(api, prefix='/v')\n"
            + indent
            + "from . import admin  # noqa\n",
        },
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/v/admin/me", "conditional")]


def test_an_import_in_a_loop_else_runs_after_the_loop_body(tmp_path: Path) -> None:
    """The else block runs once, after the last pass, so nothing before it runs again."""
    model = build(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": "from .api import api\n@api.get('/admin/me')\ndef me(): ...\n",
            "pkg/main.py": "from fastapi import FastAPI\nfrom .api import api\napp = FastAPI()\n"
            "for _ in range(2):\n    app.include_router(api, prefix='/v')\nelse:\n    from . import admin  # noqa\n",
        },
    )
    assert [r.path for r in model.routes] == []


def test_a_lazy_read_in_a_def_header_runs_before_its_decorator_registers(tmp_path: Path) -> None:
    """Defaults and decorator expressions are evaluated before the decorator is
    applied, so the lazily imported module registers first.
    """
    model = build_lazy(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": "from .api import api\n@api.get('/admin/me')\ndef me(): ...\ndef dep(): ...\n",
            "pkg/main.py": "from fastapi import Depends, FastAPI\nfrom .api import api\nfrom . import admin\n"
            "@api.get('/admin/{id}')\ndef f(id: str, d=Depends(admin.dep)): ...\n"
            "app = FastAPI()\napp.include_router(api)\n",
        },
        {"pkg.main": {3}},
        include_model=LIVE,
    )
    assert [r.path for r in model.routes] == ["/admin/me", "/admin/{id}"]


def test_a_lazy_read_in_the_statement_of_an_include_runs_before_it(tmp_path: Path) -> None:
    """Python may evaluate the read first (the test of a conditional expression)."""
    model = build_lazy(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": "from .api import api\n@api.get('/admin')\ndef admin(): ...\nX = 1\n",
            "pkg/main.py": "from fastapi import FastAPI\nfrom .api import api\nfrom . import admin\napp = FastAPI()\n"
            "r = app.include_router(api) if admin.X else None\n",
        },
        {"pkg.main": {3}},
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/admin", "conditional")]


_CLASS_BODY_ADMIN = "from .api import api\n@api.get('/admin/me')\ndef me(): ...\nclass Base: ...\nX = 1\n"


@pytest.mark.parametrize(
    ("body", "served"),
    [
        ("class C:\n    app.include_router(api)\n    z = admin.X\n", False),
        ("with nullcontext():\n    class C:\n        app.include_router(api)\n        z = admin.X\n", False),
        ("class C:\n    app.include_router(api)\n    class D:\n        z = admin.X\n", False),
        ("class C:\n    with nullcontext():\n        app.include_router(api)\n        z = admin.X\n", False),
        ("class C:\n    for _ in [1]:\n        app.include_router(api)\n        z = admin.X\n", True),
        ("class C(admin.Base):\n    app.include_router(api)\n", True),
        ("class C:\n    z = admin.X\n    app.include_router(api)\n", True),
    ],
    ids=["body", "class-in-with", "nested-class", "with-in-body", "loop-in-body", "base", "read-first"],
)
def test_a_lazy_read_in_a_class_body_runs_at_the_statement_holding_it(tmp_path: Path, body: str, served: bool) -> None:
    """A class body runs in order, after the class's bases; a loop in it runs its
    body again, so a read there runs before the loop.
    """
    model = build_lazy(
        tmp_path,
        {
            "pkg/api.py": "from fastapi import APIRouter\napi = APIRouter()\n",
            "pkg/admin.py": _CLASS_BODY_ADMIN,
            "pkg/main.py": "from contextlib import nullcontext\nfrom fastapi import FastAPI\nfrom .api import api\n"
            "from . import admin\napp = FastAPI()\n" + body,
        },
        {"pkg.main": {4}},
    )
    assert [r.path for r in model.routes] == (["/admin/me"] if served else [])


def test_a_long_chain_of_re_exports_resolves_without_deep_recursion(tmp_path: Path) -> None:
    hops = 400
    files = {"pkg/__init__.py": "", "pkg/m0.py": "from fastapi import APIRouter\nrouter = APIRouter()\n"}
    files["pkg/m0.py"] += "@router.get('/x')\ndef x(): ...\n"
    files.update({f"pkg/m{i}.py": f"from .m{i - 1} import router\n" for i in range(1, hops)})
    files["pkg/main.py"] = (
        f"from fastapi import FastAPI\nfrom .m{hops - 1} import router\napp = FastAPI()\napp.include_router(router)\n"
    )
    write(tmp_path, files)
    model = build_backend_model(tmp_path, "pkg", MAIN, tmp_path)
    assert [r.path for r in model.routes] == ["/x"]
    assert model.limitations == ()


def test_messages_name_the_argument_and_the_part_that_failed(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/routers.py": """
                from fastapi import APIRouter
                class Base(APIRouter):
                    def __init__(self, **kw):
                        kw.setdefault("prefix", "/base")
                        super().__init__(**kw)
                class Leaf(Base):
                    pass
                """,
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                from .routers import Leaf
                class Cfg:
                    prefix = "/old"
                Cfg.prefix = "/new"
                router = Leaf()
                other = APIRouter(prefix=Cfg.prefix)
                def add(path):
                    @other.get(path)
                    def h(): ...
                for p in ("/a", "/b"):
                    add(p)
                app = FastAPI()
                app.include_router(router)
                app.include_router(other)
                """,
        },
    )
    messages = sorted(p.message for p in model.limitations)
    assert any(
        m.startswith("router pkg.main:router is built by class Leaf, which overrides Base.__init__") for m in messages
    )
    assert "router pkg.main:router: its prefix could not be evaluated (Leaf.__init__ may set it)" in "\n".join(messages)
    assert "router pkg.main:other: prefix=Cfg.prefix could not be evaluated (Cfg: changed in place)" in "\n".join(
        messages
    )
    assert "@other.get(...) on h(): its path could not be evaluated (p: loop target)" in "\n".join(messages)


def test_routers_made_by_one_factory_on_one_line_get_distinct_ids(tmp_path: Path) -> None:
    """A second router from the same line is told apart by the call's column."""
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                def make(p):
                    return APIRouter(prefix=p)
                app = FastAPI()
                app.include_router(make("/a")); app.include_router(make("/b")); app.include_router(make("/c"))
                """,
        },
    )
    ids = [n.id for n in model.routers]
    assert len(ids) == len(set(ids)) == 4
    assert sorted((n.id, n.prefix) for n in model.routers if n.kind == "APIRouter") == [
        ("pkg.main:L5", "/a"),
        ("pkg.main:L5:51", "/b"),
        ("pkg.main:L5:83", "/c"),
    ]


def test_a_local_assigned_twice_is_reported_not_read_as_the_module_name(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                PATH = "/module"
                def make(flag):
                    PATH = "/a"
                    if flag:
                        PATH = "/b"
                    r = APIRouter()
                    @r.get(PATH)
                    def x(): ...
                    return r
                app = FastAPI()
                app.include_router(make(True))
                """,
        },
    )
    assert [r.path for r in model.routes] == ["<unresolved: PATH>"]
    (limit,) = model.limitations
    assert limit.kind == "unresolved_route_path"
    assert "local variable of make(), assigned more than once" in limit.message


def test_a_module_nothing_imports_changes_no_live_router(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/a.py": """
                from fastapi import APIRouter
                router = APIRouter()
                @router.get("/a")
                def a(): ...
                """,
            "pkg/extra.py": """
                from pkg.a import router
                @router.get("/extra")
                def extra(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.a import router
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/a"]
    assert limits(model) == [("unimported_router_change", "pkg/extra.py", 2)]
    assert "pkg.extra is not imported when pkg.main:app is imported" in model.limitations[0].message


_NAMESPACE_USERS = {
    "pkg/ns/users.py": """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("/users")
        def users(): ...
        """,
}


_NO_INIT: dict[str, str] = {}
_BROKEN_INIT = {"pkg/ns/__init__.py": "def (:\n"}
_PARSE_FAILED = [("parse_failed", "parse file", "pkg/ns/__init__.py")]


@pytest.mark.parametrize(
    ("init", "diagnostics"), [(_NO_INIT, []), (_BROKEN_INIT, _PARSE_FAILED)], ids=["namespace", "unparsed-init"]
)
def test_a_star_import_of_a_package_without_an_analyzed_init_imports_nothing(
    tmp_path: Path, init: dict[str, str], diagnostics: list[tuple[str, str, str]]
) -> None:
    """A namespace package has no ``__init__.py`` and so no ``__all__``: Python imports none of
    its submodules for ``*``, so ``pkg.ns.users`` stays unreached. A package whose ``__init__.py``
    does not parse is not an analyzed module either, and is read the same way.
    """
    model = build(
        tmp_path,
        {
            **_NAMESPACE_USERS,
            **init,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.ns import *
                app = FastAPI()
                @app.get("/health")
                def health(): ...
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/health")]
    assert [(d.kind, d.step, d.file) for d in model.diagnostics] == diagnostics
    assert limits(model) == [("unmounted_router", "pkg/ns/users.py", 2)]


@pytest.mark.parametrize(
    ("init", "diagnostics"), [(_NO_INIT, []), (_BROKEN_INIT, _PARSE_FAILED)], ids=["namespace", "unparsed-init"]
)
def test_a_name_such_a_star_import_may_bind_is_unresolved_not_missing(
    tmp_path: Path, init: dict[str, str], diagnostics: list[tuple[str, str, str]]
) -> None:
    """``users`` is bound by the star import only because ``import pkg.ns.users`` set it as an
    attribute of ``pkg.ns``; the analysis does not track that, so the include is reported.
    """
    model = build(
        tmp_path,
        {
            **_NAMESPACE_USERS,
            **init,
            "pkg/main.py": """
                from fastapi import FastAPI
                import pkg.ns.users
                from pkg.ns import *
                app = FastAPI()
                app.include_router(users.router)
                """,
        },
    )
    assert model.routes == ()
    assert [(d.kind, d.step, d.file) for d in model.diagnostics] == diagnostics
    assert limits(model) == [("unresolved_include", "pkg/main.py", 5), ("unmounted_router", "pkg/ns/users.py", 2)]
    (include,) = (p for p in model.limitations if (p.kind, p.file) == ("unresolved_include", "pkg/main.py"))
    assert "star import from a package with no analyzed __init__.py" in include.message


def test_an_app_passed_to_an_outside_library_is_one_limitation(tmp_path: Path) -> None:
    """The Echo shape: under a setting, the app is handed to a package function
    that hands it to an outside library's object. That call is the one place
    routes may come from that the analysis cannot see, so it is reported once,
    at the call in the app module.
    """
    model = build(
        tmp_path,
        {
            "pkg/echo.py": """
                from importlib import import_module
                def _echo_app():
                    return import_module("echo_service.app")
                def mount_echo(app, path):
                    _echo_app().mount_echo(app, path)
                    app.state.authenticator = object()
                """,
            "pkg/routes.py": """
                from fastapi import APIRouter
                router = APIRouter(prefix="/r")
                @router.get("/x")
                def x(): ...
                """,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.echo import mount_echo
                from pkg.routes import router
                ECHO = "/etc/echo.toml"
                app = FastAPI(redirect_slashes=False)
                if ECHO:
                    mount_echo(app, ECHO)
                app.include_router(router)
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/r/x"]
    assert limits(model) == [("opaque_router_call", "pkg/main.py", 7)]
    assert "is passed to mount_echo(...)" in model.limitations[0].message


@pytest.mark.parametrize(
    ("reaches_it", "reason"),
    [
        ('TARGET = "pkg.hooks:later"\n', "later is used at pkg/main.py:2 other than as a call the analysis follows"),
        ('TARGET = "pkg.hooks.later"\n', "later is used at pkg/main.py:2 other than as a call the analysis follows"),
        (
            "print(hooks)\n",
            "every name of pkg.hooks is reachable (module pkg.hooks is used as a value at pkg/main.py:2)",
        ),
        ("from inspect import getmembers as gm\ngm(hooks)\n", "inspect.getmembers() at pkg/main.py:3"),
        ("import importlib as il\nil.import_module(NAME)\n", "importlib.import_module() at pkg/main.py:3"),
        ("import sys\nsys.modules\n", "sys.modules at pkg/main.py:3"),
        ("dir(hooks)\n", "dir(...) at pkg/main.py:2"),
    ],
)
def test_every_way_to_reach_a_function_keeps_its_route_deferred(tmp_path: Path, reaches_it: str, reason: str) -> None:
    """A string naming the function, its module object used as a value, or a
    dynamic lookup (also through an import alias or an attribute call) may run
    it at import before the include, so its route is never left out.
    """
    model = build(
        tmp_path,
        {
            "pkg/hooks.py": """
                from fastapi import APIRouter
                child = APIRouter()
                def handler(): ...
                def later():
                    child.add_api_route("/late", handler)
                """,
            "pkg/main.py": "from pkg import hooks\n"
            + reaches_it
            + "from fastapi import FastAPI\napp = FastAPI()\napp.include_router(hooks.child)\n",
        },
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/late", "deferred")]
    (message,) = [p.message for p in model.limitations if p.kind == "deferred_route_registration"]
    assert reason in message


def test_a_module_read_only_through_constant_attributes_does_not_hide_its_functions(tmp_path: Path) -> None:
    """``hooks.child`` and ``import_module("pkg.hooks").child`` read one name
    each, so ``later`` still provably runs only after the include.
    """
    model = build(
        tmp_path,
        {
            "pkg/hooks.py": """
                from fastapi import APIRouter
                child = APIRouter()
                def handler(): ...
                def later():
                    child.add_api_route("/late", handler)
                """,
            "pkg/main.py": """
                import importlib
                from pkg import hooks
                from fastapi import FastAPI
                app = FastAPI()
                app.include_router(hooks.child)
                importlib.import_module("pkg.hooks").child
                """,
        },
    )
    assert model.routes == ()
    assert [p.kind for p in model.limitations] == ["deferred_route_registration"]
    assert "not served through that include" in model.limitations[0].message


@pytest.mark.parametrize(
    ("lookup", "reason"),
    [
        (
            (
                'import importlib.metadata\nfor ep in importlib.metadata.entry_points(group="pkg.plugins"):\n'
                "    ep.load()()\n"
            ),
            "importlib.metadata.entry_points() at pkg/main.py:3",
        ),
        (
            (
                'from importlib.metadata import entry_points\nfor ep in entry_points(group="pkg.plugins"):\n'
                "    ep.load()()\n"
            ),
            "importlib.metadata.entry_points() at pkg/main.py:3",
        ),
        (
            'import pkg_resources\nfor ep in pkg_resources.iter_entry_points("pkg.plugins"):\n    ep.load()()\n',
            "pkg_resources.iter_entry_points() at pkg/main.py:3",
        ),
    ],
)
def test_an_entry_point_lookup_keeps_a_route_deferred(tmp_path: Path, lookup: str, reason: str) -> None:
    """Entry points name their target (``late = pkg.hooks:later``) in package
    metadata, outside the source, so loading them may run any function at
    import: the route stays listed, and the reason names the lookup.
    """
    model = build(
        tmp_path,
        {
            "pkg/hooks.py": """
                from fastapi import APIRouter
                child = APIRouter()
                def handler(): ...
                def later():
                    child.add_api_route("/late", handler)
                """,
            "pkg/main.py": "from pkg import hooks\n"
            + lookup
            + "from fastapi import FastAPI\napp = FastAPI()\napp.include_router(hooks.child)\n",
        },
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/late", "deferred")]
    (message,) = [p.message for p in model.limitations if p.kind == "deferred_route_registration"]
    assert reason in message


def test_a_call_in_an_evaluated_string_annotation_is_a_use(tmp_path: Path) -> None:
    """``def g(x: "later()")`` runs ``later()`` when the annotation is evaluated
    (typing.get_type_hints, FastAPI reading a signature), so the route stays listed.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                child = APIRouter()
                def handler(): ...
                def later():
                    child.add_api_route("/late", handler)
                def g(x: "later()"): ...
                app = FastAPI()
                app.include_router(child)
                """,
        },
    )
    assert [(r.path, r.mount) for r in model.routes] == [("/late", "deferred")]
    (message,) = [p.message for p in model.limitations if p.kind == "deferred_route_registration"]
    assert "later is used at pkg/main.py:6 other than as a call the analysis follows" in message


def test_methods_none_is_fastapis_default_get(tmp_path: Path) -> None:
    """``methods=None``, written out, through a name or from ``**`` arguments,
    is FastAPI's default: GET, not ANY, and nothing is reported.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                NONE = None
                OPTS = {"methods": None}
                def h(): ...
                router.add_api_route("/literal", h, methods=None)
                router.add_api_route("/name", h, methods=NONE)
                router.add_api_route("/kwargs", h, **OPTS)
                router.add_api_route("/kwargs-set", h, **{"methods": ["put"]})
                @router.api_route("/decorated", methods=None)
                def decorated(): ...
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [
        ("GET", "/literal"),
        ("GET", "/name"),
        ("GET", "/kwargs"),
        ("PUT", "/kwargs-set"),
        ("GET", "/decorated"),
    ]
    assert model.limitations == ()


def test_methods_from_unknown_kwargs_are_reported_as_any(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                def h(): ...
                def opts(): return {}
                router.add_api_route("/x", h, **opts())
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("ANY", "/x")]
    (problem,) = [p for p in model.limitations if p.kind == "unresolved_route_methods"]
    assert "router.add_api_route(...): **opts() could not be evaluated" in problem.message


def test_methods_set_by_a_kwargs_mapping_are_named_with_their_source(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import APIRouter, FastAPI
                router = APIRouter()
                def h(): ...
                OPTS = {"methods": "GET"}
                router.add_api_route("/x", h, **OPTS)
                app = FastAPI()
                app.include_router(router)
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("ANY", "/x")]
    (problem,) = [p for p in model.limitations if p.kind == "unresolved_route_methods"]
    assert 'methods="GET" (from **OPTS) could not be evaluated (not a sequence)' in problem.message


LATE = {
    "pkg/deps.py": DEPS,
    "pkg/items.py": """
        from fastapi import APIRouter
        router = APIRouter(prefix="/items")
        @router.get("/early")
        def early(): ...
        """,
    "pkg/main.py": """
        from fastapi import FastAPI, Depends
        from pkg.deps import verify_key
        from pkg.items import router
        app = FastAPI()
        app.include_router(router, prefix="/v1", dependencies=[Depends(verify_key)])
        @router.get("/late")
        def late(): ...
        """,
}


def test_a_route_added_after_the_include_is_served_only_by_the_live_model(tmp_path: Path) -> None:
    copy = build(tmp_path / "copy", LATE, include_model=COPY)
    assert rows(copy) == [("GET", "/v1/items/early", "early", ["verify_key"])]
    assert copy.limitations == ()

    live = build(tmp_path / "live", LATE, include_model=LIVE)
    assert rows(live) == [
        ("GET", "/v1/items/early", "early", ["verify_key"]),
        ("GET", "/v1/items/late", "late", ["verify_key"]),
    ]
    assert live.limitations == ()
    assert live.include_model is LIVE


def test_an_unknown_fastapi_version_lists_a_late_route_as_deferred_naming_the_lock(tmp_path: Path) -> None:
    """With no ``backend/uv.lock`` to read, the late route is neither dropped
    (the copy model) nor served (the live model): it is listed as deferred,
    and the limitation says why the version is unknown.
    """
    model = build(tmp_path, LATE, include_model=None, lock="backend/uv.lock")
    assert model.include_model.kind == "unknown"
    assert [(r.path, r.mount) for r in model.routes] == [("/v1/items/early", "static"), ("/v1/items/late", "deferred")]
    assert limits(model) == [("deferred_route_registration", "pkg/main.py", 6)]
    (message,) = [p.message for p in model.limitations]
    assert "app.include_router(pkg.items:router) at pkg/main.py:5" in message
    assert "0.137 and later" in message
    assert "backend/uv.lock: could not read lockfile" in message


def test_the_locked_version_in_the_backend_lock_picks_the_model(tmp_path: Path) -> None:
    lock = 'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "{}"\n'
    write(tmp_path / "copy", {"backend/uv.lock": lock.format("0.135.2")})
    write(tmp_path / "live", {"backend/uv.lock": lock.format("0.143.0")})
    assert [r.path for r in build(tmp_path / "copy", LATE, include_model=None, lock="backend/uv.lock").routes] == [
        "/v1/items/early"
    ]
    assert [r.path for r in build(tmp_path / "live", LATE, include_model=None, lock="backend/uv.lock").routes] == [
        "/v1/items/early",
        "/v1/items/late",
    ]


NEVER_CALLED = {
    "pkg/items.py": """
        from fastapi import APIRouter
        router = APIRouter()
        """,
    "pkg/main.py": """
        from fastapi import FastAPI
        from pkg.items import router
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        def register():
            @router.get("/maybe")
            def maybe(): ...
        """,
}


def test_a_registration_that_may_never_run_stays_deferred(tmp_path: Path) -> None:
    """``register()`` is never called at import but an importer may call it:
    the copy model drops the route (the include ran first) and says so; the
    live model would serve it if it ever ran, so it is listed as deferred.
    """
    copy = build(tmp_path / "copy", NEVER_CALLED, include_model=COPY)
    assert copy.routes == ()
    assert [k for k, _, _ in limits(copy)] == ["deferred_route_registration"]
    for name, model in (("live", LIVE), ("unknown", UNKNOWN)):
        built = build(tmp_path / name, NEVER_CALLED, include_model=model)
        assert [(r.path, r.mount) for r in built.routes] == [("/v1/maybe", "deferred")], name
        assert {k for k, _, _ in limits(built)} == {"deferred_route_registration"}, name


MOUNTED = {
    "pkg/items.py": """
        from fastapi import APIRouter, FastAPI
        sub = FastAPI()
        @sub.get("/s")
        def s(): ...
        router = APIRouter(prefix="/items")
        router.mount("/sub", sub)
        @router.get("/one")
        def one(): ...
        """,
    "pkg/main.py": """
        from fastapi import FastAPI
        from pkg.items import router
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        """,
}


def test_a_mount_on_an_included_router_is_served_only_by_the_live_model(tmp_path: Path) -> None:
    copy = build(tmp_path / "copy", MOUNTED, include_model=COPY)
    assert [(r.path, r.mount) for r in copy.routes] == [("/v1/items/one", "static")]

    live = build(tmp_path / "live", MOUNTED, include_model=LIVE)
    # The router's own prefix does not apply to a mount; the include's does.
    assert sorted((r.path, r.mount) for r in live.routes) == [("/v1/items/one", "static"), ("/v1/sub/s", "static")]
    assert live.limitations == ()

    unknown = build(tmp_path / "unknown", MOUNTED, include_model=UNKNOWN)
    assert sorted((r.path, r.mount) for r in unknown.routes) == [("/v1/items/one", "static"), ("/v1/sub/s", "deferred")]
    assert [k for k, _, _ in limits(unknown)] == ["deferred_router_mount"]
    assert "no lock in this test" in unknown.limitations[0].message


def test_a_mount_at_a_path_the_analysis_cannot_evaluate_is_reported(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                import os
                from fastapi import FastAPI
                sub = FastAPI()
                @sub.get("/items")
                def items(): ...
                app = FastAPI()
                app.mount(os.environ["P"], sub)
                """,
        },
    )
    assert [r.path for r in model.routes] == ['<unresolved: os.environ["P"]>/items']
    assert limits(model) == [("unresolved_mount_path", "pkg/main.py", 7)]


def test_mutually_recursive_escapes_are_reported_at_every_call_site(tmp_path: Path) -> None:
    """Following f cuts its call back into g; g's own site must still be checked."""
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                def f(app):
                    g(app)
                    app.router.routes.clear()
                def g(app):
                    f(app)
                app = FastAPI()
                f(app)
                g(app)
                """,
        },
    )
    assert {(kind, line) for kind, _file, line in limits(model)} >= {
        ("opaque_router_change", 8),
        ("opaque_router_change", 9),
    }


def test_a_change_past_the_escape_depth_is_a_change_whichever_site_comes_first(tmp_path: Path) -> None:
    """`a1` reaches `k` past the depth limit and `h` within it; the first
    answer must not decide the second site's.
    """
    body = """
        from fastapi import FastAPI
        def k(app):
            app.router.routes.clear()
        def h(app):
            k(app)
        def a4(app):
            h(app)
        def a3(app):
            a4(app)
        def a2(app):
            a3(app)
        def a1(app):
            a2(app)
        app = FastAPI()
        """
    for calls in ("a1(app)\nh(app)", "h(app)\na1(app)"):
        source = body.rstrip() + "".join(f"\n        {c}" for c in calls.splitlines()) + "\n"
        model = build(tmp_path / calls[:2], {"pkg/main.py": source})
        assert not model.diagnostics
        assert {kind for kind, _file, _line in limits(model)} == {"opaque_router_change"}, calls


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("get_openapi(title='x', version='1', routes=app.routes)", []),
        ("get_openapi('x', '1', app.routes)", []),
        ("sorted(app.routes, key=id)", []),
        ("[*app.routes]", []),
        ("logger.info('routes %s', app.routes)", ["opaque_router_change"]),
        ("keep(routes=app.routes)", ["opaque_router_change"]),
    ],
)
def test_a_route_list_handed_on_inside_a_function_is_a_change_unless_only_read(
    tmp_path: Path, use: str, expected: list[str]
) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": f"""
                import logging
                from fastapi import FastAPI
                from fastapi.openapi.utils import get_openapi
                logger = logging.getLogger(__name__)
                def keep(routes): ...
                def install(app):
                    return {use}
                app = FastAPI()
                install(app)
                """,
        },
    )
    assert [k for k, _, _ in limits(model)] == expected


def test_a_route_under_an_earlier_mount_is_reported_as_never_reached(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                sub = FastAPI()
                @sub.get("/items")
                def items(): ...
                app = FastAPI()
                app.mount("/sub", sub)
                @app.get("/sub/x")
                def shadowed(): ...
                @app.get("/subway")
                def beside(): ...
                """,
        },
    )
    assert [r.path for r in model.routes] == ["/sub/items", "/sub/x", "/subway"]
    assert limits(model) == [("mount_shadows_route", "pkg/main.py", 7)]
    assert "GET /sub/x is registered after pkg.main:app.mount() at pkg/main.py:6" in model.limitations[0].message


@pytest.mark.parametrize(
    ("mount", "route", "caught"),
    [
        ("/sub", "/sub/x", "always"),
        ("/sub", "/subway", None),
        ("/sub", "/sub", None),
        ("/sub", "/sub/", "always"),
        ("", "/x", "always"),
        ("/t/{tenant}", "/t/{tid}/x", "always"),
        ("/t/{tenant:int}", "/t/{tid}/x", "sometimes"),
        ("/v2", "/{version}/health", "sometimes"),
        ("/v2", "/v1/health", None),
        ("/files", "/{rest:path}", "sometimes"),
    ],
)
def test_which_later_routes_a_mount_catches(mount: str, route: str, caught: str | None) -> None:
    assert router_graph._mount_catches(mount, route) == caught


def test_a_route_a_parameterized_mount_may_catch_is_reported(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                sub = FastAPI()
                app = FastAPI()
                app.mount("/v2", sub)
                @app.get("/{version}/health")
                def health(version: str): ...
                """,
        },
    )
    assert limits(model) == [("mount_shadows_route", "pkg/main.py", 5)]
    assert "may send some of the route's requests to the mount" in model.limitations[0].message


def test_a_route_that_is_not_static_lists_the_places_that_decide_whether_it_runs(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                import os
                from fastapi import FastAPI
                app = FastAPI()
                if os.getenv("A"):
                    from pkg.agents import router as agents_router
                    app.include_router(agents_router)
                """,
            "pkg/agents/__init__.py": """
                import os
                from fastapi import APIRouter
                router = APIRouter()
                if os.getenv("B"):
                    from .chat import router as chat_router
                    router.include_router(chat_router)
                """,
            "pkg/agents/chat.py": """
                from fastapi import APIRouter
                router = APIRouter()
                if os.getenv("C"):
                    @router.post("/chat")
                    def chat(): ...
                @router.get("/plain")
                def plain(): ...
                """,
        },
    )
    sites = {r.path: [(s.file, s.line) for s in r.sites] for r in model.routes}
    through = [("pkg/main.py", 6), ("pkg/main.py", 5), ("pkg/agents/__init__.py", 6)]
    assert sites["/chat"] == [*through, ("pkg/agents/chat.py", 4)]
    assert sites["/plain"] == [*through, ("pkg/agents/chat.py", 6)]
    assert [r.mount for r in model.routes] == ["conditional", "conditional"]
    assert {(p.kind, p.file, p.line) for p in model.limitations if p.kind.startswith("conditional")} == {
        ("conditional_router_mount", "pkg/agents/__init__.py", 6),
        ("conditional_import", "pkg/main.py", 5),
        ("conditional_router_mount", "pkg/main.py", 6),
    }


def test_a_static_route_lists_no_places(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/x')\ndef x(): ...\n",
        },
    )
    assert [(r.mount, r.sites) for r in model.routes] == [("static", ())]


@pytest.mark.parametrize(
    ("child", "fix"),
    [
        ("auth_lib.get_router()", "configure [backend.capture] and run stack-intel capture"),
        ("auth_lib.router", "configure [backend.capture] and run stack-intel capture"),
        ("users.get_router(1, 2)", "configure [backend.capture] and run stack-intel capture"),
        ("plugins.load_router()", None),
        ("plugins.make().router", None),
        ("plugins.ROUTERS[0]", None),
    ],
)
def test_an_unresolved_include_carries_a_fix_only_for_a_router_a_library_builds(
    tmp_path: Path, child: str, fix: str | None
) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": f"""
                from fastapi import FastAPI
                import auth_lib
                from pkg import plugins
                users = auth_lib.Users(1)
                app = FastAPI()
                app.include_router({child})
                """,
            "pkg/plugins.py": (
                "ROUTERS = []\n\ndef load_router():\n    return ROUTERS[0]\n\ndef make():\n    return ROUTERS\n"
            ),
        },
    )
    assert [(p.kind, p.fix) for p in model.limitations] == [("unresolved_include", fix)]


@pytest.mark.parametrize(
    ("source", "prefix"),
    [
        ('app.include_router(lib.router, prefix="/auth")', "/auth"),
        ("app.include_router(lib.router)", ""),
        (
            'api = APIRouter(prefix="/api")\napi.include_router(lib.router, prefix="/v1")\napp.include_router(api)',
            "/api/v1",
        ),
        ('app.include_router(lib.router, prefix=f"/{NAME}")', None),
        ("api = APIRouter(prefix=NAME)\napi.include_router(lib.router)\napp.include_router(api)", None),
        ('api = APIRouter(prefix="/api")\napi.include_router(lib.router)', None),
    ],
)
def test_an_unresolved_include_records_its_full_static_prefix(tmp_path: Path, source: str, prefix: str | None) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": f"""
                from fastapi import APIRouter, FastAPI
                import lib
                NAME = make_name()
                app = FastAPI()
                {source.replace(chr(10), chr(10) + "                ")}
                """,
        },
    )
    assert [p.prefix for p in model.limitations if p.kind == "unresolved_include"] == [prefix]


_CHAT = """
    from fastapi import APIRouter
    router = APIRouter()
    @router.get("/chat")
    def chat(): ...
    """
_AGENTS_INIT = """
    CHAT_ENABLED = flag()
    if CHAT_ENABLED:
        from .chat import router
    """


def chat_route(model: BackendModel) -> LiveRoute:
    return next(r for r in model.routes if r.path == "/chat")


@pytest.mark.parametrize(
    ("main", "extra"),
    [
        ("from pkg.agents.chat import router", {}),
        ("from pkg.wiring import router", {"pkg/wiring.py": "from pkg.agents.chat import router\n"}),
    ],
    ids=["direct", "through-an-import-that-always-runs"],
)
def test_a_module_an_import_that_always_runs_also_reaches_is_not_conditional(
    tmp_path: Path, main: str, extra: dict[str, str]
) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": f"""
                from fastapi import FastAPI
                {main}
                app = FastAPI()
                app.include_router(router)
                """,
            "pkg/agents/__init__.py": _AGENTS_INIT,
            "pkg/agents/chat.py": _CHAT,
            **extra,
        },
    )
    route = chat_route(model)
    assert (route.mount, route.sites) == ("static", ())
    assert [p.kind for p in model.limitations] == []


def test_a_module_only_a_conditional_import_reaches_keeps_the_condition(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.agents import router
                app = FastAPI()
                app.include_router(router)
                """,
            "pkg/agents/__init__.py": _AGENTS_INIT,
            "pkg/agents/chat.py": _CHAT,
        },
    )
    route = chat_route(model)
    assert route.mount == "conditional"
    assert [(s.file, s.line) for s in route.sites] == [
        ("pkg/main.py", 4),
        ("pkg/agents/__init__.py", 3),
        ("pkg/agents/chat.py", 3),
    ]
    assert [(p.kind, p.file, p.line) for p in model.limitations] == [
        ("conditional_import", "pkg/agents/__init__.py", 3)
    ]


def test_a_router_handed_to_same_named_functions_is_reported_once_and_both_are_recorded(tmp_path: Path) -> None:
    helper = "def ping():\n    return {}\n\n\ndef setup(r):\n    r.add_api_route('/a', ping)\n"
    model = build(
        tmp_path,
        {
            "pkg/a.py": helper,
            "pkg/b.py": helper,
            "pkg/main.py": (
                "import os\n\nfrom fastapi import APIRouter, FastAPI\n\nif os.environ.get('X'):\n"
                "    from pkg.a import setup\nelse:\n    from pkg.b import setup\n\nrouter = APIRouter()\n"
                "app = FastAPI()\napp.include_router(router)\n\n\ndef later():\n    setup(router)\n"
            ),
        },
    )
    (opaque,) = [p for p in model.limitations if p.kind == "opaque_router_call"]
    assert opaque.message.count("registers routes on it (.add_api_route) (in setup)") == 1
    assert {(h.file, h.qualname, h.param) for h in model.handed} == {
        ("pkg/a.py", "setup", "r"),
        ("pkg/b.py", "setup", "r"),
    }


_TWO_USERS = {
    "pkg/legacy/__init__.py": "",
    "pkg/legacy/users.py": """
        from fastapi import APIRouter
        router = APIRouter(prefix="/legacy")
        @router.get("/u")
        def u(): ...
        """,
    "pkg/ns/users.py": """
        from fastapi import APIRouter
        router = APIRouter(prefix="/new")
        @router.get("/u")
        def u(): ...
        """,
}


def _star_main(ns_init: str, main: str) -> dict[str, str]:
    return {**_TWO_USERS, "pkg/ns/__init__.py": ns_init, "pkg/main.py": main}


_LEGACY_THEN_STAR = """
    from fastapi import FastAPI
    from pkg.legacy.users import router
    from pkg.ns import *
    app = FastAPI()
    app.include_router(router)
    """


@pytest.mark.parametrize(
    "ns_init",
    ['from pkg.ns.users import router\n__all__ = ["router"]\n', "from pkg.ns.users import router\n"],
    ids=["all", "public-names"],
)
def test_a_star_import_that_exports_the_name_rebinds_it(tmp_path: Path, ns_init: str) -> None:
    model = build(tmp_path, _star_main(ns_init, _LEGACY_THEN_STAR))
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/new/u")]
    assert limits(model) == [("unmounted_router", "pkg/legacy/users.py", 2)]


def test_a_star_import_whose_exports_lack_the_name_keeps_it(tmp_path: Path) -> None:
    ns_init = 'from pkg.ns.users import router\n__all__ = ["other"]\nother = 1\n'
    model = build(tmp_path, _star_main(ns_init, _LEGACY_THEN_STAR))
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/legacy/u")]
    assert limits(model) == [("unmounted_router", "pkg/ns/users.py", 2)]


@pytest.mark.parametrize(
    "ns_init",
    [
        "from pkg.ns.users import router\n__all__ = [n for n in ['router']]\n",
        "from pkg.ns.users import *\n",
    ],
    ids=["computed-all", "own-star-of-unknown-exports"],
)
def test_a_star_import_whose_exports_are_unknown_makes_the_name_ambiguous(tmp_path: Path, ns_init: str) -> None:
    """Either router may be the one included: both are listed, under a limitation."""
    files = _star_main(ns_init, _LEGACY_THEN_STAR)
    if "import *" in ns_init:
        files["pkg/ns/users.py"] = files["pkg/ns/users.py"] + "__all__ = [n for n in ['router']]\n"
    model = build(tmp_path, files)
    assert sorted(r.path for r in model.routes) == ["/legacy/u", "/new/u"]
    assert limits(model) == [("unresolved_include", "pkg/main.py", 5)]
    assert "may hold one of 2 values" in model.limitations[0].message


def test_a_star_import_from_outside_the_package_makes_the_name_unresolved(tmp_path: Path) -> None:
    main = _LEGACY_THEN_STAR.replace("from pkg.ns import *", "from os.path import *")
    model = build(tmp_path, _star_main("", main))
    assert model.routes == ()
    assert ("unresolved_include", "pkg/main.py", 5) in limits(model)


def test_a_star_import_in_a_block_that_may_run_rebinds_too(tmp_path: Path) -> None:
    main = """
        from fastapi import FastAPI
        from pkg.legacy.users import router
        try:
            from pkg.ns import *
        except ImportError:
            pass
        app = FastAPI()
        app.include_router(router)
        """
    model = build(tmp_path, _star_main('from pkg.ns.users import router\n__all__ = ["router"]\n', main))
    assert sorted(r.path for r in model.routes) == ["/legacy/u", "/new/u"]
    assert limits(model) == [("unresolved_include", "pkg/main.py", 8)]


def test_an_explicit_import_after_a_star_import_wins(tmp_path: Path) -> None:
    main = """
        from fastapi import FastAPI
        from pkg.ns import *
        from pkg.legacy.users import router
        app = FastAPI()
        app.include_router(router)
        """
    model = build(tmp_path, _star_main('from pkg.ns.users import router\n__all__ = ["router"]\n', main))
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/legacy/u")]
    assert limits(model) == [("unmounted_router", "pkg/ns/users.py", 2)]


def test_a_star_import_rebinds_a_module_whose_attribute_is_read(tmp_path: Path) -> None:
    main = """
        from fastapi import FastAPI
        from pkg.legacy import users
        from pkg.ns import *
        app = FastAPI()
        app.include_router(users.router)
        """
    model = build(tmp_path, _star_main('from . import users\n__all__ = ["users"]\n', main))
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/new/u")]
    assert limits(model) == [("unmounted_router", "pkg/legacy/users.py", 2)]


_TWO_DEPS = {
    "pkg/legacy/__init__.py": "",
    "pkg/legacy/deps.py": "def check(): ...\n",
    "pkg/ns/deps.py": "def check(): ...\n",
}


@pytest.mark.parametrize(
    ("ns_init", "expected"),
    [
        ("X = 1\n", None),
        ('X = 1\n__all__ = ["deps"]\n', None),
        ('X = 1\n__all__ = ["X"]\n', ["pkg.legacy.deps:check"]),
    ],
    ids=["no-all", "all-with-the-submodule", "all-without-it"],
)
def test_a_star_import_of_a_package_may_bind_a_submodule(
    tmp_path: Path, ns_init: str, expected: list[str] | None
) -> None:
    """Without ``__all__``, ``from pkg.ns import *`` binds every public attribute of the package,
    which includes ``pkg.ns.deps`` once anything has imported it.
    """
    model = build(
        tmp_path,
        {
            **_TWO_DEPS,
            "pkg/ns/__init__.py": ns_init,
            "pkg/main.py": """
                from fastapi import Depends, FastAPI
                from pkg.legacy import deps
                import pkg.ns.deps
                from pkg.ns import *
                app = FastAPI()
                @app.get("/x", dependencies=[Depends(deps.check)])
                def x(): ...
                """,
        },
    )
    (route,) = model.routes
    ids = [use.target.id for use in model.dependencies.route_deps(route)]
    if expected is None:
        assert ids != ["pkg.legacy.deps:check"]
        assert all(i.startswith("unresolved:") for i in ids), ids
    else:
        assert ids == expected


_API = {
    "pkg/models.py": "X = 1\n",
    "pkg/api.py": "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api')\n@router.get('/x')\ndef x(): ...\n",
}


def test_a_function_defined_before_a_star_import_that_does_not_export_its_names_keeps_them(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            **_API,
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.api import router
                app = FastAPI()
                def setup():
                    app.include_router(router)
                from pkg.models import *
                setup()
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/api/x")]
    assert limits(model) == []


def test_a_function_defined_before_a_star_import_that_rebinds_its_name_may_see_either(tmp_path: Path) -> None:
    main = """
        from fastapi import FastAPI
        from pkg.legacy.users import router
        app = FastAPI()
        def setup():
            app.include_router(router)
        from pkg.ns import *
        setup()
        """
    model = build(tmp_path, _star_main('from pkg.ns.users import router\n__all__ = ["router"]\n', main))
    assert "/new/u" in [r.path for r in model.routes]
    assert ("unresolved_include", "pkg/main.py", 5) in limits(model)


def test_an_include_whose_router_and_parent_are_both_unresolved_is_reported(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            **_API,
            "pkg/main.py": """
                import importlib
                from fastapi import FastAPI
                app = FastAPI()
                def load_app():
                    return importlib.import_module("pkg.main").app
                holder = load_app()
                r = importlib.import_module("pkg.api").router
                holder.include_router(r)
                """,
        },
    )
    assert model.routes == ()
    assert sorted(limits(model)) == [("unmounted_router", "pkg/api.py", 2), ("unresolved_include", "pkg/main.py", 8)]


def test_a_star_import_of_a_module_that_deletes_the_name_may_not_rebind_it(tmp_path: Path) -> None:
    ns_init = "from pkg.ns.users import router\nother = router\ndel router\n"
    model = build(tmp_path, _star_main(ns_init, _LEGACY_THEN_STAR))
    assert "/new/u" not in [r.path for r in model.routes]
    assert ("unresolved_include", "pkg/main.py", 5) in limits(model)


def test_a_star_import_of_a_module_that_imports_the_name_back_keeps_it(tmp_path: Path) -> None:
    """The circular-views layout: ``views`` reads ``app`` from ``main`` while ``main`` runs its
    star import, so the name ``views`` exports is ``main``'s own, as bound before the star.
    """
    model = build(
        tmp_path,
        {
            "pkg/main.py": "from fastapi import FastAPI\napp = FastAPI()\nfrom pkg.views import *\n",
            "pkg/views.py": "from pkg.main import app\n@app.get('/v')\ndef v(): ...\n",
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/v")]
    assert limits(model) == []


def test_a_star_import_of_the_package_itself_changes_nothing(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            **_API,
            "pkg/__init__.py": "from fastapi import FastAPI\nfrom .api import router\napp = FastAPI()\n"
            "from . import *\napp.include_router(router)\n",
        },
        app="pkg:app",
    )
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/api/x")]
    assert limits(model) == []


def test_a_relative_star_import_rebinds_too(tmp_path: Path) -> None:
    main = _LEGACY_THEN_STAR.replace("from pkg.ns import *", "from .ns import *")
    model = build(tmp_path, _star_main('from .users import router\n__all__ = ["router"]\n', main))
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/new/u")]
    assert limits(model) == [("unmounted_router", "pkg/legacy/users.py", 2)]


@pytest.mark.parametrize("event", ["route", "include"])
def test_an_event_on_a_router_that_may_be_one_of_several_is_reported(tmp_path: Path, event: str) -> None:
    """``router`` may be the star import's or its own; the app includes the one ``mine`` holds,
    so what is registered on ``router`` may or may not be served there.
    """
    use = "@router.get('/r')\ndef r(): ...\n" if event == "route" else "router.include_router(extra)\n"
    model = build(
        tmp_path,
        {
            **_TWO_USERS,
            "pkg/extra.py": "from fastapi import APIRouter\nextra = APIRouter()\n@extra.get('/r')\ndef r(): ...\n",
            "pkg/ns/__init__.py": "import os\nif os.environ.get('X'):\n    from .users import router\n",
            "pkg/main.py": "from fastapi import FastAPI, APIRouter\nfrom pkg.extra import extra\n"
            "router = APIRouter(prefix='/mine')\nmine = router\nfrom pkg.ns import *\n"
            + use
            + "app = FastAPI()\napp.include_router(mine)\n",
        },
    )
    kind = "unresolved_route_router" if event == "route" else "unresolved_include"
    assert (kind, "pkg/main.py", 6) in limits(model)


def test_a_module_that_read_the_name_part_way_through_may_star_export_a_later_value(tmp_path: Path) -> None:
    """``views`` ran while ``main`` had bound ``router`` once of twice: the star import may
    put back either value, so the include is not certain.
    """
    files = {
        **_star_main("", ""),
        "pkg/ns/__init__.py": "from pkg.ns.users import router\n",
        "pkg/other.py": "import pkg.views\n",
        "pkg/views.py": "from pkg.main import router\n",
        "pkg/main.py": "from fastapi import FastAPI\nfrom pkg.legacy.users import router\nimport pkg.other\n"
        "from pkg.ns import router\nfrom pkg.views import *\napp = FastAPI()\napp.include_router(router)\n",
    }
    model = build(tmp_path, files)
    assert ("unresolved_include", "pkg/main.py", 7) in limits(model)


@pytest.mark.parametrize("delete", ["del users\n", "import os\nif os.environ.get('X'):\n    del users\n"])
def test_a_name_the_source_deletes_may_be_its_submodule(tmp_path: Path, delete: str) -> None:
    files = {
        **_TWO_USERS,
        "pkg/api/__init__.py": "from pkg.legacy import users\n" + delete,
        "pkg/api/users.py": _TWO_USERS["pkg/ns/users.py"],
        "pkg/main.py": "from fastapi import FastAPI\nfrom pkg.api import users\napp = FastAPI()\n"
        "app.include_router(users.router)\n",
    }
    del files["pkg/ns/users.py"]
    model = build(tmp_path, files)
    assert "/new/u" in [r.path for r in model.routes]
    assert ("unresolved_include", "pkg/main.py", 4) in limits(model)


def test_two_star_imports_after_a_function_that_export_nothing_it_reads_keep_its_names(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            **_API,
            "pkg/schemas.py": "Y = 2\n",
            "pkg/main.py": """
                from fastapi import FastAPI
                from pkg.api import router
                app = FastAPI()
                def setup():
                    app.include_router(router)
                from pkg.models import *
                from pkg.schemas import *
                setup()
                """,
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/api/x")]
    assert limits(model) == []


def test_an_include_of_one_of_several_routers_says_the_routes_may_come_from_either(tmp_path: Path) -> None:
    ns_init = "from pkg.ns.users import router\n__all__ = [n for n in ['router']]\n"
    model = build(tmp_path, _star_main(ns_init, _LEGACY_THEN_STAR))
    (include,) = (p for p in model.limitations if p.kind == "unresolved_include")
    assert "missing" not in include.message
    assert "may come from any of them" in include.message
    assert sorted(r.path for r in model.routes) == ["/legacy/u", "/new/u"]


def test_a_del_of_a_local_name_leaves_the_module_name_alone(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/deps.py": (
                "from fastapi import APIRouter\nrouter = APIRouter(prefix='/d')\n"
                "@router.get('/x')\ndef x(): ...\n"
                "def cleanup(items):\n    for router in items:\n        del router\n"
                "class Holder:\n    router = 1\n    del router\n"
            ),
            "pkg/main.py": (
                "from fastapi import FastAPI\nfrom pkg.deps import router\napp = FastAPI()\n"
                "app.include_router(router)\n"
            ),
        },
    )
    assert [(r.method, r.path) for r in model.routes] == [("GET", "/d/x")]
    assert limits(model) == []


def test_a_del_of_a_local_name_leaves_a_dependency_resolved(tmp_path: Path) -> None:
    model = build(
        tmp_path,
        {
            "pkg/deps.py": "def get_db(): ...\ndef cleanup():\n    get_db = None\n    del get_db\n",
            "pkg/main.py": "from fastapi import Depends, FastAPI\nfrom pkg.deps import get_db\napp = FastAPI()\n"
            "@app.get('/x', dependencies=[Depends(get_db)])\ndef x(): ...\n",
        },
    )
    (route,) = model.routes
    assert [use.target.id for use in model.dependencies.route_deps(route)] == ["pkg.deps:get_db"]


@pytest.mark.parametrize(
    "deleter",
    [
        "if True:\n    del router\n",
        "def drop():\n    global router\n    del router\n",
        "other = 1\ndel (other, router)\n",
        "del [router]\n",
    ],
    ids=["module-level-block", "global-in-a-function", "tuple-target", "list-target"],
)
def test_a_del_at_module_level_or_under_global_may_remove_the_name(tmp_path: Path, deleter: str) -> None:
    model = build(
        tmp_path,
        {
            "pkg/deps.py": "from fastapi import APIRouter\nrouter = APIRouter(prefix='/d')\n"
            "@router.get('/x')\ndef x(): ...\n" + deleter,
            "pkg/main.py": (
                "from fastapi import FastAPI\nfrom pkg.deps import router\napp = FastAPI()\n"
                "app.include_router(router)\n"
            ),
        },
    )
    assert ("unresolved_include", "pkg/main.py", 4) in limits(model)


def test_an_include_of_a_router_and_an_unresolved_candidate_lists_no_routes_and_says_so(tmp_path: Path) -> None:
    model = build(tmp_path, _star_main("__all__ = [n for n in ['router']]\n", _LEGACY_THEN_STAR))
    assert model.routes == ()
    (include,) = (p for p in model.limitations if p.kind == "unresolved_include")
    assert "listed" not in include.message
    assert "missing" in include.message


HANDS_A_CLASS = {
    "a name": 'app.add_api_route("/s", Search)',
    "a module attribute": 'app.add_api_route("/s", found.Search)',
    "a keyword": 'app.add_api_route("/s", endpoint=Search)',
    "a websocket": 'app.add_api_websocket_route("/s", Search)',
    "a decorator applied by hand": 'app.get("/s")(Search)',
    "an alias": 'Other = Search\napp.add_api_route("/s", Other)',
    "a nested class": 'app.add_api_route("/s", found.Outer.Search)',
}


@pytest.mark.parametrize("handed", list(HANDS_A_CLASS))
def test_a_class_handed_to_a_registering_call_is_its_handler(tmp_path: Path, handed: str) -> None:
    main = "from fastapi import FastAPI\nfrom pkg import found\nfrom pkg.found import Search\n\napp = FastAPI()\n"
    found = "class Search:\n    pass\n\n\nclass Outer:\n    class Search:\n        pass\n"
    model = build(tmp_path, {"pkg/found.py": found, "pkg/main.py": main + HANDS_A_CLASS[handed] + "\n"})
    (route,) = model.routes
    handler_id, line = ("pkg.found:Outer.Search", 6) if handed == "a nested class" else ("pkg.found:Search", 1)
    assert (route.handler, route.handler_id, route.file, route.line) == ("Search", handler_id, "pkg/found.py", line)


MAY_BE_ANOTHER = {
    "either branch": "if FLAG:\n    S = A\nelse:\n    S = B\n",
    "a failed import": "try:\n    from pkg.found import A as S\nexcept ImportError:\n    S = B\n",
    "a function or a class": "if FLAG:\n    S = f\nelse:\n    S = A\n",
}


@pytest.mark.parametrize("bound", list(MAY_BE_ANOTHER))
def test_a_name_that_may_be_one_of_several_is_no_class_handler(tmp_path: Path, bound: str) -> None:
    main = (
        "from fastapi import FastAPI\nfrom pkg.found import FLAG, A, B, f\n\napp = FastAPI()\n"
        + MAY_BE_ANOTHER[bound]
        + 'app.add_api_route("/s", S)\n'
    )
    found = "FLAG = True\n\n\nclass A:\n    pass\n\n\nclass B:\n    pass\n\n\ndef f():\n    pass\n"
    model = build(tmp_path, {"pkg/found.py": found, "pkg/main.py": main})
    (route,) = model.routes
    expected = "pkg.found:f" if bound == "a function or a class" else "unresolved:pkg.main:S"
    assert route.handler_id == expected


def _import_chain(root: Path, modules: int) -> Path:
    """A router that reaches the app through ``modules`` modules, each importing it from the one before."""
    files = {
        "pkg/__init__.py": "",
        "pkg/m0.py": "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/a')\ndef a(): ...\n",
        "pkg/main.py": (
            f"from fastapi import FastAPI\nfrom pkg.m{modules} import router\n"
            "app = FastAPI()\napp.include_router(router)\n"
        ),
    }
    files.update({f"pkg/m{i}.py": f"from pkg.m{i - 1} import router\n" for i in range(1, modules + 1)})
    write(root, files)
    return root


def _unresolved_includes(root: Path, includes: int) -> Path:
    lines = "".join(f"app.include_router(plugins.router_{i})\n" for i in range(includes))
    write(
        root,
        {
            "pkg/__init__.py": "",
            "pkg/main.py": f"import plugins\nfrom fastapi import FastAPI\napp = FastAPI()\n{lines}",
        },
    )
    return root


@pytest.mark.scaling
@pytest.mark.parametrize(("make", "n"), [(_import_chain, 300), (_unresolved_includes, 300)], ids=["chain", "includes"])
def test_the_work_per_router_module_and_include_does_not_grow_with_them(
    tmp_path: Path, make: Callable[[Path, int], Path], n: int
) -> None:
    import scaling_check

    def made(size: int) -> Path:
        return make(tmp_path / f"n{size}", size)

    def run(root: Path) -> BackendModel:
        return build_backend_model(root, "pkg", MAIN, root, include_model=LIVE)

    model = run(made(3))
    assert len(model.routes) == 1 if make is _import_chain else len(model.limitations) == 3
    scaling_check.assert_scales_linearly(made, run, n)


_REGISTERS = """\
from pkg.router import router

def handler(): ...

def register():
    router.add_api_route("/a", handler)
"""


@pytest.mark.parametrize(
    "files",
    [
        {"setup.py": "from pkg.registers import register\nregister()\n"},
        {"setup.py": "from .registers import register as again\nagain()\n"},
        {"setup.py": "from pkg import registers\nregisters.register()\n"},
        {"setup.py": "import pkg.registers\npkg.registers.register()\n"},
        {"setup.py": "from pkg.registers import *\nregister()\n"},
        {
            "again.py": "from pkg.registers import register\n",
            "setup.py": "from pkg.again import register\nregister()\n",
        },
        {"again.py": "from pkg.registers import *\n", "setup.py": "from pkg.again import register\nregister()\n"},
        {
            "again.py": "from pkg.registers import register\ndef twice():\n    register()\n",
            "setup.py": "from pkg.again import twice\ntwice()\n",
        },
        # The wrapper's module sorts before the one it calls into.
        {
            "a_wrapper.py": "from pkg import registers\ndef wrapped():\n    registers.register()\n",
            "setup.py": "from pkg.a_wrapper import wrapped\nwrapped()\n",
        },
    ],
    ids=[
        "from",
        "relative-renamed",
        "module",
        "dotted",
        "star",
        "re-export",
        "star-re-export",
        "caller",
        "early-caller",
    ],
)
def test_a_module_that_only_imports_a_registering_function_is_read(tmp_path: Path, files: dict[str, str]) -> None:
    model = build(
        tmp_path,
        {
            "pkg/router.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
            "pkg/registers.py": _REGISTERS,
            "pkg/main.py": (
                "from fastapi import FastAPI\nimport pkg.setup\nfrom pkg.router import router\n"
                "app = FastAPI()\napp.include_router(router)\n"
            ),
            **{f"pkg/{name}": source for name, source in files.items()},
        },
    )
    assert [route.path for route in model.routes] == ["/a"]
