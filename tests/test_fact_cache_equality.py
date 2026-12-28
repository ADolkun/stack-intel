"""A report built from stored facts is the report built without them, byte for
byte: cold, warm, after the store is lost, and after each kind of change to
the checkout. The scoped report gives each doc what the full report gives it.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest
from fact_cache_repo import (
    BACKEND_LAYOUT,
    EXTRA,
    FILES,
    ITEMS,
    MAIN,
    ODD_FILES,
    ODD_LINKS,
    OUTSIDE,
    TOOL,
    TWIN,
    Checkout,
    Result,
    git,
    make_checkout,
    run_check,
)
from fixture_repo import hermetic_git
from mcp_fixtures import CONFIG_FILE, E2E_LAYOUT, config_toml

from stack_intel import (
    agent_card,
    analysis_runtime,
    doc_check,
    doc_impact_facts,
    doc_regions,
    fact_store,
    repo_files,
    router_facts,
    tool_answers,
    ts_bridge,
)
from stack_intel import server as mcp_server
from stack_intel.doc_report import DocReport

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

ITEMS_FILE = "backend/service_backend/api/items.py"
EXTRA_FILE = "backend/service_backend/api/extra.py"
BASE_FINDINGS = [("AGENTS.md", "path"), ("docs/notes.md", "path")]
MORE_ROUTER = EXTRA.replace("/extra", "/more")
MAIN_WITH_MORE = (
    MAIN + "from service_backend.api.more import router as more_router\n\napp.include_router(more_router)\n"
)
SCOPED_DOCS = ["docs/a.md", "docs/b.md", "docs/notes.md", "docs/README.md", "AGENTS.md"]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    hermetic_git(monkeypatch, tmp_path / "home")
    return make_checkout(tmp_path / "repo", monkeypatch)


def findings(result: Result) -> list[tuple[str, str]]:
    return [(row["file"], row["kind"]) for row in json.loads(result.out)["findings"]]


def stored_extractors() -> set[str]:
    fact_store.close_shared()
    db = sqlite3.connect(fact_store.default_path())
    try:
        return {row[0].split(" ")[0] for row in db.execute("SELECT DISTINCT extractor FROM facts")}
    finally:
        db.close()


def test_the_counter_sees_the_python_indexer_a_code_delta_runs(checkout: Checkout) -> None:
    counts = checkout.counted(lambda: doc_impact_facts.python_file("a.py", b"x = 1\n"))
    assert counts.python_indexes == 1


def test_the_fixture_has_findings_of_each_kind_and_stores_every_fact(checkout: Checkout) -> None:
    result = checkout.check()
    assert result.code == 1, result.err
    assert findings(result) == BASE_FINDINGS
    assert stored_extractors() == {
        "analysis_runtime.doc_di_rows",
        "code_words.group_words",
        "code_words.plain_words",
        "code_words.python_words",
        "doc_refs.command_parts",
        "doc_refs.commands",
        "markdown_facts.doc_facts",
        "router_facts.module_analysis",
        "router_facts.module_summary",
        "router_facts.module_words",
        "symbol_resolve.index_python_file",
    }


def test_cold_warm_and_uncached_reports_are_the_same_bytes(checkout: Checkout) -> None:
    reference = checkout.uncached()
    cold = checkout.check()
    results: list[Result] = []
    warm_counts = checkout.counted(lambda: results.append(checkout.check()))
    assert (cold.code, cold.out, cold.err) == (reference.code, reference.out, reference.err)
    assert (results[0].code, results[0].out, results[0].err) == (reference.code, reference.out, reference.err)
    assert (warm_counts.extractors, warm_counts.backend_models, warm_counts.di_builds) == (0, 0, 0)


def test_a_lost_store_changes_nothing(checkout: Checkout) -> None:
    cold = checkout.check()
    fact_store.default_path().unlink()
    assert checkout.check().out == cold.out
    assert checkout.check().out == cold.out


def test_a_damaged_store_changes_nothing(checkout: Checkout) -> None:
    cold = checkout.check()
    path = fact_store.default_path()
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    with path.open("r+b") as handle:
        handle.truncate(path.stat().st_size // 2)
    assert checkout.check().out == cold.out
    assert checkout.check().out == cold.out


def test_rows_swapped_between_files_change_nothing(checkout: Checkout) -> None:
    """One file's stored facts under another file's key: the checksum covers the key, so both are misses.
    Rows of one reader are swapped whatever its parameters (after a space: a module's name and flag). A
    reader's only row has nothing to swap with and is deleted, so the readers behind it are reached: without
    the docs check's route row, the backend is built from the swapped router rows.
    """
    cold = checkout.check()
    fact_store.close_shared()
    db = sqlite3.connect(fact_store.default_path())
    swapped = set()
    for reader in stored_extractors():
        values = db.execute(
            "SELECT rowid, value FROM facts WHERE extractor = ? OR extractor LIKE ? ORDER BY content",
            (reader, reader + " %"),
        )
        rowids, texts = zip(*values.fetchall(), strict=True)
        if len(rowids) == 1:
            db.execute("DELETE FROM facts WHERE rowid = ?", rowids)
            continue
        swapped.add(reader)
        for rowid, text in zip(rowids, texts[1:] + texts[:1], strict=True):
            db.execute("UPDATE facts SET value = ? WHERE rowid = ?", (text, rowid))
    db.commit()
    db.close()
    assert {router_facts.SUMMARY, router_facts.ANALYSIS} <= swapped
    outs: list[str] = []
    counts = checkout.counted(lambda: outs.append(checkout.check().out))
    assert outs == [cold.out]
    assert counts.backend_models == 1


def changes(checkout: Checkout) -> dict[str, Any]:
    """Each change with a finding it must cause (None: the report changes some other way)."""
    root = checkout.root

    def edit_router() -> None:
        checkout.write(EXTRA_FILE, EXTRA.replace('"/ping"', '"/pong"'))

    def delete_router() -> None:
        (root / EXTRA_FILE).unlink()

    def add_untracked_router() -> None:
        # A route of a file git does not track is not a route of the checkout CI sees, nor is its
        # mention a finding: the work tree serves it.
        checkout.write("backend/service_backend/api/more.py", MORE_ROUTER)
        checkout.write("backend/service_backend/main.py", MAIN_WITH_MORE)
        checkout.write("docs/b.md", (root / "docs/b.md").read_text(encoding="utf-8") + "\nAlso `GET /more/ping`.\n")

    def move_router() -> None:
        git(root, "mv", ITEMS_FILE, "backend/service_backend/api/things.py")

    def move_router_and_its_import() -> None:
        git(root, "mv", ITEMS_FILE, "backend/service_backend/api/things.py")
        checkout.write("backend/service_backend/main.py", MAIN.replace("api.items", "api.things"))

    def rename_route() -> None:
        checkout.write(ITEMS_FILE, ITEMS.replace('"/{item_id}"', '"/{item_id}/now"'))

    def rename_symbol() -> None:
        checkout.write(ITEMS_FILE, ITEMS.replace("list_items", "all_items"))

    def rename_attribute_outside_the_backend() -> None:
        checkout.write("tools/report.py", TOOL.replace("loaded_at", "read_at"))

    def edit_doc() -> None:
        checkout.write("docs/b.md", "# Reference\n\n## Another part\n")

    def change_backend_config() -> None:
        config = (root / CONFIG_FILE).read_text(encoding="utf-8")
        checkout.write(
            CONFIG_FILE, config.replace('app = "service_backend.main:app"', 'app = "service_backend.main:nope"')
        )

    return {
        "edit-router": (edit_router, ("docs/a.md", "route")),
        # `main.py` still includes the deleted router, so the include is a gap and the mention is not_checked.
        "delete-router": (delete_router, None),
        "add-untracked-router": (add_untracked_router, None),
        "move-router": (move_router, ("docs/a.md", "path")),
        "move-router-and-import": (move_router_and_its_import, ("docs/a.md", "path")),
        "rename-route": (rename_route, ("docs/a.md", "route")),
        "rename-symbol": (rename_symbol, None),
        "rename-attribute-outside-backend": (rename_attribute_outside_the_backend, None),
        "edit-doc": (edit_doc, ("docs/a.md", "link")),
        "change-backend-config": (change_backend_config, None),
    }


CHANGES = [
    "edit-router",
    "delete-router",
    "add-untracked-router",
    "move-router",
    "move-router-and-import",
    "rename-route",
    "rename-symbol",
    "rename-attribute-outside-backend",
    "edit-doc",
    "change-backend-config",
]


@pytest.mark.parametrize("name", CHANGES)
def test_after_a_change_the_warm_report_is_the_uncached_one(checkout: Checkout, name: str) -> None:
    change, expected = changes(checkout)[name]
    before = checkout.check()
    assert checkout.check().out == before.out
    change()
    after = checkout.check()
    reference = checkout.uncached()
    assert (after.code, after.out) == (reference.code, reference.out), after.err
    assert after.out != before.out
    if expected is not None:
        assert expected in findings(after)
        assert expected not in findings(before)
    assert checkout.check().out == reference.out


@pytest.mark.parametrize("name", CHANGES)
def test_a_server_sees_each_change_too(checkout: Checkout, name: str) -> None:
    """One long-lived runtime, which also keeps the last full report in memory."""
    change, _ = changes(checkout)[name]
    with checkout.process() as runtime:
        before = run_check(runtime)
        assert run_check(runtime).out == before.out
        change()
        after = run_check(runtime)
    assert after.out == checkout.uncached().out
    assert after.out != before.out


def test_tracking_an_untracked_router_adds_its_routes(checkout: Checkout) -> None:
    """Nothing the backend model reads changes, only what git lists: the
    stored DI rows are the same and the report is not.
    """
    changes(checkout)["add-untracked-router"][0]()
    with checkout.process() as server:
        untracked = checkout.check()
        assert run_check(server).out == untracked.out
        assert findings(untracked) == BASE_FINDINGS
        limitations = json.loads(untracked.out)["analysis_limitations"]
        assert [lim["file"] for lim in limitations if lim["kind"] == "untracked_code_file"] == [
            "backend/service_backend/api/more.py"
        ]
        git(checkout.root, "add", "-A")
        tracked: list[Result] = []
        counts = checkout.counted(lambda: tracked.append(checkout.check()))
        assert counts.di_builds == 0
        assert findings(tracked[0]) == BASE_FINDINGS
        assert tracked[0].out != untracked.out
        assert tracked[0].out == checkout.uncached().out
        assert run_check(server).out == tracked[0].out


def test_a_server_returns_the_kept_report_while_nothing_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, layout=BACKEND_LAYOUT)
    git(checkout.root, "commit", "-q", "-m", "all")
    with checkout.process() as runtime:
        first = runtime.get_doc_report()
        assert runtime.get_doc_report() is first
        checkout.write("docs/notes.md", "# Notes\n")
        second = runtime.get_doc_report()
        assert second is not first
        assert runtime.get_doc_report() is second
        # History answers come from HEAD, so a commit ends the kept report though no file changed.
        git(checkout.root, "commit", "-q", "-a", "-m", "notes")
        third = runtime.get_doc_report()
        assert third is not second
        assert third.report == second.report


def test_a_report_that_lacks_the_frontend_is_not_kept(checkout: Checkout) -> None:
    with checkout.process() as runtime:
        first = runtime.get_doc_report()
        assert first.frontend_problems
        assert runtime.get_doc_report() is not first


def route_digest(checkout: Checkout) -> str | None:
    with checkout.process() as runtime:
        config = runtime.config("doc_refs")
        files = runtime._repo_files("doc_refs")
        return analysis_runtime.route_inputs(runtime.repo_root, config.require_backend(), files.files, 0).digest


def test_the_route_digest_follows_untracked_files_renames_and_the_backend_table(checkout: Checkout) -> None:
    seen = [route_digest(checkout)]
    assert seen[0] is not None
    assert route_digest(checkout) == seen[0]

    def changed() -> bool:
        seen.append(route_digest(checkout))
        return seen[-1] is not None and seen[-1] not in seen[:-1]

    checkout.write("backend/service_backend/api/new_untracked.py", "X = 1\n")
    assert changed()
    git(checkout.root, "mv", ITEMS_FILE, "backend/service_backend/api/things.py")
    assert changed()
    checkout.write("backend/pyproject.toml", "[project]\nname = 'service-backend'\n")
    assert changed()
    config = (checkout.root / CONFIG_FILE).read_text(encoding="utf-8")
    checkout.write(
        CONFIG_FILE, config.replace('package = "service_backend"', 'package = "service_backend"\nlock = "uv.lock"')
    )
    assert changed()
    checkout.write("uv.lock", "version = 1\n")
    assert changed()


def test_the_route_digest_ignores_what_the_backend_model_does_not_read(checkout: Checkout) -> None:
    before = route_digest(checkout)
    checkout.write("docs/a.md", "# Guide\n")
    checkout.write("frontend/src/app.ts", "export {};\n")
    checkout.write(".gitignore", "ignored/\n")
    checkout.write("backend/service_backend/ignored/mod.py", "X = 1\n")
    assert route_digest(checkout) == before


LOCK = 'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.115.0"\n'


def with_lock(checkout: Checkout) -> Path:
    config = (checkout.root / CONFIG_FILE).read_text(encoding="utf-8")
    checkout.write(
        CONFIG_FILE, config.replace('package = "service_backend"', 'package = "service_backend"\nlock = "uv.lock"')
    )
    return checkout.root / "uv.lock"


@pytest.mark.os_dependent
def test_the_route_digest_reads_the_lock_as_the_model_does(checkout: Checkout, tmp_path: Path) -> None:
    """A lock the model refuses (a symlink out of the repository) or cannot
    read is neither the file's content nor an absent file.
    """
    lock = with_lock(checkout)
    outside = tmp_path / "outside.lock"
    outside.write_text(LOCK, encoding="utf-8")
    states = {"absent": route_digest(checkout)}
    lock.symlink_to(outside)
    states["a symlink out of the repository"] = route_digest(checkout)
    lock.unlink()
    lock.symlink_to(checkout.root / "nowhere")
    states["a dangling symlink"] = route_digest(checkout)
    lock.unlink()
    checkout.write("uv.lock", LOCK)
    states["a regular file"] = route_digest(checkout)
    lock.chmod(0)
    try:
        states["unreadable"] = route_digest(checkout)
    finally:
        lock.chmod(0o644)
    lock.unlink()
    lock.mkdir()
    states["a directory"] = route_digest(checkout)
    assert None not in states.values()
    assert len(set(states.values())) == len(states), states


@pytest.mark.os_dependent
def test_a_lock_symlinked_out_of_the_repository_then_made_a_file_is_read_again(
    checkout: Checkout, tmp_path: Path
) -> None:
    lock = with_lock(checkout)
    outside = tmp_path / "outside.lock"
    outside.write_text(LOCK, encoding="utf-8")
    lock.symlink_to(outside)
    git(checkout.root, "add", "-A")
    linked = checkout.check()
    assert linked.out == checkout.uncached().out
    assert checkout.check().out == linked.out
    lock.unlink()
    checkout.write("uv.lock", LOCK)
    git(checkout.root, "add", "-A")
    builds = checkout.counted(checkout.check)
    assert builds.di_builds == 1
    assert checkout.check().out == checkout.uncached().out


def test_di_rows_with_a_diagnostic_are_not_stored(checkout: Checkout) -> None:
    checkout.write(ITEMS_FILE, "def broken(:\n")
    first = checkout.counted(checkout.check)
    second = checkout.counted(checkout.check)
    assert (first.di_builds, second.di_builds) == (1, 1)


def doc_di(runtime: analysis_runtime.AnalysisRuntime) -> tuple[dict[str, object], dict[str, object]]:
    """The rows the docs check gets, and the DI result they are taken from."""
    config = runtime.config("doc_refs")
    visible = runtime._repo_files("doc_refs").files
    return dict(runtime._doc_di(config, visible)), runtime._get_di(visible)


def test_stored_di_rows_are_what_the_build_returned(checkout: Checkout) -> None:
    with checkout.process(store=False) as runtime:
        rows, raw = doc_di(runtime)
    assert rows == {name: raw[name] for name in analysis_runtime._NO_DI}
    assert rows["routes"]
    with checkout.process() as runtime:
        assert doc_di(runtime)[0] == rows
    with checkout.process() as runtime:
        config = runtime.config("doc_refs")
        visible = runtime._repo_files("doc_refs").files
        stored: list[object] = []
        counts = checkout.counted(lambda: stored.append(runtime._doc_di(config, visible)))
    assert (counts.backend_models, counts.di_builds) == (0, 0)
    assert stored == [rows]


def _route_rows() -> int:
    fact_store.close_shared()
    db = sqlite3.connect(fact_store.default_path())
    try:
        return db.execute("SELECT COUNT(*) FROM facts WHERE extractor = ?", (analysis_runtime.DOC_DI_ROWS,)).fetchone()[
            0
        ]
    finally:
        db.close()


def _check_with(checkout: Checkout, before_build: Callable[[], None], after_build: Callable[[], None]) -> None:
    """One docs check whose DI build runs between ``before_build`` and ``after_build``."""
    real = analysis_runtime.AnalysisRuntime._get_di

    def get_di(runtime: analysis_runtime.AnalysisRuntime, visible: Any) -> dict[str, object]:
        before_build()
        try:
            return real(runtime, visible)
        finally:
            after_build()

    with checkout.monkeypatch.context() as patch:
        patch.setattr(analysis_runtime.AnalysisRuntime, "_get_di", get_di)
        checkout.check()


def test_no_route_rows_when_a_source_is_edited_and_put_back_while_the_docs_check_builds(
    checkout: Checkout,
) -> None:
    original = (checkout.root / EXTRA_FILE).read_text(encoding="utf-8")
    _check_with(
        checkout,
        lambda: checkout.write(EXTRA_FILE, original.replace('"/ping"', '"/pong"')),
        lambda: checkout.write(EXTRA_FILE, original),
    )
    assert _route_rows() == 0
    assert checkout.check().out == checkout.uncached().out


def test_no_route_rows_when_a_source_changes_under_the_same_stamp_while_the_docs_check_builds(
    checkout: Checkout,
) -> None:
    """Same size, and the mtime put back: only the content shows the build read other bytes."""
    path = checkout.root / EXTRA_FILE
    stamp = path.stat()
    edited = path.read_text(encoding="utf-8").replace('"/ping"', '"/pong"')
    assert len(edited) == stamp.st_size

    def edit() -> None:
        path.write_text(edited, encoding="utf-8")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    _check_with(checkout, edit, lambda: None)
    assert _route_rows() == 0
    assert checkout.check().out == checkout.uncached().out


def test_route_rows_of_a_file_just_written_are_kept_when_the_build_read_it(checkout: Checkout) -> None:
    os.utime(checkout.root / EXTRA_FILE)
    first = checkout.check()
    results: list[Result] = []
    counts = checkout.counted(lambda: results.append(checkout.check()))
    assert (counts.backend_models, counts.di_builds) == (0, 0)
    reference = checkout.uncached()
    assert first.out == reference.out
    assert results[0].out == reference.out


def test_no_route_rows_when_a_file_just_written_is_edited_and_put_back_under_one_stamp(checkout: Checkout) -> None:
    """As under a file clock too coarse to show either write: only the bytes the build read show them."""
    path = checkout.root / EXTRA_FILE
    os.utime(path)
    stamp = path.stat()
    original = path.read_text(encoding="utf-8")

    def write(text: str) -> None:
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    _check_with(checkout, lambda: write(original.replace('"/ping"', '"/pong"')), lambda: write(original))
    assert _route_rows() == 0
    assert checkout.check().out == checkout.uncached().out


def test_no_route_rows_when_the_config_changes_while_the_docs_check_builds(checkout: Checkout) -> None:
    """The build reads the config again, so it may build from a newer ``[backend]`` table than the key holds."""
    original = (checkout.root / CONFIG_FILE).read_text(encoding="utf-8")
    edited = original.replace('app = "service_backend.main:app"', 'app = "service_backend.api.extra:router"')
    assert edited != original
    _check_with(checkout, lambda: checkout.write(CONFIG_FILE, edited), lambda: None)
    checkout.write(CONFIG_FILE, original)
    assert _route_rows() == 0
    assert checkout.check().out == checkout.uncached().out


APP_LINE = 'app = "service_backend.main:app"'
OTHER_APP_LINE = 'app = "service_backend.api.extra:router"'


@contextlib.contextmanager
def _config_edited_by_the_version_check(checkout: Checkout) -> Generator[None]:
    """``runtime_compatible``, which ``keep_going`` asks before the routes, reads the config again;
    the first call writes another ``app`` first, so the report goes on with a config read after its own.
    """
    config = checkout.root / CONFIG_FILE
    original = config.read_text(encoding="utf-8")
    assert APP_LINE in original
    real = analysis_runtime.AnalysisRuntime.runtime_compatible
    calls: list[None] = []

    def compatible(runtime: analysis_runtime.AnalysisRuntime) -> bool:
        if not calls:
            calls.append(None)
            checkout.write(CONFIG_FILE, original.replace(APP_LINE, OTHER_APP_LINE))
        return real(runtime)

    with checkout.monkeypatch.context() as patch:
        patch.setattr(analysis_runtime.AnalysisRuntime, "runtime_compatible", compatible)
        yield
    assert calls


def test_no_route_rows_when_the_config_is_read_again_before_the_docs_check_builds(checkout: Checkout) -> None:
    original = (checkout.root / CONFIG_FILE).read_text(encoding="utf-8")
    with _config_edited_by_the_version_check(checkout), checkout.process() as runtime:
        runtime.get_doc_report(keep_going=True)
    checkout.write(CONFIG_FILE, original)
    assert _route_rows() == 0
    assert checkout.check().out == checkout.uncached().out


def test_no_kept_report_from_a_config_read_again_while_it_was_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The config put back with its bytes and its stamp: a report kept from the other one would be returned."""
    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, layout=BACKEND_LAYOUT)
    git(checkout.root, "commit", "-q", "-m", "all")
    config = checkout.root / CONFIG_FILE
    original, stamp = config.read_bytes(), config.stat()
    with checkout.process(store=False) as runtime:
        expected = runtime.get_doc_report().report
        assert runtime._kept_report is not None, "a report this checkout gives is kept"
    with checkout.process(store=False) as runtime:
        with _config_edited_by_the_version_check(checkout):
            assert runtime.get_doc_report(keep_going=True).report != expected
        config.write_bytes(original)
        os.utime(config, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert runtime.get_doc_report().report == expected


@pytest.mark.parametrize("docs", [[doc] for doc in SCOPED_DOCS] + [SCOPED_DOCS[:2], SCOPED_DOCS], ids=str)
def test_a_scoped_report_gives_each_doc_what_the_full_report_gives_it(checkout: Checkout, docs: list[str]) -> None:
    with checkout.process(store=False) as runtime:
        full = runtime.get_doc_report().report
    for store in (False, True, True):
        with checkout.process(store=store) as runtime:
            scoped = runtime.get_doc_report(docs).report
        assert scoped.only == frozenset(docs)
        assert set(scoped.docs) == set(docs) & set(full.docs)
        for doc in scoped.docs:
            assert scoped.docs[doc] == full.docs[doc]
        assert scoped.config == full.config


def test_a_scoped_check_prints_the_full_checks_findings_for_those_files(checkout: Checkout) -> None:
    full = json.loads(checkout.check().out)["findings"]
    assert {row["file"] for row in full} == {"AGENTS.md", "docs/notes.md"}
    for docs in ([doc] for doc in SCOPED_DOCS):
        scoped = checkout.check(*docs)
        assert json.loads(scoped.out)["findings"] == [row for row in full if row["file"] in docs]
        assert scoped.code == (1 if any(row["file"] in docs for row in full) else 0)


PLAIN_DOCS = {
    "docs/plain.md": "# Plain\n\nNo code is named here. See [the guide](a.md) and [nothing](gone.md).\n",
    "docs/empty.md": "",
    "docs/paths.md": "# Paths\n\nOnly files: `backend/service_backend/main.py` and `backend/gone_file.py`.\n",
}


@pytest.mark.parametrize("doc", sorted(PLAIN_DOCS))
def test_a_doc_without_a_symbol_span_is_checked_without_the_symbol_table(checkout: Checkout, doc: str) -> None:
    for rel, text in PLAIN_DOCS.items():
        checkout.write(rel, text)
    git(checkout.root, "add", "-A")
    with checkout.process(store=False) as runtime:
        full = runtime.get_doc_report().report
    assert "symbols" in full.docs[doc].checks
    with checkout.process(store=False) as runtime:
        loaded: list[DocReport] = []
        counts = checkout.counted(lambda: loaded.append(runtime.get_doc_report([doc]).report))
    assert loaded[0].docs[doc] == full.docs[doc]
    assert (counts.python_indexes, counts.code_words, counts.backend_models) == (0, 0, 0)
    assert loaded[0].symbols == ()
    with checkout.process(store=False) as runtime:
        counts = checkout.counted(lambda: runtime.get_doc_report(["docs/b.md"]))
    assert counts.python_indexes > 0


def test_a_scoped_check_gives_a_file_claim_the_symbol_table_its_fix_names(checkout: Checkout) -> None:
    doc = "docs/claims.md"
    checkout.write(
        doc,
        "# Claims\n\n`backend/service_backend/api/extra.py::delete_item` and "
        "`backend/service_backend/api/extra.py::ItemStore.load`.\n",
    )
    git(checkout.root, "add", "-A")
    with checkout.process(store=False) as runtime:
        full = runtime.get_doc_report().report
    claims = [ref for ref in full.docs[doc].references if ref.kind == "file_claim"]
    assert [(ref.status, bool(ref.defined_in)) for ref in claims] == [("wrong_file", True), ("wrong_file", True)]
    with checkout.process(store=False) as runtime:
        scoped = runtime.get_doc_report([doc]).report
    assert scoped.docs[doc] == full.docs[doc]
    assert scoped.symbols != ()


def test_a_scoped_check_names_a_file_that_is_not_checked(checkout: Checkout) -> None:
    result = checkout.check("backend/service_backend/main.py", "docs/notes.md")
    assert "backend/service_backend/main.py is not a checked doc or agent file; skipped" in result.err
    assert findings(result) == [("docs/notes.md", "path")]


@pytest.mark.os_dependent
def test_files_arguments_become_repository_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "docs" / "deep").mkdir(parents=True)
    (tmp_path / "link").symlink_to(repo, target_is_directory=True)
    outside = tmp_path / "other.md"

    def relative(*paths: str, cwd: Path = repo) -> list[str]:
        return doc_check.repo_relative(paths, repo, cwd)

    assert relative("docs/a.md", "./AGENTS.md", "docs/a.md") == ["docs/a.md", "AGENTS.md"]
    assert relative("a.md", "../README.md", "deep/x.md", cwd=repo / "docs") == [
        "docs/a.md",
        "README.md",
        "docs/deep/x.md",
    ]
    assert relative(str(repo / "docs" / "a.md")) == ["docs/a.md"]
    assert relative("docs/a.md", cwd=tmp_path / "link") == ["docs/a.md"]
    assert relative(str(outside), "../other.md") == [str(outside)]
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "docs").mkdir(parents=True)
    assert relative("docs/a.md", "AGENTS.md", cwd=elsewhere) == [
        str(elsewhere / "docs" / "a.md"),
        str(elsewhere / "AGENTS.md"),
    ]


