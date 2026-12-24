"""A ``[backend]`` without ``package``: ``main.py`` beside ``routers/``, run as ``uvicorn main:app``.

Every top-level module and regular package under the root is the backend. A top-level directory
without ``__init__.py`` is imported only when no installed package has its name, which the analysis
cannot see, so what it holds ends in an ``unresolved`` limitation and never in a route.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import analysis_runtime, cli, include_model, runner, runtime_check, tool_answers, ts_bridge
from stack_intel import server as mcp_server
from stack_intel.backend_model import BackendModel, Unknown
from stack_intel.config import ConfigError, ConfigFile, load_config
from stack_intel.py_sources import NAMESPACE_REASON, TEST_REASON, PySources, flat_tops, stdlib_reason
from stack_intel.router_graph import build_backend_model

CONFIG = """\
[backend]
root = "."
app = "main:app"

[docs]
scope = ["docs/**/*.md"]
"""

MAIN = """\
from fastapi import Depends, FastAPI

from dependencies import get_token
from routers import items

app = FastAPI()
app.include_router(items.router, prefix="/items", dependencies=[Depends(get_token)])


@app.get("/health")
def health():
    return {}
"""

ITEMS = """\
from fastapi import APIRouter

router = APIRouter()


@router.get("/{item_id}")
def read_item(item_id: str):
    return item_id
