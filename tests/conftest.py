"""Shared fixtures for the stack-intel tests.

``STACK_INTEL_REQUIRE_TOOLCHAIN=1`` (CI) turns a missing node or bun, TypeScript or
fastapi into a test failure instead of a skip. Any other value, or unset, skips.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import pytest
import scaling_check
import shards

from stack_intel import code_paths, fact_store, git_history, provision, read_ahead, ts_bridge

REQUIRE_TOOLCHAIN_ENV = "STACK_INTEL_REQUIRE_TOOLCHAIN"


# Python 3.15's tomllib reads TOML 1.1 (multi-line inline tables); 3.14's rejects it.
TOMLLIB_READS_TOML_1_1 = sys.version_info >= (3, 15)

pytest_plugins = ["fastapi_fixtures"]


def _pin_real_runtime() -> None:
    """Point ``STACK_INTEL_NODE`` at the node or bun binary itself.

    A version manager's shim (mise, asdf) finds its configuration through
    ``HOME`` and the working directory. Hermetic git moves ``HOME``, and the
    shim then refuses to run, failing every test that starts the helper. The
    binary the shim resolves to needs neither.
    """
    binary = ts_bridge.find_toolchain(Path(__file__).resolve().parent.parent).runtime_binary
    if binary is not None:
        os.environ[ts_bridge.NODE_ENV] = binary


def pytest_addoption(parser: pytest.Parser) -> None:
    shards.add_options(parser)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers() -> int | None:
    # xdist asks psutil, which the dev group holds, for the physical cores: 2 of the 4 that a Linux runner gives.
    return None if "PYTEST_XDIST_AUTO_NUM_WORKERS" in os.environ else os.process_cpu_count()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "real_ctime: keep the kernel's ctime in file stamps where ctime_follows_mtime applies"
    )
    config.addinivalue_line(
        "markers", "budget: a wall-clock limit, which depends on the machine; runs only under `-m budget`"
    )
    config.addinivalue_line(
        "markers",
        "scaling: compares two timings, which other workers' load skews; CI runs it alone, after the parallel run",
    )
    config.addinivalue_line(
        "markers",
        "os_dependent: the result can depend on the operating system; `check` and a pull request run these on macOS",
    )
    config.addinivalue_line(
        "markers", "slow: a long equality matrix; runs only under `-m slow`, which CI runs as its own step"
    )
    if not hasattr(config, "workerinput"):  # xdist workers inherit the controller's environment
        _pin_real_runtime()
    shards.start_record(config)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shards.select(config, items)
    markexpr = config.getoption("markexpr") or ""
    for marker, reason in shards.OPT_IN.items():
        if marker in markexpr:
            continue
        skip = pytest.mark.skip(reason=reason)
        for item in items:
            if item.get_closest_marker(marker) is not None:
                item.add_marker(skip)


def pytest_runtest_setup(item: pytest.Item) -> None:
    scaling_check.running_a_scaling_test = item.get_closest_marker("scaling") is not None


def pytest_runtest_teardown(item: pytest.Item) -> None:
    scaling_check.running_a_scaling_test = False


@pytest.fixture(autouse=True)
def no_automatic_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that finds no toolchain must not start an npm install; the tests of the install pass their own env."""
    monkeypatch.setenv(provision.NO_AUTO_ENV, "1")


@pytest.fixture(autouse=True)
def no_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """No hook leaves a process behind; the tests of the reader start it themselves."""
    monkeypatch.setattr(read_ahead, "start", lambda *_, **__: None)


@pytest.fixture(autouse=True)
def history_cache_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """The docs check keeps what git history answered in the user's cache; a test must not read or write it."""
    cache = tmp_path_factory.mktemp("history-cache")
    monkeypatch.setattr(git_history, "history_cache_dir", lambda root: cache)


@pytest.fixture(autouse=True)
def hint_search_not_cut_by_a_slow_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The search that words a fix stops after two real seconds, and a test's hint must not depend on them."""
    from stack_intel import doc_fixes

    monkeypatch.setattr(doc_fixes, "_HINT_SECONDS", 60.0)


