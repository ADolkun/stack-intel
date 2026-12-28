"""The captured route table of an app the static analysis cannot assemble (``[backend] source = "capture"``).

The fixture app is built by a factory that hands the repository's router to an
installed "library" (``fakehost``, a distribution with ``.dist-info`` metadata in
the site-packages of a virtual environment made for these tests, whose other
packages are hard links to this interpreter's, or copies across volumes) whose ``build_app`` builds the
FastAPI app and adds routes of its own. Static analysis reads it as
``unresolved_app``. Other fake distributions there (``write_site``) are read by
the import in the ways that count a distribution's lock entries, or not at all,
and ``backend/uv.lock`` locks every distribution installed there.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import importlib.metadata
import io
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import test_verify
from fixture_repo import hermetic_git

from stack_intel import (
    app_routes,
    capture,
    cli,
    doc_queries,
    library_capture,
    repo_init,
    repo_shape,
    runner,
    shape_frontend,
    tool_answers,
    toolchain_pins,
    ts_bridge,
)
from stack_intel import server as mcp_server
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ClientSpec, ConfigFile, load_config
from stack_intel.repo_files import list_repo_files, one_listing
from stack_intel.repo_shape import LeftOut, Proven, Survey

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

CAPTURE_FILE = ".stack-intel/library-capture.json"
FAKEHOST_VERSION = "2.0.0"

FAKEHOST = """\
from fastapi import APIRouter, FastAPI


def list_jobs():
    return []


def get_run(job_id: str, run_id: str):
    return {}


class AppHost:
    def __init__(self, routers):
        self.routers = routers

    def build_app(self):
        app = FastAPI()
        router = APIRouter()
        router.add_api_route("/jobs", list_jobs, methods=["GET"])
        router.add_api_route("/jobs/{job_id}/runs/{run_id}", get_run, methods=["GET"])
        app.include_router(router)
        for extra in self.routers:
            app.include_router(extra)
        return app


def logged(function):
    from functools import wraps

    @wraps(function)
    def wrapper(*args, **kwargs):
        return function(*args, **kwargs)

    return wrapper
"""

API = """\
from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/items")
def list_items():
    return []


@router.delete("/items/{item_id}")
def delete_item(item_id: int):
    return None
"""

SERVER = """\
import fakehost

from pkg.api import router


def create_app():
    return fakehost.AppHost([router]).build_app()
"""

CONFIG = """\
[backend]
root = "backend"
package = "pkg"
app = "pkg.server:create_app()"
lock = "backend/uv.lock"
source = "capture"

[backend.capture]
python = "backend/.venv/bin/python"
env = { APP_OFFLINE = "1" }

[docs]
scope = ["docs/**/*.md"]
"""

GUIDE = """\
# Guide

- `GET /jobs/{job_id}/runs/{run_id}` returns one run.
- `GET /api/items` lists the items.
- `DELETE /api/items/{item_id}` deletes one.
"""


def interpreter_version() -> str:
    return app_routes.interpreter_version(Path(sys.executable))


PYTHON: list[Path] = []


def site_of(python: Path) -> Path:
    return python.parents[1] / "lib" / f"python{interpreter_version()}" / "site-packages"


def new_venv(where: Path, copy_of: Path) -> Path:
    """A virtual environment at ``where`` whose site-packages holds ``copy_of``'s files as hard links, or as
    copies where ``copy_of`` is on another volume than the temporary directory.
    """
    venv = where / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    python = venv / "bin" / "python"
    shutil.copytree(copy_of, site_of(python), dirs_exist_ok=True, copy_function=_link_or_copy, symlinks=True)
    return python


def _link_or_copy(source: str, target: str) -> None:
    try:
        os.link(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copy2(source, target)


@pytest.fixture(scope="session")
def capture_python(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A virtual environment holding fastapi and ``fakehost`` in its own site-packages, as a
    capture interpreter has them: a package reached any other way is a read the capture refuses.
    """
    where = tmp_path_factory.mktemp("capture-env")
    python = new_venv(where, Path(sysconfig.get_paths()["purelib"]))
    write_site(site_of(python), where / "linked-store")
    return python


@pytest.fixture(autouse=True)
def _capture_python(capture_python: Path) -> Iterator[None]:
    PYTHON.append(capture_python)
    yield
    PYTHON.pop()


@pytest.fixture
def own_python(capture_python: Path, tmp_path: Path) -> Iterator[Path]:
    """A capture interpreter of the test's own, for a test that changes what is installed."""
    python = new_venv(tmp_path / "own-env", site_of(capture_python))
    PYTHON.append(python)
    yield python
    PYTHON.pop()


def install(site: Path, name: str, version: str, files: Mapping[str, str], entry_points: str | None = None) -> None:
    """A distribution as an installer leaves it: its files, and a ``.dist-info`` whose ``RECORD`` lists
    them and its own files. A file is written anew, never through a hard link into another venv.
    """
    for rel, text in files.items():
        (site / rel).parent.mkdir(parents=True, exist_ok=True)
        (site / rel).unlink(missing_ok=True)
        (site / rel).write_text(text, encoding="utf-8")
    info = f"{name.replace('-', '_')}-{version}.dist-info"
    (site / info).mkdir(exist_ok=True)
    own = {"METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", "INSTALLER": "uv\n"}
    if entry_points is not None:
        own["entry_points.txt"] = entry_points
    for file, text in own.items():
        (site / info / file).unlink(missing_ok=True)
        (site / info / file).write_text(text, encoding="utf-8")
    listed = [*files, *(f"{info}/{file}" for file in own), f"{info}/RECORD"]
    (site / info / "RECORD").unlink(missing_ok=True)
    (site / info / "RECORD").write_text("".join(f"{rel},,\n" for rel in listed), encoding="utf-8")


def uninstall(site: Path, name: str) -> None:
    for info in site.glob(f"{name.replace('-', '_')}-*.dist-info"):
        for line in (info / "RECORD").read_text(encoding="utf-8").splitlines():
            (site / line.split(",")[0]).unlink(missing_ok=True)
        shutil.rmtree(info, ignore_errors=True)


FAKEPLUGINS = """\
from fastapi import APIRouter

router = APIRouter()


@router.get("/plugin")
def plugin():
    return {}
"""


def write_site(site: Path, store: Path) -> None:
    install(site, "fakehost", FAKEHOST_VERSION, {"fakehost/__init__.py": FAKEHOST})
    (site / f"fakehost-{FAKEHOST_VERSION}.dist-info" / "top_level.txt").write_text("fakehost\n", encoding="utf-8")
    install(site, "fakestub", "1.0", {"fakestub-stubs/__init__.pyi": ""})
    install(
        site,
        "fakecli",
        "1.0",
        {"fakecli/__init__.py": "def main(): pass\n"},
        "[console_scripts]\nfakecli = fakecli:main\n",
    )
    install(
        site,
        "fakeplugins",
        "1.0",
        {"fakeplugins/__init__.py": FAKEPLUGINS},
        "[fake.plugins]\nextra = fakeplugins:router\n",
    )
    install(site, "fakemeta", "1.0", {"fakemeta/__init__.py": ""})
    install(site, "fakens-a", "1.0", {"fakens/a.py": ""})
    install(site, "fakens-b", "1.0", {"fakens/b.py": ""})
    install(site, "fakepth", "1.0", {"fakepth.pth": f"{store / 'not-there'}\n"})
    # As uv's symlink mode installs: the module file links into a store outside site-packages.
    install(site, "fakelinked", "1.0", {"fakelinked/__init__.py": ""})
    (store / "fakelinked").mkdir(parents=True)
    (store / "fakelinked" / "__init__.py").write_text("LINKED = True\n", encoding="utf-8")
    (site / "fakelinked" / "__init__.py").unlink()
    (site / "fakelinked" / "__init__.py").symlink_to(store / "fakelinked" / "__init__.py")


def lock_entries(site: Path) -> dict[str, dict[str, Any]]:
    """One registry ``[[package]]`` of each distribution installed in ``site``, as uv writes it."""
    import importlib.metadata

    entries: dict[str, dict[str, Any]] = {}
    for dist in importlib.metadata.distributions(path=[str(site)]):
        name = toolchain_pins.normalized_name(dist.metadata["Name"])
        entries[name] = registry_entry(name, dist.version)
    return dict(sorted(entries.items()))


def registry_entry(name: str, version: str, seed: str = "") -> dict[str, Any]:
    digest = hashlib.sha256(f"{name}-{version}{seed}".encode()).hexdigest()
    place = {"size": 1000, "upload-time": "2026-01-01T00:00:00Z"}
    return {
        "name": name,
        "version": version,
        "source": {"registry": "https://pypi.org/simple"},
        "sdist": {"url": f"https://files.example/{name}-{version}.tar.gz", "hash": f"sha256:{digest}", **place},
        "wheels": [
            {"url": f"https://files.example/{name}-{version}-py3-none-any.whl", "hash": f"sha256:{digest}", **place}
        ],
    }


def _toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{key} = {_toml(item)}" for key, item in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    return json.dumps(value)


def lock_toml(
    entries: Iterable[Mapping[str, Any]], header: str = 'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n'
) -> str:
    blocks = ["".join(f"{key} = {_toml(value)}\n" for key, value in entry.items()) for entry in entries]
    return header + "".join(f"\n[[package]]\n{block}" for block in blocks)


