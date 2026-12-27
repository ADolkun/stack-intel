"""Per-module router facts kept by content (``router_facts``): a model built from
them, in memory or from the store, is the model a fresh build makes.

Each comparison builds tree A with the store on, then tree B in one of three ways,
and compares B with a fresh build of B; and the reverse, from an empty store:

- ``cross``: a new builder that finds only the store, as another process does;
- ``shared``: the same builder at another root (``build_at``), as the base build does;
- ``in_place``: the same builder after the files changed, as a long-running process does.

The signature covers routes, unmounted routes, routers, edges, diagnostics,
limitations, files scanned, the include model and the whole DI result.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import inspect
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import test_py_values
import test_router_graph
from fact_cache_repo import EXTRA, Checkout, git, make_checkout, run_check
from fixture_repo import hermetic_git

from stack_intel import (
    analysis_runtime,
    capture,
    code_paths,
    di_map,
    doc_impact,
    fact_store,
    module_changes,
    router_bases,
    router_facts,
    router_graph,
)
from stack_intel.backend_model import BackendModel
from stack_intel.oracles.fastapi_cases import CASES
from stack_intel.oracles.fastapi_dependency_cases import DEPENDENCY_CASES
from stack_intel.problems import Problem
from stack_intel.router_graph import BackendBuilder, build_backend_model

CORPUS = {**CASES, **DEPENDENCY_CASES}
LAZY_KEYWORD = sys.version_info >= (3, 15)


def plain(v: object) -> object:
    if isinstance(v, ast.AST):
        return (
            type(v).__name__,
            *(getattr(v, a, None) for a in ("lineno", "col_offset", "end_lineno", "end_col_offset")),
        )
    if isinstance(v, Problem):
        return tuple(sorted(v.as_dict().items()))
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return (type(v).__name__, *(plain(getattr(v, f.name)) for f in dataclasses.fields(v)))
    if isinstance(v, (tuple, list)):
        return tuple(plain(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted(((repr(plain(k)), plain(x)) for k, x in v.items()), key=lambda kv: kv[0]))
    if isinstance(v, (set, frozenset)):
        return tuple(sorted(repr(plain(x)) for x in v))
    return v


def signature(model: Any) -> tuple[object, ...]:
    return (
        model.app_id,
        model.redirect_slashes,
        plain(model.routes),
        plain(model.unmounted_routes),
        plain(model.routers),
        plain(model.edges),
        plain(model.diagnostics),
        plain(model.limitations),
        model.files_scanned,
        plain(model.include_model),
        json.dumps(di_map.build_di(model), sort_keys=True, default=str),
    )


def digest_of(sig: tuple[object, ...]) -> str:
    return hashlib.sha256(repr(sig).encode()).hexdigest()


@dataclasses.dataclass(frozen=True)
class App:
    package: str
    app: str
    root: str = ""
    lock: str | None = None
    library: str | None = None
    python_version_file: str | None = None

    def builder(self, repo: Path, store: fact_store.FactStore | None) -> BackendBuilder:
        return BackendBuilder(
            repo / self.root,
            self.package,
            self.app,
            repo,
            lock=self.lock,
            library=self.library,
            python_version_file=self.python_version_file,
            store=store,
        )

    def fresh(self, repo: Path) -> tuple[Any, ...]:
        return signature(self.builder(repo, None).build())


def write_tree(root: Path, files: dict[str, str]) -> Path:
    if root.exists():
        shutil.rmtree(root)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def empty_store() -> None:
    fact_store.close_shared()
    path = fact_store.default_path()
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def store_rows(where: str = "1") -> list[tuple[str, str]]:
    fact_store.close_shared()
    db = sqlite3.connect(fact_store.default_path())
    try:
        return db.execute(f"SELECT extractor, content FROM facts WHERE {where} ORDER BY extractor").fetchall()  # noqa: S608 -- the tests write `where`
    finally:
        db.close()


MODES = ("cross", "shared", "in_place")


def from_a_to_b(
    tmp: Path, app: App, a: dict[str, str], b: dict[str, str], mode: str
) -> tuple[tuple[object, ...], router_facts.Stats]:
    """B's signature after A was built with an empty store, and what B's build took from A's."""
    empty_store()
    first = write_tree(tmp / "a", a)
    builder = app.builder(first, fact_store.shared(first))
    builder.build()
    if mode == "cross":
        fact_store.close_shared()
        second = write_tree(tmp / "b", b)
        builder = app.builder(second, fact_store.shared(second))
        model = builder.build()
    elif mode == "shared":
        second = write_tree(tmp / "b", b)
        model = builder.build_at(second / app.root, second)
    else:
        second = write_tree(first, b)
        model = builder.build()
    assert builder._modules is not None
    stats = builder._modules.stats
    got = signature(model)
    fact_store.close_shared()
    return got, stats


def both_directions(
    tmp: Path, app: App, a: dict[str, str], b: dict[str, str], modes: tuple[str, ...] = MODES
) -> dict[str, int]:
    """Asserts each of ``modes`` in both directions; returns what each A-to-B build took from A."""
    fresh_a = app.fresh(write_tree(tmp / "fresh", a))
    fresh_b = app.fresh(write_tree(tmp / "fresh", b))
    taken: dict[str, int] = {}
    for mode in modes:
        got, stats = from_a_to_b(tmp, app, a, b, mode)
        assert got == fresh_b, ("a->b", mode)
        taken[mode] = stats.shared if mode != "cross" else stats.summaries_loaded
        got, _ = from_a_to_b(tmp, app, b, a, mode)
        assert got == fresh_a, ("b->a", mode)
    return taken


def warm_equals_fresh(tmp: Path, app: App, files: dict[str, str]) -> router_facts.Stats:
    """Cold, then warm in a new builder: both equal a fresh build. Returns the warm build's stats."""
    empty_store()
    root = write_tree(tmp / "tree", files)
    expected = app.fresh(root)
    assert signature(app.builder(root, fact_store.shared(root)).build()) == expected, "cold"
    fact_store.close_shared()
    warm = app.builder(root, fact_store.shared(root))
    assert signature(warm.build()) == expected, "warm"
    fact_store.close_shared()
    assert warm._modules is not None
    return warm._modules.stats


def _module_edits(files: dict[str, str]) -> Iterator[tuple[str, dict[str, str]]]:
    for rel in sorted(files):
        if rel.endswith(".py") and not rel.endswith("__init__.py"):
            yield f"comment {rel}", {**files, rel: files[rel] + "\n# edited\n"}
            yield f"delete {rel}", {k: v for k, v in files.items() if k != rel}


def _case_app(app: str) -> App:
    return App(app.split(".", 1)[0], app)


@pytest.mark.parametrize(("index", "case_id"), list(enumerate(sorted(CORPUS))))
def test_a_corpus_case_from_stored_facts_equals_a_fresh_build(tmp_path: Path, index: int, case_id: str) -> None:
    """Every case warm, and one edit of it in one mode, both rotating with the
    case's index; the hand-written scenarios below run every mode.
    """
    case = CORPUS[case_id]
    app = _case_app(case.app)
    stats = warm_equals_fresh(tmp_path, app, case.files)
    assert stats.summaries_loaded > 0
    edits = list(_module_edits(case.files))
    if edits:
        label, changed = edits[index % len(edits)]
        mode = MODES[index % len(MODES)]
        taken = both_directions(tmp_path, app, case.files, changed, (mode,))
        assert all(taken.values()), (label, mode, taken)