def test_files_named_from_outside_the_repository_are_not_the_repositorys_own(
    checkout: Checkout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from stack_intel import cli

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    code = cli.main(["doc-check", "--repo-root", str(checkout.root), "--files", "docs/notes.md", "AGENTS.md"])
    captured = capsys.readouterr()
    assert (code, captured.out) == (0, "")
    for name in ("docs/notes.md", "AGENTS.md"):
        assert f"{elsewhere / name} is not a checked doc or agent file; skipped" in captured.err
    code = cli.main(["doc-check", "--repo-root", str(checkout.root), "--files", str(checkout.root / "AGENTS.md")])
    assert code == 1
    assert "AGENTS.md:" in capsys.readouterr().out


def working_tree(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if ".git" not in path.parts)


def test_the_command_line_takes_files_from_the_working_directory(checkout: Checkout) -> None:
    def run_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != ts_bridge.TS_DIR_ENV}
        env[ts_bridge.CACHE_ENV] = str(checkout.root.parent / "cache")
        command = [sys.executable, "-c", "from stack_intel.cli import main; raise SystemExit(main())", "doc-check"]
        return subprocess.run(
            [*command, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            env=env,
            check=False,
        )

    before = working_tree(checkout.root)
    full = run_cli("--json", cwd=checkout.root)
    assert full.returncode == 1, full.stderr
    rows = json.loads(full.stdout)["findings"]
    scoped = run_cli(
        "--json", "--files", "notes.md", "a.md", "../backend/service_backend/main.py", cwd=checkout.root / "docs"
    )
    assert scoped.returncode == 1, scoped.stderr
    assert json.loads(scoped.stdout)["findings"] == [row for row in rows if row["file"] == "docs/notes.md"]
    assert "backend/service_backend/main.py is not a checked doc or agent file; skipped" in scoped.stderr
    clean = run_cli("--files", "docs/a.md", cwd=checkout.root)
    assert (clean.returncode, clean.stdout) == (0, ""), clean.stderr
    # The cache directory, and nothing in the checkout, holds what the runs kept.
    assert (checkout.root.parent / "cache" / fact_store.FILE_NAME).is_file()
    assert working_tree(checkout.root) == before


def test_status_says_when_the_store_was_reset(checkout: Checkout) -> None:
    from stack_intel import presenters

    checkout.check()
    with checkout.process() as runtime:
        run_check(runtime)
        block = runtime.status().cache["fact_store"]
        assert (block["state"], block["resets"], block["path"]) == ("ok", 0, str(fact_store.default_path()))
        assert block["hits"] > 0
        assert "Fact store" not in presenters.status(runtime.status()).text
    fact_store.default_path().write_bytes(b"not a database" * 100)
    with checkout.process() as runtime:
        assert run_check(runtime).out == checkout.uncached().out
        assert runtime.status().cache["fact_store"]["resets"] == 1
        assert "was corrupt and was started again" in presenters.status(runtime.status()).text


def with_generated_text(checkout: Checkout) -> None:
    """A routing region in ``AGENTS.md`` and the session card, both holding what is generated now."""
    with checkout.process(store=False) as runtime:
        generated = agent_card.generated(
            runtime.config("doc_refs"),
            python=repo_files.has_python(checkout.root),
            protocols=repo_files.has_protocols(checkout.root),
        )
    body = generated.body(agent_card.ROUTING_KIND)
    card = generated.file(agent_card.CARD_SESSION)
    assert body is not None
    assert card is not None
    agents = (checkout.root / "AGENTS.md").read_text(encoding="utf-8")
    checkout.write("AGENTS.md", agents + "\n" + doc_regions.wrap(agent_card.ROUTING_KIND, body))
    checkout.write(agent_card.CARD_SESSION, card)
    git(checkout.root, "add", "-A")


def change_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a change to the capability registry does: other generated text for the same config."""
    real = agent_card.generated

    def generated(config: Any, **options: Any) -> doc_regions.Generated:
        now = real(config, **options)
        return dataclasses.replace(
            now,
            regions=tuple((kind, body + "\n- another capability") for kind, body in now.regions),
            files=tuple((rel, text + "\nanother capability\n") for rel, text in now.files),
        )

    monkeypatch.setattr(agent_card, "generated", generated)


STALE = [("AGENTS.md", "region"), (agent_card.CARD_SESSION, "region")]


def test_stored_facts_never_serve_generated_text_of_an_older_registry(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_generated_text(checkout)
    cold = checkout.check()
    assert findings(cold) == BASE_FINDINGS
    assert checkout.check().out == cold.out == checkout.uncached().out
    change_the_registry(monkeypatch)
    warm = checkout.check()
    assert warm.out == checkout.uncached().out
    assert sorted(findings(warm)) == sorted(BASE_FINDINGS + STALE)
    assert findings(checkout.check("AGENTS.md")) == [("AGENTS.md", "path"), ("AGENTS.md", "region")]
    assert findings(checkout.check(agent_card.CARD_SESSION)) == [(agent_card.CARD_SESSION, "region")]
    assert findings(checkout.check("docs/notes.md")) == [("docs/notes.md", "path")]


def test_a_server_does_not_keep_a_report_of_an_older_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, layout=BACKEND_LAYOUT)
    with_generated_text(checkout)
    git(checkout.root, "commit", "-q", "-m", "all")
    with checkout.process() as runtime:
        first = runtime.get_doc_report()
        assert runtime.get_doc_report() is first
        before = run_check(runtime)
        change_the_registry(monkeypatch)
        after = run_check(runtime)
    assert findings(before) == BASE_FINDINGS
    assert sorted(findings(after)) == sorted(BASE_FINDINGS + STALE)
    assert after.out == checkout.uncached().out


def test_a_marker_problem_is_read_from_the_store_as_it_was_computed(checkout: Checkout) -> None:
    agents = (checkout.root / "AGENTS.md").read_text(encoding="utf-8")
    checkout.write(
        "AGENTS.md", agents + "\n<!-- stack-intel:begin nosuchkind -->\n<!-- stack-intel:end nosuchkind -->\n"
    )
    cold = checkout.check()
    counts = checkout.counted(checkout.check)
    assert counts.doc_facts == 0
    assert ("AGENTS.md", "region") in findings(cold)
    assert checkout.check().out == cold.out == checkout.uncached().out


def test_one_check_asks_git_for_the_file_list_once(checkout: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    listings: list[Path] = []
    real = repo_files._list_repo_files

    def listing(root: Path) -> repo_files.RepoFiles:
        listings.append(root)
        return real(root)

    monkeypatch.setattr(repo_files, "_list_repo_files", listing)
    checkout.check("AGENTS.md")
    assert listings == [checkout.root]
    checkout.check()
    assert listings == [checkout.root] * 2
    with checkout.process() as runtime:
        runtime.get_doc_report()
        runtime.get_agent_report()
    assert len(listings) > 3, "outside one check every caller lists again"


def test_a_cache_directory_inside_the_checkout_leaves_it_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stack_intel import presenters

    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, layout=BACKEND_LAYOUT)
    git(checkout.root, "commit", "-q", "-m", "all")
    reference = checkout.uncached()
    monkeypatch.setattr(fact_store, "default_path", lambda: checkout.root / ".cache" / fact_store.FILE_NAME)
    before = working_tree(checkout.root)
    with checkout.process() as runtime:
        assert run_check(runtime).out == reference.out
        first = runtime.get_doc_report()
        assert runtime.get_doc_report() is first, "nothing was written, so the kept report holds"
        status = runtime.status()
    assert working_tree(checkout.root) == before
    block = status.cache["fact_store"]
    assert (block["state"], block["written"]) == ("off", 0)
    assert "is inside the repository" in block["reason"]
    assert "Fact store:     off for this process (the cache directory" in presenters.status(status).text


def test_another_threads_listing_is_its_own(checkout: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared listing belongs to the check's own call chain: a thread that
    lists meanwhile asks git itself, and so sees a file written since.
    """
    listings: list[str] = []
    real = repo_files._list_repo_files

    def listing(root: Path) -> repo_files.RepoFiles:
        listings.append(threading.current_thread().name)
        return real(root)

    monkeypatch.setattr(repo_files, "_list_repo_files", listing)
    with repo_files.one_listing():
        first = repo_files.list_repo_files(checkout.root)
        (checkout.root / "new.txt").write_text("", encoding="utf-8")
        assert repo_files.list_repo_files(checkout.root) is first
        seen: list[repo_files.RepoFiles] = []
        other = threading.Thread(target=lambda: seen.append(repo_files.list_repo_files(checkout.root)), name="other")
        other.start()
        other.join()
        shared: list[repo_files.RepoFiles] = []
        run = contextvars.copy_context().run
        worker = threading.Thread(target=run, args=(lambda: shared.append(repo_files.list_repo_files(checkout.root)),))
        worker.start()
        worker.join()
    assert "new.txt" in seen[0].files
    assert "new.txt" not in first.files
    assert shared[0] is first
    assert listings == ["MainThread", "other"]
    assert "new.txt" in repo_files.list_repo_files(checkout.root).files


BESIDE = {
    "package.json": '{"name": "app", "scripts": {"build": "tsc"}}\n',
    "frontend/tsconfig.json": "{}\n",
    "frontend/src/widget.tsx": "export function Widget() {\n  return <div />;\n}\n",
    "libs/pkg/src/mylib/__init__.py": "",
    "libs/pkg/src/mylib/core.py": "def helper_fn() -> int:\n    return 1\n",
    "docs/extra.md": "# Extra\n\nRun `npm run build` and `npm run lint`. `mylib.core.helper_fn` and `Widget` help.\n",
}
BESIDE_CHANGES = {
    "tsconfig-paths": {
        "frontend/tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}\n'
    },
    "package-type-module": {"package.json": '{"name": "app", "type": "module", "scripts": {"build": "tsc"}}\n'},
    "package-workspaces-and-scripts": {
        "package.json": '{"name": "app", "workspaces": ["frontend"], "scripts": {"lint": "eslint ."}}\n',
        "frontend/package.json": '{"name": "frontend", "scripts": {"build": "vite build"}}\n',
    },
    "pyproject-module-root": {"libs/pkg/pyproject.toml": '[project]\nname = "mylib"\n'},
    "pyproject-of-the-backend": {"backend/pyproject.toml": '[project]\nname = "service-backend"\n'},
}


@pytest.fixture(params=["no-typescript", "typescript"])
def beside(request: pytest.FixtureRequest) -> Checkout:
    """The checkout with ``BESIDE``, analyzed without a TypeScript and with the real one, stored as the pinned
    install's.

    The real install is found before ``checkout`` moves ``HOME``, under which it lives.
    """
    found: ts_bridge.Toolchain | None = (
        request.getfixturevalue("typescript_toolchain") if request.param == "typescript" else None
    )
    checkout: Checkout = request.getfixturevalue("checkout")
    if found is not None:
        checkout.toolchain = dataclasses.replace(
            found, typescript_source="helper", lockfile_typescript_version=found.typescript_version
        )
    for rel, text in BESIDE.items():
        checkout.write(rel, text)
    git(checkout.root, "add", "-A")
    return checkout


@pytest.mark.parametrize("change", sorted(BESIDE_CHANGES))
def test_a_change_beside_the_sources_gives_the_uncached_report(beside: Checkout, change: str) -> None:
    cold = beside.check()
    assert cold.out == beside.uncached().out
    assert beside.check().out == cold.out
    for rel, text in BESIDE_CHANGES[change].items():
        beside.write(rel, text)
    git(beside.root, "add", "-A")
    warm = beside.check()
    reference = beside.uncached()
    assert (warm.code, warm.out) == (reference.code, reference.out), warm.err
    assert beside.check().out == reference.out


def test_the_real_helpers_facts_are_stored_in_that_fixture(beside: Checkout) -> None:
    beside.check()
    stored = "ts_facts.file_facts" in stored_extractors()
    assert stored == (beside.toolchain is not None)


LEDGER = """\
def sync_ledger():
    return None


def keep_ledger():
    return None
"""
LEDGER_WITHOUT_SYNC = LEDGER.replace("def sync_ledger():\n    return None\n\n\n", "")
HOWTO = "docs/howto.md"
DECISION = "docs/ledger-decision.md"
HISTORY_FILES = {
    **FILES,
    "docs/README.md": FILES["docs/README.md"] + "- [How to](howto.md)\n- [Decision](ledger-decision.md)\n",
    "tools/__init__.py": "",
    "tools/ledger.py": LEDGER,
    "tools/kinds.py": "type RowId = int\n",
    HOWTO: "# How to\n\nCall `sync_ledger` once a day. Rows are keyed by `tools.kinds.RowId`.\n",
    DECISION: (
        "# Ledger sync\n\nStatus: Superseded\n\n## Context\n\n`sync_ledger` ran nightly.\n\n"
        "## Decision\n\nSync on write.\n"
    ),
}


@pytest.fixture
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    """A first commit defines ``sync_ledger``, which a how-to and a
    superseded ADR name; ``remove_sync`` commits its removal.
    """
    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, HISTORY_FILES, layout=BACKEND_LAYOUT)
    git(checkout.root, "commit", "-q", "-m", "first")
    return checkout


