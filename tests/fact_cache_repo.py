"""A git checkout analyzed by the real analyzers, for the tests of what the
fact store may and may not change: each ``Checkout.check`` is one process's
``doc-check --json`` (a new runtime), and ``Counts`` says what that run had to
compute.
"""

from __future__ import annotations

import io
import os
import subprocess
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from mcp_fixtures import CONFIG_FILE, E2E_LAYOUT, config_toml, toolchain

from stack_intel import analysis_runtime, code_words, doc_check, fact_store, markdown_facts, py_index, symbol_resolve
from stack_intel.config import ConfigFile
from stack_intel.ts_bridge import Toolchain

MAIN = """\
from fastapi import FastAPI

from service_backend.api.items import router as items_router
from service_backend.api.extra import router as extra_router

app = FastAPI()
app.include_router(items_router)
app.include_router(extra_router)
"""

ITEMS = """\
from fastapi import APIRouter

router = APIRouter(prefix="/items")


class ItemStore:
    def load(self) -> list[int]:
        return []


@router.get("")
def list_items() -> list[int]:
    return ItemStore().load()


@router.delete("/{item_id}")
def delete_item(item_id: int) -> None:
    return None
"""

EXTRA = """\
from fastapi import APIRouter

router = APIRouter(prefix="/extra")


@router.get("/ping")
def ping() -> str:
    return "pong"
"""

# Outside the backend package: indexed as every tracked Python file is.
TOOL = """\
class Report:
    def __init__(self) -> None:
        self.rows = []

    def load(self) -> None:
        self.loaded_at = 0


def build_report() -> Report:
    return Report()
"""

README = """\
# Docs

- [Guide](a.md)
- [Reference](b.md)
- [Notes](notes.md)
"""

A_MD = """\
# Guide

Items are served by `backend/service_backend/api/items.py`, through `ItemStore.load`.

List them with `GET /items` and remove one with `DELETE /items/{item_id}`.

Check the service with `GET /extra/ping`. See [the part](b.md#the-part).

Reports come from `build_report` in `tools/report.py`; `Report.loaded_at` says when.
"""

B_MD = """\
# Reference

## The part

`list_items` answers `GET /items`; `delete_item` and `gone_function` do the rest.
"""

NOTES_MD = """\
# Notes

Nothing here names a route. The entry point is `backend/service_backend/main.py`,
and [the guide](a.md) has the rest. `backend/service_backend/gone.py` is gone.
"""

AGENTS_MD = """\
# Agents

Read `docs/README.md` first. The API lives in `backend/service_backend/api/items.py`
and `backend/service_backend/api/old.py`.
"""

FILES = {
    ".python-version": "3.14\n",
    "backend/service_backend/__init__.py": "",
    "backend/service_backend/main.py": MAIN,
    "backend/service_backend/api/__init__.py": "",
    "backend/service_backend/api/items.py": ITEMS,
    "backend/service_backend/api/extra.py": EXTRA,
    "frontend/src/app.ts": "export const itemsUrl = '/items';\n",
    "tools/report.py": TOOL,
    "docs/README.md": README,
    "docs/a.md": A_MD,
    "docs/b.md": B_MD,
    "docs/notes.md": NOTES_MD,
    "AGENTS.md": AGENTS_MD,
}
OLD = 1_000_000_000

# Files each per-file read treats in its own way (review of the doc universe, C2): problem files
# among good ones, a package whose `__init__.py` does not parse, a module in a dot directory (in
# git's listing, which the words read, not in the walk the symbols read), the same bytes at two
# paths, and a frontend file the tests keep racy. `ODD_LINKS` adds symlinks.
TWIN = "def twin_name():\n    return 2\n"
ODD_FILES: dict[str, str | bytes] = {
    "tools/a_broken.py": "def broken(:\n",
    "tools/b_fine.py": "def fine_b():\n    return 1\n",
    "tools/c_undecodable.py": b"label = '\xff'\n",
    "tools/d_fine.py": "class FineD:\n    def load(self) -> None:\n        self.seen = 1\n",
    "tools/broken_pkg/__init__.py": "from . import (\n",
    "tools/broken_pkg/mod.py": "def in_broken_pkg():\n    return 3\n",
    "tools/good_pkg/__init__.py": "from .mod import in_good_pkg\n",
    "tools/good_pkg/mod.py": "def in_good_pkg():\n    return 4\n",
    "tools/.hidden/hidden_mod.py": "def hidden_name():\n    return 5\n",
    "tools/linked_target.py": "def linked_name():\n    return 7\n",
    "tools/twin_one.py": TWIN,
    "tools/twin_two.py": TWIN,
    "frontend/src/racy.ts": "export function racyWidget(): number {\n  return 1;\n}\n",
    "frontend/src/steady.ts": "export function steadyWidget(): number {\n  return 2;\n}\n",
    "docs/odd.md": (
        "# Odd\n\n`fine_b`, `FineD.seen`, `in_broken_pkg`, `tools.good_pkg.in_good_pkg` and `hidden_name`.\n\n"
        "`twin_name`, `racyWidget`, `steadyWidget`, `linked_name`, `outside_name` and `gone_name`.\n\n"
        "Names the changes add: `fine_c`, `twin_other`, `hidden_other`, `racyGadget` and `steadyGadget`.\n"
    ),
}
# Name: target, relative to the link's directory; `outside` is replaced by a path outside the repository.
ODD_LINKS = {
    "tools/link_inside.py": "linked_target.py",
    "tools/link_outside.py": "outside",
    "tools/link_dangling.py": "nowhere.py",
}
OUTSIDE = "def outside_name():\n    return 6\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@dataclass
class Counts:
    """What one or more runs computed instead of reading it from the store."""

    code_words: int = 0
    doc_facts: int = 0
    python_indexes: int = 0
    backend_models: int = 0
    di_builds: int = 0
    # Stored symbol and word rows decoded into dataclasses, where the docs check reads them plainly.
    typed_rows: int = 0

    @property
    def extractors(self) -> int:
        return self.code_words + self.doc_facts + self.python_indexes