@pytest.mark.slow
@pytest.mark.parametrize("case_id", sorted(CORPUS))
def test_every_edit_of_a_corpus_case_from_stored_facts_equals_a_fresh_build(tmp_path: Path, case_id: str) -> None:
    """The whole matrix: every module edit and deletion, in every mode, in both directions."""
    case = CORPUS[case_id]
    app = _case_app(case.app)
    for label, changed in _module_edits(case.files):
        taken = both_directions(tmp_path, app, case.files, changed)
        assert all(taken.values()), (label, taken)


PREFIXES = 'PREFIX = "/extra"\n'
EXTRA_ROUTER = """\
from fastapi import APIRouter

from .prefixes import PREFIX
from .shared import router as shared_router

router = APIRouter(prefix=PREFIX)
router.include_router(shared_router)


@router.get("/ping")
def ping() -> str:
    return "pong"
"""
ITEMS = """\
from fastapi import APIRouter, Depends

from service_backend.deps import get_db

router = APIRouter(prefix="/items")


class ItemStore:
    def load(self) -> list[int]:
        return []


@router.get("")
def list_items(db=Depends(get_db)) -> list[int]:
    return ItemStore().load()


@router.delete("/{item_id}")
def delete_item(item_id: int) -> None:
    return None
"""
MAIN = """\
from fastapi import FastAPI

from service_backend.api.items import router as items_router
from service_backend.api.extra import router as extra_router

app = FastAPI()
app.include_router(items_router)
app.include_router(extra_router)
"""
SHARED = (
    'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/shared")\ndef shared() -> str:\n'
    '    return "s"\n'
)
MORE = EXTRA_ROUTER.replace("prefix=PREFIX", 'prefix="/more"')
LATER = (
    'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/later")\ndef later() -> str:\n'
    '    return "l"\n'
)
# The include runs before `later` adds its route: copied, FastAPI before 0.137 never serves it.
LATE_MAIN = MAIN + "from service_backend.api.later import router as later_router\napp.include_router(later_router)\n"
LATE_EXTRA = EXTRA_ROUTER.replace(
    "router.include_router(shared_router)\n",
    "router.include_router(shared_router)\nfrom service_backend.api import later  # noqa: E402\n",
)
LOCK = '[[package]]\nname = "fastapi"\nversion = "{}"\n'
CAPTURE_FILE = ".stack-intel/library-capture.json"
CAPTURE = json.dumps(
    {
        "format": 1,
        "app": "service_backend.main:app",
        "distributions": {"extlib": "1.2.3", "fastapi": "0.135.2"},
        "includes": [
            {
                "file": "backend/service_backend/main.py",
                "router": "extlib.make()",
                "occurrence": 1,
                "routes": [
                    {
                        "method": "GET",
                        "path": "/me",
                        "kind": "http",
                        "handler_id": "extlib:make.<locals>.me",
                        "location": {"dist": "extlib", "file": "extlib/__init__.py", "line": 4},
                        "route_deps": [],
                        "param_deps": [],
                    }
                ],
            }
        ],
        "dependencies": [],
        "callables": {},
    }
)
BASE = {
    "backend/service_backend/__init__.py": "",
    "backend/service_backend/deps.py": "def get_db():\n    yield 'db'\n",
    "backend/service_backend/main.py": MAIN,
    "backend/service_backend/api/__init__.py": "",
    "backend/service_backend/api/prefixes.py": PREFIXES,
    "backend/service_backend/api/shared.py": SHARED,
    "backend/service_backend/api/items.py": ITEMS,
    "backend/service_backend/api/extra.py": EXTRA_ROUTER,
    "backend/uv.lock": LOCK.format("0.135.2"),
    "tools/report.py": "class Report:\n    loaded_at = 0\n",
}
API = "backend/service_backend/api/"
BACKEND = App(
    "service_backend",
    "service_backend.main:app",
    "backend",
    lock="backend/uv.lock",
    library=CAPTURE_FILE,
    python_version_file=".python-version",
)


def _without(files: dict[str, str], *rels: str) -> dict[str, str]:
    return {k: v for k, v in files.items() if k not in rels}


def _moved(files: dict[str, str], old: str, new: str) -> dict[str, str]:
    out = _without(files, old)
    out[new] = files[old]
    return out