def remove_sync(checkout: Checkout) -> None:
    checkout.write("tools/ledger.py", LEDGER_WITHOUT_SYNC)
    git(checkout.root, "commit", "-q", "-a", "-m", "remove sync_ledger")


def symbol_refs(report: Any, doc: str) -> dict[str, tuple[str, str | None, str | None]]:
    return {ref.text: (ref.status, ref.detail, ref.fix) for ref in report.docs[doc].references if ref.kind == "symbol"}


def test_after_a_commit_removes_a_definition_the_warm_report_is_the_uncached_one(history: Checkout) -> None:
    before = history.check()
    remove_sync(history)
    after = history.check()
    reference = history.uncached()
    assert (after.code, after.out) == (reference.code, reference.out), after.err
    assert after.out != before.out
    assert findings(after) == findings(before)
    assert history.check().out == reference.out
    with history.process() as server:
        assert run_check(server).out == reference.out


@pytest.mark.parametrize("docs", [[HOWTO], [DECISION], [HOWTO, DECISION]], ids=str)
def test_a_scoped_report_gives_each_doc_the_full_reports_removal_hints_and_roles(
    history: Checkout, docs: list[str]
) -> None:
    remove_sync(history)
    with history.process(store=False) as runtime:
        full = runtime.get_doc_report().report
    how_to, decision = symbol_refs(full, HOWTO), symbol_refs(full, DECISION)
    assert how_to["sync_ledger"][0] == "unresolved"
    assert str(how_to["sync_ledger"][2]).startswith("git shows a definition of sync_ledger removed in ")
    assert how_to["tools.kinds.RowId"][0] == "ok"
    assert decision["sync_ledger"][0] == "historical"
    assert str(decision["sync_ledger"][1]).startswith("git shows a definition of sync_ledger removed in ")
    for store in (False, True, True):
        with history.process(store=store) as runtime:
            scoped = runtime.get_doc_report(docs).report
        assert set(scoped.docs) == set(docs)
        for doc in docs:
            assert scoped.docs[doc] == full.docs[doc]


