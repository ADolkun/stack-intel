"""A git checkout analyzed by the real analyzers, for the tests of what the
fact store may and may not change: each ``Checkout.check`` is one process's
``doc-check --json`` (a new runtime), and ``Counts`` says what that run had to
compute."""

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

from stack_intel import analysis_runtime, code_words, doc_check, fact_store, markdown_facts, symbol_resolve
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

    def write(self, rel: str, text: str) -> None:
        """Each edit gets a later mtime than the last, still far in the past, so no stamp is racy."""
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.edits += 1
        os.utime(path, (OLD + self.edits, OLD + self.edits))

    def runtime(self, *, store: bool = True) -> analysis_runtime.AnalysisRuntime:
        counts = self.counts
        real = analysis_runtime.Analyzers.real()

        def build_backend_model(*args: Any) -> Any:
            counts.backend_models += 1
            return real.build_backend_model(*args)

        def build_di(model: Any) -> dict:
            counts.di_builds += 1
            return real.build_di(model)

        analyzers = analysis_runtime.Analyzers(build_backend_model=build_backend_model, build_di=build_di)
        return analysis_runtime.AnalysisRuntime(
            self.root,
            ConfigFile.locate(self.root),
            [],
            find_toolchain=lambda root: self.toolchain or toolchain(root, available=False),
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
    root: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str] | None = None, *, layout: str = E2E_LAYOUT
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