SCENARIOS: dict[str, Callable[[dict[str, str]], dict[str, str]]] = {
    "edit-router": lambda f: {**f, API + "extra.py": EXTRA_ROUTER.replace('"/ping"', '"/pong"')},
    "delete-router": lambda f: _without(f, API + "extra.py"),
    "add-router": lambda f: {
        **f,
        API + "more.py": MORE,
        "backend/service_backend/main.py": MAIN
        + "from service_backend.api.more import router as more_router\napp.include_router(more_router)\n",
    },
    # Each star import rebinds what is bound before it: `app` is stored as a star verdict inside another.
    "star-imports": lambda f: {
        **f,
        API + "more.py": MORE,
        "backend/service_backend/main.py": MAIN.replace(
            "app = FastAPI()\n",
            "app = FastAPI()\nfrom service_backend.api.more import *\nfrom service_backend.api.prefixes import *\n",
        ),
    },
    "move-router": lambda f: _moved(f, API + "items.py", API + "things.py"),
    "move-router-and-import": lambda f: {
        **_moved(f, API + "items.py", API + "things.py"),
        "backend/service_backend/main.py": MAIN.replace("api.items", "api.things"),
    },
    "rename-route": lambda f: {**f, API + "items.py": ITEMS.replace('"/{item_id}"', '"/{item_id}/now"')},
    "rename-symbol": lambda f: {**f, API + "items.py": ITEMS.replace("list_items", "all_items")},
    "edit-outside-backend": lambda f: {**f, "tools/report.py": "class Report:\n    read_at = 0\n"},
    "edit-doc": lambda f: {**f, "docs/b.md": "# Reference\n"},
    "module-to-package": lambda f: {
        **_moved(f, API + "extra.py", API + "extra/__init__.py"),
        API + "extra/prefixes.py": 'PREFIX = "/inner"\n',
        API + "extra/shared.py": SHARED.replace("/shared", "/inner-shared"),
    },
    "delete-imported-module": lambda f: _without(f, API + "prefixes.py"),
    "rename-router": lambda f: {
        **f,
        API + "items.py": ITEMS.replace("router", "items_api"),
        "backend/service_backend/main.py": MAIN.replace("items import router as", "items import items_api as"),
    },
    "edit-prefix": lambda f: {**f, API + "prefixes.py": 'PREFIX = "/extra2"\n'},
    "edit-dependency": lambda f: {
        **f,
        "backend/service_backend/deps.py": "from fastapi import Depends\n\n\ndef get_settings():\n    return 1\n\n\n"
        "def get_db(settings=Depends(get_settings)):\n    yield 'db'\n",
    },
    "parse-error": lambda f: {**f, API + "shared.py": "def broken(:\n"},
    # The lock decides whether `include_router` copies the routes a module adds after it runs.
    "lock": lambda f: {
        **f,
        API + "later.py": LATER,
        API + "extra.py": LATE_EXTRA,
        "backend/uv.lock": LOCK.format("0.143.0"),
    },
    "lock-only": lambda f: {**f, "backend/uv.lock": LOCK.format("0.143.0")},
    "capture-fills-routes": lambda f: {
        **f,
        "backend/service_backend/main.py": MAIN + "import extlib\napp.include_router(extlib.make(), prefix='/lib')\n",
        CAPTURE_FILE: CAPTURE,
        "backend/uv.lock": LOCK.format("0.135.2") + '\n[[package]]\nname = "extlib"\nversion = "1.2.3"\n',
    },
    "capture-malformed": lambda f: {**f, CAPTURE_FILE: "{not json\n"},
    "capture-for-another-app": lambda f: {
        **f,
        CAPTURE_FILE: json.dumps({"version": 1, "app": "other.main:app", "includes": [], "dependencies": []}),
    },
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_a_backend_change_from_stored_facts_equals_a_fresh_build(tmp_path: Path, name: str) -> None:
    taken = both_directions(tmp_path, BACKEND, BASE, SCENARIOS[name](BASE))
    assert all(taken.values()), taken


def test_the_scenarios_change_the_model(tmp_path: Path) -> None:
    base = BACKEND.fresh(write_tree(tmp_path / "t", BASE))
    unchanged = {"edit-outside-backend", "edit-doc"}
    for name, change in SCENARIOS.items():
        assert (BACKEND.fresh(write_tree(tmp_path / "t", change(BASE))) == base) == (name in unchanged), name


def test_a_changed_app_spec_from_stored_facts_equals_a_fresh_build(tmp_path: Path) -> None:
    warm_equals_fresh(tmp_path, BACKEND, BASE)
    other = dataclasses.replace(BACKEND, app="service_backend.main:nope")
    root = tmp_path / "tree"
    expected = other.fresh(root)
    assert signature(other.builder(root, fact_store.shared(root)).build()) == expected


def test_an_import_root_moved_shares_the_modules_and_gives_each_its_new_path(tmp_path: Path) -> None:
    """The same modules, names and bytes under another import root: only their
    paths change, and a builder that has them in memory reports the new ones.
    """
    moved = {rel.replace("backend/", "server/", 1): text for rel, text in BASE.items()}
    moved["backend/uv.lock"] = BASE["backend/uv.lock"]
    server = dataclasses.replace(BACKEND, root="server")
    expected = server.fresh(write_tree(tmp_path / "fresh", moved))
    empty_store()
    builder = BACKEND.builder(write_tree(tmp_path / "a", BASE), fact_store.shared(tmp_path / "a"))
    builder.build()
    second = write_tree(tmp_path / "b", moved)
    got = builder.build_at(second / "server", second)
    assert signature(got) == expected
    assert {route.file for route in got.routes} == {
        "server/service_backend/api/items.py",
        "server/service_backend/api/shared.py",
        "server/service_backend/api/extra.py",
    }
    assert builder._modules is not None
    assert builder._modules.stats.shared == len(got.sources.modules)


LAZY_MAIN = (
    "__lazy_modules__ = ['service_backend.api.later']\n"
    "from fastapi import FastAPI\n"
    "from service_backend.api.extra import router\n"
    "import service_backend.api.later\n"
    "app = FastAPI()\n"
    "app.include_router(router)\n"
)
LAZY_LATER = "from .extra import router\n\n\n@router.get('/later')\ndef later() -> str:\n    return 'l'\n"
LAZY_BASE = {
    **BASE,
    "backend/service_backend/main.py": LAZY_MAIN,
    API + "later.py": LAZY_LATER,
    "backend/uv.lock": LOCK.format("0.143.0"),
    ".python-version": "3.15\n",
}
LAZY_SCENARIOS: dict[str, Callable[[dict[str, str]], dict[str, str]]] = {
    # Below 3.15 `__lazy_modules__` makes nothing lazy: the stored summary keeps both readings.
    "python-version": lambda f: {**f, ".python-version": "3.14\n"},
    "not-listed": lambda f: {**f, "backend/service_backend/main.py": LAZY_MAIN.replace("api.later'", "api.other'")},
    "read-at-import": lambda f: {
        **f,
        "backend/service_backend/main.py": LAZY_MAIN + "service_backend.api.later.later()\n",
    },
    "edit-lazy-module": lambda f: {**f, API + "later.py": LAZY_LATER.replace("/later", "/later2")},
}


@pytest.mark.parametrize("name", sorted(LAZY_SCENARIOS))
def test_a_lazy_import_change_from_stored_facts_equals_a_fresh_build(tmp_path: Path, name: str) -> None:
    changed = LAZY_SCENARIOS[name](LAZY_BASE)
    assert BACKEND.fresh(write_tree(tmp_path / "t", changed)) != BACKEND.fresh(write_tree(tmp_path / "t", LAZY_BASE))
    taken = both_directions(tmp_path, BACKEND, LAZY_BASE, changed)
    assert all(taken.values()), taken


def _keyword_lazy(files: dict[str, str]) -> dict[str, str]:
    """``LAZY_BASE`` with the ``lazy`` keyword instead of ``__lazy_modules__``."""
    main = LAZY_MAIN.replace("__lazy_modules__ = ['service_backend.api.later']\n", "").replace(
        "import service_backend.api.later", "lazy import service_backend.api.later"
    )
    return {**files, "backend/service_backend/main.py": main}


@pytest.mark.skipif(not LAZY_KEYWORD, reason="the lazy keyword needs Python 3.15 (PEP 810)")
@pytest.mark.parametrize("name", sorted({**LAZY_SCENARIOS, **SCENARIOS}))
def test_lazy_keyword_source_changes_from_stored_facts_equal_a_fresh_build(tmp_path: Path, name: str) -> None:
    base = _keyword_lazy(LAZY_BASE)
    change = {**LAZY_SCENARIOS, **SCENARIOS}[name]
    taken = both_directions(tmp_path, BACKEND, base, change(base))
    assert all(taken.values()), taken


def _lazy_source(text: str, lines: set[int]) -> str:
    rows = text.splitlines(keepends=True)
    starts = sorted(
        (
            (node.lineno, node.col_offset)
            for node in ast.walk(ast.parse(text))
            if isinstance(node, (ast.Import, ast.ImportFrom)) and node.lineno in lines
        ),
        reverse=True,
    )
    for line, column in starts:
        row = rows[line - 1]
        rows[line - 1] = row[:column] + "lazy " + row[column:]
    return "".join(rows)


def _build_lazy_through_the_store(
    tmp_path: Path, files: dict[str, str], lazy: dict[str, set[int]], **kwargs: Any
) -> BackendModel:
    """``test_router_graph.build_lazy`` with the ``lazy`` keyword written into the source, built
    cold and warm through the store; both equal a fresh build, and the warm one is returned.
    """
    files = {"pkg/__init__.py": "", **files}
    for name, lines in lazy.items():
        path = name.replace(".", "/")
        rel = f"{path}.py" if f"{path}.py" in files else f"{path}/__init__.py"
        files[rel] = _lazy_source(files[rel], lines)
    test_router_graph.write(tmp_path, files)
    kwargs.setdefault("include_model", test_router_graph.COPY)
    expected = signature(build_backend_model(tmp_path, "pkg", test_router_graph.MAIN, tmp_path, **kwargs))
    cold = build_backend_model(
        tmp_path, "pkg", test_router_graph.MAIN, tmp_path, store=fact_store.shared(tmp_path), **kwargs
    )
    assert signature(cold) == expected, "cold"
    fact_store.close_shared()
    builder = BackendBuilder(
        tmp_path, "pkg", test_router_graph.MAIN, tmp_path, store=fact_store.shared(tmp_path), **kwargs
    )
    warm = builder.build()
    assert signature(warm) == expected, "warm"
    assert builder._modules is not None
    assert builder._modules.stats.summaries_loaded == len(warm.sources.modules)
    fact_store.close_shared()
    return warm


def _build_lazy_tests() -> Iterator[Any]:
    for name, test in vars(test_router_graph).items():
        if not name.startswith("test_") or "build_lazy(" not in inspect.getsource(test):
            continue
        marks = [mark for mark in getattr(test, "pytestmark", []) if mark.name == "parametrize"]
        if not marks:
            yield pytest.param(name, {}, id=name)
            continue
        (mark,) = marks
        names = mark.args[0]
        names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
        ids = mark.kwargs.get("ids")
        for k, case in enumerate(mark.args[1]):
            given = case.values if hasattr(case, "values") else case
            values = (given,) if len(names) == 1 else given
            yield pytest.param(name, dict(zip(names, values, strict=True)), id=f"{name}[{ids[k] if ids else k}]")


BUILD_LAZY_TESTS = list(_build_lazy_tests())


def test_every_build_lazy_test_has_a_twin() -> None:
    assert len({param.values[0] for param in BUILD_LAZY_TESTS}) == 8
    assert len(BUILD_LAZY_TESTS) >= 9


@pytest.mark.skipif(not LAZY_KEYWORD, reason="the lazy keyword needs Python 3.15 (PEP 810)")
@pytest.mark.parametrize(("name", "params"), BUILD_LAZY_TESTS)
def test_the_build_lazy_tests_hold_for_lazy_source_read_through_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, params: dict[str, Any]
) -> None:
    monkeypatch.setattr(test_router_graph, "build_lazy", _build_lazy_through_the_store)
    getattr(test_router_graph, name)(tmp_path=tmp_path, **params)