RACY_TS = "frontend/src/racy.ts"


def keep_racy(checkout: Checkout) -> None:
    """A stamp in the future is inside the racy window for the whole test, however long it runs."""
    later = time.time_ns() + 3600 * 1_000_000_000
    os.utime(checkout.root / RACY_TS, ns=(later, later))


@pytest.fixture
def odd(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    """``ODD_FILES`` and ``ODD_LINKS`` beside the fixture, analyzed with the real TypeScript stored as the
    pinned install's. The install is found before ``hermetic_git`` moves ``HOME``, under which it lives.
    """
    found: ts_bridge.Toolchain = request.getfixturevalue("typescript_toolchain")
    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, {**FILES, **ODD_FILES})
    checkout.toolchain = dataclasses.replace(
        found, typescript_source="helper", lockfile_typescript_version=found.typescript_version
    )
    outside = tmp_path / "outside.py"
    outside.write_text(OUTSIDE, encoding="utf-8")
    for rel, target in ODD_LINKS.items():
        (checkout.root / rel).symlink_to(outside if target == "outside" else target)
    keep_racy(checkout)
    git(checkout.root, "add", "-A")
    return checkout


def odd_changes(checkout: Checkout) -> dict[str, Callable[[Callable[[], None]], None]]:
    """Each change, given a check of the report to make between its steps."""
    root = checkout.root

    def break_two_more_files(between: Callable[[], None]) -> None:
        checkout.write("tools/b_fine.py", "def fine_b(:\n")
        checkout.write("tools/d_fine.py", b"seen = '\xfe'\n")

    def break_an_init(between: Callable[[], None]) -> None:
        checkout.write("tools/good_pkg/__init__.py", "from .mod import (\n")

    def retarget_the_links(between: Callable[[], None]) -> None:
        (root / "tools/link_inside.py").unlink()
        (root / "tools/link_inside.py").symlink_to("d_fine.py")
        checkout.write("tools/nowhere.py", "def linked_name():\n    return 8\n")
        (root / "tools/link_outside.py").unlink()
        (root / "tools/link_outside.py").symlink_to("linked_target.py")

    def delete_a_tracked_file(between: Callable[[], None]) -> None:
        (root / "tools/b_fine.py").unlink()

    def edit_the_dot_directory(between: Callable[[], None]) -> None:
        checkout.write("tools/.hidden/hidden_mod.py", "def hidden_other():\n    return 5\n")

    def edit_then_revert(between: Callable[[], None]) -> None:
        checkout.write("tools/b_fine.py", "def fine_c():\n    return 1\n")
        between()
        checkout.write("tools/b_fine.py", ODD_FILES["tools/b_fine.py"])

    def same_bytes_at_another_path(between: Callable[[], None]) -> None:
        checkout.write("tools/twin_three.py", TWIN)
        git(root, "add", "tools/twin_three.py")
        checkout.write("tools/twin_one.py", "def twin_other():\n    return 2\n")

    def edit_the_racy_frontend_file(between: Callable[[], None]) -> None:
        # The bytes of `steady.ts`, whose facts are stored: a store hit while the stamp is racy.
        steady = ODD_FILES["frontend/src/steady.ts"]
        assert isinstance(steady, str)
        checkout.write(RACY_TS, steady)
        keep_racy(checkout)
        between()
        racy = root / RACY_TS
        before = racy.stat()
        racy.write_text(steady.replace("steadyWidget", "steadyGadget"), encoding="utf-8")
        os.utime(racy, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert racy.stat().st_mtime_ns == before.st_mtime_ns
        assert racy.stat().st_size == before.st_size

    def narrow_the_doc_scope(between: Callable[[], None]) -> None:
        checkout.write(CONFIG_FILE, config_toml(E2E_LAYOUT, scope=["docs/odd.md", "docs/a.md"]))

    def edit_a_frontend_declaration(between: Callable[[], None]) -> None:
        checkout.write("frontend/src/steady.ts", "export function steadyGadget(): number {\n  return 2;\n}\n")

    return {
        "break-two-more-files": break_two_more_files,
        "break-an-init": break_an_init,
        "retarget-the-links": retarget_the_links,
        "delete-a-tracked-file": delete_a_tracked_file,
        "edit-the-dot-directory": edit_the_dot_directory,
        "edit-then-revert": edit_then_revert,
        "same-bytes-at-another-path": same_bytes_at_another_path,
        "edit-the-racy-frontend-file": edit_the_racy_frontend_file,
        "narrow-the-doc-scope": narrow_the_doc_scope,
        "edit-a-frontend-declaration": edit_a_frontend_declaration,
    }


ODD_CHANGES = [
    "break-two-more-files",
    "break-an-init",
    "retarget-the-links",
    "delete-a-tracked-file",
    "edit-the-dot-directory",
    "edit-then-revert",
    "same-bytes-at-another-path",
    "edit-the-racy-frontend-file",
    "narrow-the-doc-scope",
    "edit-a-frontend-declaration",
]


@pytest.mark.os_dependent
def test_the_odd_files_reach_the_report(odd: Checkout) -> None:
    """Each kind of odd file shows in the report, so the equality below compares something. A code file
    that does not parse or decode is one limitation of the word index, and the symbol index's failure on
    it is not listed again.
    """
    analysis = json.loads(odd.uncached().out)
    broken = {"tools/a_broken.py", "tools/c_undecodable.py", "tools/broken_pkg/__init__.py"}
    found = [
        (row["stage"], row["file"], row["kind"]) for row in analysis["analysis_limitations"] if row["file"] in broken
    ]
    assert sorted(found) == [
        ("doc refs", "tools/a_broken.py", "unparsable_code_file"),
        ("doc refs", "tools/broken_pkg/__init__.py", "unparsable_code_file"),
        ("doc refs", "tools/c_undecodable.py", "undecodable_code_file"),
    ]
    assert not [row for row in analysis["diagnostics"] if row["file"] in broken]
    with odd.process(store=False) as runtime:
        refs = symbol_refs(runtime.get_doc_report().report, "docs/odd.md")
    assert refs["racyWidget"][0] == refs["steadyWidget"][0] == refs["linked_name"][0] == "ok"
    assert refs["outside_name"][0] != "ok"
    assert refs["gone_name"][0] != "ok"


@pytest.mark.parametrize("name", ODD_CHANGES)
def test_odd_files_give_the_uncached_report_cold_warm_and_after_a_change(odd: Checkout, name: str) -> None:
    reference = odd.uncached()
    cold = odd.check()
    assert (cold.code, cold.out) == (reference.code, reference.out), cold.err
    assert odd.check().out == reference.out

    def between() -> None:
        assert odd.check().out == odd.uncached().out

    odd_changes(odd)[name](between)
    after = odd.check()
    reference = odd.uncached()
    assert (after.code, after.out) == (reference.code, reference.out), after.err
    assert odd.check().out == reference.out


@pytest.mark.parametrize("store", ["empty", "warm"])
@pytest.mark.parametrize("name", ODD_CHANGES)
def test_a_server_gives_odd_files_the_uncached_report_too(odd: Checkout, name: str, store: str) -> None:
    """From an empty store the server keeps what it parsed; from a warm one, what it read from the store."""
    reference = odd.uncached()
    if store == "warm":
        assert odd.check().out == reference.out
    with odd.process() as runtime:
        assert run_check(runtime).out == reference.out
        assert run_check(runtime).out == reference.out

        def between() -> None:
            served = run_check(runtime).out
            # Without `Checkout.process`, whose exit closes the shared store the server still uses.
            with odd.monkeypatch.context() as patch:
                patch.setattr(fact_store, "shared", lambda repo_root=None: fact_store.NO_STORE)
                reference = run_check(odd.runtime(store=False)).out
            assert served == reference

        odd_changes(odd)[name](between)
        after = run_check(runtime)
        again = run_check(runtime)
    reference = odd.uncached()
    assert (after.code, after.out) == (reference.code, reference.out), after.err
    assert again.out == reference.out


SERVED_NAMES = [
    "racyWidget",
    "racyGadget",
    "steadyWidget",
    "steadyGadget",
    "usesWidget",
    "fine_b",
    "fine_c",
    "FineD",
    "twin_name",
    "twin_other",
    "hidden_other",
    "linked_name",
    "in_good_pkg",
]
USES_TS = 'import { steadyWidget } from "./steady";\n\nexport const usesWidget = steadyWidget;\n'


# The case whose every ``doc_refs`` call builds the report, so repeated builds of an unchanged tree are compared too.
BUILDS_EVERY_CALL = "edit-then-revert"
assert BUILDS_EVERY_CALL in ODD_CHANGES


def served(
    runtime: analysis_runtime.AnalysisRuntime, monkeypatch: pytest.MonkeyPatch, *, every_call: bool
) -> list[str]:
    """``symbol_resolve`` on both sides and on the backend for each name, then ``doc_refs``, whose
    TypeScript rows then come from the facts those calls kept.

    Without ``every_call`` the report is built for ``doc_refs(doc=)`` and the first name, and the other
    names are looked up in the second build: a build starts some 25 git processes, and the tree does not
    change within one pass.
    """
    build = runtime.get_doc_report
    reports: list[analysis_runtime.DocReportResult] = []

    def report() -> analysis_runtime.DocReportResult:
        if every_call or len(reports) < 2:
            reports.append(build())
        return reports[-1]

    with monkeypatch.context() as patch:
        patch.setattr(tool_answers, "runtime", runtime)
        patch.setattr(runtime, "get_doc_report", report)
        out = [mcp_server.symbol_resolve(name, side=side) for name in SERVED_NAMES for side in ("both", "backend")]
        out.append(mcp_server.doc_refs(doc="docs/odd.md"))
        out.extend(mcp_server.doc_refs(symbol=name) for name in SERVED_NAMES)
    return out


@pytest.mark.parametrize("name", [*ODD_CHANGES, "tsconfig-and-an-imported-file"])
def test_a_server_answers_symbol_resolve_and_doc_refs_as_an_uncached_process(
    odd: Checkout, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold, warm, between the steps of a change and after it, a server's replies are those of a
    process that keeps nothing; so are a new process's from the warm store.
    """
    odd.write("frontend/src/uses.ts", USES_TS)
    git(odd.root, "add", "-A")
    every_call = name == BUILDS_EVERY_CALL

    def uncached() -> list[str]:
        with odd.monkeypatch.context() as patch:
            patch.setattr(fact_store, "shared", lambda repo_root=None: fact_store.NO_STORE)
            return served(odd.runtime(store=False), monkeypatch, every_call=every_call)

    def tsconfig_and_an_imported_file(between: Callable[[], None]) -> None:
        odd.write("frontend/tsconfig.json", '{"compilerOptions": {"jsx": "preserve", "target": "es5"}}\n')
        between()
        odd.write("frontend/src/steady.ts", "export function steadyWidget(): string {\n  return 'two';\n}\n")

    change = {**odd_changes(odd), "tsconfig-and-an-imported-file": tsconfig_and_an_imported_file}[name]
    odd.check()
    with odd.process() as server:
        reference = uncached()
        assert served(server, monkeypatch, every_call=every_call) == reference
        assert served(server, monkeypatch, every_call=every_call) == reference

        def between() -> None:
            assert served(server, monkeypatch, every_call=every_call) == uncached()

        change(between)
        reference = uncached()
        assert served(server, monkeypatch, every_call=every_call) == reference
        assert served(server, monkeypatch, every_call=every_call) == reference
    with odd.process() as warm:
        assert served(warm, monkeypatch, every_call=every_call) == reference