@pytest.fixture(autouse=True)
def fact_store_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Parsed facts are kept in the user's cache; a test must not read or write it, nor another test's."""
    path = tmp_path_factory.mktemp("fact-store") / fact_store.FILE_NAME
    monkeypatch.setattr(fact_store, "default_path", lambda: path)
    yield
    fact_store.close_shared()


@pytest.fixture
def analysis_fails(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make parts of the docs analysis raise when they are built: ``_doc_symbols`` (the symbol index),
    ``_doc_di`` (the backend model, with the routes).
    """
    from stack_intel import analysis_runtime

    def failing(part: str) -> Callable[..., NoReturn]:
        def fail(self: analysis_runtime.AnalysisRuntime, *args: object, **kwargs: object) -> NoReturn:
            raise analysis_runtime.AnalysisFailed.build(
                "doc_refs", analysis_runtime.STEP_RESOLVE_DOC_REFS, f"{part} failed", self.repo_root, None
            )

        return fail

    def fail_parts(*parts: str) -> None:
        for part in parts:
            monkeypatch.setattr(analysis_runtime.AnalysisRuntime, part, failing(part))

    return fail_parts


@pytest.fixture
def ctime_follows_mtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """File stamps take their ctime from mtime.

    Tests that model a file's timeline with ``os.utime`` and an injected clock
    need this: the kernel's ctime is wall-clock time and cannot be set, so it
    would make every stamp racy against the injected clock, and it would change
    the stamp of a same-size rewrite meant to keep it, so a test of the racy
    content check would pass without reaching that check. A test marked
    ``real_ctime`` keeps the kernel's value, to check what ctime itself catches.
    """
    if request.node.get_closest_marker("real_ctime") is not None:
        return

    def from_stat(cls: type[code_paths.FileStamp], st: os.stat_result) -> code_paths.FileStamp:
        return cls(st.st_mtime_ns, st.st_size, st.st_ino, st.st_mtime_ns)

    monkeypatch.setattr(code_paths.FileStamp, "from_stat", classmethod(from_stat))


def _wait_for_ctime_tick(path: Path) -> None:
    """Return once a change next to ``path`` gets a ctime other than its own.

    Filesystems with coarse timestamps give writes in one tick the same ctime;
    a rewrite in the tick of the stamp is the racy case the stamp's age guards,
    so a test of what ctime catches has to write in a later tick.
    """
    ctime_ns = path.stat().st_ctime_ns
    probe = path.with_name(path.name + ".tick")
    try:
        for _ in range(200):
            probe.write_bytes(b"")
            if probe.stat().st_ctime_ns != ctime_ns:
                return
            time.sleep(0.01)
    finally:
        probe.unlink(missing_ok=True)
    pytest.fail(f"the ctime next to {path} stayed at {ctime_ns} for 2 s, so no rewrite can change it")


@pytest.fixture
def rewrite_keeping_mtime() -> Callable[[Path, str], None]:
    """Rewrite a file with same-size text and set its mtime back, as ``touch -r``
    or ``cp -p`` onto the file would: mtime, size and inode end up as before,
    and only the kernel's ctime shows the write.
    """

    def rewrite(path: Path, text: str) -> None:
        before = path.stat()
        _wait_for_ctime_tick(path)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        assert (after.st_mtime_ns, after.st_size, after.st_ino) == (before.st_mtime_ns, before.st_size, before.st_ino)

    return rewrite


def toolchain_required() -> bool:
    return os.environ.get(REQUIRE_TOOLCHAIN_ENV) == "1"


def unavailable(message: str) -> NoReturn:
    """Skip, or fail when ``STACK_INTEL_REQUIRE_TOOLCHAIN=1``."""
    if toolchain_required():
        pytest.fail(f"{message} ({REQUIRE_TOOLCHAIN_ENV}=1)", pytrace=False)
    pytest.skip(message)