def lock_text(**changed: Mapping[str, Any] | None) -> str:
    """The lock of what the capture interpreter installs, with the entry of each of ``changed`` (by its
    name with ``_`` for ``-``) replaced or added, or removed when None.
    """
    entries = lock_entries(site_of(PYTHON[-1]))
    for key, entry in changed.items():
        name = key.replace("_", "-")
        if entry is None:
            entries.pop(name)
        else:
            entries[name] = dict(entry)
    return lock_toml(entries.values())


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pytest.importorskip("fastapi")
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    files = {
        ".gitignore": ".venv/\n",
        ".stack-intel/config.toml": CONFIG,
        "backend/pkg/__init__.py": "",
        "backend/pkg/api.py": API,
        "backend/pkg/server.py": SERVER,
        "backend/uv.lock": lock_text(),
        # The configured interpreter's version, as a virtual environment records it; the tests run the
        # capture with --python and this one's version, so the table is fresh for it.
        "backend/.venv/pyvenv.cfg": f"version_info = {interpreter_version()}\n",
        "docs/guide.md": GUIDE,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    test_verify.git(root, "init", "-q")
    test_verify.git(root, "add", "-A")
    return root


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def run_capture(repo: Path, *args: str) -> tuple[int, str, str]:
    return run_cli("capture", "--repo-root", str(repo), "--python", str(PYTHON[-1]), *args)


def captured(repo: Path) -> library_capture.AppRoutes:
    return library_capture.read(repo / CAPTURE_FILE)["app_routes"]


def capture_and_commit(repo: Path) -> None:
    code, _, err = run_capture(repo)
    assert code == 0, err
    test_verify.git(repo, "add", "-A")


def route_verdicts(repo: Path) -> dict[str, tuple[str, str | None]]:
    report = AnalysisRuntime(repo, ConfigFile.locate(repo), []).get_doc_report().report
    return {
        ref.text: (ref.status, ref.detail) for ref in report.docs["docs/guide.md"].references if ref.kind == "route"
    }


def visible_files(repo: Path) -> frozenset[str]:
    from stack_intel.repo_files import list_repo_files

    return list_repo_files(repo).files


PACKAGE_READS = ["backend/pkg/__init__.py", "backend/pkg/api.py", "backend/pkg/server.py"]


def other_reads(repo: Path) -> list[str]:
    """The table's ``input_files`` besides the package modules every capture of the fixture app reads."""
    return [rel for rel in captured(repo)["input_files"] if rel not in PACKAGE_READS]


def write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


def test_capture_writes_the_route_table_of_an_app_a_factory_builds_through_a_library(repo: Path) -> None:
    code, out, err = run_capture(repo)
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 4 routes (2 with a handler outside the repository)\n"
    capture = library_capture.read(repo / CAPTURE_FILE)
    assert capture["distributions"] == {"fakehost": FAKEHOST_VERSION, "fastapi": capture["distributions"]["fastapi"]}
    table = capture["app_routes"]
    assert [(r["method"], r["path"], r["handler"], r["file"], r["line"]) for r in table["routes"]] == [
        ("GET", "/jobs", "fakehost:list_jobs", None, None),
        ("GET", "/jobs/{job_id}/runs/{run_id}", "fakehost:get_run", None, None),
        ("GET", "/api/items", "pkg.api:list_items", "backend/pkg/api.py", 7),
        ("DELETE", "/api/items/{item_id}", "pkg.api:delete_item", "backend/pkg/api.py", 12),
    ]
    assert table["routes"][1]["library"] == {"dist": "fakehost", "file": "fakehost/__init__.py", "line": 8}
    assert table["mounts"] == []
    assert table["redirect_slashes"] is True


MIXED_SERVER = """\
import fakehost
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse

from pkg.api import router


def plain(request):
    return PlainTextResponse("plain")


def create_app():
    app = fakehost.AppHost([router]).build_app()
    app.add_route("/plain", plain, methods=["GET"])

    @app.websocket("/ws/{room}")
    async def room(websocket, room: str):
        await websocket.close()

    @app.get("/after")
    def after():
        return 1

    app.mount("/legacy", Starlette())
    return app
"""


ODD_ENDPOINTS = """\
import functools
import operator

import fakehost
from starlette.routing import Route

from pkg.wrapping import logged


def page(q: str = "", limit: int = 1):
    return q


@functools.singledispatch
def spread(value: str = ""):
    return value


class Answer:
    def __call__(self):
        return 1


class Inherited(Answer):
    pass


class Report:
    def build(self):
        return 1


class Logged:
    @logged
    def __call__(self):
        return 1


class LoggedByInstalled:
    @fakehost.logged
    def __call__(self):
        return 1


def add(app):
    app.add_api_route("/object", Answer())
    app.add_api_route("/inherited", Inherited())
    app.add_api_route("/wrapped-call", Logged())
    app.add_api_route("/wrapped-call-installed", LoggedByInstalled())
    app.add_api_route("/partial", functools.partial(page, q="x"))
    app.add_api_route("/nested", functools.partial(functools.partial(page, q="x"), limit=2))
    app.add_api_route("/partial-object", functools.partial(Answer()))
    app.add_api_route("/partial-installed", functools.partial(fakehost.list_jobs))
    app.add_api_route("/singledispatch", spread)
    app.add_api_route("/class", Report)
    app.add_api_route("/c-function", len)
    app.add_api_route("/c-method", "x".upper)
    app.add_api_route("/c-object", operator.itemgetter("a"))
    app.router.routes.append(Route("/plain-object", Answer(), methods=["GET"]))
    app.router.routes.append(Route("/plain-partial", functools.partial(page), methods=["GET"]))
"""

WRAPPING = """\
import functools


def logged(function):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        return function(*args, **kwargs)

    return wrapper
"""

ODD_SERVER = """\
import fakehost

from pkg import odd
from pkg.api import router


def create_app():
    app = fakehost.AppHost([router]).build_app()
    odd.add(app)
    return app
"""

# path, name, handler, then the text on the handler's line: in odd.py, in installed code, or nowhere to be found.
ODD_ROUTES = [
    ("/object", "Answer", "pkg.odd:Answer.__call__", "def __call__"),
    ("/inherited", "Inherited", "pkg.odd:Answer.__call__", "def __call__"),
    ("/wrapped-call", "Logged", "pkg.odd:Logged.__call__", "def __call__"),
    ("/wrapped-call-installed", "LoggedByInstalled", "pkg.odd:LoggedByInstalled.__call__", "def __call__"),
    ("/partial", "page", "pkg.odd:page", "def page("),
    ("/nested", "page", "pkg.odd:page", "def page("),
    ("/partial-object", "Answer", "pkg.odd:Answer.__call__", "def __call__"),
    ("/partial-installed", "list_jobs", "fakehost:list_jobs", "installed"),
    ("/singledispatch", "spread", "pkg.odd:spread", "def spread("),
    ("/class", "Report", "pkg.odd:Report", "class Report"),
    ("/c-function", "len", "builtins:len", None),
    ("/c-method", "upper", "builtins:str.upper", None),
    ("/c-object", "itemgetter", "operator:itemgetter", None),
    ("/plain-object", "Answer", "pkg.odd:Answer.__call__", "def __call__"),
    ("/plain-partial", "page", "pkg.odd:page", "def page("),
]


def test_an_endpoint_with_no_name_of_its_own_is_captured_by_what_it_runs(repo: Path) -> None:
    write(repo, "backend/pkg/odd.py", ODD_ENDPOINTS)
    write(repo, "backend/pkg/wrapping.py", WRAPPING)
    write(repo, "backend/pkg/server.py", ODD_SERVER)
    test_verify.git(repo, "add", "-A")
    capture_and_commit(repo)
    routes = {r["path"]: r for r in captured(repo)["routes"]}
    lines = ODD_ENDPOINTS.splitlines()
    for path, name, handler, on_line in ODD_ROUTES:
        route = routes[path]
        where = (route["file"], route["line"])
        assert (route["name"], route["handler"]) == (name, handler), path
        if on_line in (None, "installed"):
            assert where == (None, None), path
            assert ("library" in route) == (on_line == "installed"), path
        else:
            file, line = where
            assert file == "backend/pkg/odd.py", path
            assert line is not None, path
            assert on_line in lines[line - 1], path
    assert run_capture(repo, "--check")[0] == 0


def test_plain_routes_websockets_and_mounts_keep_their_dispatch_order(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", MIXED_SERVER)
    capture_and_commit(repo)
    table = captured(repo)
    assert [(r["method"], r["path"]) for r in table["routes"]] == [
        ("GET", "/jobs"),
        ("GET", "/jobs/{job_id}/runs/{run_id}"),
        ("GET", "/api/items"),
        ("DELETE", "/api/items/{item_id}"),
        ("GET", "/plain"),
        ("HEAD", "/plain"),
        ("WS", "/ws/{room}"),
        ("GET", "/after"),
    ]
    assert table["mounts"] == [{"path": "/legacy", "app": "Starlette"}]
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    loaded = app_routes.load(repo, runtime.config().require_backend(), app_routes.WorkTree(repo, visible_files(repo)))
    assert {r.path: r.kind for r in loaded.routes if r.method == "WS"} == {"/ws/{room}": "websocket"}
    assert loaded.starlette == (importlib.metadata.version("starlette"),)
    mounts = [lim for lim in runtime.get_doc_report().report.route_limitations if lim["kind"] == "asgi_mount"]
    assert [(lim["prefix"], lim["stage"]) for lim in mounts] == [("/legacy", app_routes.STAGE)]


def test_a_mention_under_a_mount_of_a_captured_app_is_not_checked(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", MIXED_SERVER)
    write(repo, "docs/guide.md", GUIDE + "- `GET /legacy/status` and `GET /jobs/nope` and `WS /ws/7`.\n")
    capture_and_commit(repo)
    verdicts = route_verdicts(repo)
    assert verdicts["GET /legacy/status"] == (
        "not_checked",
        "under /legacy, where the app mounts an application that is not a FastAPI app, whose routes are not captured",
    )
    assert verdicts["GET /jobs/nope"][0] == "missing"
    assert verdicts["WS /ws/7"][0] == "ok"


SPA_SERVER = """\
import fakehost
from fastapi.staticfiles import StaticFiles

from pkg.api import router


def create_app():
    app = fakehost.AppHost([router]).build_app()
    app.mount("/", StaticFiles(directory=__file__.rsplit("/", 1)[0], html=True))
    return app
"""


def test_a_static_files_mount_at_the_root_leaves_get_and_head_mentions_unchecked_and_the_other_methods_missing(
    repo: Path,
) -> None:
    write(repo, "backend/pkg/server.py", SPA_SERVER)
    mentions = ["POST /api/nope", "DELETE /api/nope", "WebSocket /ws/nope", "GET /api/nope", "HEAD /about"]
    write(repo, "docs/guide.md", GUIDE + "".join(f"- `{text}` and `GET /favicon.ico`.\n" for text in mentions))
    capture_and_commit(repo)
    assert captured(repo)["mounts"] == [{"path": "", "app": "StaticFiles", "static_files": True}]
    verdicts = route_verdicts(repo)
    detail = (
        "the StaticFiles mount at / serves any file in its directory to GET and HEAD, and its files are not checked"
    )
    for text in ("GET /api/nope", "HEAD /about", "GET /favicon.ico"):
        assert verdicts[text] == ("not_checked", detail), text
    for text in ("POST /api/nope", "DELETE /api/nope", "WebSocket /ws/nope"):
        assert verdicts[text][0] == "missing", text
    assert verdicts["GET /api/items"][0] == "ok"


STATIC_SUBCLASS_SERVER = """\
import fakehost
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles

from pkg.api import router

HERE = __file__.rsplit("/", 1)[0]


class Gateway(StaticFiles):
    async def get_response(self, path, scope):
        if scope["method"] == "POST":
            return PlainTextResponse("accepted")
        return await super().get_response(path, scope)


class Kept(StaticFiles):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)


def create_app():
    app = fakehost.AppHost([router]).build_app()
    app.mount("/plain/files", Gateway(directory=HERE))
    app.mount("/plain/kept", Kept(directory=HERE))
    app.mount("/plain", StaticFiles(directory=HERE))
    return app
"""


def test_a_static_files_subclass_is_static_files_only_while_it_keeps_call_and_get_response(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", STATIC_SUBCLASS_SERVER)
    mentions = ["POST /plain/files/upload", "DELETE /plain/a.txt", "DELETE /plain/kept/a.txt", "GET /plain/kept/a.txt"]
    write(repo, "docs/guide.md", GUIDE + "".join(f"- `{text}`.\n" for text in mentions))
    capture_and_commit(repo)
    assert captured(repo)["mounts"] == [
        {"path": "/plain/files", "app": "Gateway"},
        {"path": "/plain/kept", "app": "Kept", "static_files": True},
        {"path": "/plain", "app": "StaticFiles", "static_files": True},
    ]
    verdicts = route_verdicts(repo)
    assert verdicts["POST /plain/files/upload"] == (
        "not_checked",
        (
            "under /plain/files, where the app mounts an application that is not a FastAPI app, whose routes are "
            "not captured"
        ),
    )
    assert verdicts["DELETE /plain/a.txt"][0] == "missing"
    assert verdicts["DELETE /plain/kept/a.txt"][0] == "missing"
    assert verdicts["GET /plain/kept/a.txt"][0] == "not_checked"


def test_a_second_capture_writes_the_same_bytes_and_check_passes(repo: Path) -> None:
    capture_and_commit(repo)
    before = (repo / CAPTURE_FILE).read_bytes()
    assert run_capture(repo)[0] == 0
    assert (repo / CAPTURE_FILE).read_bytes() == before
    code, out, _ = run_capture(repo, "--check")
    assert code == 0
    assert out == f"capture: {CAPTURE_FILE} is up to date (4 routes (2 with a handler outside the repository))\n"


def test_check_and_if_stale_say_what_changed(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", PLUGIN_LOADER)
    write(repo, "shared/plugins/a.py", PLUGIN.replace("{name}", "a"))
    capture_and_commit(repo)
    write(repo, "shared/plugins/b.py", PLUGIN.replace("{name}", "b"))
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace('"1"', '"0"'), encoding="utf-8")
    code, out, _ = run_capture(repo, "--check")
    assert code == 1
    assert (
        "  app_routes inputs: shared/plugins/b.py (untracked) changed; the capture env APP_OFFLINE changed; "
        "the names in shared/plugins/ changed (+b.py)\n"
    ) in out
    test_verify.git(repo, "add", "-A")
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0
    assert "the capture env APP_OFFLINE changed; the names in shared/plugins/ changed (+b.py)); starting the app" in err


STDLIB_SERVER = """\
import uuid

import fakehost

from pkg.api import router


def create_app():
    app = fakehost.AppHost([router]).build_app()
    app.add_api_route("/id", uuid.uuid4)
    return app
"""


def test_a_standard_library_endpoint_is_recorded_without_a_path_of_this_machine(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", STDLIB_SERVER)
    code, out, err = run_capture(repo)
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 5 routes (3 with a handler outside the repository)\n"
    route = captured(repo)["routes"][-1]
    assert (route["handler"], route["file"], route["line"]) == ("uuid:uuid4", None, None)
    assert sysconfig.get_paths()["stdlib"] not in (repo / CAPTURE_FILE).read_text(encoding="utf-8")


OUTSIDE_SERVER = """\
import functools
import operator
import uuid

import fakehost

from pkg.api import router


def create_app():
    app = fakehost.AppHost([router]).build_app()
    for place, register in (("api", app.add_api_route), ("plain", app.add_route)):
        register(f"/{place}/stdlib", uuid.uuid4)
        register(f"/{place}/stdlib-partial", functools.partial(uuid.uuid5, uuid.NAMESPACE_URL))
        register(f"/{place}/installed", fakehost.list_jobs)
    # Starlette takes these for ASGI applications in ``add_route``.
    app.add_api_route("/api/stdlib-class", uuid.UUID)
    app.add_api_route("/api/c-object", operator.methodcaller("x"))
    return app
"""


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("linked", "environment_linked"),
    [(False, False), (True, False), (True, True)],
    ids=["copied", "symlinked", "symlinked-in-a-linked-environment"],
)
def test_a_handler_outside_the_repository_is_recorded_without_a_path_however_it_is_registered(
    repo: Path, own_python: Path, tmp_path: Path, linked: bool, environment_linked: bool
) -> None:
    if environment_linked:
        (tmp_path / "env-link").symlink_to(own_python.parents[1])
        PYTHON[-1] = tmp_path / "env-link" / "bin" / "python"
    module = site_of(own_python) / "fakehost" / "__init__.py"
    module.unlink()
    if linked:
        store = tmp_path / "store" / "__init__.py"
        store.parent.mkdir()
        store.write_text(FAKEHOST, encoding="utf-8")
        module.symlink_to(store)
    else:
        module.write_text(FAKEHOST, encoding="utf-8")
    write(repo, "backend/pkg/server.py", OUTSIDE_SERVER)
    capture_and_commit(repo)
    routes = {r["path"]: r for r in captured(repo)["routes"]}
    both = [f"/{place}/{name}" for place in ("api", "plain") for name in ("stdlib", "stdlib-partial", "installed")]
    for path in [*both, "/api/stdlib-class", "/api/c-object"]:
        route = routes[path]
        assert (route["file"], route["line"]) == (None, None), route
        assert ("library" in route) == path.endswith("/installed"), route
    assert run_capture(repo, "--check")[0] == 0


@pytest.mark.parametrize(
    "recorded",
    ["/elsewhere/lib/python3.14/uuid.py", "backend/.venv/lib/python3.14/site-packages/metrics/__init__.py"],
    ids=["absolute", "site-packages"],
)
def test_check_says_how_to_replace_a_table_that_holds_a_path_of_an_environment(repo: Path, recorded: str) -> None:
    write(repo, "backend/pkg/server.py", STDLIB_SERVER)
    capture_and_commit(repo)
    old = library_capture.read(repo / CAPTURE_FILE)
    old["app_routes"]["routes"][-1].update(file=recorded, line=774)
    write(repo, CAPTURE_FILE, library_capture.dumps(old))
    code, out, err = run_capture(repo, "--check")
    assert code == 1, err
    assert out.lstrip().startswith("the committed table records")
    assert "route GET /id: changed" in out
    assert "run stack-intel capture and commit it" in out


@pytest.mark.parametrize(
    ("file", "recorded"),
    [
        ("backend/pkg/api.py", "backend/pkg/api.py"),
        (".python/lib/python3.14/uuid.py", None),
        ("/opt/python/lib/python3.14/uuid.py", None),
    ],
    ids=["listed", "an interpreter inside the repository", "outside it"],
)
def test_a_route_records_a_file_only_when_git_lists_it(file: str, recorded: str | None) -> None:
    row = {"path": "/id", "handler_id": "uuid:uuid4", "handler": "uuid4", "file": file, "line": 3}
    route = capture._app_route(row, "GET", frozenset({"backend/pkg/api.py"}))
    assert (route["file"], route["line"]) == (recorded, recorded and 3)


def test_check_detects_a_route_change(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", API.replace('"/items/{item_id}"', '"/things/{item_id}"'))
    code, out, err = run_capture(repo, "--check")
    assert code == 1, err
    assert "route DELETE /api/items/{item_id}: removed" in out
    assert "route DELETE /api/things/{item_id}: added" in out
    assert library_capture.read(repo / CAPTURE_FILE)["app_routes"]["routes"][3]["path"] == "/api/items/{item_id}"


def test_if_stale_does_not_start_the_app_while_the_inputs_are_unchanged(repo: Path) -> None:
    capture_and_commit(repo)
    code, out, _ = run_capture(repo, "--if-stale")
    assert (code, out) == (0, f"capture: {CAPTURE_FILE} is up to date (its staged inputs are unchanged)\n")
    write(repo, "backend/pkg/api.py", API + "\n# edited\n")
    test_verify.git(repo, "add", "-A")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0
    assert "route capture is stale" in err
    assert out.startswith("capture: wrote")


ROUTE_EDIT = API.replace('"/items/{item_id}"', '"/things/{item_id}"')


def test_if_stale_passes_a_table_that_matches_the_index_whatever_is_unstaged(repo: Path) -> None:
    capture_and_commit(repo)
    committed = (repo / CAPTURE_FILE).read_bytes()
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    code, out, err = run_capture(repo, "--if-stale")
    assert (code, err) == (0, "")
    assert out == f"capture: {CAPTURE_FILE} is up to date (its staged inputs are unchanged)\n"
    assert (repo / CAPTURE_FILE).read_bytes() == committed


def at_the_repository_root(repo: Path) -> None:
    """The fixture app moved to ``backend.root = "."``."""
    for rel in ("backend/pkg", "backend/uv.lock"):
        test_verify.git(repo, "mv", rel, rel.removeprefix("backend/"))
    (repo / "backend/.venv").rename(repo / ".venv")
    config = (repo / ".stack-intel/config.toml").read_text(encoding="utf-8")
    write(repo, ".stack-intel/config.toml", config.replace('root = "backend"', 'root = "."').replace('"backend/', '"'))
    test_verify.git(repo, "add", "-A")


def test_if_stale_ignores_an_untracked_scratch_file_under_a_repository_root(repo: Path) -> None:
    at_the_repository_root(repo)
    capture_and_commit(repo)
    write(repo, "scratch.py", "print('trying something')\n")
    code, out, err = run_capture(repo, "--if-stale")
    assert (code, err) == (0, "")
    assert "is up to date" in out


def test_if_stale_refuses_a_stale_table_while_an_input_differs_from_the_index(repo: Path) -> None:
    capture_and_commit(repo)
    committed = (repo / CAPTURE_FILE).read_bytes()
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    write(repo, "backend/pkg/server.py", SERVER + "\n# not staged\n")
    code, out, err = run_capture(repo, "--if-stale")
    assert (code, out) == (2, "")
    assert "backend/pkg/server.py differ between the work tree and the index" in err
    assert "stage or stash them" in err
    assert (repo / CAPTURE_FILE).read_bytes() == committed


def test_if_stale_captures_again_beside_an_unstaged_edit_to_a_module_read_by_name_only(repo: Path) -> None:
    write(repo, "backend/pkg/cli.py", "print('cli')\n")
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    write(repo, "backend/pkg/cli.py", "print('cli, edited')\n")
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert "starting the app" in err


def test_if_stale_captures_again_when_an_input_only_changed_its_mode(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    (repo / "backend/pkg/server.py").chmod(0o755)
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith("capture: wrote"), err


def captured_then_cloned_check(repo: Path, tmp_path: Path) -> None:
    """Captures, commits, and checks the table in a clone, where git checks the files out afresh."""
    capture_and_commit(repo)
    assert run_capture(repo, "--if-stale")[1].endswith("(its staged inputs are unchanged)\n")
    test_verify.git(repo, "commit", "-q", "-m", "routes")
    clean = tmp_path / "clean"
    test_verify.git(repo, "clone", "-q", str(repo), str(clean))
    write(clean, "backend/.venv/pyvenv.cfg", f"version_info = {interpreter_version()}\n")
    code, out, err = run_capture(clean, "--check")
    assert code == 0, out + err
    assert route_verdicts(clean)["GET /api/items"][0] == "ok"


@pytest.mark.parametrize(("command", "at"), [("doc-check", "."), ("route-check", "."), ("route-check", "apps/one")])
def test_pushed_reads_a_captured_table_with_the_work_tree_s_interpreter(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_toolchain: ts_bridge.Toolchain,
    command: str,
    at: str,
) -> None:
    top = repo
    if at != ".":
        repo = top / at
        repo.mkdir(parents=True)
        for name in (".gitignore", ".stack-intel", "backend", "docs"):
            (top / name).rename(repo / name)
        test_verify.git(top, "add", "-A")
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    # A template directory of hooks alone, which a clone takes no `info/` from.
    (tmp_path / "template" / "hooks").mkdir(parents=True)
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(tmp_path / "template"))
    if command == "route-check":
        frontend = '[frontend]\nroot = "web"\n\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = 0\n'
        write(repo, ".stack-intel/config.toml", CONFIG + frontend)
        write(repo, "web/api.ts", 'export const items = () => fetch("/api/items");\n')
        test_verify.git(repo, "add", "-A")
    capture_and_commit(repo)
    test_verify.git(repo, "commit", "-q", "-m", "routes")
    if command == "route-check":
        origin = tmp_path / "origin.git"
        test_verify.git(repo, "clone", "-q", "--bare", str(top), str(origin))
        test_verify.git(repo, "remote", "add", "origin", str(origin))
        test_verify.git(repo, "fetch", "-q", "origin")
        write(repo, "web/api.ts", 'export const items = () => fetch("/api/gone");\n')
        test_verify.git(repo, "commit", "-q", "-a", "-m", "calls a route that is not there")
    write(repo, "notes.txt", "not committed\n")
    code, out, err = run_cli(command, "--repo-root", str(repo), "--pushed")
    assert "not the uncommitted changes" in err
    assert "stale" not in out + err
    assert code == (1 if command == "route-check" else 0), out + err
    # The copy is cleaned each time, which must not reach through the link.
    assert run_cli(command, "--repo-root", str(repo), "--pushed")[0] == code
    assert (repo / "backend/.venv/pyvenv.cfg").is_file()


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("link", "target", "environment"),
    [("backend/.venv", "../.venv", ".venv"), ("backend/envs", "../local/envs", "local/envs/api")],
    ids=["to-it", "above-it"],
)
def test_a_tracked_link_to_the_capture_environment_leaves_the_base_read(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_toolchain: ts_bridge.Toolchain,
    link: str,
    target: str,
    environment: str,
) -> None:
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    (repo / environment).parent.mkdir(parents=True, exist_ok=True)
    (repo / "backend" / ".venv").rename(repo / environment)
    (repo / link).symlink_to(target, target_is_directory=True)
    python = ".venv/bin/python" if link.endswith(".venv") else "envs/api/bin/python"
    frontend = '[frontend]\nroot = "web"\n\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = 0\n'
    write(repo, ".gitignore", ".venv/\nlocal/\n")
    write(repo, ".stack-intel/config.toml", CONFIG.replace(".venv/bin/python", python) + frontend)
    write(repo, "web/api.ts", 'export const items = () => fetch("/api/items");\n')
    test_verify.git(repo, "add", "-A")
    capture_and_commit(repo)
    test_verify.git(repo, "commit", "-q", "-m", "routes")
    write(repo, "web/api.ts", 'export const items = () => fetch("/api/gone");\n')
    code, out, err = run_cli("route-check", "--repo-root", str(repo), "--base", "HEAD")
    assert code == 1, out + err


def test_a_file_whose_name_starts_with_a_quote_is_hashed_as_itself(repo: Path) -> None:
    write(repo, "backend/pkg/x.txt", "a\n")
    write(repo, 'backend/pkg/"x.txt', "b\n")
    reads_quoted = "import pathlib\n\npathlib.Path(__file__).with_name('\"x.txt').read_text()\n"
    write(repo, "backend/pkg/server.py", reads_quoted + SERVER)
    capture_and_commit(repo)
    write(repo, 'backend/pkg/"x.txt', "c\n")
    assert_stale(repo)


def test_a_file_below_the_top_of_the_git_repository_is_hashed(repo: Path) -> None:
    write(repo, "backend/pkg/x.txt", "a\n")
    write(repo, 'backend/pkg/"x.txt', "b\n")
    ids = app_routes.blob_ids(repo / "backend", ["pkg/x.txt", 'pkg/"x.txt'])
    assert list(ids.values()) == list(app_routes.blob_ids(repo, ["backend/pkg/x.txt", 'backend/pkg/"x.txt']).values())


def test_a_table_captured_with_crlf_checkouts_is_fresh_in_a_clone(repo: Path, tmp_path: Path) -> None:
    write(repo, ".gitattributes", "*.py text eol=crlf\n")
    test_verify.git(repo, "add", "--renormalize", ".")
    captured_then_cloned_check(repo, tmp_path)
    assert b"\r\n" in (tmp_path / "clean/backend/pkg/api.py").read_bytes()


def test_a_table_captured_through_a_clean_filter_is_fresh_in_a_clone(repo: Path, tmp_path: Path) -> None:
    write(repo, ".gitattributes", "*.py filter=strip-local\n")
    test_verify.git(repo, "config", "filter.strip-local.clean", "grep -v '# local only'")
    write(repo, "backend/pkg/api.py", API + "# local only\n")
    captured_then_cloned_check(repo, tmp_path)
    assert b"# local only" not in (tmp_path / "clean/backend/pkg/api.py").read_bytes()


def test_a_table_captured_with_autocrlf_is_fresh_in_a_clone(repo: Path, tmp_path: Path) -> None:
    test_verify.git(repo, "config", "core.autocrlf", "true")
    write(repo, "backend/pkg/api.py", API.replace("\n", "\r\n"))
    captured_then_cloned_check(repo, tmp_path)
    assert b"\r\n" not in (tmp_path / "clean/backend/pkg/api.py").read_bytes()


def test_if_stale_refuses_a_partly_staged_input(repo: Path) -> None:
    capture_and_commit(repo)
    # What `git add -p` leaves: one hunk staged, the next one only in the work tree.
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    write(repo, "backend/pkg/api.py", ROUTE_EDIT + "\n# the hunk left unstaged\n")
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 2
    assert "backend/pkg/api.py differ between the work tree and the index" in err


def test_if_stale_captures_a_stale_table_again_when_the_index_holds_its_inputs(repo: Path, tmp_path: Path) -> None:
    capture_and_commit(repo)
    test_verify.git(repo, "commit", "-q", "-m", "base")
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    # Neither an untracked file the import does not read nor an unstaged edit outside the inputs counts.
    write(repo, "backend/pkg/scratch.py", "x = 1\n")
    write(repo, "docs/guide.md", GUIDE + "\nA draft.\n")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith("capture: wrote"), err
    assert "route capture is stale" in err
    assert "DELETE /api/things/{item_id}" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}
    # The digest is the index's: it holds no scratch.py, which the work tree's digest reads.
    assert run_capture(repo, "--if-stale")[1].endswith("is up to date (its staged inputs are unchanged)\n")
    test_verify.git(repo, "add", CAPTURE_FILE)
    test_verify.git(repo, "commit", "-q", "-m", "routes")
    clean = tmp_path / "clean"
    test_verify.git(repo, "clone", "-q", str(repo), str(clean))
    write(clean, "backend/.venv/pyvenv.cfg", f"version_info = {interpreter_version()}\n")
    code, out, err = run_capture(clean, "--check")
    assert code == 0, out + err


def test_a_plain_capture_of_unstaged_inputs_warns(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", API + "\n# edited\n")
    code, out, err = run_capture(repo)
    assert code == 0
    assert out.startswith("capture: wrote")
    assert "the table reflects changes the index does not hold (backend/pkg/api.py)" in err
    test_verify.git(repo, "add", "-A")
    code, _, err = run_capture(repo)
    assert (code, err) == (0, "")


def test_a_module_git_ignores_that_the_import_loads_is_refused(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\ngenerated.py\n")
    write(repo, "backend/pkg/generated.py", "def health():\n    return 'ok'\n")
    write(
        repo,
        "backend/pkg/api.py",
        API + "\nfrom pkg.generated import health\n\nrouter.add_api_route('/health', health)\n",
    )
    code, _, err = run_capture(repo)
    assert code == 2
    assert "backend/pkg/generated.py (git ignores it)" in err
    assert not (repo / CAPTURE_FILE).exists()


SHARED = """\
from fastapi import APIRouter

shared = APIRouter()


@shared.get("/alpha")
def alpha():
    return 1
"""


def with_shared_router(repo: Path, where: Path) -> None:
    """``shared_routes``, a router in ``where`` that the import reaches through ``PYTHONPATH``."""
    where.mkdir(parents=True, exist_ok=True)
    (where / "shared_routes.py").write_text(SHARED, encoding="utf-8")
    config = repo / ".stack-intel" / "config.toml"
    env = f'env = {{ APP_OFFLINE = "1", PYTHONPATH = {json.dumps(str(where))} }}'
    config.write_text(config.read_text(encoding="utf-8").replace('env = { APP_OFFLINE = "1" }', env), "utf-8")
    write(repo, "backend/pkg/server.py", SERVER + "\nfrom shared_routes import shared\n")
    write(repo, "backend/pkg/api.py", API + "\nfrom shared_routes import shared\n\nrouter.include_router(shared)\n")


def test_a_module_outside_the_root_that_the_import_reads_is_part_of_the_digest(repo: Path) -> None:
    with_shared_router(repo, repo / "shared")
    capture_and_commit(repo)
    assert other_reads(repo) == ["shared/shared_routes.py"]
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, "shared/shared_routes.py", SHARED.replace("/alpha", "/beta"))
    assert_stale(repo)
    test_verify.git(repo, "add", "-A")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith("capture: wrote"), err
    assert "GET /api/beta" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}


@pytest.mark.os_dependent
def test_a_module_outside_the_repository_that_the_import_reads_is_refused(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    with_shared_router(repo, outside)
    code, _, err = run_capture(repo)
    assert code == 2
    assert f"{(outside / 'shared_routes.py').resolve()} (read, outside the repository)" in err
    assert "[backend.capture] env" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_an_ignored_env_file_the_build_reads_is_refused(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\n.env\n")
    write(repo, ".env", "APP_MODE=full\n")
    reads_env = "import pathlib\n\npathlib.Path(__file__).parents[2].joinpath('.env').read_text()\n"
    write(repo, "backend/pkg/server.py", reads_env + SERVER)
    code, _, err = run_capture(repo)
    assert code == 2
    assert ".env (git ignores it)" in err


def test_a_tracked_data_file_the_build_reads_is_part_of_the_digest(repo: Path) -> None:
    write(repo, "config/routes.txt", "/api\n")
    reads_data = "import pathlib\n\npathlib.Path(__file__).parents[2].joinpath('config/routes.txt').read_text()\n"
    write(repo, "backend/pkg/server.py", reads_data + SERVER)
    capture_and_commit(repo)
    assert other_reads(repo) == ["config/routes.txt"]
    write(repo, "config/routes.txt", "/v2\n")
    assert_stale(repo)


def test_a_reused_analysis_sees_an_edit_to_a_file_outside_the_root_the_import_read(repo: Path) -> None:
    write(repo, "config/routes.txt", "/api\n")
    reads_data = "import pathlib\n\npathlib.Path(__file__).parents[2].joinpath('config/routes.txt').read_text()\n"
    write(repo, "backend/pkg/server.py", reads_data + SERVER)
    capture_and_commit(repo)
    # Settled stamps, so the cache is reused unless its fingerprint names the edited file.
    past = time.time() - 100
    for path in repo.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            os.utime(path, (past, past))
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    assert runtime.get_doc_report().report.route_limitations == ()
    data = repo / "config" / "routes.txt"
    data.write_text("/v2\n", encoding="utf-8")
    os.utime(data, (past + 50, past + 50))
    kinds = [lim["kind"] for lim in runtime.get_doc_report().report.route_limitations]
    assert kinds == ["routes_capture_stale"]


def test_a_file_the_import_read_that_git_now_ignores_makes_the_table_stale(repo: Path) -> None:
    with_shared_router(repo, repo / "shared")
    capture_and_commit(repo)
    write(repo, ".gitignore", ".venv/\nshared/\n")
    test_verify.git(repo, "rm", "-q", "--cached", "shared/shared_routes.py")
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}
    assert all(
        "shared/shared_routes.py, which the import read, is no longer a file git lists" in (detail or "")
        for _, detail in verdicts.values()
    )


def test_doc_impact_counts_a_file_outside_the_root_the_import_read_as_an_input(repo: Path) -> None:
    with_shared_router(repo, repo / "shared")
    committed_capture(repo)
    write(repo, "shared/shared_routes.py", SHARED + "\n# a comment\n")
    capture_and_commit(repo)
    assert "this change edits what it was captured from" in doc_impact_notes(repo)["routes_captured"]


def test_distribution_metadata_the_import_reads_is_not_an_input(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\n*.egg-info/\n")
    write(repo, "backend/pkg.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n")
    reads_version = "import importlib.metadata\n\nimportlib.metadata.version('pkg')\n"
    write(repo, "backend/pkg/server.py", reads_version + SERVER)
    capture_and_commit(repo)
    assert other_reads(repo) == []


def reads_of(files: Sequence[str | tuple[str, str]], **other: list[Any]) -> dict[str, Any]:
    """The oracle's ``reads``: each file as one path, or as opened and its realpath."""
    rows = [(f, f) if isinstance(f, str) else f for f in files]
    return {
        "files": [{"path": real, "opened": opened, "sha256": f"sha of {real}"} for opened, real in rows],
        "dirs": [],
        "libraries": [],
        "private": [],
        "interpreters": [],
        "projects": [],
        "distributions": {},
        **other,
    }


@pytest.mark.os_dependent
def test_the_reads_are_sorted_into_inputs_refusals_and_what_is_not_an_input(tmp_path: Path) -> None:
    repo = (tmp_path / "repo").resolve()
    reads = reads_of(
        [
            str(repo / "backend/app.py"),
            str(repo / "shared/x.py"),
            str(repo / ".env"),
            str(repo / "backend/.venv/lib/site-packages/m.py"),
            str(repo / "backend/pkg.egg-info/PKG-INFO"),
            "/opt/python/lib/python3.14/os.py",
            "/opt/python/lib/python3.14/site-packages/fastapi/__init__.py",
            "/opt/python/README",
            "/private/tmp/run/tmp/state.db",
            "/etc/mime.types",
            "/usr/share/zoneinfo/UTC",
            "/home/someone/.config/app.toml",
        ],
        libraries=["/opt/python/lib/python3.14", "/opt/python/lib/python3.14/site-packages"],
        interpreters=[str(repo / "backend/.venv"), "/opt/python"],
        private=["/private/tmp/run/tmp"],
    )
    found = app_routes.import_reads(repo, reads, frozenset({"backend/app.py", "shared/x.py"}), nothing_ignored)
    assert found.files == {
        "backend/app.py": f"sha of {repo}/backend/app.py",
        "shared/x.py": f"sha of {repo}/shared/x.py",
    }
    assert found.refused == (
        ".env (git ignores it)",
        "/opt/python/README (read, outside the repository)",
        "/home/someone/.config/app.toml (read, outside the repository)",
    )


@pytest.mark.os_dependent
def test_a_repository_under_an_interpreter_prefix_is_still_the_repository(tmp_path: Path) -> None:
    # Debian's interpreter has base_prefix /usr, and an app at /usr/src/app lies under it.
    repo = (tmp_path / "usr/src/app").resolve()
    usr = str((tmp_path / "usr").resolve())
    reads = reads_of(
        [str(repo / "pkg/api.py"), str(repo / "notes.txt"), f"{usr}/local/lib/settings.toml"],
        libraries=[f"{usr}/lib/python3.11", f"{usr}/local/lib/python3.11/dist-packages"],
        interpreters=[usr],
    )
    found = app_routes.import_reads(repo, reads, frozenset({"pkg/api.py"}), nothing_ignored)
    assert found.files == {"pkg/api.py": f"sha of {repo}/pkg/api.py"}
    assert found.refused == (
        "notes.txt (git ignores it)",
        f"{usr}/local/lib/settings.toml (read, outside the repository)",
    )
    # An app deployed under an operating-system directory is still read as the repository.
    deployed = PurePosixPath("/usr/lib/app")
    reads = reads_of([str(deployed / "pkg/api.py")])
    found = app_routes.import_reads(Path(deployed), reads, frozenset({"pkg/api.py"}), nothing_ignored)
    assert found.files == {"pkg/api.py": "sha of /usr/lib/app/pkg/api.py"}


@pytest.mark.os_dependent
def test_a_path_is_excluded_as_opened_or_as_its_realpath_and_in_the_repository_by_its_realpath(tmp_path: Path) -> None:
    repo = (tmp_path / "repo").resolve()
    site = "/opt/python/lib/python3.14/site-packages"
    reads = reads_of(
        [
            ("/usr/share/zoneinfo/Europe/Paris", "/private/var/db/timezone/tz/2026a/zoneinfo/Europe/Paris"),
            (f"{site}/plugin.txt", "/srv/data/plugin.txt"),
            (str(repo / "linked.txt"), "/srv/data/secret.txt"),
            (str(repo / "alias.py"), str(repo / "pkg/api.py")),
        ],
        libraries=[site],
    )
    found = app_routes.import_reads(repo, reads, frozenset({"alias.py", "pkg/api.py"}), nothing_ignored)
    assert found.files == {"pkg/api.py": f"sha of {repo}/pkg/api.py"}
    assert found.refused == (f"{repo}/linked.txt (read, a link to /srv/data/secret.txt, outside the repository)",)


def nothing_ignored(paths: Iterable[str]) -> frozenset[str]:
    return frozenset()


@pytest.mark.os_dependent
def test_a_listed_directory_is_refused_outside_the_repository_or_when_git_ignores_a_name_in_it(
    tmp_path: Path,
) -> None:
    repo = (tmp_path / "repo").resolve()
    (repo / "pages" / "drafts").mkdir(parents=True)
    site = "/opt/python/lib/python3.14/site-packages"

    def listed(rel: str, names: list[str] | None) -> dict[str, Any]:
        path = str(repo / rel) if rel != "." else str(repo)
        return {"path": path, "opened": path, "names": names}

    dirs = [
        listed(".", ["pages", ".git"]),
        listed("pages", ["a.md", "beta.md", "drafts", "__pycache__", "empty"]),
        listed("absent", []),
        {"path": site, "opened": site, "names": None},
        {"path": "/srv/plugins", "opened": "/srv/plugins", "names": None},
    ]
    asked: list[str] = []

    def ignored(paths: Iterable[str]) -> frozenset[str]:
        asked.extend(paths)
        return frozenset({"pages/beta.md", "pages/drafts/"}) & set(asked)

    found = app_routes.import_reads(repo, reads_of([], dirs=dirs, libraries=[site]), frozenset({"pages/a.md"}), ignored)
    assert found.dirs == (".", "absent", "pages")
    assert sorted(asked) == [".git", "pages/beta.md", "pages/drafts/", "pages/empty"]
    assert found.refused == (
        "/srv/plugins (listed, outside the repository)",
        "pages/beta.md (in a listed directory, and git ignores it; move it out or stop ignoring it)",
        "pages/drafts (in a listed directory, and git ignores it; move it out or stop ignoring it)",
    )


def test_the_names_of_a_listed_directory_are_its_files_and_the_directories_on_the_way(tmp_path: Path) -> None:
    files = frozenset({"a.py", "plugins/b.py", "plugins/deep/c.py", "pluginsx/d.py"})
    assert app_routes.listings(files, [".", "plugins", "none"]) == {
        ".": ("a.py", "plugins", "pluginsx"),
        "plugins": ("b.py", "deep"),
        "none": (),
    }


PLUGIN_LOADER = """\
import importlib.util
import os
import pathlib

import fakehost

from pkg.api import router

PLUGINS = pathlib.Path(__file__).parents[2] / "shared" / "plugins"


def plugin_routers():
    for name in sorted(os.listdir(PLUGINS)):
        if name.endswith(".py"):
            spec = importlib.util.spec_from_file_location(name[:-3], PLUGINS / name)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            yield module.router


def create_app():
    return fakehost.AppHost([router, *plugin_routers()]).build_app()
"""

PLUGIN = """\
from fastapi import APIRouter

router = APIRouter()


@router.get("/plugin/{name}")
def plugin():
    return 1
"""


def test_a_directory_a_plugin_loader_lists_is_an_input(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", PLUGIN_LOADER)
    write(repo, "shared/plugins/a.py", PLUGIN.replace("{name}", "a"))
    capture_and_commit(repo)
    assert captured(repo)["input_dirs"] == ["shared/plugins"]
    assert other_reads(repo) == ["shared/plugins/a.py"]
    write(repo, "shared/plugins/b.py", PLUGIN.replace("{name}", "b"))
    # Untracked, b.py is in no commit, so the table still describes the index.
    assert run_capture(repo, "--if-stale")[0:2] == (
        0,
        f"capture: {CAPTURE_FILE} is up to date (its staged inputs are unchanged)\n",
    )
    test_verify.git(repo, "add", "-A")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith("capture: wrote"), err
    assert "route capture is stale" in err, err
    assert "GET /plugin/b" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}


def test_if_stale_refuses_to_capture_from_a_file_or_listing_the_index_does_not_hold(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", PLUGIN_LOADER)
    write(repo, "shared/plugins/a.py", PLUGIN.replace("{name}", "a"))
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    write(repo, "shared/plugins/c.py", PLUGIN.replace("{name}", "c"))
    code, out, err = run_capture(repo, "--if-stale")
    assert (code, out) == (2, "")
    assert "shared/plugins/c.py (untracked), shared/plugins/ (the names in it) differ between" in err


def test_if_stale_refuses_sources_in_a_submodule_the_index_does_not_read(repo: Path, tmp_path: Path) -> None:
    vendor = tmp_path / "vendor"
    write(vendor, "lib.py", "")
    test_verify.git(vendor, "init", "-q")
    test_verify.git(vendor, "add", "-A")
    test_verify.git(vendor, "commit", "-q", "-m", "lib")
    test_verify.git(
        repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(vendor), "backend/pkg/vendor"
    )
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", ROUTE_EDIT)
    test_verify.git(repo, "add", "-A")
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 2
    assert "backend/pkg/vendor/lib.py (in the submodule backend/pkg/vendor) differ between" in err


@pytest.mark.os_dependent
def test_the_index_refuses_what_it_cannot_read_as_the_work_tree_does(repo: Path) -> None:
    (repo / "backend/pkg/link.py").symlink_to("api.py")
    test_verify.git(repo, "add", "-A")
    with pytest.raises(app_routes.InputsUnknown, match=r"link\.py is a symbolic link"):
        app_routes.Index(repo).read(["backend/pkg/link.py"])
    test_verify.git(repo, "commit", "-q", "-m", "base")
    test_verify.git(repo, "checkout", "-q", "-b", "other")
    write(repo, "backend/pkg/api.py", API + "# other\n")
    test_verify.git(repo, "commit", "-q", "-am", "other")
    test_verify.git(repo, "checkout", "-q", "-")
    write(repo, "backend/pkg/api.py", API + "# mine\n")
    test_verify.git(repo, "commit", "-q", "-am", "mine")
    subprocess.run(["git", "merge", "-q", "other"], cwd=repo, capture_output=True, check=False)
    with pytest.raises(app_routes.InputsUnknown, match=r"api\.py is unmerged"):
        app_routes.Index(repo).read(["backend/pkg/api.py"])


GLOB_LOADER = """\
import glob
import pathlib

import fakehost
from fastapi import APIRouter

from pkg.api import router

yaml_routes = APIRouter()
for spec in sorted(glob.glob(str(pathlib.Path(__file__).parent / "routes" / "*.yaml"))):
    yaml_routes.add_api_route("/" + pathlib.Path(spec).read_text().strip(), lambda: 1)


def create_app():
    return fakehost.AppHost([router, yaml_routes]).build_app()
"""


def test_a_glob_of_data_files_under_the_root_is_an_input(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", GLOB_LOADER)
    write(repo, "backend/pkg/routes/one.yaml", "one\n")
    capture_and_commit(repo)
    assert captured(repo)["input_dirs"] == ["backend/pkg/routes"]
    write(repo, "backend/pkg/routes/two.yaml", "two\n")
    assert_stale(repo, because="the names in backend/pkg/routes/ changed (+two.yaml)")


@pytest.mark.parametrize("rules", [".gitignore", ".git/info/exclude"])
def test_an_ignored_file_in_a_listed_directory_refuses_the_capture(repo: Path, rules: str) -> None:
    write(repo, ".gitignore", ".venv/\n")
    write(repo, rules, ".venv/\n*.local.yaml\n")
    write(repo, "backend/pkg/server.py", GLOB_LOADER)
    write(repo, "backend/pkg/routes/one.yaml", "one\n")
    write(repo, "backend/pkg/routes/beta.local.yaml", "beta\n")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "backend/pkg/routes/beta.local.yaml (in a listed directory, and git ignores it" in err
    assert not (repo / CAPTURE_FILE).exists()


MODULE_DISCOVERY = PLUGIN_LOADER.replace(
    """    for name in sorted(os.listdir(PLUGINS)):
        if name.endswith(".py"):
            spec = importlib.util.spec_from_file_location(name[:-3], PLUGINS / name)""",
    """    for found in pkgutil.iter_modules([str(PLUGINS)]):
        if True:
            spec = importlib.util.spec_from_file_location(found.name, PLUGINS / f"{found.name}.py")""",
).replace("import os\n", "import pkgutil\n")


def test_module_discovery_counts_only_names_that_could_be_modules(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\n.DS_Store\nnotes.txt\n")
    write(repo, "backend/pkg/server.py", MODULE_DISCOVERY)
    write(repo, "shared/plugins/a.py", PLUGIN.replace("{name}", "a"))
    write(repo, "shared/plugins/.DS_Store", "finder")
    write(repo, "shared/plugins/notes.txt", "mine")
    capture_and_commit(repo)
    assert captured(repo)["input_module_dirs"] == ["shared/plugins"]
    write(repo, "shared/plugins/todo.txt", "")
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, "shared/plugins/b.py", PLUGIN.replace("{name}", "b"))
    assert_stale(repo)


DISCOVERY_PROBE = """\
import importlib.resources, json, os, pathlib, pkgutil, sys
from stack_intel.oracles import fastapi_oracle

root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
reads = fastapi_oracle._Reads(root)
reads.install()
importlib.resources.contents("plugins")
os.listdir(root / "both")
list(pkgutil.iter_modules([str(root / "both")]))
list((root / "data").iterdir())
print(json.dumps({pathlib.Path(d["opened"]).name: d["discovery"] for d in reads.stop()["dirs"]}))
"""


@pytest.mark.os_dependent
def test_a_listing_is_module_discovery_when_the_standard_library_lists_for_pkgutil_or_resources(
    tmp_path: Path,
) -> None:
    for rel in ("plugins/__init__.py", "both/x.py", "data/x.txt"):
        write(tmp_path, rel, "")
    out = subprocess.run(
        [sys.executable, "-c", DISCOVERY_PROBE, str(tmp_path.resolve())], capture_output=True, text=True, check=True
    ).stdout
    assert json.loads(out) == {"plugins": True, "both": False, "data": False}


def test_os_junk_in_a_listed_directory_neither_refuses_nor_counts(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", PLUGIN_LOADER)
    write(repo, "shared/plugins/a.py", PLUGIN.replace("{name}", "a"))
    write(repo, "shared/plugins/.DS_Store", "finder")
    write(repo, "shared/plugins/.a.py.swp", "vim")
    capture_and_commit(repo)
    test_verify.git(repo, "rm", "-q", "--cached", "shared/plugins/.DS_Store", "shared/plugins/.a.py.swp")
    # Without them, as a clean checkout in CI has the directory, the table is still fresh.
    for junk in ("shared/plugins/.DS_Store", "shared/plugins/.a.py.swp"):
        (repo / junk).unlink()
    assert run_capture(repo, "--check")[0] == 0
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, ".gitignore", ".venv/\n.DS_Store\n")
    write(repo, "shared/plugins/.DS_Store", "finder")
    code, _, err = run_capture(repo)
    assert code == 0, err


def test_an_ignored_document_in_a_listed_directory_refuses_the_capture(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\nlocal.md\n")
    write(repo, "backend/pkg/server.py", PLUGIN_LOADER)
    write(repo, "shared/plugins/a.py", PLUGIN.replace("{name}", "a"))
    write(repo, "shared/plugins/local.md", "mine")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "shared/plugins/local.md (in a listed directory, and git ignores it" in err


def test_an_import_lists_no_directory_of_its_own(repo: Path) -> None:
    capture_and_commit(repo)
    assert captured(repo)["input_dirs"] == []
    assert other_reads(repo) == []


def test_a_time_zone_the_app_loads_at_import_is_the_systems(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", "import zoneinfo\n\nPARIS = zoneinfo.ZoneInfo('Europe/Paris')\n" + SERVER)
    code, _, err = run_capture(repo)
    assert code == 0, err


@pytest.fixture
def linked_from_site_packages(capture_python: Path, tmp_path: Path) -> Iterator[str]:
    """A file in a directory of no interpreter, opened through a symlink in the capture interpreter's
    site-packages (as macOS reaches its time zones through /usr/share).
    """
    target = tmp_path / "elsewhere" / "data.txt"
    target.parent.mkdir()
    target.write_text("/linked\n", encoding="utf-8")
    site = capture_python.parents[1] / "lib" / f"python{interpreter_version()}" / "site-packages"
    link = site / f"linked-{os.getpid()}-{tmp_path.name}.txt"
    link.symlink_to(target)
    yield link.name
    link.unlink()


@pytest.mark.os_dependent
def test_a_file_opened_through_a_link_in_an_excluded_directory_is_not_an_input(
    repo: Path, linked_from_site_packages: str
) -> None:
    reads_link = (
        "import pathlib\n\nimport fakehost\n\n"
        f"pathlib.Path(fakehost.__file__).parents[1].joinpath({linked_from_site_packages!r}).read_text()\n"
    )
    write(repo, "backend/pkg/server.py", reads_link + SERVER)
    capture_and_commit(repo)
    assert other_reads(repo) == []


@pytest.mark.os_dependent
def test_a_read_on_another_thread_while_one_is_recorded_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from stack_intel.oracles import fastapi_oracle

    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    for path in (first, second):
        path.write_text("x", encoding="utf-8")
    reads = fastapi_oracle._Reads(tmp_path)
    reads.active = True
    record = reads._add_file

    def while_recording(path: str) -> None:
        if path == str(first):
            other = threading.Thread(target=reads._hook, args=("open", (str(second), "r", os.O_RDONLY)))
            other.start()
            other.join()
        record(path)

    monkeypatch.setattr(reads, "_add_file", while_recording)
    reads._hook("open", (str(first), "r", os.O_RDONLY))
    assert sorted(real for real, _ in reads.files.values()) == [str(first.resolve()), str(second.resolve())]


PYPROJECT = """\
[project]
name = "pkg"
version = "1.0"

[project.entry-points."pkg.routers"]
extra = "pkg.extra:router"
"""

ENTRY_POINT_SERVER = """\
from importlib.metadata import entry_points

import fakehost

from pkg.api import router


def create_app():
    found = [point.load() for point in entry_points(group="pkg.routers")]
    return fakehost.AppHost([router, *found]).build_app()
"""


@pytest.fixture
def through_a_link(repo: Path, tmp_path: Path) -> Path:
    """The repository as reached through a symlinked parent directory (macOS's ``/tmp`` and ``/var``)."""
    link = tmp_path.parent / f"{tmp_path.name}-link"
    link.symlink_to(tmp_path, target_is_directory=True)
    return link / repo.name


@pytest.fixture
def installed_editable(repo: Path, capture_python: Path, request: pytest.FixtureRequest) -> Iterator[None]:
    """The repository's ``backend`` project installed in the capture interpreter as ``uv sync`` installs
    a project: its metadata in site-packages, with a ``direct_url.json`` that points at the project, by
    the symlinked path when the test also asks for ``through_a_link``.
    """
    project = (
        request.getfixturevalue("through_a_link") if "through_a_link" in request.fixturenames else repo
    ) / "backend"
    site = capture_python.parents[1] / "lib" / f"python{interpreter_version()}" / "site-packages"
    info = site / "pkg-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n", encoding="utf-8")
    (info / "entry_points.txt").write_text("[pkg.routers]\nextra = pkg.extra:router\n", encoding="utf-8")
    url = project.absolute().as_uri()
    (info / "direct_url.json").write_text(json.dumps({"url": url, "dir_info": {"editable": True}}), encoding="utf-8")
    yield
    shutil.rmtree(info)


def with_entry_point_app(repo: Path, metadata: Mapping[str, str]) -> None:
    for rel, text in metadata.items():
        write(repo, f"backend/{rel}", text)
    write(repo, "backend/pkg/extra.py", SHARED.replace("shared", "router"))
    write(repo, "backend/pkg/server.py", ENTRY_POINT_SERVER)
    capture_and_commit(repo)
    assert captured(repo)["entry_points"] == ["backend"]
    assert "GET /alpha" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}


@pytest.mark.os_dependent
def test_a_router_registered_through_static_entry_points_is_tracked_by_those_tables(
    repo: Path, installed_editable: None
) -> None:
    with_entry_point_app(repo, {"pyproject.toml": PYPROJECT})
    write(repo, "backend/pyproject.toml", PYPROJECT.replace('version = "1.0"', 'version = "1.1"'))
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, "backend/pyproject.toml", PYPROJECT + 'other = "pkg.other:router"\n')
    assert_stale(repo, because="the entry points of backend changed")


@pytest.mark.os_dependent
def test_a_project_installed_through_a_symlinked_path_is_recorded_as_through_the_real_one(
    repo: Path, through_a_link: Path, installed_editable: None
) -> None:
    write(repo, "backend/pyproject.toml", PYPROJECT)
    write(repo, "backend/pkg/extra.py", SHARED.replace("shared", "router"))
    write(repo, "backend/pkg/server.py", ENTRY_POINT_SERVER)
    code, _, err = run_capture(through_a_link)
    assert code == 0, err
    test_verify.git(repo, "add", "-A")
    assert captured(repo)["entry_points"] == ["backend"]
    assert run_capture(repo, "--check")[0] == 0
    assert run_capture(through_a_link, "--check")[0] == 0


@pytest.mark.os_dependent
def test_a_module_read_through_a_symlinked_path_is_recorded_as_through_the_real_one(
    repo: Path, through_a_link: Path
) -> None:
    with_shared_router(repo, through_a_link / "shared")
    code, _, err = run_capture(through_a_link)
    assert code == 0, err
    test_verify.git(repo, "add", "-A")
    assert other_reads(repo) == ["shared/shared_routes.py"]
    assert run_capture(repo, "--check")[0] == 0


@pytest.mark.os_dependent
def test_a_stray_egg_info_at_the_import_root_leaves_the_table_as_it_is(repo: Path, installed_editable: None) -> None:
    write(repo, ".gitignore", ".venv/\n*.egg-info/\n")
    write(repo, "backend/pyproject.toml", PYPROJECT)
    write(repo, "backend/pkg/extra.py", SHARED.replace("shared", "router"))
    write(repo, "backend/pkg/server.py", ENTRY_POINT_SERVER)
    # What a local editable build leaves: found first on sys.path, so the site-packages metadata is never read.
    write(repo, "backend/pkg.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n")
    write(repo, "backend/pkg.egg-info/entry_points.txt", "[pkg.routers]\nextra = pkg.extra:router\n")
    capture_and_commit(repo)
    with_leftover = (repo / CAPTURE_FILE).read_bytes()
    assert captured(repo)["entry_points"] == ["backend"]
    shutil.rmtree(repo / "backend/pkg.egg-info")
    assert run_capture(repo, "--check")[0] == 0
    assert run_capture(repo)[0] == 0
    assert (repo / CAPTURE_FILE).read_bytes() == with_leftover


def with_egg_info(repo: Path, pyproject: str, entry_points: str) -> tuple[int, str, str]:
    """An entry-point app whose project metadata the import reads from a hand-made ``.egg-info``."""
    write(repo, ".gitignore", ".venv/\n*.egg-info/\n")
    write(repo, "backend/pyproject.toml", pyproject)
    write(repo, "backend/pkg/extra.py", SHARED.replace("shared", "router"))
    write(repo, "backend/pkg/other.py", SHARED.replace("shared", "router").replace("/alpha", "/omega"))
    write(repo, "backend/pkg/server.py", ENTRY_POINT_SERVER)
    write(repo, "backend/pkg.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n")
    write(repo, "backend/pkg.egg-info/entry_points.txt", entry_points)
    return run_capture(repo)


def test_installed_metadata_that_differs_from_the_declared_entry_points_is_refused(repo: Path) -> None:
    code, _, err = with_egg_info(repo, PYPROJECT, "[pkg.routers]\nextra = pkg.extra:router\nother = pkg.other:router\n")
    assert code == 2
    assert "the installed metadata of pkg is stale; run `uv sync`" in err


# Poetry 2 keeps reading [tool.poetry] for each table [project] does not declare.
MIXED_POETRY = """\
[project]
name = "pkg"
version = "1.0"

[tool.poetry.scripts]
app = "pkg.cli:main"

[tool.poetry.plugins."pkg.routers"]
extra = "pkg.extra:router"

[build-system]
requires = ["poetry-core>=2"]
build-backend = "poetry.core.masonry.api"
"""
# What poetry-core 2.5 writes for MIXED_POETRY.
MIXED_INSTALLED = "[console_scripts]\napp=pkg.cli:main\n\n[pkg.routers]\nextra=pkg.extra:router\n"


def test_a_poetry_2_project_with_tool_poetry_entry_points_matches_what_poetry_installs(repo: Path) -> None:
    code, _, err = with_egg_info(repo, MIXED_POETRY, MIXED_INSTALLED)
    assert code == 0, err
    test_verify.git(repo, "add", "-A")
    assert "GET /alpha" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}
    write(repo, "backend/pyproject.toml", MIXED_POETRY.replace("pkg.cli:main", "pkg.cli:run"))
    assert_stale(repo, because="the entry points of backend changed")


def test_a_poetry_2_project_whose_installed_metadata_holds_another_plugin_is_refused(repo: Path) -> None:
    code, _, err = with_egg_info(repo, MIXED_POETRY, MIXED_INSTALLED + "other=pkg.other:router\n")
    assert code == 2
    assert "the installed metadata of pkg is stale; run `uv sync`" in err


def test_the_own_projects_entry_points_count_though_the_import_reads_no_metadata(repo: Path) -> None:
    write(repo, "pyproject.toml", '[project]\nname = "app"\nversion = "1.0"\n')
    capture_and_commit(repo)
    assert captured(repo)["entry_points"] == ["."]
    write(repo, "pyproject.toml", '[project]\nname = "app"\nversion = "1.1"\n')
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(
        repo, "pyproject.toml", '[project]\nname = "app"\nversion = "1.1"\n\n[project.scripts]\napp = "pkg.cli:main"\n'
    )
    assert_stale(repo, because="the entry points of . changed")


def test_a_pyproject_of_tool_settings_alone_is_no_project(repo: Path) -> None:
    write(repo, "pyproject.toml", "[tool.ruff]\nline-length = 100\n")
    capture_and_commit(repo)
    assert captured(repo)["entry_points"] == []
    write(repo, "pyproject.toml", "[tool.ruff]\nline-length = 120\n")
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, "pyproject.toml", '[build-system]\nrequires = ["setuptools"]\n\n[tool.ruff]\nline-length = 120\n')
    assert_stale(repo, because="pyproject.toml changed")


PLUGIN_ENTRY_POINT_SERVER = ENTRY_POINT_SERVER.replace('"pkg.routers"', '"plugin.routers"')


@pytest.mark.parametrize("layout", ["", "src/"])
def test_another_project_in_the_repository_is_found_through_its_egg_info(repo: Path, layout: str) -> None:
    write(repo, ".gitignore", ".venv/\n*.egg-info/\n")
    code = repo / "plugins" / layout
    write(
        repo,
        "plugins/setup.cfg",
        "[metadata]\nname = plugin\n\n[options.entry_points]\nplugin.routers =\n    a = plugin_routes:shared\n",
    )
    write(code, "plugin_routes.py", SHARED)
    write(code, "plugin.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: plugin\nVersion: 1.0\n")
    write(code, "plugin.egg-info/entry_points.txt", "[plugin.routers]\na = plugin_routes:shared\n")
    config = repo / ".stack-intel" / "config.toml"
    env = f'env = {{ APP_OFFLINE = "1", PYTHONPATH = {json.dumps(str(code))} }}'
    config.write_text(config.read_text(encoding="utf-8").replace('env = { APP_OFFLINE = "1" }', env), "utf-8")
    write(repo, "backend/pkg/server.py", PLUGIN_ENTRY_POINT_SERVER)
    capture_and_commit(repo)
    assert captured(repo)["entry_points"] == ["plugins"]
    assert "GET /alpha" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}
    write(repo, "plugins/setup.cfg", (repo / "plugins/setup.cfg").read_text(encoding="utf-8") + "    b = x:y\n")
    assert_stale(repo, because="plugins/setup.cfg changed")


def test_an_own_project_added_after_the_capture_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/setup.cfg", "[metadata]\nname = pkg\n")
    assert_stale(repo, because="backend/setup.cfg (untracked) changed")


POETRY = """\
[build-system]
requires = ["poetry-core"]
build-backend = "poetry.core.masonry.api"

[tool.poetry]
name = "pkg"
version = "1.0"

[tool.poetry.plugins."pkg.routers"]
extra = "pkg.extra:router"
"""


@pytest.mark.os_dependent
def test_a_poetry_project_is_tracked_by_its_plugins_and_scripts(repo: Path, installed_editable: None) -> None:
    with_entry_point_app(repo, {"pyproject.toml": POETRY})
    edited = POETRY.replace('version = "1.0"', 'version = "1.1"') + '\n[tool.poetry.dependencies]\nhttpx = "*"\n'
    write(repo, "backend/pyproject.toml", edited)
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, "backend/pyproject.toml", edited.replace("pkg.extra:router", "pkg.other:router"))
    assert_stale(repo, because="the entry points of backend changed")


@pytest.mark.os_dependent
def test_entry_points_a_pyproject_lists_as_dynamic_are_tracked_by_setup_cfg(
    repo: Path, installed_editable: None
) -> None:
    dynamic = '[project]\nname = "pkg"\nversion = "1.0"\ndynamic = ["entry-points"]\n'
    setup = "[options.entry_points]\npkg.routers =\n    extra = pkg.extra:router\n"
    with_entry_point_app(repo, {"pyproject.toml": dynamic, "setup.cfg": setup})
    write(repo, "backend/setup.cfg", "[metadata]\nlicense = MIT\n\n" + setup)
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"
    write(repo, "backend/setup.cfg", setup + "    other = pkg.other:router\n")
    assert_stale(repo, because="the entry points of backend changed")


def source_of(tmp_path: Path, metadata: Mapping[str, str]) -> app_routes.EntryPointSource | None:
    for name, text in metadata.items():
        write(tmp_path, name, text)
    return app_routes.entry_point_source(".", app_routes.WorkTree(tmp_path, frozenset(metadata)))


def test_where_a_projects_entry_points_are_read_from(tmp_path: Path) -> None:
    assert source_of(tmp_path / "tools", {"pyproject.toml": "[tool.ruff]\n"}) is None
    scripts = PYPROJECT + '\n[project.scripts]\napp = "pkg.cli:main"\n'
    static = source_of(tmp_path / "static", {"pyproject.toml": scripts, "setup.py": "setup()\n"})
    assert static is not None
    assert static.whole == ()
    assert static.name == "pkg"
    installed = "[console_scripts]\napp = pkg.cli:main\n\n[pkg.routers]\nextra = pkg.extra:router\n"
    assert static.declared == app_routes.installed_entry_points(installed)
    assert static.declared == {"console_scripts": {"app": "pkg.cli:main"}, "pkg.routers": {"extra": "pkg.extra:router"}}
    poetry = source_of(tmp_path / "poetry", {"pyproject.toml": POETRY})
    assert poetry is not None
    assert poetry.whole == ()
    assert poetry.declared is None
    assert json.loads(poetry.tables or "") == {
        "tool.poetry": {
            "entry-points": {"pkg.routers": {"extra": "pkg.extra:router"}},
            "gui-scripts": {},
            "scripts": {},
        }
    }
    dynamic = '[project]\nname = "pkg"\ndynamic = ["entry-points"]\n'
    cfg = "[options.entry_points]\npkg.routers =\n    extra = pkg.extra : router\n"
    by_cfg = source_of(tmp_path / "dynamic", {"pyproject.toml": dynamic, "setup.cfg": cfg, "setup.py": "setup()\n"})
    assert by_cfg is not None
    assert by_cfg.whole == ("setup.py",)
    assert json.loads(by_cfg.tables or "") == {"setup.cfg": {"pkg.routers": {"extra": "pkg.extra:router"}}}
    both = POETRY.replace(
        "[tool.poetry]", '[project]\nname = "pkg"\n\n[project.scripts]\napp = "pkg.cli:main"\n\n[tool.poetry]'
    )
    mixed = source_of(tmp_path / "mixed", {"pyproject.toml": both + '\n[tool.poetry.scripts]\nold = "pkg.cli:old"\n'})
    assert mixed is not None
    assert mixed.declared == {
        "console_scripts": {"app": "pkg.cli:main"},
        "pkg.routers": {"extra": "pkg.extra:router"},
    }
    file_script = MIXED_POETRY.replace('"pkg.cli:main"', '{ reference = "bin/app", type = "file" }')
    unchecked = source_of(tmp_path / "file", {"pyproject.toml": file_script})
    assert unchecked is not None
    assert unchecked.declared is None
    built = source_of(tmp_path / "built", {"pyproject.toml": '[build-system]\nrequires = ["hatchling"]\n'})
    assert built == app_routes.EntryPointSource(None, ("pyproject.toml",))
    legacy = source_of(tmp_path / "legacy", {"setup.cfg": "[metadata]\nname = pkg\n"})
    assert legacy == app_routes.EntryPointSource(None, ("setup.cfg",))


def test_input_files_must_be_sorted_repository_paths() -> None:
    for files in (["b.py", "a.py"], ["/abs.py"], ["../up.py"]):
        bad: dict[str, object] = {
            **library_capture.empty("pkg.server:create_app()"),
            "app_routes": {"inputs": "x", "input_files": files, "redirect_slashes": True, "routes": [], "mounts": []},
        }
        with pytest.raises(library_capture.CaptureFormatError, match="input_files"):
            library_capture.from_json(bad)


def test_a_file_outside_the_root_edited_while_the_app_is_imported_writes_nothing(repo: Path) -> None:
    write(repo, "config/routes.txt", "/api\n")
    edits = (
        "import pathlib\n\n"
        "data = pathlib.Path(__file__).parents[2].joinpath('config/routes.txt')\n"
        "data.read_text()\n"
        "data.write_text('/v2\\n')\n"
    )
    write(repo, "backend/pkg/server.py", edits + SERVER)
    code, _, err = run_capture(repo)
    assert code == 2
    assert "changed while the app was imported" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_a_module_added_while_the_app_is_imported_writes_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = runner.run_oracle

    def editing(python: Path, arguments: Sequence[str], env: Mapping[str, str]) -> dict[str, object]:
        write(repo, "backend/pkg/late.py", "")
        return real(python, arguments, env)

    monkeypatch.setattr(runner, "run_oracle", editing)
    code, _, err = run_capture(repo)
    assert code == 2
    assert "changed while the app was imported" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_what_the_app_writes_to_the_temp_directory_is_removed_after_the_capture(repo: Path) -> None:
    record = repo / "backend" / "temp-record.txt"
    write(
        repo,
        "backend/pkg/server.py",
        "import pathlib, tempfile\n"
        "made = tempfile.mkdtemp(prefix='app-build-')\n"
        "pathlib.Path(made, 'state.db').write_text('x')\n"
        f"pathlib.Path({str(record)!r}).write_text(made)\n" + SERVER,
    )
    code, _, err = run_capture(repo)
    assert code == 0, err
    made = Path(record.read_text(encoding="utf-8"))
    assert made.name.startswith("app-build-")
    assert not made.exists()


@pytest.mark.os_dependent
def test_a_capture_interpreter_without_pyvenv_cfg_is_refused(repo: Path, tmp_path: Path) -> None:
    bare = tmp_path / "bare" / "python"
    bare.parent.mkdir()
    bare.symlink_to(sys.executable)
    code, _, err = run_cli("capture", "--repo-root", str(repo), "--python", str(bare))
    assert code == 2
    assert "has no pyvenv.cfg" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_a_python_of_another_version_than_the_configured_one_is_refused(repo: Path) -> None:
    write(repo, "backend/.venv/pyvenv.cfg", "version_info = 3.99.0\n")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "but [backend.capture] python backend/.venv/bin/python is Python 3.99" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_route_mentions_resolve_against_the_captured_table(repo: Path) -> None:
    capture_and_commit(repo)
    verdicts = route_verdicts(repo)
    assert {text: status for text, (status, _) in verdicts.items()} == {
        "GET /jobs/{job_id}/runs/{run_id}": "ok",
        "GET /api/items": "ok",
        "DELETE /api/items/{item_id}": "ok",
    }


def test_a_route_removed_from_the_app_is_missing_once_captured_again(repo: Path) -> None:
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    capture_and_commit(repo)
    status, _ = route_verdicts(repo)["DELETE /api/items/{item_id}"]
    assert status == "missing"


def test_without_capture_the_route_mentions_are_not_checked(repo: Path) -> None:
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}
    assert all("there is no route capture" in (detail or "") for _, detail in verdicts.values())


def capture_limitation(repo: Path) -> Mapping[str, Any]:
    report = AnalysisRuntime(repo, ConfigFile.locate(repo), []).get_doc_report().report
    [limitation] = [lim for lim in report.route_limitations if lim["kind"] == "routes_capture_stale"]
    return limitation


def test_each_reason_for_no_table_gives_its_own_fix(repo: Path) -> None:
    assert capture_limitation(repo)["fix"] == f"run stack-intel capture and commit {CAPTURE_FILE}"
    assert run_capture(repo)[0] == 0
    untracked = capture_limitation(repo)
    assert untracked["fix"] == f"run git add {CAPTURE_FILE}"
    assert untracked["message"] == f"the route capture {CAPTURE_FILE} is not tracked by git: run git add {CAPTURE_FILE}"
    test_verify.git(repo, "add", "-A")
    write(repo, "backend/pkg/api.py", API + "\n")
    assert capture_limitation(repo)["fix"] == "run stack-intel capture"


def test_the_docs_tool_gives_a_missing_table_its_fix(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    payload = json.loads(mcp_server.doc_refs(route="GET /api/items", output_format="json"))
    [limitation] = [lim for lim in payload["analysis_limitations"] if lim["kind"] == "routes_capture_stale"]
    assert limitation["fix"] == f"run stack-intel capture and commit {CAPTURE_FILE}"


def assert_stale(repo: Path, because: str = "") -> None:
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}, verdicts
    assert all("route capture is stale" in (detail or "") for _, detail in verdicts.values())
    assert all(because in (detail or "") for _, detail in verdicts.values()), verdicts
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    report = runtime.get_doc_report().report
    assert [lim["kind"] for lim in report.route_limitations] == ["routes_capture_stale"]


def test_an_unstaged_edit_to_a_tracked_file_makes_the_table_stale(repo: Path) -> None:
    write(repo, "backend/pkg/api.py", API.replace('"/items/{item_id}"', '"/gone"'))
    capture_and_commit(repo)
    # The index still holds the captured text; the work tree does not.
    write(repo, "backend/pkg/api.py", API)
    assert_stale(repo)


def test_an_edit_to_a_test_beside_a_package_at_the_repository_root_leaves_the_table_fresh(repo: Path) -> None:
    at_the_repository_root(repo)
    write(repo, "tests/test_api.py", "def test_x():\n    pass\n")
    capture_and_commit(repo)
    write(repo, "tests/test_api.py", "def test_x():\n    assert True\n")
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"


def test_an_edit_to_a_module_of_the_package_the_import_does_not_read_leaves_the_table_fresh(repo: Path) -> None:
    write(repo, "backend/pkg/cli.py", "def main():\n    pass\n")
    capture_and_commit(repo)
    assert "backend/pkg/cli.py" not in captured(repo)["input_files"]
    write(repo, "backend/pkg/cli.py", "def main():\n    return 1\n")
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"


def test_an_edit_to_a_module_the_import_reads_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/server.py", SERVER + "\n# edited\n")
    assert_stale(repo)


def test_a_module_an_optional_import_missed_makes_the_table_stale_once_it_exists(repo: Path) -> None:
    optional = "try:\n    from pkg import extra\nexcept ImportError:\n    extra = None\n\n"
    write(repo, "backend/pkg/server.py", optional + SERVER)
    capture_and_commit(repo)
    write(repo, "backend/pkg/extra.py", "")
    assert_stale(repo)


def test_removing_a_module_the_import_does_not_read_makes_the_table_stale(repo: Path) -> None:
    write(repo, "backend/pkg/cli.py", "")
    capture_and_commit(repo)
    (repo / "backend/pkg/cli.py").unlink()
    assert_stale(repo)


def test_the_package_is_a_module_file_or_comes_from_the_app_when_not_configured() -> None:
    from stack_intel.config import BackendConfig

    def backend(package: str) -> BackendConfig:
        return BackendConfig(root="src", package=package, app="app.main:app", lock=None, python_version_file=None)

    visible = frozenset({"src/mod.py", "src/other.py", "src/app/a.py", "src/app/sub/b.py", "src/b.py"})
    assert app_routes.package_modules(backend("mod"), visible) == ["src/mod.py"]
    assert app_routes.package_modules(backend(""), visible) == ["src/app/a.py", "src/app/sub/b.py"]


OPTIONAL_TOP_LEVEL = "try:\n    import extra_routes\nexcept ImportError:\n    extra_routes = None\n\n"


def test_a_module_an_optional_import_missed_at_the_import_root_makes_the_table_stale(repo: Path) -> None:
    write(repo, "backend/pkg/server.py", OPTIONAL_TOP_LEVEL + SERVER)
    capture_and_commit(repo)
    write(repo, "backend/extra_routes.py", SHARED.replace("/alpha", "/beta"))
    test_verify.git(repo, "add", "-A")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith("capture: wrote"), err
    assert "backend/extra_routes.py changed" in err


def test_a_new_top_level_module_that_could_shadow_a_library_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/yaml.py", "")
    assert_stale(repo, because="backend/yaml.py (untracked) changed")


def test_a_submodule_an_optional_import_missed_in_a_sibling_package_makes_the_table_stale(repo: Path) -> None:
    write(repo, "backend/contrib/__init__.py", "try:\n    import contrib.extra\nexcept ImportError:\n    pass\n")
    write(repo, "backend/pkg/server.py", "import contrib\n\n" + SERVER)
    capture_and_commit(repo)
    write(repo, "backend/contrib/extra.py", "")
    assert_stale(repo, because="backend/contrib/extra.py (untracked) changed")


def test_a_new_namespace_package_at_the_import_root_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/plugins/x.txt", "")
    assert_stale(repo, because="backend/plugins/ (untracked) changed")


def test_tests_beside_the_package_under_the_import_root_leave_the_table_fresh(repo: Path) -> None:
    write(repo, "backend/tests/test_api.py", "def test_x():\n    pass\n")
    capture_and_commit(repo)
    write(repo, "backend/tests/test_api.py", "def test_x():\n    assert True\n")
    write(repo, "backend/tests/test_more.py", "")
    write(repo, "backend/notes.md", "")
    assert route_verdicts(repo)["GET /api/items"][0] == "ok"


def test_an_extension_module_beside_a_source_module_makes_the_table_stale(repo: Path) -> None:
    import importlib.machinery

    capture_and_commit(repo)
    write(repo, f"backend/pkg/api{importlib.machinery.EXTENSION_SUFFIXES[0]}", "")
    assert_stale(repo)


def test_if_stale_refuses_a_staged_module_the_work_tree_deleted(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/opt.py", SHARED)
    test_verify.git(repo, "add", "-A")
    (repo / "backend/pkg/opt.py").unlink()
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 2
    assert "backend/pkg/opt.py (removed) differ between the work tree and the index" in err
    assert "starting the app" not in err


def test_a_table_from_an_older_schema_says_only_that(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture_and_commit(repo)
    data = json.loads((repo / CAPTURE_FILE).read_text(encoding="utf-8"))
    del data["app_routes"]["input_parts"]
    (repo / CAPTURE_FILE).write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(app_routes, "SCHEMA", app_routes.SCHEMA + 1)
    assert_stale(
        repo, because=f"(since {CAPTURE_FILE} was written: the table's schema changed (5 -> {app_routes.SCHEMA}))"
    )


def test_a_new_untracked_module_in_the_package_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/sitecustomize.py", "")
    assert_stale(repo)


def test_a_stale_table_names_the_inputs_that_changed(repo: Path) -> None:
    write(repo, "backend/pkg/unused.py", "")
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", API + "# edited\n")
    write(repo, "backend/pkg/new.py", "")
    (repo / "backend/pkg/unused.py").unlink()
    detail = route_verdicts(repo)["GET /api/items"][1] or ""
    assert (
        "written: backend/pkg/api.py, backend/pkg/new.py (untracked), backend/pkg/unused.py (removed) changed)"
        in detail
    )
    write(repo, "backend/pkg/more.py", "")
    assert "backend/pkg/new.py (untracked) and 1 more changed)" in (route_verdicts(repo)["GET /api/items"][1] or "")


def test_an_ignored_python_file_does_not_make_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    (repo / "backend" / ".venv" / "lib").mkdir()
    write(repo, "backend/.venv/lib/site.py", "")
    assert {status for status, _ in route_verdicts(repo).values()} == {"ok"}


def test_an_edit_to_the_capture_env_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace('"1"', '"0"'), encoding="utf-8")
    assert_stale(repo, because="the capture env APP_OFFLINE changed")
    config.write_text(config.read_text(encoding="utf-8").replace('"0" }', '"0", EXTRA = "1" }'), encoding="utf-8")
    assert_stale(repo, because="the capture env EXTRA was added")


def test_another_interpreter_version_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/.venv/pyvenv.cfg", "version_info = 3.99\n")
    assert_stale(repo, because=f"the interpreter changed ({interpreter_version()} -> 3.99)")


def test_a_job_without_the_capture_interpreter_says_why_the_table_is_not_fresh(repo: Path) -> None:
    capture_and_commit(repo)
    (repo / "backend" / ".venv" / "pyvenv.cfg").unlink()
    details = {detail for _, detail in route_verdicts(repo).values()}
    assert details == {
        (
            "the capture interpreter backend/.venv/bin/python does not exist here (no pyvenv.cfg beside it), so the "
            "table cannot be shown fresh: run `uv sync` (in CI, before the docs check)"
        )
    }


LOCK = "backend/uv.lock"
# What every capture of the fixture app counts besides the interpreter's own packages.
FIXTURE_COUNTED = {"fakehost", "fakepth", "fastapi", "pydantic", "starlette"}


def relock(repo: Path, **changed: Mapping[str, Any] | None) -> None:
    write(repo, LOCK, lock_text(**changed))


def counted(repo: Path) -> set[str]:
    return set(captured(repo).get("input_distributions", ()))


def is_fresh(repo: Path) -> bool:
    return {status for status, _ in route_verdicts(repo).values()} == {"ok"}


def with_server(repo: Path, server: str) -> None:
    write(repo, "backend/pkg/server.py", server)
    capture_and_commit(repo)
    test_verify.git(repo, "commit", "-q", "-m", "base")


def test_a_bump_of_distributions_the_import_does_not_read_leaves_the_table_fresh(repo: Path) -> None:
    committed_capture(repo)
    assert counted(repo) >= FIXTURE_COUNTED
    assert not counted(repo) & {"fakestub", "fakecli", "fakemeta", "fakeplugins", "fakens-a", "fakens-b"}
    relock(repo, fakestub=registry_entry("fakestub", "1.1"), fakecli=registry_entry("fakecli", "1.1"))
    assert is_fresh(repo)
    code, out, err = run_capture(repo, "--check")
    assert code == 0, out + err
    assert "note" not in err, out + err
    assert "routes_captured" not in doc_impact_notes(repo)
    test_verify.git(repo, "add", LOCK)
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, out + err
    assert "is up to date" in out, out + err


def test_a_bump_of_a_distribution_the_import_ran_makes_the_table_stale(repo: Path) -> None:
    committed_capture(repo)
    relock(repo, fakehost=registry_entry("fakehost", "2.0.1"))
    assert_stale(repo, because=f"{LOCK}: fakehost 2.0.0 -> 2.0.1")
    notes = doc_impact_notes(repo)
    assert notes["routes_captured"].startswith("route mentions were not checked: the route capture is stale")
    test_verify.git(repo, "add", LOCK)
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 2
    assert "starting the app" in err
    assert f"fakehost 2.0.0 is installed but {LOCK} locks 2.0.1" in err


def test_a_name_added_to_or_removed_from_the_lock_makes_the_table_stale(repo: Path) -> None:
    committed_capture(repo)
    relock(repo, fakeabsent=registry_entry("fakeabsent", "1.0"))
    assert_stale(repo, because=f"{LOCK}: the distributions it locks changed (+fakeabsent)")
    relock(repo, fakestub=None)
    assert_stale(repo, because=f"{LOCK}: the distributions it locks changed (-fakestub)")


def test_entry_points_read_of_every_distribution_count_only_for_the_one_whose_code_runs(repo: Path) -> None:
    server = SERVER.replace(
        "def create_app():\n    return fakehost.AppHost([router]).build_app()",
        "def create_app():\n"
        "    from importlib.metadata import entry_points\n\n"
        '    (point,) = entry_points(group="fake.plugins")\n'
        "    return fakehost.AppHost([router, point.load()]).build_app()",
    )
    with_server(repo, server)
    assert "GET /plugin" in {f"{r['method']} {r['path']}" for r in captured(repo)["routes"]}
    # The import read fakecli's entry_points.txt, which its RECORD lists, and ran none of its code.
    assert "fakeplugins" in counted(repo)
    assert "fakecli" not in counted(repo)


def test_metadata_the_import_reads_counts_its_distribution(repo: Path) -> None:
    with_server(repo, "import importlib.metadata\n\nimportlib.metadata.version('fakemeta')\n" + SERVER)
    assert "fakemeta" in counted(repo)


def test_an_app_reading_every_distributions_metadata_counts_them_all(repo: Path) -> None:
    every = "import importlib.metadata\n\nNAMES = [d.metadata['Name'] for d in importlib.metadata.distributions()]\n"
    with_server(repo, every + SERVER)
    assert {"fakestub", "fakecli", "fakemeta"} <= counted(repo)
    relock(repo, fakestub=registry_entry("fakestub", "1.1"))
    assert_stale(repo, because=f"{LOCK}: fakestub 1.0 -> 1.1")


def test_a_missed_optional_import_counts_nothing_and_its_provider_in_the_lock_stales(repo: Path) -> None:
    committed_capture(repo)
    before = counted(repo)
    optional = "try:\n    import fakeabsent\nexcept ImportError:\n    fakeabsent = None\n\n"
    with_server(repo, optional + SERVER)
    assert counted(repo) == before
    relock(repo, fakeabsent=registry_entry("fakeabsent", "1.0"))
    assert_stale(repo, because="(+fakeabsent)")


def test_a_namespace_counts_the_portions_read_or_every_one_it_lists(repo: Path) -> None:
    with_server(repo, "import fakens.a\n\n" + SERVER)
    assert "fakens-a" in counted(repo)
    assert "fakens-b" not in counted(repo)
    listing = "import pkgutil\n\nimport fakens\n\nFOUND = list(pkgutil.iter_modules(fakens.__path__))\n\n"
    with_server(repo, listing + SERVER)
    assert {"fakens-a", "fakens-b"} <= counted(repo)


def test_the_owner_of_a_pth_file_counts(repo: Path) -> None:
    committed_capture(repo)
    assert "fakepth" in counted(repo)
    relock(repo, fakepth=registry_entry("fakepth", "1.1"))
    assert_stale(repo, because=f"{LOCK}: fakepth 1.0 -> 1.1")


def test_a_module_linked_from_outside_site_packages_counts_by_the_path_it_was_opened_at(repo: Path) -> None:
    with_server(repo, "import fakelinked\n\n" + SERVER)
    assert "fakelinked" in counted(repo)
    relock(repo, fakelinked=registry_entry("fakelinked", "1.1"))
    assert_stale(repo, because=f"{LOCK}: fakelinked 1.0 -> 1.1")


def test_a_capture_that_cannot_count_fastapi_is_refused(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_oracle = runner.run_oracle

    def uncounted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = run_oracle(*args, **kwargs)
        del result["reads"]["distributions"]["fastapi"]
        return result

    monkeypatch.setattr(runner, "run_oracle", uncounted)
    code, _, err = run_capture(repo)
    assert code == 2
    assert "could not tell which installed files the import loaded belong to fastapi" in err
    assert not (repo / CAPTURE_FILE).exists()


OPTIONS = 'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n\n[options]\nexclude-newer = "2026-01-01T00:00:00Z"\n'


def test_what_does_not_change_what_is_installed_leaves_the_table_fresh(repo: Path) -> None:
    host = registry_entry("fakehost", FAKEHOST_VERSION)
    relock(repo, fakehost={**host, "metadata": {"requires-dist": [{"name": "fastapi"}]}})
    committed_capture(repo)
    wheel = host["wheels"][0]
    for place in ({"url": "https://mirror.example/fakehost.whl"}, {"size": 2}, {"upload-time": "2026-02-02T00:00:00Z"}):
        relock(
            repo,
            fakehost={**host, "wheels": [{**wheel, **place}], "metadata": {"requires-dist": [{"name": "fastapi"}]}},
        )
        assert is_fresh(repo), place
    relock(repo, fakehost={**host, "metadata": {"requires-dist": [{"name": "fastapi", "specifier": ">=1"}]}})
    assert is_fresh(repo)
    entries = lock_entries(site_of(PYTHON[-1]))
    entries["fakehost"] = {**host, "metadata": {"requires-dist": [{"name": "fastapi"}]}}
    header = OPTIONS.replace("revision = 3", "revision = 4") + '\n[manifest]\nmembers = ["pkg"]\n'
    write(repo, LOCK, lock_toml(entries.values(), header))
    assert is_fresh(repo)
    relock(repo, fakehost={**host, "sdist": {**host["sdist"], "hash": "sha256:" + "0" * 64}})
    assert_stale(repo, because=f"{LOCK}: fakehost 2.0.0 changed its source, artifacts or dependencies")


def test_a_new_commit_of_a_git_source_at_the_same_version_makes_the_table_stale(repo: Path) -> None:
    git = {"source": {"git": "https://example.com/fakehost.git?rev=main#aaa"}, "sdist": None, "wheels": None}
    relock(
        repo,
        fakehost={k: v for k, v in {**registry_entry("fakehost", FAKEHOST_VERSION), **git}.items() if v is not None},
    )
    committed_capture(repo)
    git["source"] = {"git": "https://example.com/fakehost.git?rev=main#bbb"}
    relock(
        repo,
        fakehost={k: v for k, v in {**registry_entry("fakehost", FAKEHOST_VERSION), **git}.items() if v is not None},
    )
    assert_stale(repo, because=f"{LOCK}: fakehost 2.0.0 changed its source, artifacts or dependencies")


MEMBER_PYPROJECT = '[project]\nname = "pkg"\nversion = "1.0"\ndependencies = ["fakehost"]\n'


def member(
    version: str | None = "1.0", marker: str = "sys_platform != 'win32'", specifier: str = ">=2"
) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": "pkg", "version": version, "source": {"editable": "."}}
    entry["dependencies"] = [{"name": "fakehost", "marker": marker}]
    entry["metadata"] = {"requires-dist": [{"name": "fakehost", "specifier": specifier}]}
    return {key: value for key, value in entry.items() if value is not None}


def test_the_workspaces_own_projects_always_count(repo: Path) -> None:
    write(repo, "backend/pyproject.toml", MEMBER_PYPROJECT)
    tool = {"name": "tool", "version": "0.1", "source": {"virtual": "tools"}, "dependencies": [{"name": "fakestub"}]}
    relock(repo, pkg=member(), tool=tool)
    committed_capture(repo)
    assert "pkg" not in counted(repo)
    relock(repo, pkg=member(specifier=">=2.0.0"), tool=tool)
    assert is_fresh(repo)
    relock(repo, pkg=member(marker="sys_platform == 'linux'"), tool=tool)
    assert_stale(repo, because=f"{LOCK}: pkg 1.0 changed its source, artifacts or dependencies")
    relock(repo, pkg=member(), tool={**tool, "dependencies": [{"name": "fakecli"}]})
    assert_stale(repo, because=f"{LOCK}: tool 0.1 changed its source, artifacts or dependencies")
    relock(repo, pkg=member(version=None), tool=tool)
    capture_and_commit(repo)
    assert captured(repo)["input_parts"]["locked:pkg"].startswith("(dynamic) ")


@pytest.mark.os_dependent
def test_an_own_project_locked_at_a_version_not_synced_still_captures(repo: Path, own_python: Path) -> None:
    write(repo, "backend/pyproject.toml", MEMBER_PYPROJECT)
    site = site_of(own_python)
    # As uv installs an editable project: a .pth file, and metadata pointing at the project.
    install(site, "pkg", "1.0", {"_pkg.pth": f"{repo / 'backend'}\n"})
    url = json.dumps({"url": (repo / "backend").as_uri(), "dir_info": {"editable": True}})
    (site / "pkg-1.0.dist-info" / "direct_url.json").write_text(url, encoding="utf-8")
    relock(repo, pkg=member())
    committed_capture(repo)
    assert "pkg" in counted(repo)
    relock(repo, pkg=member(version="1.1"))
    code, _, err = run_capture(repo)
    assert code == 0, err


def test_a_forked_lock_counts_every_entry_of_a_name(repo: Path) -> None:
    entries = list(lock_entries(site_of(PYTHON[-1])).values())
    old: dict[str, Any] = {
        **registry_entry("fakehost", "1.0.0"),
        "resolution-markers": ["python_full_version < '3.14'"],
    }
    write(repo, LOCK, lock_toml([*entries, old]))
    committed_capture(repo)
    assert captured(repo)["input_parts"]["locked:fakehost"].startswith("1.0.0, 2.0.0 ")
    write(repo, LOCK, lock_toml([*entries, {**old, **registry_entry("fakehost", "1.0.1")}]))
    assert_stale(repo, because=f"{LOCK}: fakehost 1.0.0, 2.0.0 -> 1.0.1, 2.0.0")
    # Each entry's content counts, not only the versions.
    for which in ("1.0.0", "2.0.0"):
        changed = [
            {**entry, "sdist": {**entry["sdist"], "hash": "sha256:" + "0" * 64}}
            if entry["name"] == "fakehost" and entry["version"] == which
            else entry
            for entry in [*entries, old]
        ]
        write(repo, LOCK, lock_toml(changed))
        assert_stale(repo, because=f"{LOCK}: fakehost 1.0.0, 2.0.0 changed its source, artifacts or dependencies")


def test_a_distribution_the_import_read_that_the_lock_does_not_hold_at_its_version_is_refused(repo: Path) -> None:
    relock(repo, fakehost=registry_entry("fakehost", "1.9.0"))
    code, _, err = run_capture(repo)
    assert code == 2
    assert f"fakehost 2.0.0 is installed but {LOCK} locks 1.9.0" in err
    assert not (repo / CAPTURE_FILE).exists()
    relock(repo, fakehost=None)
    code, _, err = run_capture(repo)
    assert code == 2
    assert f"the import read fakehost 2.0.0, which {LOCK} does not lock" in err
    assert "uv sync --locked" in err
    assert "uv lock" in err
    assert not (repo / CAPTURE_FILE).exists()
    # An entry without a version (a dynamic one) holds whatever version is installed.
    host = {"name": "fakehost", "source": {"directory": "../vendor/fakehost"}}
    relock(repo, fakehost=host)
    code, _, err = run_capture(repo)
    assert code == 0, err


@pytest.mark.os_dependent
def test_a_module_in_site_packages_no_distribution_owns_counts_for_none(repo: Path, own_python: Path) -> None:
    (site_of(own_python) / "fakeloose.py").write_text("", encoding="utf-8")
    committed_capture(repo)
    before = counted(repo)
    with_server(repo, "import fakeloose\n\n" + SERVER)
    assert counted(repo) == before


def test_a_table_of_schema_6_says_the_schema_changed_until_captured_again(repo: Path) -> None:
    committed_capture(repo)
    data = json.loads((repo / CAPTURE_FILE).read_text(encoding="utf-8"))
    # A table of schema 6 has the digest of other inputs: the whole lock, by its blob id.
    data["app_routes"]["input_parts"]["schema"] = "6"
    data["app_routes"]["inputs"] = "0" * 64
    (repo / CAPTURE_FILE).write_text(json.dumps(data), encoding="utf-8")
    assert_stale(
        repo,
        because=(
            "(since .stack-intel/library-capture.json was written: the table's schema changed (6 -> "
            f"{app_routes.SCHEMA}))"
        ),
    )
    capture_and_commit(repo)
    assert is_fresh(repo)


def test_if_stale_decides_on_the_staged_lock(repo: Path) -> None:
    committed_capture(repo)
    relock(repo, fakestub=registry_entry("fakestub", "1.1"))
    test_verify.git(repo, "add", LOCK)
    relock(repo, fakestub=registry_entry("fakestub", "1.1"), fakehost=registry_entry("fakehost", "2.0.1"))
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, out + err
    assert "is up to date" in out, out + err
    test_verify.git(repo, "add", LOCK)
    relock(
        repo,
        fakestub=registry_entry("fakestub", "1.1"),
        fakehost=registry_entry("fakehost", "2.0.1"),
        fakecli=registry_entry("fakecli", "2"),
    )
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 2
    assert f"{LOCK} differ between the work tree and the index" in err


OPTIONAL_ROUTER = """\
try:
    import fakeabsent
except ImportError:
    fakeabsent = None
"""


def with_fakeabsent_from_fakestub(repo: Path, own_python: Path, module: str) -> None:
    """The app captured before fakestub 1.1 ships ``fakeabsent``, then fakestub 1.1 synced with its lock."""
    write(
        repo,
        "backend/pkg/server.py",
        OPTIONAL_ROUTER
        + SERVER.replace(
            "[router]", "[router, *([fakeabsent.router] if fakeabsent and hasattr(fakeabsent, 'router') else [])]"
        ),
    )
    committed_capture(repo)
    site = site_of(own_python)
    uninstall(site, "fakestub")
    install(site, "fakestub", "1.1", {"fakestub-stubs/__init__.pyi": "", "fakeabsent/__init__.py": module})
    relock(repo, fakestub=registry_entry("fakestub", "1.1"))


@pytest.mark.os_dependent
def test_check_fails_when_a_bump_of_a_distribution_the_import_did_not_read_changes_the_routes(
    repo: Path, own_python: Path
) -> None:
    with_fakeabsent_from_fakestub(repo, own_python, FAKEPLUGINS.replace("/plugin", "/absent"))
    # The residual the static check misses: fakestub was not counted, and only its new version ships the module.
    assert is_fresh(repo)
    code, out, err = run_capture(repo, "--check")
    assert code == 1, out + err
    assert "route GET /absent: added" in out


@pytest.mark.os_dependent
def test_check_notes_and_passes_when_only_the_distributions_read_differ(
    repo: Path, own_python: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_fakeabsent_from_fakestub(repo, own_python, "")
    code, out, err = run_capture(repo, "--check")
    assert code == 0, out + err
    assert (
        "capture: note: the import here reads distributions the committed table does not count (+fakestub 1.1); "
        "the table is up to date, and a lock change to those alone does not make it stale." in err
    )
    monkeypatch.setattr(runner, "interpreter", lambda *args: own_python)
    code, out, err = run_cli("verify", "--repo-root", str(repo), "library-capture")
    assert code == 0, out + err
    assert "note: the import here reads distributions the committed table does not count (+fakestub 1.1)" in out


def test_check_names_a_counted_lock_entry_that_changed(repo: Path) -> None:
    committed_capture(repo)
    host = registry_entry("fakehost", FAKEHOST_VERSION)
    relock(repo, fakehost={**host, "sdist": {**host["sdist"], "hash": "sha256:" + "0" * 64}})
    code, out, err = run_capture(repo, "--check")
    assert code == 1, out + err
    assert (
        f"app_routes inputs: {LOCK}: fakehost 2.0.0 changed its source, artifacts or dependencies"
        in out.splitlines()[0]
    )


def test_check_names_a_file_the_import_reads_now(repo: Path) -> None:
    reads_if_there = (
        "import pathlib\n\n"
        "EXTRA = pathlib.Path(__file__).parents[2] / 'data' / 'extra.txt'\n"
        "if EXTRA.exists():\n    EXTRA.read_text()\n\n"
    )
    with_server(repo, reads_if_there + SERVER)
    write(repo, "data/extra.txt", "x\n")
    code, out, err = run_capture(repo, "--check")
    assert code == 1, out + err
    assert "app_routes input_files: +data/extra.txt" in out


def test_the_oracle_records_what_importing_fastapi_reads(repo: Path) -> None:
    capture = load_config(repo).require_capture()
    arguments = ["--import-root", str(repo / "backend"), "--repo-root", str(repo), "--package", "pkg"]
    result = runner.run_oracle(
        PYTHON[-1], [*arguments, "--app", "pkg.server:create_app()", "--routes-only"], dict(capture.env)
    )
    # pydantic reads every distribution's entry points while FastAPI is imported.
    assert any(item["opened"].endswith(".dist-info/entry_points.txt") for item in result["reads"]["files"]), result[
        "reads"
    ]["files"]


@pytest.mark.os_dependent
def test_an_installed_repository_project_read_through_entry_points_is_an_input(repo: Path, own_python: Path) -> None:
    write(
        repo,
        "tools/cli/pyproject.toml",
        '[project]\nname = "cli"\nversion = "0.1"\n\n[project.scripts]\ncli = "cli:main"\n',
    )
    site = site_of(own_python)
    install(site, "cli", "0.1", {}, "[console_scripts]\ncli = cli:main\n")
    url = json.dumps({"url": (repo / "tools/cli").as_uri(), "dir_info": {"editable": True}})
    (site / "cli-0.1.dist-info" / "direct_url.json").write_text(url, encoding="utf-8")
    relock(repo)
    committed_capture(repo)
    assert "tools/cli" in captured(repo)["entry_points"]
    write(
        repo,
        "tools/cli/pyproject.toml",
        '[project]\nname = "cli"\nversion = "0.1"\n\n[project.scripts]\ncli = "cli:run"\n',
    )
    assert_stale(repo, because="the entry points of tools/cli changed")
    write(repo, ".gitignore", ".venv/\ntools/\n")
    test_verify.git(repo, "rm", "-q", "--cached", "tools/cli/pyproject.toml")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "tools/cli/ (an installed project whose metadata files git does not list)" in err


def test_a_lock_edited_while_the_app_is_imported_writes_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_oracle = runner.run_oracle

    def editing(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = run_oracle(*args, **kwargs)
        relock(repo, fakestub=registry_entry("fakestub", "1.1"))
        return result

    monkeypatch.setattr(runner, "run_oracle", editing)
    code, _, err = run_capture(repo)
    assert code == 2
    assert "changed while the app was imported" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_the_lock_is_parsed_once_per_blob(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel import fact_store

    committed_capture(repo)
    backend = load_config(repo).require_backend()
    tree = app_routes.WorkTree(repo, visible_files(repo))
    assert app_routes.load(repo, backend, tree).stale is None
    parse = toolchain_pins.lock_packages

    def refused(data: bytes, where: str) -> dict[str, list[dict[str, object]]]:
        raise AssertionError("parsed again")

    monkeypatch.setattr(toolchain_pins, "lock_packages", refused)
    loaded = app_routes.load(repo, backend, tree)
    assert (loaded.stale, loaded.starlette) == (None, (importlib.metadata.version("starlette"),))
    blob = tree.ids([LOCK])[LOCK]
    fact_store.shared(repo).put(app_routes.LOCK_INPUTS.extractor, blob, ["of", "another", "shape"])
    parsed: list[str] = []
    monkeypatch.setattr(toolchain_pins, "lock_packages", lambda data, where: parsed.append(where) or parse(data, where))
    assert app_routes.load(repo, backend, tree).stale is None
    assert parsed == [LOCK]


def compile_tree(python: Path, directory: Path) -> None:
    subprocess.run([str(python), "-m", "compileall", "-q", str(directory)], check=True)


OPTIONAL_FAKEFAIL = "try:\n    import fakefail\nexcept ImportError:\n    fakefail = None\n\n"


@pytest.mark.os_dependent
def test_a_distribution_module_run_from_its_cache_counts_though_its_import_raised(repo: Path, own_python: Path) -> None:
    site = site_of(own_python)
    install(site, "fakefail", "1.0", {"fakefail/__init__.py": "raise ImportError('not on this machine')\n"})
    compile_tree(own_python, site / "fakefail")
    relock(repo)
    with_server(repo, OPTIONAL_FAKEFAIL + SERVER)
    assert "fakefail" in counted(repo)
    relock(repo, fakefail=registry_entry("fakefail", "1.1"))
    assert_stale(repo, because=f"{LOCK}: fakefail 1.0 -> 1.1")


@pytest.mark.os_dependent
@pytest.mark.parametrize("where", ["inside", "outside"])
def test_a_module_run_from_a_pycache_prefix_counts_though_its_import_raised(
    repo: Path, own_python: Path, tmp_path: Path, where: str
) -> None:
    site = site_of(own_python)
    prefix = site / "pycache-prefix" if where == "inside" else tmp_path / "pycache-prefix"
    install(site, "fakefail", "1.0", {"fakefail/__init__.py": "raise ImportError('not on this machine')\n"})
    environment = {**os.environ, "PYTHONPYCACHEPREFIX": str(prefix)}
    subprocess.run([str(own_python), "-m", "compileall", "-q", str(site / "fakefail")], check=True, env=environment)
    config = repo / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8").replace('"1" }', f'"1", PYTHONPYCACHEPREFIX = "{prefix}" }}')
    config.write_text(text, encoding="utf-8")
    relock(repo)
    with_server(repo, OPTIONAL_FAKEFAIL + SERVER)
    assert "fakefail" in counted(repo)
    relock(repo, fakefail=registry_entry("fakefail", "1.1"))
    assert_stale(repo, because=f"{LOCK}: fakefail 1.0 -> 1.1")


@pytest.mark.os_dependent
def test_a_distribution_module_that_replaces_itself_counts(repo: Path, own_python: Path) -> None:
    site = site_of(own_python)
    module = "import sys\nimport types\n\nsys.modules[__name__] = types.SimpleNamespace()\n"
    install(site, "fakeself", "1.0", {"fakeself/__init__.py": module})
    compile_tree(own_python, site / "fakeself")
    relock(repo)
    with_server(repo, "import fakeself\n\n" + SERVER)
    assert "fakeself" in counted(repo)
    relock(repo, fakeself=registry_entry("fakeself", "1.1"))
    assert_stale(repo, because=f"{LOCK}: fakeself 1.0 -> 1.1")


def test_a_repository_module_run_from_its_cache_is_read_though_its_import_raised(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\n__pycache__/\n")
    write(repo, "backend/pkg/extra.py", "raise ImportError('not yet')\n")
    compile_tree(PYTHON[-1], repo / "backend" / "pkg")
    optional = "try:\n    from pkg.extra import router as extra\nexcept ImportError:\n    extra = None\n\n"
    with_server(repo, optional + SERVER.replace("[router]", "[router, *([extra] if extra else [])]"))
    assert "backend/pkg/extra.py" in captured(repo)["input_files"]
    write(repo, "backend/pkg/extra.py", FAKEPLUGINS.replace("/plugin", "/extra"))
    assert_stale(repo, because="backend/pkg/extra.py changed")


@pytest.mark.os_dependent
def test_a_handler_in_a_namespace_portion_belongs_to_the_distribution_that_installs_it(
    repo: Path, own_python: Path
) -> None:
    site = site_of(own_python)
    uninstall(site, "fakens-b")
    install(site, "fakens-b", "1.0", {"fakens/b.py": FAKEPLUGINS.replace("/plugin", "/b")})
    server = SERVER.replace(
        "from pkg.api import router", "from fakens.b import router as b_router\nfrom pkg.api import router"
    )
    with_server(repo, server.replace("[router]", "[router, b_router]"))
    route = next(route for route in captured(repo)["routes"] if route["path"] == "/b")
    assert route.get("library", {}).get("dist") == "fakens-b"


def test_an_artifact_without_a_hash_counts_by_its_url(repo: Path) -> None:
    url = "https://example.com/fakehost-2.0.0-py3-none-any.whl"
    host = {"name": "fakehost", "version": FAKEHOST_VERSION, "source": {"url": url}, "wheels": [{"url": url}]}
    relock(repo, fakehost=host)
    committed_capture(repo)
    relock(repo, fakehost={**host, "wheels": [{"url": url.replace("2.0.0", "2.0.0.patched")}]})
    assert_stale(repo, because=f"{LOCK}: fakehost 2.0.0 changed its source, artifacts or dependencies")


def test_a_lock_rewritten_while_it_is_read_is_kept_under_the_bytes_parsed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed_capture(repo)
    backend = load_config(repo).require_backend()
    # A lock the fact store has not seen, which leaves the table fresh.
    unseen = lock_text(fakestub=registry_entry("fakestub", "1.1"))
    write(repo, LOCK, unseen)
    ids = app_routes.WorkTree.ids

    def rewriting(self: app_routes.WorkTree, rels: Sequence[str]) -> dict[str, str]:
        found = ids(self, rels)
        if LOCK in rels:
            relock(repo, fakehost=registry_entry("fakehost", "2.0.1"))
        return found

    # A lock hashed, then rewritten before it is read, must not store the new parse under the old id.
    tree = app_routes.WorkTree(repo, visible_files(repo))
    with monkeypatch.context() as patched:
        patched.setattr(app_routes.WorkTree, "ids", rewriting)
        assert "changed while it was read" in (app_routes.load(repo, backend, tree).stale or "")
    write(repo, LOCK, unseen)
    assert app_routes.load(repo, backend, tree).stale is None
    relock(repo, fakehost=registry_entry("fakehost", "2.0.1"))
    assert "fakehost 2.0.0 -> 2.0.1" in (app_routes.load(repo, backend, tree).stale or "")


def test_the_index_reads_the_lock_by_the_blob_id_it_listed(repo: Path) -> None:
    committed_capture(repo)
    index = app_routes.Index(repo)
    listed = index.ids([LOCK])[LOCK]
    staged = (repo / LOCK).read_bytes()
    # Staged again after the index was listed: the id the digest used is the old blob's.
    relock(repo, fakehost=registry_entry("fakehost", "2.0.1"))
    test_verify.git(repo, "add", LOCK)
    assert index.blob(LOCK, listed) == staged
    assert app_routes.locked(index, LOCK).versions["fakehost"] == (FAKEHOST_VERSION,)


def test_a_warm_run_reads_no_byte_of_the_lock(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    committed_capture(repo)
    reads: list[str] = []
    for snapshot in (app_routes.WorkTree, app_routes.Index):
        blob = snapshot.blob

        def counted(self: app_routes.Snapshot, rel: str, blob_id: str, blob: Any = blob) -> bytes:
            reads.append(rel)
            return blob(self, rel, blob_id)

        monkeypatch.setattr(snapshot, "blob", counted)
    read = app_routes.WorkTree.read
    monkeypatch.setattr(
        app_routes.WorkTree, "read", lambda self, rels: reads.extend(r for r in rels if r == LOCK) or read(self, rels)
    )
    assert is_fresh(repo)
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, out + err
    assert "is up to date" in out, out + err
    assert reads == []
    relock(repo, fakestub=registry_entry("fakestub", "1.1"))
    assert is_fresh(repo)
    assert reads == [LOCK, LOCK]


def test_a_lock_that_cannot_be_hashed_fails_the_library_capture_check(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed_capture(repo)
    blob_ids = app_routes.blob_ids

    def failing(root: Path, rels: Sequence[str]) -> dict[str, str]:
        if list(rels) == [LOCK]:
            raise app_routes.InputsUnknown("git hash-object could not hash the work tree's inputs")
        return blob_ids(root, rels)

    monkeypatch.setattr(app_routes, "blob_ids", failing)
    monkeypatch.setattr(runner, "interpreter", lambda *args: PYTHON[-1])
    code, out, err = run_cli("verify", "--repo-root", str(repo), "library-capture")
    assert code != 0
    assert "ERROR   library-capture  git hash-object could not hash the work tree's inputs" in out + err
    from stack_intel import capture

    with pytest.raises(capture.CaptureError, match=f"{LOCK} cannot be hashed, so a change to it while the app"):
        capture._lock_id(repo, LOCK)


def test_the_note_groups_the_versions_of_each_distribution() -> None:
    from stack_intel import capture

    locks = app_routes.LockInputs(("a", "b"), (), {"a": ("1.0", "2.0"), "b": ("3",)}, {"a": "x", "b": "y"})
    old: Any = {"input_distributions": ["c"]}
    new: Any = {"input_distributions": ["a", "b"]}
    note = capture._counted_note(old, new, locks)
    assert "does not count (+a 1.0|2.0, +b 3) and does not read some it counts (-c)" in note


def test_a_stale_table_names_three_lock_changes_and_how_many_more(repo: Path) -> None:
    committed_capture(repo)
    installed = lock_entries(site_of(PYTHON[-1]))
    bumps = {
        name: registry_entry(name, installed[name]["version"] + ".1")
        for name in ("fakehost", "fakepth", "pydantic", "starlette")
    }
    relock(repo, **{name.replace("-", "_"): entry for name, entry in bumps.items()})
    assert_stale(repo, because=f"{LOCK}: fakehost 2.0.0 -> 2.0.0.1, {LOCK}: fakepth 1.0 -> 1.0.1, {LOCK}: pydantic ")
    assert_stale(repo, because=" and 1 more")
    assert not any("starlette" in (detail or "") for _, detail in route_verdicts(repo).values())


@pytest.mark.parametrize(
    ("old", "new"),
    [('app = "pkg.server:create_app()"', 'app = "pkg.api:router"'), ('package = "pkg"', 'package = "pkg.sub"')],
)
def test_another_app_or_package_makes_the_table_stale(repo: Path, old: str, new: str) -> None:
    capture_and_commit(repo)
    (repo / "backend" / "pkg" / "sub").mkdir()
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    key, _, value = new.partition(" = ")
    assert_stale(repo, because=f"{key} changed ({old.partition(' = ')[2].strip(chr(34))} -> {value.strip(chr(34))})")


def test_a_new_schema_version_makes_the_table_stale(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture_and_commit(repo)
    monkeypatch.setattr(app_routes, "SCHEMA", app_routes.SCHEMA + 1)
    assert_stale(repo, because=f"the table's schema changed ({app_routes.SCHEMA - 1} -> {app_routes.SCHEMA})")


def test_a_capture_file_git_does_not_track_is_no_table_for_the_docs_check(repo: Path) -> None:
    assert run_capture(repo)[0] == 0
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}
    assert all("not tracked by git" in (detail or "") for _, detail in verdicts.values())


def test_doc_check_is_incomplete_without_a_table_and_says_how_to_make_one(repo: Path) -> None:
    code, _, err = run_cli("doc-check", "--repo-root", str(repo))
    assert code == 2
    first, second = err.splitlines()[:2]
    assert first.startswith("doc-check: 3 route references NOT CHECKED, ")
    assert second == "⚠ INCOMPLETE — 1 captured route table is not in the commit; results may be imprecise."
    assert (
        f"  [routes_capture_absent] there is no route capture ({CAPTURE_FILE} does not exist), so no route mention "
        f"was checked Fix: run stack-intel capture and commit {CAPTURE_FILE}\n"
    ) in err
    assert err.count("there is no route capture") == 1
    assert "routes_capture_stale" not in err
    assert "?:" not in err
    code, out, _ = run_cli("doc-check", "--repo-root", str(repo), "--json")
    payload = json.loads(out)
    assert code == 2
    assert payload["complete"] is False
    assert [(d["kind"], d["fix"]) for d in payload["diagnostics"]] == [
        ("routes_capture_absent", f"run stack-intel capture and commit {CAPTURE_FILE}")
    ]
    assert "routes_capture_stale" not in {lim["kind"] for lim in payload["analysis_limitations"]}


def test_a_missing_table_shortens_only_its_own_reason(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = doc_queries.doc_check

    def with_another_reason(*args: Any, **kwargs: Any) -> doc_queries.DocCheck:
        result = read(*args, **kwargs)
        return dataclasses.replace(result, unread_reasons=("frontend pages", *result.unread_reasons))

    monkeypatch.setattr(doc_queries, "doc_check", with_another_reason)
    _, out, _ = run_cli("doc-check", "--repo-root", str(repo), "--json")
    assert json.loads(out)["routes_not_checked"]["reasons"] == [
        "frontend pages",
        "the route capture is not in the commit",
    ]


def test_doc_check_is_incomplete_while_git_does_not_track_the_table(repo: Path) -> None:
    assert run_capture(repo)[0] == 0
    code, _, err = run_cli("doc-check", "--repo-root", str(repo))
    assert code == 2
    assert (
        f"  [routes_capture_absent] the route capture {CAPTURE_FILE} is not tracked by git, so no route mention was "
        f"checked Fix: run git add {CAPTURE_FILE}\n"
    ) in err
    test_verify.git(repo, "add", CAPTURE_FILE)
    assert run_cli("doc-check", "--repo-root", str(repo))[0] == 0


def test_an_ignored_capture_file_says_git_ignores_it(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\n.stack-intel/library-capture.json\n")
    test_verify.git(repo, "add", ".gitignore")
    code, _, err = run_capture(repo)
    assert code == 0
    fix = f"remove the ignore rule for {CAPTURE_FILE}, or run git add -f {CAPTURE_FILE}"
    assert f"capture: the route capture {CAPTURE_FILE} is ignored by git, so it is not tracked" in err
    assert fix in err
    assert capture_limitation(repo)["fix"] == fix
    code, _, err = run_cli("doc-check", "--repo-root", str(repo))
    assert code == 2
    assert f"Fix: {fix}" in err


def test_a_table_both_untracked_and_stale_is_untracked(repo: Path) -> None:
    assert run_capture(repo)[0] == 0
    write(repo, "backend/pkg/api.py", API + "\n")
    assert capture_limitation(repo)["fix"] == f"run git add {CAPTURE_FILE}"
    code, _, err = run_cli("doc-check", "--repo-root", str(repo))
    assert code == 2
    assert f"Fix: run git add {CAPTURE_FILE}" in err


def test_a_missing_table_leaves_the_checks_of_uncommitted_work_passing(repo: Path) -> None:
    assert run_cli("doc-check", "--repo-root", str(repo), "--files", str(repo / "docs/guide.md"))[0] == 0
    assert run_cli("doc-impact", "--repo-root", str(repo))[0] == 0


def test_the_hooks_stay_silent_about_a_missing_table(repo: Path) -> None:
    from stack_intel import hooks

    test_verify.git(repo, "commit", "-q", "-m", "base")

    def payload(event: str, **fields: Any) -> dict[str, Any]:
        return {"session_id": "s1", "cwd": str(repo), "hook_event_name": event, **fields}

    assert hooks.respond("session-start", payload("SessionStart", source="startup")) is None
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/items/{item_id}` reads one.\n")
    edited = {"file_path": str(repo / "docs/guide.md")}
    assert hooks.respond("post-edit", payload("PostToolUse", tool_name="Edit", tool_input=edited)) is None
    assert hooks.respond("stop", payload("Stop", stop_hook_active=False)) is None


def test_if_stale_says_to_add_a_table_git_does_not_track(repo: Path) -> None:
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0
    assert f"capture: there is no route capture ({CAPTURE_FILE} does not exist); starting the app" in err
    assert f"capture: wrote {CAPTURE_FILE}" in out
    note = (
        f"capture: the route capture {CAPTURE_FILE} is not tracked by git, so the docs check in CI has no route "
        f"table; run git add {CAPTURE_FILE}\n"
    )
    assert note in err
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0
    assert "is up to date" in out
    assert note in err
    test_verify.git(repo, "add", CAPTURE_FILE)
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0
    assert "is up to date" in out
    assert err == ""


def test_capture_without_a_lock_says_how_to_set_one(repo: Path) -> None:
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(CONFIG.replace('lock = "backend/uv.lock"\n', ""), encoding="utf-8")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "Fix: set lock in [backend] to the uv.lock the capture interpreter is synced from" in err


def test_doc_check_exits_0_with_a_stale_table(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/nothing` lists nothing.\n")
    assert run_cli("doc-check", "--repo-root", str(repo))[0] == 1
    write(repo, "backend/pkg/api.py", API + "\n")
    code, out, err = run_cli("doc-check", "--repo-root", str(repo))
    assert code == 0, out + err


def doc_impact_notes(repo: Path) -> dict[str, str]:
    code, out, err = run_cli("doc-impact", "--repo-root", str(repo), "--json")
    assert code == 0, err
    # A change that touches nothing prints nothing.
    return {note["kind"]: note["message"] for note in json.loads(out)["limitations"]} if out else {}


def committed_capture(repo: Path) -> None:
    capture_and_commit(repo)
    test_verify.git(repo, "commit", "-q", "-m", "base")


def test_doc_impact_says_route_mentions_were_not_checked_when_the_change_makes_the_table_stale(repo: Path) -> None:
    committed_capture(repo)
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/items/{item_id}` reads one.\n")
    notes = doc_impact_notes(repo)
    assert notes["routes_captured"].startswith("route mentions were not checked: the route capture is stale")


def test_doc_impact_says_a_route_impact_may_be_missing_when_the_change_edits_what_was_captured(repo: Path) -> None:
    committed_capture(repo)
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    capture_and_commit(repo)
    notes = doc_impact_notes(repo)
    assert "this change edits what it was captured from" in notes["routes_captured"]
    assert "the routes come from a captured table" in notes.get("base_routes_unavailable", ""), notes


def test_doc_impact_has_no_captured_routes_note_for_a_change_outside_the_inputs(repo: Path) -> None:
    committed_capture(repo)
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/items` again.\n")
    assert "routes_captured" not in doc_impact_notes(repo)


def test_verify_names_the_checks_a_captured_app_skips_and_why(repo: Path) -> None:
    committed_capture(repo)
    checks = ("backend-content", "handler-locations", "docs-routes-are-live", "docs-lookups")
    code, out, err = run_cli("verify", "--repo-root", str(repo), *checks)
    assert code == 0, out + err
    assert out.splitlines()[-2] == (
        "verify: skipped backend-content, handler-locations, docs-routes-are-live: they check the static backend "
        "analysis, which a captured app does not build (library-capture checks the captured route table)"
    )


@pytest.fixture
def frontend_repo(repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    from stack_intel import ts_bridge

    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + '\n[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n\n'
        + '[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = 0\ninit_arg = 1\n',
        encoding="utf-8",
    )
    (repo / "frontend").mkdir()
    write(repo, "frontend/tsconfig.json", "{}\n")
    write(
        repo,
        "frontend/api.ts",
        'export function runs() {\n  return fetch("/jobs/a1/runs/r1");\n}\n'
        'export function items() {\n  return fetch("/api/items");\n}\n',
    )
    capture_and_commit(repo)
    return repo


def test_route_match_answers_with_the_captured_handlers(frontend_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), [])
    monkeypatch.setattr(tool_answers, "runtime", runtime)
    payload = json.loads(mcp_server.route_match(path="/jobs/{job_id}/runs/{run_id}", output_format="json"))
    assert [m["backend"]["handler"] for m in payload["matches"]] == ["get_run"]
    payload = json.loads(mcp_server.route_match(path="/api/items", output_format="json"))
    assert [(m["backend"]["handler"], m["backend"]["file"]) for m in payload["matches"]] == [
        ("list_items", "backend/pkg/api.py")
    ]


def test_symbol_refs_on_a_captured_app_keeps_route_lines_and_adds_no_fastapi_lines(
    frontend_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guarded = API.replace("from fastapi import APIRouter", "from fastapi import APIRouter, Depends").replace(
        'router = APIRouter(prefix="/api")\n',
        'router = APIRouter(prefix="/api")\n\n\ndef current_space():\n    return "space"\n',
    )
    write(
        frontend_repo,
        "backend/pkg/api.py",
        guarded.replace("def list_items():", "def list_items(space=Depends(current_space)):"),
    )
    capture_and_commit(frontend_repo)
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), []))
    for name in ("current_space", "list_items"):
        text = mcp_server.symbol_refs(name=name)
        assert "backend/pkg/api.py" in text, text
        assert "FastAPI" not in text, text
        assert "not checked" not in text, text
    lines = mcp_server.symbol_refs(name="items")
    assert "calls GET /api/items → list_items() backend/pkg/api.py:" in lines, lines


def test_a_library_route_is_never_backend_only(frontend_repo: Path) -> None:
    routes = AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), []).get_routes()
    orphans = [*routes["backend_only"], *routes["backend_only_string_referenced"]]
    assert [(r["method"], r["path"]) for r in orphans] == [("DELETE", "/api/items/{item_id}")]
    sites = {site["file"] for r in routes["backend_only_string_referenced"] for site in r["strings"]}
    assert sites == {"frontend/api.ts"}, "the capture file names every route and uses none, a doc sends nothing"
    assert [r["path"] for r in routes["library_routes"]] == ["/jobs", "/jobs/{job_id}/runs/{run_id}"]
    assert routes["summary"]["matched_library_routes"] == 1


def test_a_stale_table_lists_no_route_and_confirms_no_unmatched_call(
    frontend_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(frontend_repo, "backend/pkg/api.py", API + "\n")
    runtime = AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), [])
    routes = runtime.get_routes()
    assert routes["backend_routes"] == []
    assert routes["library_routes"] == []
    assert [lim["kind"] for lim in routes["analysis_limitations"]] == ["routes_capture_stale"]
    monkeypatch.setattr(tool_answers, "runtime", runtime)
    text = mcp_server.route_unmatched(side="frontend")
    assert "routes_capture_stale" in text
    payload = json.loads(mcp_server.route_unmatched(side="frontend", output_format="json"))
    assert payload["frontend_only_count"] == 2
    assert payload["frontend_only_confirmed"] is False


def test_the_dependency_tools_say_dependencies_are_not_analysed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture_and_commit(repo)
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    payload = json.loads(mcp_server.di_deps(path="/api/items", output_format="json"))
    assert payload["error"] == "not_analysed"
    assert "route tools use the captured table" in payload["message"]


def capture_with(route: dict[str, Any]) -> dict[str, Any]:
    table: dict[str, object] = {"inputs": "x", "redirect_slashes": True, "mounts": [], "routes": [route]}
    return {**library_capture.empty("pkg.server:create_app()"), "app_routes": table}


LIBRARY_ROUTE: dict[str, Any] = {
    "method": "GET",
    "path": "/jobs",
    "name": "list_jobs",
    "handler": "fakehost:list_jobs",
    "file": None,
    "line": None,
    "library": {"dist": "fakehost", "file": "fakehost/__init__.py", "line": 4},
}


def test_a_library_route_needs_its_distribution_version() -> None:
    with pytest.raises(library_capture.CaptureFormatError, match="no version for 'fakehost'"):
        library_capture.from_json(capture_with(LIBRARY_ROUTE))
    with pytest.raises(library_capture.CaptureFormatError, match="both 'file' and 'line'"):
        library_capture.from_json(capture_with({**LIBRARY_ROUTE, "line": 3}))


def test_source_capture_needs_the_capture_table(tmp_path: Path) -> None:
    from stack_intel.config import ConfigError, load_config

    path = tmp_path / ".stack-intel" / "config.toml"
    path.parent.mkdir()
    path.write_text('[backend]\nroot = "."\npackage = "pkg"\napp = "pkg:app"\nsource = "capture"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=r'source = "capture" in \[backend\] needs \[backend.capture\]'):
        load_config(tmp_path)


def test_doc_impact_says_a_stale_table_was_not_checked_after_a_change_to_doc_lines_that_name_no_route(
    repo: Path,
) -> None:
    """The command prints the limitations, so it resolves the whole doc: only its other lines name a route."""
    committed_capture(repo)
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    test_verify.git(repo, "commit", "-q", "-a", "-m", "routes changed, not captured again")
    write(repo, "docs/guide.md", GUIDE + "\nA line that names nothing the app serves.\n")
    notes = doc_impact_notes(repo)
    assert notes["routes_captured"].startswith("route mentions were not checked: the route capture is stale")


FRONTEND = """
[frontend]
root = "web"
tsconfig = "web/tsconfig.json"
"""
FRONTEND_FILES = {
    "web/package.json": '{"name": "web", "dependencies": {"react": "19"}, "devDependencies": {"vite": "7"}}\n',
    "web/tsconfig.json": '{"compilerOptions": {"strict": true, "jsx": "react-jsx"}, "include": ["src"]}\n',
    "web/src/api.ts": 'export const items = () => fetch("/api/items");\n',
}
FETCH_CLIENT = ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True)
CLIENTS_PASTE = (
    "            init found fetch, whose calls match the backend's routes. To use it, add:\n"
    '              [[frontend.clients]]\n              kind = "global"\n              name = "fetch"\n'
    "              same_origin_only = true\n"
)


@pytest.fixture
def ts_cache(typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch) -> None:
    """The TypeScript install, pinned before ``repo``'s hermetic git moves the cache with ``HOME``."""
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(ts_bridge.cache_dir()))


@pytest.fixture
def init_repo(ts_cache: None, repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``repo`` with a frontend whose one ``fetch`` call reaches a route of the captured app."""
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    write(repo, ".stack-intel/config.toml", CONFIG + FRONTEND)
    for rel, text in FRONTEND_FILES.items():
        write(repo, rel, text)
    return repo


def init_clients(repo: Path) -> repo_shape.Row[Any]:
    files = list_repo_files(repo)
    with one_listing():
        existing = load_config(repo)
        return next(iter(shape_frontend.detect_clients(Survey(repo, files, (), existing))))


def test_init_proves_the_clients_against_a_current_table(init_repo: Path) -> None:
    capture_and_commit(init_repo)
    row = init_clients(init_repo)
    assert row.finding == Proven((FETCH_CLIENT,))
    assert row.detail == ("fetch: 1 call, 1 match a route",)


def test_init_proves_the_clients_of_a_backend_it_detected(init_repo: Path) -> None:
    capture_and_commit(init_repo)
    backend = load_config(init_repo).backend
    assert backend is not None
    files = list_repo_files(init_repo)
    detected = (repo_shape.Row("backend", Proven(backend), lambda config, _view: config),)
    with one_listing():
        found = tuple(shape_frontend.detect_frontend(Survey(init_repo, files, detected, None)))
        row = next(iter(shape_frontend.detect_clients(Survey(init_repo, files, (*detected, *found), None))))
    assert row.finding == Proven((FETCH_CLIENT,))


def test_init_prints_the_clients_of_a_kept_capture_backend_to_paste(
    init_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capture_and_commit(init_repo)
    before = (init_repo / ".stack-intel" / "config.toml").read_text(encoding="utf-8")
    assert repo_init.main(["--repo-root", str(init_repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    assert (init_repo / ".stack-intel" / "config.toml").read_text(encoding="utf-8") == before
    assert CLIENTS_PASTE in capsys.readouterr().out


def test_init_leaves_the_clients_out_when_the_table_is_stale(init_repo: Path) -> None:
    capture_and_commit(init_repo)
    write(init_repo, "backend/pkg/api.py", API + "\n\n@router.get('/more')\ndef more():\n    return []\n")
    test_verify.git(init_repo, "add", "-A")
    finding = init_clients(init_repo).finding
    assert isinstance(finding, LeftOut)
    assert finding.reason.startswith(
        "the captured route table cannot prove the clients: the route capture is stale (since "
        f"{CAPTURE_FILE} was written: "
    )
    assert finding.reason.endswith(": run stack-intel capture"), finding.reason


def test_a_stale_table_row_says_what_became_of_each_found_client(init_repo: Path) -> None:
    capture_and_commit(init_repo)
    write(init_repo, "backend/pkg/api.py", API + "\n\n@router.get('/more')\ndef more():\n    return []\n")
    test_verify.git(init_repo, "add", "-A")
    lines = init_clients(init_repo).lines
    assert lines
    assert all(line.endswith(", not proposed: its calls were not matched to routes") for line in lines), lines


def test_init_leaves_the_clients_out_when_git_does_not_track_the_table(init_repo: Path) -> None:
    capture_and_commit(init_repo)
    test_verify.git(init_repo, "rm", "-q", "--cached", CAPTURE_FILE)
    finding = init_clients(init_repo).finding
    assert finding == LeftOut(
        "the captured route table cannot prove the clients: "
        f"the route capture {CAPTURE_FILE} is not tracked by git: run git add {CAPTURE_FILE}"
    )


def test_init_leaves_the_clients_out_when_git_ignores_the_table(init_repo: Path) -> None:
    capture_and_commit(init_repo)
    test_verify.git(init_repo, "rm", "-q", "--cached", CAPTURE_FILE)
    write(init_repo, ".gitignore", ".venv/\n.stack-intel/library-capture.json\n")
    test_verify.git(init_repo, "add", "-A")
    finding = init_clients(init_repo).finding
    assert finding == LeftOut(
        "the captured route table cannot prove the clients: "
        f"the route capture {CAPTURE_FILE} is ignored by git, so it is not tracked: "
        f"remove the ignore rule for {CAPTURE_FILE}, or run git add -f {CAPTURE_FILE}"
    )


def test_route_check_reads_the_committed_table_of_the_base(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    # The `repo` fixture moved HOME, and the cache with it.
    assert typescript_toolchain.typescript_dir is not None
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(typescript_toolchain.typescript_dir.parents[3]))
    frontend = '\n[frontend]\nroot = "frontend"\n\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\n'
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(CONFIG + frontend, encoding="utf-8")
    api = repo / "frontend" / "src" / "api.ts"
    api.parent.mkdir(parents=True)
    api.write_text('export const items = () => fetch("/api/items");\n', encoding="utf-8")

    def commit(message: str) -> None:
        test_verify.git(repo, "add", "-A")
        capture_and_commit(repo)
        test_verify.git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)

    commit("base")
    served = repo / "backend" / "pkg" / "api.py"
    served.write_text(API.replace('@router.get("/items")', '@router.get("/things")'), encoding="utf-8")
    commit("moved")
    code, out, err = run_cli("route-check", "--repo-root", str(repo), "--base", "HEAD~1")
    assert code == 1, out + err
    assert "lost GET /api/items  frontend/src/api.ts:1" in out