def test_rows_are_keyed_by_reader_module_and_flag_and_hold_no_path(tmp_path: Path) -> None:
    root = write_tree(tmp_path / "tree", BASE)
    BACKEND.builder(root, fact_store.shared(root)).build()
    rows = store_rows()
    readers = {extractor.split(" ")[0] for extractor, _ in rows}
    assert readers == {router_facts.SUMMARY, router_facts.ANALYSIS, router_facts.WORDS, router_facts.USES}
    digest = code_paths.bytes_digest((root / API / "items.py").read_bytes())
    assert (f"{router_facts.ANALYSIS} service_backend.api.items 0", digest) in rows
    assert (f"{router_facts.SUMMARY} service_backend.api 1", code_paths.bytes_digest(b"")) in rows
    db = sqlite3.connect(fact_store.default_path())
    values = [zlib.decompress(value).decode() for (value,) in db.execute("SELECT value FROM facts")]
    db.close()
    assert values
    assert not any(str(tmp_path) in value or "backend/" in value for value in values)


def test_a_module_with_a_problem_is_never_stored_and_is_analyzed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = router_bases.RouterBases

    class Failing(real):
        def __init__(self, module: Any) -> None:
            if module.name.endswith(".items"):
                raise RuntimeError("boom")
            super().__init__(module)

    monkeypatch.setattr(router_bases, "RouterBases", Failing)
    stats = warm_equals_fresh(tmp_path, BACKEND, BASE)
    assert stats.analyzed == 1
    assert not store_rows(f"extractor = '{router_facts.ANALYSIS} service_backend.api.items 0'")
    model = BACKEND.fresh(tmp_path / "tree")
    assert any("analysis_failed" in repr(problem) for problem in model[6])


def _warm(root: Path, app: App = BACKEND) -> tuple[tuple[object, ...], router_facts.Stats]:
    fact_store.close_shared()
    builder = app.builder(root, fact_store.shared(root))
    got = signature(builder.build())
    fact_store.close_shared()
    assert builder._modules is not None
    return got, builder._modules.stats


def _cold(tmp_path: Path, files: dict[str, str] = BASE) -> tuple[Path, tuple[object, ...]]:
    empty_store()
    root = write_tree(tmp_path / "tree", files)
    BACKEND.builder(root, fact_store.shared(root)).build()
    fact_store.close_shared()
    return root, BACKEND.fresh(root)


PKG = App("pkg", "pkg.main:app")
NAMED_PREFIXES = """\
from fastapi import APIRouter, FastAPI

from pkg.routes import PREFIX

router = APIRouter()


@router.get("/x")
def read():
    return 1


app = FastAPI()
app.include_router(router, prefix=PREFIX)
"""


def _rebound(patch: str) -> dict[str, str]:
    rebound = {rel: textwrap.dedent(text).lstrip("\n") for rel, text in test_py_values.REBOUND.items()}
    return {**rebound, "pkg/main.py": NAMED_PREFIXES, "pkg/patch.py": patch}


@pytest.mark.parametrize(("patch", "reason"), test_py_values.REBOUND_PATCHES, ids=test_py_values.REBOUND_IDS)
def test_a_change_made_elsewhere_is_answered_the_same_from_stored_facts(
    tmp_path: Path, patch: str, reason: str | None
) -> None:
    files = _rebound(patch)
    warm_equals_fresh(tmp_path, PKG, files)
    diagnostics = repr(PKG.fresh(tmp_path / "tree")[6:8])
    if reason is None:
        assert "by another module" not in diagnostics
    else:
        assert reason in diagnostics


def test_only_a_module_whose_bytes_are_new_is_read_for_the_changes_it_makes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_store()
    patch, reason = test_py_values.REBOUND_PATCHES[0]
    files = _rebound(patch)
    root = write_tree(tmp_path / "tree", files)
    read: list[str] = []
    spelled: list[str] = []
    real_uses, real_words = module_changes.module_uses, router_facts.python_tree_words

    def uses(scope: Any) -> Any:
        read.append(scope.module.name)
        return real_uses(scope)

    def words(tree: ast.Module, *walked: list[ast.AST]) -> Any:
        spelled.append("a module")
        return real_words(tree, *walked)

    monkeypatch.setattr(module_changes, "module_uses", uses)
    monkeypatch.setattr(router_facts, "python_tree_words", words)
    cold = signature(PKG.builder(root, fact_store.shared(root)).build())
    assert reason is not None
    assert reason in repr(cold[6:8])
    assert "pkg.patch" in read
    assert len(read) == len(set(read)), "once for each module"
    assert len(spelled) == len(files)

    # Another process: nothing is read from a tree again, and no tree is parsed for it.
    read.clear()
    spelled.clear()
    fact_store.close_shared()
    builder = PKG.builder(root, fact_store.shared(root))
    assert signature(builder.build()) == cold
    assert read == spelled == []
    assert builder._modules is not None
    assert not builder._modules._by_key[next(k for k in builder._modules._by_key if k[0] == "pkg.patch")].parsed

    # A new state: the edited module alone, in this builder's build of it and in a copy of the old one.
    write_tree(root, {**files, "pkg/patch.py": patch + "\n# edited\n"})
    builder.build()
    copy = write_tree(tmp_path / "base", files)
    assert signature(builder.build_at(copy, copy)) == cold
    assert read == ["pkg.patch"]
    assert spelled == ["a module"]
    fact_store.close_shared()


def test_a_store_that_is_off_takes_the_path_without_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_tree(tmp_path / "tree", BASE)
    expected = BACKEND.fresh(root)
    summarize = []
    monkeypatch.setattr(router_facts, "summarize", lambda *a: summarize.append(a))
    builder = BACKEND.builder(root, fact_store.NO_STORE)
    model = builder.build()
    assert signature(model) == expected
    assert summarize == []
    assert not any(isinstance(m, router_facts.CachedModule) for m in model.sources.modules.values())