"""

FILES = {
    "main.py": MAIN,
    "dependencies.py": "def get_token():\n    return 'token'\n",
    "routers/__init__.py": "",
    "routers/items.py": ITEMS,
    # A test app and a script app beside the configured one: neither is the app uvicorn serves.
    "tests/__init__.py": "",
    "tests/test_main.py": (
        "from fastapi import FastAPI\n\nother = FastAPI()\n\n\n@other.get('/test-only')\ndef t():\n    return 1\n"
    ),
    "scripts/mock_server.py": (
        "from fastapi import FastAPI\n\nmock = FastAPI()\n\n\n@mock.get('/mock')\ndef m():\n    return 1\n"
    ),
}

COPY = include_model.for_version("0.135.2", source=None)


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


def model(root: Path, files: dict[str, str]) -> BackendModel:
    write(root, files)
    return build_backend_model(root, None, "main:app", root, include_model=COPY)


def routes(built: BackendModel) -> list[tuple[str, str, str, str]]:
    return [(r.method, r.path, r.handler_id, r.file) for r in built.routes]


def unresolved(built: BackendModel) -> list[tuple[str, str]]:
    return [(p.kind, p.message) for p in built.limitations if p.kind.startswith("unresolved")]


def test_the_app_beside_its_routers_is_analyzed_with_include_prefixes_and_dependencies(tmp_path: Path) -> None:
    built = model(tmp_path, FILES)
    assert routes(built) == [
        ("GET", "/items/{item_id}", "routers.items:read_item", "routers/items.py"),
        ("GET", "/health", "main:health", "main.py"),
    ]
    guards = [
        ast.unparse(loc.node)
        for layer in built.routes[0].layers
        if not isinstance(layer.dependencies, Unknown)
        for loc in layer.dependencies
    ]
    assert guards == ["Depends(get_token)"]
    assert unresolved(built) == []


def test_only_the_configured_app_serves_routes(tmp_path: Path) -> None:
    built = model(tmp_path, FILES)
    served = {path for _, path, _, _ in routes(built)}
    assert "/test-only" not in served
    assert "/mock" not in served
    # Test files are not read; scripts/ has no __init__.py, so nothing in it is loaded.
    assert built.unmounted_routes == ()
    assert sorted(built.sources.modules) == ["dependencies", "main", "routers", "routers.items"]
    assert built.limitations == ()


def test_routers_without_init_end_unresolved_and_give_no_route(tmp_path: Path) -> None:
    files = {rel: text for rel, text in FILES.items() if rel != "routers/__init__.py"}
    built = model(tmp_path, files)
    assert routes(built) == [("GET", "/health", "main:health", "main.py")]
    ((kind, message),) = unresolved(built)
    assert kind == "unresolved_include"
    assert f"routers.items: {NAMESPACE_REASON}" in message
    assert "routers.items" not in built.sources.modules


@pytest.mark.parametrize("name", ["fastapi_users", "httpx", "routers"])
def test_a_namespace_directory_named_like_an_installed_package_never_gives_a_route(tmp_path: Path, name: str) -> None:
    """``import <name>.items`` loads an installed ``<name>`` when there is one, whatever the directory holds."""
    built = model(
        tmp_path,
        {
            "main.py": f"from fastapi import FastAPI\nfrom {name} import items\n\napp = FastAPI()\n"
            "app.include_router(items.router)\n",
            f"{name}/items.py": ITEMS,
        },
    )
    assert routes(built) == []
    assert [kind for kind, _ in unresolved(built)] == ["unresolved_include"]
    assert built.sources.in_package(f"{name}.items")
    assert built.sources.unseen_reason(f"{name}.items") == NAMESPACE_REASON


def test_a_module_named_like_the_standard_library_is_not_the_backend(tmp_path: Path) -> None:
    """Whether ``from queue import router`` gets this file depends on whether ``queue`` was imported first."""
    built = model(
        tmp_path,
        {
            "main.py": (
                "from fastapi import FastAPI\nfrom queue import router\n\napp = FastAPI()\napp.include_router(router)\n"
            ),
            "queue.py": ITEMS,
        },
    )
    assert routes(built) == []
    ((kind, message),) = unresolved(built)
    assert kind == "unresolved_include"
    assert "queue.py shadows the standard library module queue; rename it" in message
    assert "queue" not in built.sources.modules
    assert built.sources.in_package("queue")


def test_a_directory_named_like_the_standard_library_without_init_is_the_standard_library(tmp_path: Path) -> None:
    """Python takes a regular package over a namespace portion, so ``email/`` here is never imported."""
    built = model(tmp_path, {**FILES, "email/items.py": ITEMS})
    assert not built.sources.in_package("email")
    assert built.sources.unseen_reason("email.items") is None
    assert built.limitations == ()


def test_a_test_named_module_inside_a_package_has_the_test_reason(tmp_path: Path) -> None:
    write(tmp_path, {"main.py": "", "routers/__init__.py": "", "routers/ab_test.py": ""})
    sources = PySources(tmp_path, None, tmp_path).load()
    assert sources.unseen_reason("routers.ab_test") == TEST_REASON
    assert sources.unseen_reason("routers.ab_test.router") == TEST_REASON
    assert sources.unseen_reason("routers") is None
    assert sources.unseen_reason("routers.missing") is None


def test_a_relative_import_from_a_top_level_module_climbs_above_the_package(tmp_path: Path) -> None:
    built = model(
        tmp_path,
        {
            "main.py": (
                "from fastapi import FastAPI\nfrom . import items\n\napp = FastAPI()\n"
                "app.include_router(items.router)\n"
            ),
            "items.py": ITEMS,
        },
    )
    assert routes(built) == []
    assert [kind for kind, _ in unresolved(built)] == ["unresolved_include"]


def test_a_package_wins_over_a_module_of_the_same_name(tmp_path: Path) -> None:
    built = model(
        tmp_path,
        {
            "main.py": "from fastapi import FastAPI\nfrom routers import router\n\napp = FastAPI()\n"
            "app.include_router(router)\n",
            "routers.py": (
                "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get('/module')\ndef m():\n"
                "    return 1\n"
            ),
            "routers/__init__.py": ITEMS,
        },
    )
    assert routes(built) == [("GET", "/{item_id}", "routers:read_item", "routers/__init__.py")]
    assert [file.rel for file in built.sources.files] == ["main.py", "routers/__init__.py"]


def test_flat_tops_sorts_the_top_level_names() -> None:
    tops = flat_tops(
        [
            ("main.py",),
            ("routers", "__init__.py"),
            ("routers", "items.py"),
            ("api", "v1", "users.py"),
            ("json.py",),
            ("my-scripts", "x.py"),
            ("both.py",),
            ("both", "__init__.py"),
            ("email", "__init__.py"),
            ("conftest.py",),
            ("test_main.py",),
            ("tests", "__init__.py"),
            ("routers", "items_test.py"),
        ]
    )
    assert tops.modules == {"main", "both"}
    assert tops.packages == {"routers", "both"}
    assert tops.unseen == {
        "api": NAMESPACE_REASON,
        "conftest": TEST_REASON,
        "email": stdlib_reason("email/", "email"),
        "json": stdlib_reason("json.py", "json"),
        "test_main": TEST_REASON,
        "tests": TEST_REASON,
    }
    assert tops.loads(("main.py",))
    assert tops.loads(("routers", "items.py"))
    assert not tops.loads(("both.py",))
    assert tops.loads(("both", "__init__.py"))
    assert not tops.loads(("api", "v1", "users.py"))
    assert not tops.loads(("json.py",))
    assert not tops.loads(("routers", "items_test.py"))
    assert not tops.loads(("conftest.py",))


def test_in_package_with_a_package_is_unchanged(tmp_path: Path) -> None:
    write(tmp_path, {"pkg/__init__.py": "", "pkg/main.py": "", "other.py": ""})
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    assert sources.in_package("pkg")
    assert sources.in_package("pkg.anything")
    assert not sources.in_package("other")
    assert not sources.in_package("pkgx")
    assert sources.unseen_reason("pkg.main") is None
    assert sources.unseen_reason("other") is None
    assert sorted(sources.modules) == ["pkg", "pkg.main"]


def test_in_package_without_a_package_names_what_the_import_root_holds(tmp_path: Path) -> None:
    write(tmp_path, {"main.py": "", "routers/__init__.py": "", "api/v1/users.py": "", "docs/conf.txt": ""})
    sources = PySources(tmp_path, None, tmp_path).load()
    assert sorted(sources.modules) == ["main", "routers"]
    assert sources.in_package("main")
    assert sources.in_package("routers.missing")
    assert sources.in_package("api.v1")
    assert not sources.in_package("fastapi")
    assert not sources.in_package("docs")
    assert sources.unseen_reason("api.v1.users") == NAMESPACE_REASON
    assert sources.unseen_reason("routers") is None


def test_package_is_optional_and_source_dir_follows_it(tmp_path: Path) -> None:
    write(tmp_path, {".stack-intel/config.toml": CONFIG})
    backend = load_config(tmp_path).require_backend()
    assert (backend.package, backend.source_dir) == (None, ".")
    packaged = dataclasses.replace(backend, root="backend", package="app.core")
    assert packaged.source_dir == "backend/app/core"


def test_an_empty_package_is_still_refused(tmp_path: Path) -> None:
    write(tmp_path, {".stack-intel/config.toml": CONFIG.replace('app = "main:app"', 'package = ""\napp = "main:app"')})
    with pytest.raises(ConfigError, match="package"):
        load_config(tmp_path)


DOC = "# API\n\n`GET /items/{item_id}` is served by `read_item` in `routers/items.py`.\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root, {".stack-intel/config.toml": CONFIG, "docs/api.md": DOC, **FILES})
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_config_check_accepts_a_flat_backend(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    assert "Error" not in capsys.readouterr().err


def test_dump_di_lists_the_include_dependency(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["dump", "di", "--repo-root", str(repo), "--json"]) == 0
    di = json.loads(capsys.readouterr().out)
    by_path = {route["path"]: route for route in di["routes"]}
    assert set(by_path) == {"/items/{item_id}", "/health"}
    assert "dependencies:get_token" in json.dumps(by_path["/items/{item_id}"])


TEST_CLIENT = """\
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_health():
    assert client.get("/health").status_code == 200