@pytest.fixture(scope="session")
def typescript_toolchain() -> ts_bridge.Toolchain:
    """The real toolchain: ``STACK_INTEL_TYPESCRIPT_DIR``, else the install ``stack-intel setup`` made."""
    toolchain = ts_bridge.find_toolchain(Path(__file__).resolve().parent.parent)
    if not toolchain.available:
        problem = toolchain.problem
        detail = (
            f"{problem.message}. Fix: {problem.fix}"
            if problem
            else "ts_bridge.find_toolchain reported no problem, yet the runtime or TypeScript is missing"
        )
        unavailable(f"TypeScript toolchain unavailable: {detail}")
    return toolchain


@pytest.fixture(scope="session")
def installed_typescript() -> ts_bridge.Toolchain:
    """The install ``stack-intel setup`` made, even where ``STACK_INTEL_TYPESCRIPT_DIR`` names another."""
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(ts_bridge.TS_DIR_ENV, raising=False)
        toolchain = ts_bridge.find_toolchain(Path(__file__).resolve().parent.parent)
    if not (toolchain.available and toolchain.pinned):
        why = toolchain.problem.message if toolchain.problem else "`stack-intel setup` has not installed it"
        unavailable(f"the pinned TypeScript toolchain is unavailable: {why}")
    return toolchain


@pytest.fixture
def kept_toolchain(installed_typescript: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch) -> ts_bridge.Toolchain:
    """For a test of the kept scan: only what the installed TypeScript reads is kept."""
    monkeypatch.delenv(ts_bridge.TS_DIR_ENV, raising=False)
    return installed_typescript


@pytest.fixture(scope="module")
def module_git(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Hermetic git for a module whose trees are git work trees (``fixture_repo.git_init``).

    The TypeScript install lives under the user's cache, which hermetic git
    moves with ``HOME``, so it is pinned first.
    """
    from fixture_repo import hermetic_git

    cache = ts_bridge.cache_dir()
    with pytest.MonkeyPatch.context() as patch:
        hermetic_git(patch, tmp_path_factory.mktemp("home"))
        patch.setenv(ts_bridge.CACHE_ENV, str(cache))
        yield


@dataclass
class FactsRun:
    root: Path
    response: dict[str, object]
    by_rel: dict[str, dict[str, Any]] = field(default_factory=dict)  # tree key -> file entry


@pytest.fixture(scope="session")
def facts_helper(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path_factory: pytest.TempPathFactory
) -> Callable[..., FactsRun]:
    """``run(files) -> FactsRun``: write ``{relative path: source}`` to a fresh
    directory and run the helper's ``facts`` mode over every file once.

    Results are memoized per tree, so a module can batch its fixtures into one
    tree (one helper process) and look files up in ``by_rel``.
    """
    memo: dict[tuple[object, ...], FactsRun] = {}

    def run(
        files: Mapping[str, str],
        *,
        snippet_max: int = 500,
        signature_max: int = 200,
        attribute_tags: tuple[str, ...] = (),
    ) -> FactsRun:
        key = (tuple(sorted(files.items())), snippet_max, signature_max, attribute_tags)
        if key in memo:
            return memo[key]
        root = tmp_path_factory.mktemp("facts")
        paths: dict[str, Path] = {}
        for rel, source in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8", newline="")
            paths[rel] = path
        response = ts_bridge.run_helper(
            typescript_toolchain,
            "facts",
            {
                "files": [str(p) for p in paths.values()],
                "snippet_max": snippet_max,
                "signature_max": signature_max,
                "attribute_tags": list(attribute_tags),
            },
            timeout_s=ts_bridge.FACTS_TIMEOUT_S,
        )
        entries = {entry["path"]: entry for entry in response["files"]}
        result = FactsRun(root=root, response=response, by_rel={rel: entries[str(p)] for rel, p in paths.items()})
        memo[key] = result
        return result

    return run