@dataclass
class Result:
    code: int
    out: str
    err: str


@dataclass
class Checkout:
    root: Path
    monkeypatch: pytest.MonkeyPatch
    counts: Counts = field(default_factory=Counts)
    edits: int = 0
    # The frontend toolchain every runtime finds; None for one without TypeScript.
    toolchain: Toolchain | None = None

    def write(self, rel: str, text: str | bytes) -> None:
        """Each edit gets a later mtime than the last, still far in the past, so no stamp is racy."""
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        self.edits += 1
        os.utime(path, (OLD + self.edits, OLD + self.edits))

    def runtime(self, *, store: bool = True) -> analysis_runtime.AnalysisRuntime:
        counts = self.counts
        real = analysis_runtime.Analyzers.real()

        def build_backend_model(*args: Any) -> Any:
            counts.backend_models += 1
            return real.build_backend_model(*args)

        def build_di(model: Any) -> dict[str, object]:
            counts.di_builds += 1
            return real.build_di(model)

        analyzers = analysis_runtime.Analyzers(build_backend_model=build_backend_model, build_di=build_di)
        return analysis_runtime.AnalysisRuntime(
            self.root,
            ConfigFile.locate(self.root),
            [],
            find_toolchain=lambda root, **_: self.toolchain or toolchain(root, available=False),
            analyzers=analyzers,
            store=fact_store.shared(self.root) if store else fact_store.NO_STORE,
        )

    @contextmanager
    def process(self, *, store: bool = True) -> Generator[analysis_runtime.AnalysisRuntime]:
        """One process's runtime; with ``store=False``, one that keeps nothing between processes."""
        with self.monkeypatch.context() as patch:
            if not store:
                patch.setattr(fact_store, "shared", lambda repo_root=None: fact_store.NO_STORE)
            yield self.runtime(store=store)
        fact_store.close_shared()

    def check(self, *files: str, store: bool = True) -> Result:
        with self.process(store=store) as runtime:
            return run_check(runtime, *files)

    def uncached(self, *files: str) -> Result:
        return self.check(*files, store=False)

    def counted(self, run: Callable[[], Any]) -> Counts:
        """What ``run`` computed."""
        self.counts = Counts()
        try:
            run()
            return self.counts
        finally:
            self.counts = Counts()


def run_check(runtime: analysis_runtime.AnalysisRuntime, *files: str) -> Result:
    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(runtime, out, err, as_json=True, files=list(files) or None)
    return Result(code, out.getvalue(), err.getvalue())


BACKEND_LAYOUT = E2E_LAYOUT.split("[frontend]")[0]


def make_checkout(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str] | dict[str, str | bytes] | None = None,
    *,
    layout: str = E2E_LAYOUT,
) -> Checkout:
    """``files`` (default ``FILES``) and a config of ``layout`` and the docs tables, written and added to the index."""
    checkout = Checkout(root, monkeypatch)
    for rel, text in {**(files or FILES), CONFIG_FILE: config_toml(layout)}.items():
        checkout.write(rel, text)
    git(root, "init", "-q")
    git(root, "add", "-A")
    count(checkout, monkeypatch)
    return checkout


def count(checkout: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    def counting(module: Any, name: str, counter: str) -> None:
        real = getattr(module, name)

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            setattr(checkout.counts, counter, getattr(checkout.counts, counter) + 1)
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapped)

    counting(code_words, "_words_from_bytes", "code_words")
    counting(markdown_facts, "doc_facts_from_bytes", "doc_facts")
    counting(symbol_resolve, "index_python_module", "python_indexes")
    counting(py_index, "index_python_module", "python_indexes")
    universe = {symbol_resolve.PY_FACTS.extractor, code_words.PYTHON_WORDS.extractor, code_words.PLAIN_WORDS.extractor}
    load = fact_store.Fact.load

    def typed_load(fact: fact_store.Fact[object], store: fact_store.FactStore, content: str) -> object:
        found = load(fact, store, content)
        if found is not None and (fact.extractor in universe or fact.extractor.startswith("ts_facts.")):
            checkout.counts.typed_rows += 1
        return found

    monkeypatch.setattr(fact_store.Fact, "load", typed_load)