def test_a_store_inside_the_repository_is_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_tree(tmp_path / "tree", BASE)
    path = root / ".cache" / fact_store.FILE_NAME
    monkeypatch.setattr(fact_store, "default_path", lambda: path)
    model = BACKEND.builder(root, fact_store.shared(root)).build()
    assert signature(model) == BACKEND.fresh(root)
    fact_store.close_shared()
    assert not path.exists()


def test_a_busy_store_misses_and_keeps_its_rows_for_later(tmp_path: Path) -> None:
    """A database another process holds locked cannot take the rows (WAL still lets them be read)."""
    root, expected = _cold(tmp_path)
    empty_store()
    fact_store.shared().get("x", "y")
    fact_store.close_shared()
    db = sqlite3.connect(fact_store.default_path(), isolation_level=None)
    db.execute("BEGIN EXCLUSIVE")
    try:
        assert _warm(root)[0] == expected
        assert _warm(root)[0] == expected
    finally:
        db.execute("ROLLBACK")
        db.close()
    assert store_rows() == []
    assert _warm(root)[0] == expected


@pytest.mark.parametrize("reader", [router_facts.SUMMARY, router_facts.ANALYSIS, router_facts.WORDS, router_facts.USES])
def test_one_row_kind_evicted(tmp_path: Path, reader: str) -> None:
    root, expected = _cold(tmp_path)
    db = sqlite3.connect(fact_store.default_path())
    db.execute("DELETE FROM facts WHERE extractor LIKE ?", (reader + " %",))
    db.commit()
    db.close()
    got, stats = _warm(root)
    assert got == expected
    if reader == router_facts.SUMMARY:
        assert stats.summaries_loaded == 0
        assert stats.analyses_loaded > 0
    elif reader == router_facts.ANALYSIS:
        assert stats.summaries_loaded > 0
        assert stats.analyses_loaded == 0


def _rewrite(reader: str, module: str, change: Callable[[Any], Any]) -> None:
    """Replaces the stored value of ``module``'s ``reader`` row with a checksum-valid ``change`` of it."""
    fact_store.close_shared()
    store = fact_store.shared()
    rows = [(e, c) for e, c in store_rows() if e.startswith(f"{reader} {module} ")]
    assert rows, (reader, module)
    for extractor, content in rows:
        store = fact_store.shared()
        changed = change(store.get(extractor, content))
        store.put(extractor, content, changed)
        fact_store.close_shared()
        assert fact_store.shared().get(extractor, content) == changed
    fact_store.close_shared()


def _deep(depth: int) -> Any:
    return json.loads("[" * depth + "0" + "]" * depth)


def _retarget_first_node(value: Any) -> Any:
    """The first node path that ends below a statement, pointed at the statement itself (another class)."""

    def walk(v: Any) -> bool:
        if isinstance(v, list):
            for k, item in enumerate(v):
                if (
                    isinstance(item, list)
                    and item[:1] == ["body"]
                    and len(item) > 2
                    and all(isinstance(step, (str, int)) for step in item)
                ):
                    v[k] = item[:2]
                    return True
                if walk(item):
                    return True
        return False

    assert walk(value)
    return value


WRONG_SHAPES: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "summary-short": (router_facts.SUMMARY, lambda v: v[:-1]),
    "summary-field-type": (router_facts.SUMMARY, lambda v: [v[0], "seven", *v[2:]]),
    "summary-not-a-list": (router_facts.SUMMARY, lambda v: {"body": 3}),
    "words-not-strings": (router_facts.WORDS, lambda _: [1]),
    "uses-short": (router_facts.USES, lambda v: v[:-1]),
    "uses-field-type": (router_facts.USES, lambda v: [["x"], *v[1:]]),
    "analysis-short": (router_facts.ANALYSIS, lambda v: v[:2]),
    "analysis-node-of-another-class": (router_facts.ANALYSIS, _retarget_first_node),
    "analysis-node-out-of-range": (
        router_facts.ANALYSIS,
        lambda v: json.loads(json.dumps(v).replace('["body", ', '["body", 999, ', 1)),
    ),
    "analysis-deep": (router_facts.ANALYSIS, lambda v: [_deep(5000), *v[1:]]),
    "analysis-problem": (
        router_facts.ANALYSIS,
        lambda v: [[*v[0][:4], [["x"]], *v[0][5:]], *v[1:]],
    ),
}


@pytest.mark.parametrize("name", sorted(WRONG_SHAPES))
def test_a_checksum_valid_row_of_the_wrong_shape_is_a_miss(tmp_path: Path, name: str) -> None:
    root, expected = _cold(tmp_path)
    reader, change = WRONG_SHAPES[name]
    _rewrite(reader, "service_backend.api.items", change)
    got, stats = _warm(root)
    assert got == expected
    if reader == router_facts.ANALYSIS:
        assert stats.analyzed == 1


def test_a_node_outside_the_module_is_not_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = router_bases.analyze

    def with_a_foreign_node(mod: Any) -> Any:
        analysis = real(mod)
        if mod.name.endswith(".items"):
            analysis.escape_args[10_000] = ast.Name("x", ast.Load())
        return analysis

    monkeypatch.setattr(router_bases, "analyze", with_a_foreign_node)
    stats = warm_equals_fresh(tmp_path, BACKEND, BASE)
    assert stats.analyzed == 1
    assert not store_rows(f"extractor = '{router_facts.ANALYSIS} service_backend.api.items 0'")


def test_a_summary_that_fails_leaves_its_module_to_the_path_without_one_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = router_facts.summarize

    def failing(mod: Any, scope: Any, *nodes: Any) -> Any:
        if mod.name.endswith(".prefixes"):
            raise TypeError("planted")
        return real(mod, scope, *nodes)

    monkeypatch.setattr(router_facts, "summarize", failing)
    empty_store()
    root = write_tree(tmp_path / "tree", BASE)
    expected = BACKEND.fresh(root)
    model = BACKEND.builder(root, fact_store.shared(root)).build()

    assert signature(dataclasses.replace(model, diagnostics=())) == expected
    assert [(d["kind"], d["file"], d["exception"]) for d in (d.as_diagnostic() for d in model.diagnostics)] == [
        ("analysis_failed", "backend/service_backend/api/prefixes.py", "TypeError")
    ]
    assert not store_rows(f"extractor LIKE '{router_facts.SUMMARY} service_backend.api.prefixes %'")


def test_an_error_that_no_parse_raises_leaves_the_cached_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_store()
    root = write_tree(tmp_path / "tree", BASE)
    builder = BACKEND.builder(root, fact_store.shared(root))

    def failing(self: Any, visible: Any, modules: Any) -> Any:
        modules.failures += 1
        raise TypeError("planted")

    monkeypatch.setattr(router_graph.BackendBuilder, "_build", failing)

    with pytest.raises(TypeError, match="planted"):
        builder.build()


def test_the_summary_of_a_relative_import_above_the_package_is_stored(tmp_path: Path) -> None:
    """Its import has no module (None) beside a from-import that has one, and the
    two still sort into one row.
    """
    files = {**BASE, API + "odd.py": "from ... import above\nfrom service_backend.deps import get_db\n"}
    stats = warm_equals_fresh(tmp_path, BACKEND, files)
    assert stats.summaries_loaded == sum(rel.endswith(".py") and rel.startswith("backend/") for rel in files)
    assert store_rows(f"extractor = '{router_facts.SUMMARY} service_backend.api.odd 0'")