"""

CONFTEST = """\
import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.fixture
def client():
    return TestClient(app)
"""


def test_a_test_client_beside_the_app_leaves_route_checks_on(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The tutorial shape: ``TestClient(app)`` in ``test_main.py`` and in a ``conftest.py`` fixture."""
    write(
        repo,
        {
            "test_main.py": TEST_CLIENT,
            "conftest.py": CONFTEST,
            "docs/api.md": DOC + "\n`GET /nope` and `POST /health` are not served.\n",
        },
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tests")
    capsys.readouterr()
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "GET /nope" in out
    assert "POST /health" in out
    assert "unimported_router_change" not in out
    assert "opaque_router_call" not in out


SIDE_ROUTE = """\
from routers.items import router


@router.get("/extra")
def extra():
    return 1
"""

PLUGIN = {"plugins/extra.py": SIDE_ROUTE}


def _main(before: str = "", after: str = "") -> dict[str, str]:
    return {"main.py": before + MAIN + after}


def _plugin(text: str) -> dict[str, str]:
    return {"plugins/extra.py": text, **_main("import plugins.extra\n")}


@pytest.mark.parametrize(
    ("files", "where"),
    [
        # A test-named module inside a package the app imports.
        (
            {"routers/__init__.py": "from routers import ab_test\n", "routers/ab_test.py": SIDE_ROUTE},
            "routers/ab_test.py",
        ),
        # A test-named module beside the app.
        ({"load_test.py": SIDE_ROUTE, **_main("import load_test\n")}, "load_test.py"),
        # A directory without __init__.py.
        ({**PLUGIN, **_main("import plugins.extra\n")}, "plugins/extra.py"),
        # A module named like the standard library.
        ({"profile.py": SIDE_ROUTE, **_main("import profile\n")}, "profile.py"),
        # An import in a function the module calls at import.
        (
            {**PLUGIN, **_main(after="\n\ndef register():\n    import plugins.extra\n\n\nregister()\n")},
            "plugins/extra.py",
        ),
        # importlib with a literal name.
        ({**PLUGIN, **_main("import importlib\n", "\nimportlib.import_module('plugins.extra')\n")}, "plugins/extra.py"),
        # importlib with a name built at run time.
        (
            {
                **PLUGIN,
                **_main(
                    "import importlib\n", "\nfor name in ['extra']:\n    importlib.import_module(f'plugins.{name}')\n"
                ),
            },
            "plugins/extra.py",
        ),
        # importlib under another name.
        (
            {**PLUGIN, **_main("from importlib import import_module as im\n", "\nim('plugins.extra')\n")},
            "plugins/extra.py",
        ),
        # importlib rebound to a variable.
        (
            {**PLUGIN, **_main("import importlib\n", "\nload = importlib.import_module\nload('plugins.extra')\n")},
            "plugins/extra.py",
        ),
        # pkgutil.
        (
            {**PLUGIN, **_main("import pkgutil\n", "\npkgutil.resolve_name('plugins.extra:extra')\n")},
            "plugins/extra.py",
        ),
        # exec of the file's text.
        (
            {
                **PLUGIN,
                **_main(
                    "from pathlib import Path\n", "\nexec(compile(Path('plugins/extra.py').read_text(), 'x', 'exec'))\n"
                ),
            },
            "plugins/extra.py",
        ),
        # A library that imports a dotted name from a string (pydantic's ImportString).
        (
            {
                **PLUGIN,
                **_main(
                    "from pydantic import ImportString, TypeAdapter\n",
                    "\nTypeAdapter(ImportString).validate_python('plugins.extra')\n",
                ),
            },
            "plugins/extra.py",
        ),
        # Registrations whose receiver is not provably the module's own.
        (
            _plugin(
                "import routers.items as shared\n\nr = shared.router\n\n\n@r.get('/extra')\ndef extra():\n"
                "    return 1\n"
            ),
            "plugins/extra.py",
        ),
        (
            {
                "routers/factory.py": "from routers.items import router\n\n\ndef get_router():\n    return router\n",
                **_plugin(
                    "from routers.factory import get_router\n\nrouter = get_router()\n\n\n"
                    "@router.get('/extra')\ndef extra():\n    return 1\n"
                ),
            },
            "plugins/extra.py",
        ),
        (
            _plugin("import routers.items as shared\n\ngetattr(shared, 'router').add_api_route('/extra', lambda: 1)\n"),
            "plugins/extra.py",
        ),
        (
            _plugin("from routers.items import *\n\n\n@router.get('/extra')\ndef extra():\n    return 1\n"),
            "plugins/extra.py",
        ),
        (
            {
                "plugins/a.py": (
                    "from plugins.b import register\nfrom routers.items import router\n\nregister(router)\n"
                ),
                "plugins/b.py": "def register(r):\n    @r.get('/extra')\n    def extra():\n        return 1\n",
                **_main("import plugins.a\n"),
            },
            "plugins/b.py",
        ),
        (
            _plugin("import sys\n\nsys.modules['routers.items'].router.add_api_route('/extra', lambda: 1)\n"),
            "plugins/extra.py",
        ),
        (
            _plugin(
                "from fastapi.routing import APIRoute\n\nfrom routers.items import router\n\n"
                "router.routes.append(APIRoute('/extra', lambda: 1))\n"
            ),
            "plugins/extra.py",
        ),
        (
            _plugin(
                "import importlib\n\nm = importlib.import_module('routers.items')\n\n\n"
                "@m.router.get('/extra')\ndef extra():\n    return 1\n"
            ),
            "plugins/extra.py",
        ),
        (
            _plugin(
                "from typing import cast\n\nfrom fastapi import APIRouter\n\nimport routers.items as shared\n\n"
                "router = cast(APIRouter, shared.router)\n\n\n@router.get('/extra')\ndef extra():\n    return 1\n"
            ),
            "plugins/extra.py",
        ),
        (
            _plugin(
                "import sys\n\nm = sys.modules.get('routers.items')\nm.router.add_api_route('/extra', lambda: 1)\n"
            ),
            "plugins/extra.py",
        ),
        # A test-named module the app imports is not a test file: the binding rule would miss the alias.
        (
            {
                "routers/__init__.py": "from routers import ab_test\n",
                "routers/ab_test.py": (
                    "import routers.items as shared\n\nr = shared.router\n\n\n@r.get('/extra')\ndef extra():\n"
                    "    return 1\n"
                ),
            },
            "routers/ab_test.py",
        ),
    ],
    ids=[
        "test-in-package",
        "test-beside-app",
        "namespace",
        "stdlib",
        "in-function",
        "importlib",
        "importlib-computed",
        "importlib-alias",
        "importlib-rebound",
        "pkgutil",
        "exec",
        "import-string",
        "alias-variable",
        "factory",
        "getattr",
        "star-import",
        "parameter",
        "sys-modules",
        "routes-append",
        "importlib-module",
        "cast",
        "sys-modules-get",
        "imported-test-module",
    ],
)
def test_an_unread_module_that_registers_on_an_analyzed_router_leaves_routes_unchecked(
    repo: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], where: str
) -> None:
    """The module adds ``GET /items/extra`` to the analyzed router: however the app imports it, it serves it."""
    write(repo, {**files, "docs/api.md": DOC + "\n`GET /items/extra` is served.\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "side effect")
    capsys.readouterr()
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 0
    out, err = capsys.readouterr()
    assert "route not found" not in out + err
    assert f"[unread_router_change] {where}:" in err


@pytest.mark.parametrize(
    "files",
    [
        # Unread modules that register nothing, whether or not anything imports them.
        {
            "plugins/extra.py": "def helper():\n    return 1\n",
            "load_test.py": (
                "from fastapi.testclient import TestClient\n\nfrom main import app\n\nTestClient(app).get('/health')\n"
            ),
            "profile.py": "def helper():\n    return 1\n",
            **_main("import plugins.extra\nimport profile\n"),
        },
        # A local directory named like a library the app imports from.
        {"alembic/env.py": "from main import app\n\nconfig = app.state\n", **_main("from alembic import command\n")},
        # Tests in a directory without __init__.py.
        {
            "tests/test_api.py": (
                "from fastapi.testclient import TestClient\n\nfrom main import app\n\nclient = TestClient(app)\n\n"
                "\n"
                "def test_health():\n    assert client.get('/health').status_code == 200\n"
            )
        },
        # An import only type checkers run.
        {
            "plugins/extra.py": "class Thing:\n    pass\n",
            **_main("from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from plugins.extra import Thing\n"),
        },
        # A script that mounts an adapter on its own requests session (scripts/mock_server.py serves its own app).
        {
            "scripts/fetch.py": (
                "import requests\nfrom requests.adapters import HTTPAdapter\n\n"
                "session = requests.Session()\n"
                "session.mount('https://', HTTPAdapter())\n"
            )
        },
    ],
    ids=["register-nothing", "library-named-directory", "tests-without-init", "type-checking", "own-session"],
)
def test_unread_modules_that_register_nothing_leave_route_checks_on(
    repo: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
) -> None:
    write(repo, {**files, "docs/api.md": DOC + "\n`GET /nope` is not served.\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unread")
    capsys.readouterr()
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    out, err = capsys.readouterr()
    assert "route not found: GET /nope" in out
    assert "unread_router_change" not in out + err


def test_an_unread_module_that_cannot_be_read_is_a_route_gap(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    write(tmp_path, {**FILES, "plugins/extra.py": SIDE_ROUTE})
    (tmp_path / "plugins/extra.py").chmod(0)
    try:
        built = build_backend_model(tmp_path, None, "main:app", tmp_path, include_model=COPY)
    finally:
        (tmp_path / "plugins/extra.py").chmod(0o644)
    assert [(p.kind, p.file) for p in built.diagnostics] == [("read_failed", "plugins/extra.py")]


def test_an_unread_module_that_may_register_and_does_not_parse_is_a_route_gap(tmp_path: Path) -> None:
    """It may parse on the backend's newer Python; a test file nothing imports cannot change the app."""
    broken = SIDE_ROUTE + "\ndef later(:\n    pass\n"
    built = model(tmp_path, {**FILES, "plugins/extra.py": broken, "test_broken.py": broken})
    assert [(p.kind, p.file) for p in built.diagnostics] == [("parse_failed", "plugins/extra.py")]


def test_a_directory_named_like_a_locked_package_is_not_told_to_add_init(tmp_path: Path) -> None:
    lock = (
        'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n\n[[package]]\nname = "my-plugins"\nversion = "1.0"\n'
    )
    write(tmp_path, {**FILES, "my_plugins/extra.py": SIDE_ROUTE, "uv.lock": lock})
    built = build_backend_model(tmp_path, None, "main:app", tmp_path, include_model=COPY, lock="uv.lock")
    (message,) = [p.message for p in built.limitations if p.kind == "unread_router_change"]
    assert "named like my_plugins, which the backend's lock installs" in message
    assert "add an __init__.py" not in message
    write(tmp_path, {"uv.lock": lock.replace("my-plugins", "other")})
    rebuilt = build_backend_model(tmp_path, None, "main:app", tmp_path, include_model=COPY, lock="uv.lock")
    (message,) = [p.message for p in rebuilt.limitations if p.kind == "unread_router_change"]
    assert "if it is your code, add an __init__.py to it" in message


def test_an_import_of_a_name_from_a_loaded_module_raises_nothing(tmp_path: Path) -> None:
    built = model(tmp_path, FILES)
    assert [p.kind for p in built.limitations] == []


def test_summary_counts_the_flat_backend(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["summary", "--repo-root", str(repo)])
    out = capsys.readouterr().out
    assert "| Backend files scanned | 4 |" in out


def test_doc_impact_reports_a_renamed_handler(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "routers/items.py").write_text(ITEMS.replace("read_item", "get_item"), encoding="utf-8")
    capsys.readouterr()
    cli.main(["doc-impact", "--repo-root", str(repo)])
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "docs/api.md:3: changed: GET /items/{item_id} (signature changed in routers/items.py:7)",
        "docs/api.md:3: changed: `read_item` (read_item was removed from routers/items.py)",
    ]


def test_di_deps_and_route_match_answer_for_a_flat_backend(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    config = CONFIG.replace(
        "[docs]",
        '[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n\n'
        '[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = 0\n\n[docs]',
    )
    write(
        repo,
        {
            ".stack-intel/config.toml": config,
            "web/tsconfig.json": "{}\n",
            "web/items.ts": "export const item = (id: string) => fetch(`/items/${id}`);\n",
        },
    )
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=repo)
    runtime = analysis_runtime.AnalysisRuntime(
        repo, ConfigFile.locate(repo), [], clock=lambda: 10**19, find_toolchain=lambda _root, **_: toolchain
    )
    monkeypatch.setattr(tool_answers, "runtime", runtime)
    deps = json.loads(mcp_server.di_deps(handler="read_item", output_format="json"))
    assert "dependencies:get_token" in json.dumps(deps)
    matched = json.loads(mcp_server.route_match(path="/items/{item_id}", output_format="json"))
    assert [(m["backend"]["file"], m["backend"]["handler"], m["frontend"]["file"]) for m in matched["matches"]] == [
        ("routers/items.py", "read_item", "web/items.ts")
    ]


def test_the_oracle_is_started_with_flat_for_a_backend_without_package(tmp_path: Path) -> None:
    write(tmp_path, {".stack-intel/config.toml": CONFIG})
    backend = load_config(tmp_path).require_backend()
    arguments = runtime_check.oracle_arguments(tmp_path, backend, [], None)
    assert "--flat" in arguments
    assert "--package" not in arguments
    packaged = runtime_check.oracle_arguments(tmp_path, dataclasses.replace(backend, package="app"), [], None)
    assert "--flat" not in packaged
    assert packaged[packaged.index("--package") + 1] == "app"


@pytest.mark.parametrize("mode", [["--flat"], ["--routes-only"]])
def test_the_oracle_counts_every_module_of_the_import_root_as_the_backend(tmp_path: Path, mode: list[str]) -> None:
    pytest.importorskip("fastapi")
    root = write(tmp_path / "repo", {rel: text for rel, text in FILES.items() if not rel.startswith("tests/")})
    arguments = ["--import-root", str(root), "--repo-root", str(root), "--app", "main:app", *mode]
    result = runner.run_oracle(Path(sys.executable), arguments, {})
    assert [(r["path"], r["library"]) for r in result["routes"]] == [("/items/{item_id}", None), ("/health", None)]