def test_a_build_keeps_only_the_records_of_its_own_modules(tmp_path: Path) -> None:
    empty_store()
    root = write_tree(tmp_path / "tree", BASE)
    builder = BACKEND.builder(root, fact_store.shared(root))
    builder.build()
    assert builder._modules is not None
    before = {key[0]: key for key in builder._modules._by_key}
    write_tree(root, SCENARIOS["delete-router"](SCENARIOS["rename-route"](BASE)))
    model = builder.build()
    kept = set(builder._modules._by_key)
    assert kept == {
        (mod.name, mod.is_package, mod.record.digest)
        for mod in model.sources.modules.values()
        if isinstance(mod, router_facts.CachedModule)
    }
    assert before["service_backend.api.items"] not in kept, "the changed module's old bytes"
    assert before["service_backend.api.extra"] not in kept, "the deleted module"
    fact_store.close_shared()


MOUNTED = (
    MAIN
    + 'from fastapi.staticfiles import StaticFiles\napp.mount("/static", StaticFiles(directory="/tmp"), name="static")\n'
)
# A function that registers routes and that nothing calls: the build asks every module how it may be run.
FACTORY = 'def add_routes():\n    app.include_router(items_router, prefix="/again")\n'
FACTORY_MAIN = MAIN + FACTORY
UNUSED = "backend/service_backend/unused.py"


@pytest.mark.parametrize("main", [MAIN, MOUNTED, FACTORY_MAIN], ids=["plain", "static-mount", "factory"])
def test_a_build_parses_a_module_nothing_reads_again_once_and_holds_no_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main: str
) -> None:
    empty_store()
    unused_text = "def helper():\n    return 1\n"
    files = {**BASE, "backend/service_backend/main.py": main, UNUSED: unused_text}
    root = write_tree(tmp_path / "tree", files)
    parses: list[str] = []
    real = router_facts.parse_python
    monkeypatch.setattr(router_facts, "parse_python", lambda text, *a: (parses.append(text), real(text, *a))[1])

    model = BACKEND.builder(root, fact_store.shared(root)).build()
    modules = {m.name: m for m in model.sources.modules.values() if isinstance(m, router_facts.CachedModule)}

    assert modules["service_backend.main"].record.parsed, "a module with routes is analyzed"
    unused = modules["service_backend.unused"]
    assert unused.record.words, "read for its words, which the changes made elsewhere are looked up in"
    assert not unused.record.parsed
    assert "tree" not in vars(unused)
    # The factory asks every module how the function may be called, the one reader that needs the tree again.
    assert parses.count(unused_text) == (2 if main is FACTORY_MAIN else 1)
    assert parses.count(main) == 1
    assert signature(model) == BACKEND.fresh(root)
    fact_store.close_shared()


DISPATCH_FORMS = {
    "assign": ("files.get_response = str\n", True),
    "delete": ("del files.__call__\n", True),
    "setattr": ('setattr(files, "get_response", str)\n', True),
    "object-setattr": ('object.__setattr__(files, "__call__", str)\n', True),
    "escaped-name": ('setattr(files, "get\\x5fresponse", str)\n', True),
    "joined-name": ('setattr(files, "get_" "response", str)\n', True),
    "fullwidth-attribute": ("files.\uff47et_response = str\n", True),
    "function": ("def install(self):\n    self.get_response = str\n", True),
    "own-method": ("class A:\n    def __init__(self, f):\n        self.get_response = f\n", False),
    "read": ("files.get_response\n", False),
    "string": ('"""get_response"""\nNAME = "__call__"\n', False),
}


@pytest.mark.parametrize("where", [UNUSED, "backend/service_backend/main.py"], ids=["unimported", "app-module"])
@pytest.mark.parametrize("form", DISPATCH_FORMS)
def test_a_dispatch_override_in_any_module_leaves_no_mount_static(tmp_path: Path, form: str, where: str) -> None:
    code, overrides = DISPATCH_FORMS[form]
    empty_store()
    files = {**BASE, "backend/service_backend/main.py": MOUNTED}
    files[where] = files.get(where, "") + code
    root = write_tree(tmp_path / "tree", files)

    for _ in ("cold", "from the store"):
        model = BACKEND.builder(root, fact_store.shared(root)).build()
        [mount] = [p for p in model.limitations if p.kind == "asgi_mount"]
        assert mount.static_files is not overrides
        assert signature(model) == BACKEND.fresh(root)
        fact_store.close_shared()


def test_a_module_parsed_again_does_not_warn_about_its_source_again(tmp_path: Path) -> None:
    files = {**BASE, "backend/service_backend/main.py": MOUNTED, UNUSED: 'def __call__():\n    return "\\d"\n'}
    root = write_tree(tmp_path / "tree", files)
    script = (
        "from pathlib import Path\n"
        "from stack_intel import fact_store\n"
        "from stack_intel.router_graph import build_backend_model\n"
        f"root = Path({str(root)!r})\n"
        "build_backend_model(root / 'backend', 'service_backend', 'service_backend.main:app', root,"
        " store=fact_store.shared(root))\n"
    )
    ran = subprocess.run(
        [sys.executable, "-W", "default::SyntaxWarning", "-c", script],
        env={**os.environ, "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert ran.stderr.count("SyntaxWarning") == 1
    assert "unused.py" in ran.stderr


def test_a_module_that_does_not_parse_when_read_is_built_without_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, expected = _cold(tmp_path)
    real = router_facts.parse_python

    # Only the parse of a module loaded from its stored facts is one of bytes met before.
    def failing(text: str, filename: str = "<unknown>") -> ast.Module:
        if filename == router_facts._AGAIN and "APIRouter(prefix=PREFIX)" in text:
            raise RecursionError("too deep")
        return real(text, filename)

    monkeypatch.setattr(router_facts, "parse_python", failing)
    builder = BACKEND.builder(root, fact_store.shared(root))
    sources = builder.sources
    model = builder.build()
    assert signature(model) == expected
    assert builder._modules is not None, "that build was made without the cache"
    assert builder._modules.failures > 0, "that build was made without the cache"
    assert builder.sources is sources, "only that build"
    assert builder._modules._by_key, "the cache keeps its records"
    assert signature(builder.build()) == expected


@pytest.mark.parametrize(
    "bad",
    [
        {API + "shared.py": "def broken(:\n"},
        {API + "shared.py": "x = '\udcff'\n"},
        {API + "prefixes.py": None},
    ],
    ids=["parse", "decode", "read"],
)
def test_parse_and_read_failures_among_good_files(tmp_path: Path, bad: dict[str, str | None]) -> None:
    files = {**BASE, **{k: v for k, v in bad.items() if v is not None}}
    empty_store()
    root = write_tree(tmp_path / "tree", {k: v for k, v in files.items() if "\udcff" not in v})
    for rel, text in bad.items():
        if text is None:
            (root / rel).chmod(0)
        elif "\udcff" in text:
            (root / rel).write_bytes(b"x = '\xff'\n")
    try:
        expected = BACKEND.fresh(root)
        assert signature(BACKEND.builder(root, fact_store.shared(root)).build()) == expected
        assert _warm(root)[0] == expected
    finally:
        for rel in bad:
            (root / rel).chmod(0o644)
    assert expected[6], "the failure is a diagnostic"


def test_one_tree_per_module_whatever_reads_it_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _cold(tmp_path)
    parse = ast.parse

    def slow_parse(*args: Any, **kwargs: Any) -> ast.Module:
        time.sleep(0.005)
        return parse(*args, **kwargs)

    for _ in range(5):
        builder = BACKEND.builder(root, fact_store.shared(root))
        sources = builder.sources.load(None, builder._modules)
        mods = [m for m in sources.modules.values() if isinstance(m, router_facts.CachedModule)]
        assert mods
        assert not any(m.record.parsed for m in mods)
        barrier = threading.Barrier(8)
        seen: list[list[int]] = []
        errors: list[BaseException] = []

        def read(
            barrier: threading.Barrier,
            mods: list[router_facts.CachedModule],
            seen: list[list[int]],
            errors: list[BaseException],
        ) -> None:
            try:
                barrier.wait()
                seen.append([id(m.record.tree) for m in mods] + [id(m.tree) for m in mods])
            except BaseException as exc:  # noqa: BLE001 - reported by the test thread
                errors.append(exc)

        monkeypatch.setattr(router_facts.ast, "parse", slow_parse)
        threads = [threading.Thread(target=read, args=(barrier, mods, seen, errors)) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        monkeypatch.setattr(router_facts.ast, "parse", parse)
        assert errors == []
        assert len(seen) == 8
        assert len({tuple(row) for row in seen}) == 1
        assert seen[0][: len(mods)] == seen[0][len(mods) :]
        assert builder._modules is not None
        assert builder._modules.stats.parsed_lazily == len(mods)
        fact_store.close_shared()


CHILD = """\
import json, os, signal, sys
from pathlib import Path
sys.path.insert(0, {tests!r})
from stack_intel import fact_store
import test_router_facts as t

root, path, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
store = None if mode == "fresh" else fact_store.FactStore(path)
builder = t.BACKEND.builder(root, store)
model = builder.build()
if mode == "killed":
    # Rows are queued but not flushed, and a write is left open, when the process dies.
    db = __import__("sqlite3").connect(path, isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE facts SET value = 'garbage'")
    os.kill(os.getpid(), signal.SIGKILL)
if store is not None:
    store.close()
stats = builder._modules.stats if builder._modules is not None else None
print(json.dumps([t.digest_of(t.signature(model)), stats.summaries_loaded if stats else 0]))
"""


def _child(tmp_path: Path, root: Path, mode: str, seed: str = "0") -> subprocess.Popen[bytes]:
    script = tmp_path / "child.py"
    # Written once: rewriting it would empty the file under a child started earlier that is still reading it.
    if not script.exists():
        script.write_text(CHILD.format(tests=str(Path(__file__).parent)), encoding="utf-8")
    env = {**os.environ, "PYTHONHASHSEED": seed}
    return subprocess.Popen(
        [sys.executable, str(script), str(root), str(fact_store.default_path()), mode],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _result(child: subprocess.Popen[bytes]) -> list[Any]:
    try:
        out, err = child.communicate(timeout=120)
    finally:
        _reap(child)
    assert child.returncode == 0, err
    return json.loads(out)


def _reap(*children: subprocess.Popen[bytes]) -> None:
    for child in children:
        child.kill()
        child.wait()


@pytest.mark.os_dependent
def test_another_process_with_another_hash_seed_reads_what_one_wrote(tmp_path: Path) -> None:
    empty_store()
    root = write_tree(tmp_path / "tree", LAZY_BASE)
    _result(_child(tmp_path, root, "store", seed="1"))
    warm = _result(_child(tmp_path, root, "store", seed="2"))
    fresh = _result(_child(tmp_path, root, "fresh", seed="2"))
    assert warm[0] == fresh[0] == digest_of(BACKEND.fresh(root))
    assert warm[1] > 0


@pytest.mark.os_dependent
def test_a_process_killed_while_writing_changes_nothing(tmp_path: Path) -> None:
    empty_store()
    root = write_tree(tmp_path / "tree", BASE)
    child = _child(tmp_path, root, "store")
    _result(child)
    killed = _child(tmp_path, root, "killed")
    try:
        killed.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        _reap(killed)
        raise
    assert killed.returncode == -signal.SIGKILL
    got, stats = _warm(root)
    assert got == BACKEND.fresh(root)
    assert stats.summaries_loaded > 0


@pytest.mark.os_dependent
def test_two_writers_at_once(tmp_path: Path) -> None:
    empty_store()
    root = write_tree(tmp_path / "tree", BASE)
    expected = digest_of(BACKEND.fresh(root))
    children = [_child(tmp_path, root, "store") for _ in range(3)]
    try:
        assert {_result(child)[0] for child in children} == {expected}
    finally:
        _reap(*children)
    got, stats = _warm(root)
    assert digest_of(got) == expected
    assert stats.summaries_loaded > 0


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    hermetic_git(monkeypatch, tmp_path / "home")
    return make_checkout(tmp_path / "repo", monkeypatch)


@pytest.fixture
def analyzed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = []
    real = router_bases.analyze
    monkeypatch.setattr(router_bases, "analyze", lambda mod: names.append(mod.name) or real(mod))
    return names


EXTRA_FILE = "backend/service_backend/api/extra.py"


def test_another_process_after_a_one_module_edit_analyzes_that_module(checkout: Checkout, analyzed: list[str]) -> None:
    checkout.check()
    assert sorted(analyzed) == ["service_backend.api.extra", "service_backend.api.items", "service_backend.main"]
    checkout.write(EXTRA_FILE, EXTRA + "\n# edited\n")
    analyzed.clear()
    edited = checkout.check()
    assert analyzed == ["service_backend.api.extra"]
    assert edited.out == checkout.uncached().out


def _commit(root: Path) -> str:
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base")
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def _stop(root: Path, base: str, *, store: bool = True) -> doc_impact.ImpactReport:
    from stack_intel.config import load_config

    with pytest.MonkeyPatch.context() as patch:
        if not store:
            patch.setattr(fact_store, "shared", lambda repo_root=None: fact_store.NO_STORE)
        report = doc_impact.analyze(
            root, load_config(root, None), "base", "HEAD", doc_impact.RuntimeHead(root, None), base_commit=base
        )
    fact_store.close_shared()
    return report


def _impacts(report: doc_impact.ImpactReport) -> list[tuple[object, ...]]:
    return [(i.doc, i.cls, i.kind, i.text) for i in report.impacts] + [
        tuple(sorted(n.items())) for n in report.limitations
    ]


def test_a_stop_after_a_route_edit_analyzes_the_edited_module_once(checkout: Checkout, analyzed: list[str]) -> None:
    """The head builds the edited module; the base finds every module, the edited one's old
    bytes included, in the store, and the rest in the head builder's memory.
    """
    base = _commit(checkout.root)
    checkout.check()
    checkout.write(EXTRA_FILE, EXTRA.replace('"/ping"', '"/pong"'))
    analyzed.clear()
    report = _stop(checkout.root, base)
    assert analyzed == ["service_backend.api.extra"]
    assert [(i.doc, i.cls) for i in report.impacts if i.cls == "broken"] == [("docs/a.md", "broken")]
    assert _impacts(report) == _impacts(_stop(checkout.root, base, store=False))


# A module that only names the router class: its analysis, empty, hides the routes of any module it is stored for.
PLANTED = "from fastapi import APIRouter\n"


def test_a_store_inside_the_repository_never_reaches_the_base_build(
    checkout: Checkout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row planted where the store would be inside the checkout, which would drop a router from
    the base, is never read: that store is off for the base build as for the head.
    """
    planted = checkout.root / ".cache" / fact_store.FILE_NAME
    trivial = write_tree(
        tmp_path / "trivial",
        {
            "backend/service_backend/__init__.py": "",
            "backend/service_backend/api/__init__.py": "",
            EXTRA_FILE: PLANTED,
        },
    )
    store = fact_store.FactStore(planted)
    BACKEND.builder(trivial, store).build()
    store.close()
    extractor = router_facts.extractor(router_facts.ANALYSIS, "service_backend.api.extra", is_package=False)
    value = fact_store.FactStore(planted).get(extractor, code_paths.bytes_digest(PLANTED.encode()))
    assert value is not None
    store = fact_store.FactStore(planted)
    store.put(extractor, code_paths.bytes_digest(EXTRA.encode()), value)
    store.close()
    poisoned = fact_store.FactStore(planted)
    routes = BACKEND.builder(checkout.root, poisoned).build().routes
    poisoned.close()
    assert "/extra/ping" not in {route.path for route in routes}, "the planted row works when read"
    base = _commit(checkout.root)
    checkout.write(EXTRA_FILE, EXTRA.replace('"/ping"', '"/pong"'))
    expected = _impacts(_stop(checkout.root, base, store=False))
    monkeypatch.setattr(fact_store, "default_path", lambda: planted)
    assert _impacts(_stop(checkout.root, base)) == expected
    assert fact_store.FactStore(planted).get(extractor, code_paths.bytes_digest(EXTRA.encode())) == value


def test_a_reset_empties_the_backend_builder(checkout: Checkout) -> None:
    with checkout.process() as runtime:
        runtime.get_backend_model()
        builds = analysis_runtime.Analyzers.real().build_backend_model
        runtime.analyzers = dataclasses.replace(runtime.analyzers, build_backend_model=builds)
        runtime.reset()
        runtime.get_backend_model()
        assert isinstance(builds, analysis_runtime._BackendBuilds)
        assert builds._builders
        runtime.reset()
        assert not builds._builders


def test_the_runtime_builds_the_base_on_its_own_builder(checkout: Checkout, analyzed: list[str]) -> None:
    with checkout.process() as runtime:
        runtime.analyzers = dataclasses.replace(
            runtime.analyzers, build_backend_model=analysis_runtime.Analyzers.real().build_backend_model
        )
        head = runtime.get_backend_model()
        copy = write_tree(
            checkout.root.parent / "copy",
            {
                rel: (checkout.root / rel).read_text(encoding="utf-8")
                for rel in (m.rel for m in head.sources.modules.values())
            },
        )
        analyzed.clear()
        config = runtime.config()
        backend = config.require_backend()
        model = runtime.build_backend_at(backend, copy, set(_rels(copy)))
        assert analyzed == []
        assert [(r.method, r.path) for r in model.routes] == [(r.method, r.path) for r in head.routes]


def _rels(root: Path) -> Iterator[str]:
    return (p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


@pytest.fixture
def capture_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from library_fixture import checkout as library_checkout
    from mcp_fixtures import docs_toml

    pytest.importorskip("fastapi")
    hermetic_git(monkeypatch, tmp_path / "home")
    root = library_checkout(tmp_path / "repo", tmp_path / "site")
    config = root / ".stack-intel/config.toml"
    text = config.read_text(encoding="utf-8").split("[frontend]")[0]
    config.write_text(text + docs_toml({"scope": ["docs/**/*.md"]}), encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs/api.md").write_text(
        "# API\n\nCall `GET /own`, `GET /users/me` and `GET /status/ping`; `GET /gone` is not served.\n",
        encoding="utf-8",
    )
    git(root, "add", "-A")
    return root


def _age(root: Path) -> None:
    for path in root.rglob("*"):
        if ".git" not in path.parts and path.is_file():
            os.utime(path, (1_000_000_000, 1_000_000_000))


def _capture(root: Path, *args: str) -> tuple[int, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from stack_intel import cli

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["capture", "--repo-root", str(root), *args])
    return code, out.getvalue() + err.getvalue()


def _route_rows() -> list[tuple[str, str]]:
    return store_rows(f"extractor = '{analysis_runtime.DOC_DI_ROWS}'")


def _doc_check(root: Path, monkeypatch: pytest.MonkeyPatch, *, store: bool = True) -> tuple[str, int]:
    from fact_cache_repo import Checkout as Repo

    repo = Repo(root, monkeypatch)
    with repo.process(store=store) as runtime:
        result = run_check(runtime)
    return f"{result.code}\n{result.out}\n{result.err}", repo.counts.backend_models


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_a_fresh_static_check_stores_the_route_rows_the_docs_check_reads(
    capture_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = capture_repo
    assert _capture(root, "--python", sys.executable)[0] == 0
    git(root, "add", "-A")
    _age(root)
    uncached, _ = _doc_check(root, monkeypatch, store=False)
    empty_store()
    code, out = _capture(root, "--if-stale")
    assert (code, "up to date" in out) == (0, True), out
    assert len(_route_rows()) == 1
    from_capture, built = _doc_check(root, monkeypatch)
    assert (from_capture, built) == (uncached, 0)
    empty_store()
    from_check, built = _doc_check(root, monkeypatch)
    assert (from_check, built) == (uncached, 1)
    assert _route_rows()
    assert _doc_check(root, monkeypatch) == (uncached, 0)


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_no_route_rows_from_a_stale_or_racy_check(capture_repo: Path) -> None:
    from stack_intel.config import load_config

    root = capture_repo
    assert _capture(root, "--python", sys.executable)[0] == 0
    backend = load_config(root, None).require_backend()
    assert backend.capture is not None
    empty_store()
    assert capture.stale_reasons(root, backend, backend.capture, keep_routes=True) == []
    assert _route_rows() == [], "the files are racy"
    _age(root)
    main = root / "backend/pkg/main.py"
    main.write_text(
        main.read_text(encoding="utf-8") + "app.include_router(extlib.make_status_router(), prefix='/again')\n",
        encoding="utf-8",
    )
    _age(root)
    assert capture.stale_reasons(root, backend, backend.capture, keep_routes=True) != []
    assert _route_rows() == [], "a stale file is captured again"
    assert capture.stale_reasons(root, backend, backend.capture) != []
    main.write_text(
        main.read_text(encoding="utf-8").replace(
            "app.include_router(extlib.make_status_router(), prefix='/again')\n", ""
        ),
        encoding="utf-8",
    )
    _age(root)
    assert capture.stale_reasons(root, backend, backend.capture, keep_routes=True) == []
    assert len(_route_rows()) == 1


@pytest.mark.usefixtures("ctime_follows_mtime")
@pytest.mark.parametrize("undone", [False, True], ids=["edit-stays", "edit-undone"])
def test_no_route_rows_when_a_source_changes_while_the_check_builds(
    capture_repo: Path, monkeypatch: pytest.MonkeyPatch, undone: bool
) -> None:
    """An edit the build reads, and one put back to the same bytes long enough
    ago not to be racy: neither leaves rows under the digest taken before.
    """
    from stack_intel.config import load_config

    root = capture_repo
    assert _capture(root, "--python", sys.executable)[0] == 0
    backend = load_config(root, None).require_backend()
    assert backend.capture is not None
    _age(root)
    main = root / "backend/pkg/main.py"
    original = main.read_bytes()
    edited = original.replace(b'@app.get("/own")', b'@app.get("/mine")')
    assert edited != original
    analyze = capture._analyze

    def build_while_edited(*args: Any, **kwargs: Any) -> Any:
        main.write_bytes(edited)
        os.utime(main, (1_000_000_100, 1_000_000_100))
        try:
            return analyze(*args, **kwargs)
        finally:
            if undone:
                main.write_bytes(original)
                os.utime(main, (1_000_000_200, 1_000_000_200))

    monkeypatch.setattr(capture, "_analyze", build_while_edited)
    empty_store()
    assert capture.stale_reasons(root, backend, backend.capture, keep_routes=True) == []
    assert _route_rows() == []
