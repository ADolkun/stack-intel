"""The Stop hook over the frontend calls a session leaves without a backend route."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import fact_store, hooks, read_ahead, reading_turns, route_map, setup, ts_bridge

pytestmark = pytest.mark.os_dependent

START_READER = read_ahead.start


CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[frontend]
root = "frontend"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1

[docs]
scope = ["docs/**/*.md"]
"""

MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/api/assets/export")
def export():
    return 1


@app.get("/api/assets")
def assets():
    return 2
"""

API = """\
export function exportCsv() {
  return fetch("/api/assets/export");
}
"""

DOWNLOAD = """\
const ASSETS = "/api/assets";

export function download() {
  return fetch(`${ASSETS}/export`);
}

export function never() {
  return fetch("/api/never");
}
"""

MAIN_FILE = "backend/svc/main.py"
API_FILE = "frontend/src/api.ts"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _edit(repo: Path, rel: str, old: str, new: str) -> None:
    text = (repo / rel).read_text(encoding="utf-8")
    assert old in text
    _put(repo, rel, text.replace(old, new))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    # A cache of its own, so no session outlives the test; the TypeScript install is the machine's.
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "ts").symlink_to(ts_bridge.cache_dir() / "ts", target_is_directory=True)
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "backend/svc/__init__.py", "")
    _put(root, MAIN_FILE, MAIN)
    _put(root, API_FILE, API)
    _put(root, "frontend/src/download.ts", DOWNLOAD)
    _put(root, "docs/api.md", "# API\n\n`GET /api/assets/export` gives the CSV.\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return Path(_git(root, "rev-parse", "--show-toplevel"))


def _hook(repo: Path, event: str, session: str, **fields: Any) -> dict[str, Any] | None:
    return hooks.respond(event, {"session_id": session, "cwd": str(repo), **fields})


@pytest.fixture
def session(repo: Path, request: pytest.FixtureRequest) -> str:
    name = request.node.name.replace("[", "-").replace("]", "")[:100]
    assert _hook(repo, "session-start", name, source="startup") is None
    return name


def test_a_call_restored_and_broken_again_is_said_again(repo: Path, session: str) -> None:
    for _ in range(2):
        _rename_route(repo)
        assert "download.ts:4" in _stop(repo, session)
        _edit(repo, MAIN_FILE, '"/api/assets/download"', '"/api/assets/export"')
        assert _stop(repo, session) == ""


def test_a_path_that_takes_less_is_compared(repo: Path) -> None:
    _edit(
        repo,
        MAIN_FILE,
        '@app.get("/api/assets")\ndef assets():',
        '@app.get("/api/files/{rest:path}")\ndef assets(rest: str):',
    )
    _edit(repo, API_FILE, "/api/assets/export", "/api/files/a/b")
    _git(repo, "commit", "-q", "-am", "a nested path")
    assert _hook(repo, "session-start", "narrowed", source="startup") is None

    _edit(repo, MAIN_FILE, "{rest:path}", "{rest}")

    assert "GET /api/files/a/b" in _stop(repo, "narrowed")


def test_a_second_call_of_one_path_in_a_file_is_said_too(repo: Path, session: str) -> None:
    _rename_route(repo)
    assert "api.ts:2" in _stop(repo, session)
    _edit(
        repo, API_FILE, "export function", 'export const again = () => fetch("/api/assets/export");\n\nexport function'
    )

    reason = _stop(repo, session)

    assert "1 frontend call with no backend route" in reason
    assert "frontend/src/api.ts:1:" in reason


def test_the_base_copy_is_made_in_the_session_folder_and_a_left_one_removed(
    repo: Path, session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stack_intel import hook_calls

    folder = Path(os.environ[ts_bridge.CACHE_ENV]) / "hooks" / session / "scratch"
    left = folder / "stack-intel-base-left"
    left.mkdir(parents=True)
    os.utime(left, (0, 0))
    made: list[str] = []
    real = hook_calls.compare

    def spy(*args: Any) -> Any:
        made.append(tempfile.gettempdir())
        return real(*args)

    monkeypatch.setattr(hook_calls, "compare", spy)
    before = tempfile.gettempdir()
    _rename_route(repo)

    assert "download.ts:4" in _stop(repo, session)

    assert made == [str(folder)]
    assert tempfile.gettempdir() == before
    assert not left.exists()


def _stop(repo: Path, session: str) -> str:
    out = _hook(repo, "stop", session)
    if out is None:
        return ""
    assert out["decision"] == "block"
    return out["reason"]


def _rename_route(repo: Path) -> None:
    _edit(repo, MAIN_FILE, '"/api/assets/export"', '"/api/assets/download"')


def test_a_renamed_route_names_the_caller_the_session_left(repo: Path, session: str) -> None:
    _rename_route(repo)
    _edit(repo, API_FILE, "/api/assets/export", "/api/assets/download")

    reason = _stop(repo, session)

    assert "1 frontend call with no backend route" in reason
    assert "GET /api/assets/export  frontend/src/download.ts:4" in reason
    assert "was served by backend/svc/main.py:7; likely now GET /api/assets/download" in reason
    assert "/api/never" not in reason
    assert "api.ts" not in reason
    assert _stop(repo, session) == ""


def test_a_committed_rename_is_said_too(repo: Path, session: str) -> None:
    _rename_route(repo)
    _git(repo, "commit", "-q", "-am", "rename")

    reason = _stop(repo, session)

    assert "2 frontend calls with no backend route" in reason


def test_a_call_changed_to_a_path_no_route_serves_is_said(repo: Path, session: str) -> None:
    _edit(repo, API_FILE, "/api/assets/export", "/api/assets/exprot")

    reason = _stop(repo, session)

    assert "GET /api/assets/exprot  frontend/src/api.ts:2" in reason
    assert "no backend route" in reason
    assert "/api/never" not in reason


@pytest.mark.parametrize(
    ("rel", "old", "new"),
    [
        (MAIN_FILE, "return 2", "return 3"),
        (API_FILE, "exportCsv", "exportAssets"),
    ],
)
def test_a_change_that_leaves_every_call_its_route_says_nothing(
    repo: Path, session: str, rel: str, old: str, new: str
) -> None:
    _edit(repo, rel, old, new)

    assert _stop(repo, session) == ""


def test_a_backend_edit_that_keeps_the_routes_reads_no_frontend(
    repo: Path, session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stack_intel.analysis_runtime import AnalysisRuntime

    scans: list[object] = []
    monkeypatch.setattr(AnalysisRuntime, "get_routes", lambda *args: scans.append(args))
    _edit(repo, MAIN_FILE, "return 2", "return 3")

    assert _stop(repo, session) == ""
    assert not scans


def test_a_session_with_no_record_is_told_the_calls_were_not_compared_either(repo: Path) -> None:
    out = _hook(repo, "stop", "unrecorded")

    assert out is not None
    assert "route-check --base <the commit this session started from>" in out["reason"]


def test_a_comparison_that_cannot_be_made_is_said_once(repo: Path, session: str) -> None:
    _edit(repo, MAIN_FILE, "app = FastAPI()", "app = FastAPI(")

    reason = _stop(repo, session)

    assert "frontend calls were not checked" in reason
    assert "route-check --base" in reason
    _edit(repo, MAIN_FILE, "return 2", "return 3")
    assert _stop(repo, session) == ""


def _cut_stop(
    repo: Path,
    session: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    docs: bool = False,
    event: str = "stop",
    **fields: Any,
) -> dict[str, Any]:
    """The reply of a Stop whose comparison, or with ``docs`` whose docs check, runs past the limit, or of
    another ``event`` whose docs check does.
    """
    from stack_intel import hook_calls

    with monkeypatch.context() as patch:
        patch.setattr(*(hooks, "_analyze") if docs else (hook_calls, "compare"), lambda *_: time.sleep(60))
        patch.setitem(hooks.GIVE_UP_S, event, 4.0)
        patch.setattr(
            "sys.stdin",
            io.TextIOWrapper(io.BytesIO(json.dumps({"session_id": session, "cwd": str(repo), **fields}).encode())),
        )
        printed = tmp_path / "printed"
        with printed.open("wb") as out:
            saved = os.dup(1)
            os.dup2(out.fileno(), 1)
            try:
                hooks._watch(hooks.GIVE_UP_S[event], lambda: hooks._serve(event, experimental=False))
            finally:
                os.dup2(saved, 1)
                os.close(saved)
    text = printed.read_bytes()
    return json.loads(text) if text else {}


def test_a_stop_cut_in_the_comparison_still_says_what_the_docs_check_found(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rename_route(repo)
    reply = _cut_stop(repo, session, tmp_path, monkeypatch)

    assert reply["decision"] == "block"
    assert "docs/api.md:3" in reply["reason"]
    assert "frontend calls were not checked" in reply["reason"]


@pytest.mark.parametrize("after_an_edit_s_check_was_cut", [False, True], ids=["first", "after-a-cut-edit"])
def test_a_stop_cut_in_the_docs_check_says_the_calls_were_not_compared(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_an_edit_s_check_was_cut: bool
) -> None:
    start = _git(repo, "rev-parse", "HEAD").strip()
    _rename_route(repo)
    _git(repo, "commit", "-q", "-am", "rename")
    if after_an_edit_s_check_was_cut:
        edited = {"tool_name": "Edit", "tool_input": {"file_path": str(repo / MAIN_FILE)}}
        told = _cut_stop(repo, session, tmp_path, monkeypatch, docs=True, event="post-edit", **edited)
        assert "did not finish" in told["hookSpecificOutput"]["additionalContext"]
    reply = _cut_stop(repo, session, tmp_path, monkeypatch, docs=True)

    assert "calls were not compared with the routes" in reply["reason"]
    assert f"route-check --base {start[:12]}`" in reply["reason"]
    assert _cut_stop(repo, session, tmp_path, monkeypatch, docs=True) == {}


@pytest.mark.parametrize(
    ("cuts", "compared_again"), [pytest.param(2, True, id="two"), pytest.param(hooks.STOP_CUTS, False, id="the-last")]
)
def test_a_failed_analysis_leaves_cut_changes_open_until_the_last_cut(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cuts: int, compared_again: bool
) -> None:
    from stack_intel.doc_impact import ImpactReport

    failed = ImpactReport("base", None, limitations=({"kind": "analysis_unavailable"},))

    class Reader:
        def wait(self) -> int:
            return 0

    _edit(repo, API_FILE, "export function", "export const extra = 1;\n\nexport function")
    _rename_route(repo)
    with monkeypatch.context() as patch:
        patch.setattr(hooks, "_analyze", lambda *_: failed)
        patch.setattr(read_ahead, "start", lambda *_, **__: Reader())
        for _ in range(cuts):
            _cut_stop(repo, session, tmp_path, monkeypatch)

    assert ("download.ts:4" in _stop(repo, session)) is compared_again


def test_the_stop_after_a_cut_one_compares_again_and_after_two_no_more(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stack_intel import hook_calls

    _rename_route(repo)
    _cut_stop(repo, session, tmp_path, monkeypatch)
    assert "download.ts:4" in _stop(repo, session)

    _edit(repo, MAIN_FILE, '"/api/assets/download"', '"/api/assets/again"')
    _cut_stop(repo, session, tmp_path, monkeypatch)
    _cut_stop(repo, session, tmp_path, monkeypatch)
    monkeypatch.setattr(hook_calls, "compare", lambda *_: pytest.fail("compared again"))
    assert _stop(repo, session) == ""


def _started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """The readers the hooks start from here on, sharing the store this process reads."""
    monkeypatch.setattr(fact_store, "default_path", lambda: ts_bridge.cache_dir() / fact_store.FILE_NAME)
    started: list[subprocess.Popen[bytes]] = []

    def start(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes] | None:
        reader = START_READER(*args, **kwargs)
        assert reader is not None
        started.append(reader)
        return reader

    monkeypatch.setattr(read_ahead, "start", start)
    return started


def _helper_runs(monkeypatch: pytest.MonkeyPatch, repo: Path) -> list[bool]:
    """For each scan of the work tree from here on, whether the helper ran for it."""
    ran: list[bool] = []
    real = route_map.scan_frontend

    def spy(root: Path, *args: Any, **kwargs: Any) -> Any:
        scan = real(root, *args, **kwargs)
        if root == repo:
            assert isinstance(scan, route_map.FrontendScan)
            ran.append(bool(scan.timings_ms))
        return scan

    monkeypatch.setattr(route_map, "scan_frontend", spy)
    return ran


@pytest.mark.usefixtures("kept_toolchain")
def test_a_session_starts_without_waiting_for_the_reader_which_keeps_the_reading(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _started(monkeypatch)
    assert _hook(repo, "session-start", "s", source="startup") is None
    (reader,) = started
    assert reader.poll() is None
    assert reader.wait(60) == 0
    ran = _helper_runs(monkeypatch, repo)
    _rename_route(repo)

    assert "download.ts:4" in _stop(repo, "s")
    assert ran == [False]


@pytest.mark.usefixtures("kept_toolchain")
def test_after_a_frontend_edit_stop_takes_the_reading_of_its_reader(
    repo: Path, session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _started(monkeypatch)
    _edit(repo, API_FILE, "export function", "export const extra = 1;\n\nexport function")
    _rename_route(repo)
    ran = _helper_runs(monkeypatch, repo)

    assert "download.ts:4" in _stop(repo, session)
    assert len(started) == 1
    assert ran == [False]


def _hanging_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real: str) -> str:
    """A runtime whose helper never answers and has a child of its own, both marked with what this returns."""
    mark = f"hangs-{tmp_path.name}-{os.getpid()}"
    hang = f"'{sys.executable}' -c 'import time; time.sleep(1000)' {mark}"
    runtime = tmp_path / "node"
    runtime.write_text(
        f'#!/bin/sh\ncase "$*" in *helper.cjs*) {hang} & exec {hang} ;; esac\nexec \'{real}\' "$@"\n', encoding="utf-8"
    )
    runtime.chmod(0o755)
    monkeypatch.setenv(ts_bridge.NODE_ENV, str(runtime))
    return mark


def _listed() -> list[str]:
    # `-ww`: Linux cuts each line to COLUMNS without it, and the mark ends the line.
    listed = subprocess.run(["ps", "-A", "-ww", "-o", "command="], capture_output=True, text=True, check=True).stdout
    return listed.splitlines()


def _marked(mark: str) -> int:
    return sum(line.endswith(mark) for line in _listed())


def _wait_for(done: Any, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, [line for line in _listed() if "stack_intel" in line or "hangs-" in line]
        time.sleep(0.05)


def test_nothing_of_a_reader_is_left_after_its_limit(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept_toolchain: ts_bridge.Toolchain
) -> None:
    assert kept_toolchain.runtime is not None
    mark = _hanging_runtime(tmp_path, monkeypatch, kept_toolchain.runtime)
    reader = START_READER(repo, backend=True, limit_s=10)
    assert reader is not None
    _wait_for(lambda: _marked(mark) == 2)
    assert os.getpriority(os.PRIO_PROCESS, reader.pid) > os.getpriority(os.PRIO_PROCESS, 0)
    # One state, one reading: a second reader leaves it to the first.
    second = START_READER(repo, backend=True)
    assert second is not None
    assert second.wait(8) == 1
    assert _marked(mark) == 2

    assert reader.wait(20) == 1
    _wait_for(lambda: _marked(mark) == 0, 5)


def test_ten_asks_during_a_reading_cost_one_more(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    readings: list[bool] = []

    def read_once(root: Path, mark: Path, asked: str, *, backend: bool) -> None:
        readings.append(backend)
        if len(readings) == 1:
            # Each finds the work tree's reader at it, leaves its mark and ends.
            for _ in range(10):
                read_ahead._read(repo, backend=True)
            read_ahead._read(repo, backend=False)

    monkeypatch.setattr(read_ahead, "_read_once", read_once)

    read_ahead._read(repo, backend=False)

    assert readings == [False, True]


def test_a_reading_that_fails_does_not_lose_a_newer_ask(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    readings: list[str] = []

    def read_once(root: Path, mark: Path, asked: str, *, backend: bool) -> None:
        readings.append(asked)
        if len(readings) == 1:
            read_ahead._read(repo, backend=True)
            raise OSError

    monkeypatch.setattr(read_ahead, "_read_once", read_once)

    read_ahead._read(repo, backend=True)

    assert len(set(readings)) == 2


def test_an_ask_left_as_the_reader_lets_go_is_read_too(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, readings = read_ahead._serve, list[str]()

    def serve(root: Path, mark: Path) -> tuple[str, bool]:
        served = real(root, mark)
        if len(readings) == 1:
            read_ahead._read(repo, backend=False)
        return served

    monkeypatch.setattr(read_ahead, "_serve", serve)
    monkeypatch.setattr(read_ahead, "_read_once", lambda _root, _mark, asked, **__: readings.append(asked))

    read_ahead._read(repo, backend=False)

    assert len(set(readings)) == 2


@pytest.mark.usefixtures("kept_toolchain")
def test_a_reader_whose_reading_failed_says_so(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = route_map.FrontendUnavailable("the helper failed", None, "run it again")
    monkeypatch.setattr(route_map, "scan_frontend", lambda *_, **__: failed)

    assert read_ahead._read(repo, backend=False) is False


@pytest.mark.usefixtures("kept_toolchain")
def test_the_reader_of_a_cut_stop_reads_after_the_one_under_way(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _started(monkeypatch)
    _edit(repo, API_FILE, "export function", "export const extra = 1;\n\nexport function")
    _rename_route(repo)
    store = fact_store.shared(repo).path
    assert store is not None
    # A reader of an older state is still at it.
    with setup.exclusive(read_ahead._lock(store, repo), wait=False):
        _cut_stop(repo, session, tmp_path, monkeypatch)
    _wait_for(lambda: read_ahead.took(repo) > 0)
    ran = _helper_runs(monkeypatch, repo)

    assert "download.ts:4" in _stop(repo, session)
    assert ran == [False]


@pytest.mark.parametrize(
    ("file", "old", "new", "took", "asked"),
    [
        pytest.param(API_FILE, "exportCsv", "exportAssets", 4.5, [False], id="a-slow-frontend"),
        pytest.param(API_FILE, "exportCsv", "exportAssets", 3.5, [], id="one-stop-can-read"),
        pytest.param(API_FILE, "exportCsv", "exportAssets", 0.0, [], id="none-known"),
        pytest.param(MAIN_FILE, "return 2", "return 3", 4.5, [], id="backend"),
        pytest.param("docs/api.md", "#", "##", 4.5, [], id="a-doc"),
        # No file of the frontend's code, and a call is read through it.
        pytest.param("frontend/tsconfig.json", "{}", '{"files": []}', 4.5, [False], id="what-calls-resolve-by"),
    ],
)
def test_an_edit_starts_a_reader_only_where_stop_could_not_make_the_reading(
    repo: Path,
    session: str,
    monkeypatch: pytest.MonkeyPatch,
    file: str,
    old: str,
    new: str,
    took: float,
    asked: list[bool],
) -> None:
    started: list[bool] = []
    monkeypatch.setattr(read_ahead, "start", lambda _, *, backend: started.append(backend))
    monkeypatch.setattr(read_ahead, "took", lambda _: took)
    _put(repo, "frontend/tsconfig.json", "{}")
    _edit(repo, file, old, new)
    _hook(repo, "post-edit", session, tool_name="Edit", tool_input={"file_path": str(repo / file)})

    assert started == asked


@pytest.mark.usefixtures("kept_toolchain")
def test_a_reader_notes_how_long_the_frontend_took_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _started(monkeypatch)
    assert read_ahead.took(repo) == 0

    read_ahead.start(repo, backend=False)
    (reader,) = started
    assert reader.wait(60) == 0
    noted = read_ahead.took(repo)
    assert noted > 0

    # A reading taken from the store says nothing about how long one takes.
    read_ahead.start(repo, backend=False)
    assert started[-1].wait(60) == 0
    assert read_ahead.took(repo) == noted

    # Another checkout of the same frontend learns it with the kept reading.
    other = tmp_path / "other"
    shutil.copytree(repo, other, symlinks=True)
    read_ahead.start(other, backend=False)
    assert started[-1].wait(60) == 0
    assert read_ahead.took(other) == noted


def test_a_reader_whose_reading_could_not_be_kept_reads_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    monkeypatch.setattr(route_map, "scan_frontend", lambda *_, **__: pytest.fail("read for nothing"))

    read_ahead._read(repo, backend=True)


def test_a_hook_reads_the_frontend_as_one_nobody_asked_for(
    repo: Path, session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, asked = route_map.scan_frontend, list[bool]()

    def spy(*args: Any, **kwargs: Any) -> Any:
        asked.append(not reading_turns._unasked)
        return real(*args, **kwargs)

    monkeypatch.setattr(route_map, "scan_frontend", spy)
    _rename_route(repo)
    _stop(repo, session)

    assert asked
    assert not any(asked)


@pytest.mark.usefixtures("kept_toolchain")
def test_a_reader_waits_for_a_place(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = _started(monkeypatch)
    short = read_ahead.start
    monkeypatch.setattr(read_ahead, "start", lambda root, **kwargs: short(root, limit_s=10, **kwargs))
    places = ts_bridge.cache_dir({}) / "places"
    with contextlib.ExitStack() as held:
        for number in range(reading_turns.AT_ONCE):
            held.enter_context(setup.exclusive(places / f"reading-place-{number}.lock", wait=False))
        _hook(repo, "session-start", "s", source="startup")
        (reader,) = started
        assert reader.wait(30) == 1
    ran = _helper_runs(monkeypatch, repo)
    _rename_route(repo)

    assert "download.ts:4" in _stop(repo, "s")
    assert ran == [True]


@pytest.mark.parametrize(
    ("queued", "compared_again"), [pytest.param(True, True, id="queued"), pytest.param(False, False, id="read")]
)
def test_two_cuts_are_the_last_word_only_once_the_reader_is_done(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued: bool, compared_again: bool
) -> None:
    class Reader:
        def wait(self) -> int:
            if queued:
                time.sleep(60)
            return 0

    _edit(repo, API_FILE, "export function", "export const extra = 1;\n\nexport function")
    _rename_route(repo)
    with monkeypatch.context() as patch:
        patch.setattr(read_ahead, "start", lambda *_, **__: Reader())
        _cut_stop(repo, session, tmp_path, monkeypatch)
        _cut_stop(repo, session, tmp_path, monkeypatch)

    assert ("download.ts:4" in _stop(repo, session)) is compared_again


@pytest.mark.parametrize(
    ("cuts", "compared_again"), [pytest.param(2, True, id="two"), pytest.param(hooks.STOP_CUTS, False, id="the-last")]
)
def test_a_reader_that_gave_way_leaves_the_changes_open_until_the_last_cut(
    repo: Path, session: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cuts: int, compared_again: bool
) -> None:
    class GaveWay:
        def wait(self) -> int:
            return 1

    _edit(repo, API_FILE, "export function", "export const extra = 1;\n\nexport function")
    _rename_route(repo)
    with monkeypatch.context() as patch:
        patch.setattr(read_ahead, "start", lambda *_, **__: GaveWay())
        for _ in range(cuts):
            _cut_stop(repo, session, tmp_path, monkeypatch)

    assert ("download.ts:4" in _stop(repo, session)) is compared_again


def test_a_change_of_the_same_size_in_the_second_it_was_staged_is_seen(repo: Path) -> None:
    api, staged = repo / API_FILE, (1_700_000_000, 1_700_000_000)
    subprocess.run(["git", "config", "core.trustctime", "false"], cwd=repo, check=True)
    os.utime(api, staged)
    subprocess.run(["git", "update-index", "--refresh"], cwd=repo, check=False, capture_output=True)
    os.utime(repo / ".git" / "index", staged)
    assert _hook(repo, "session-start", "same-size", source="startup") is None
    _edit(repo, API_FILE, "/api/assets/export", "/api/assets/exprot")
    os.utime(api, staged)

    assert "GET /api/assets/exprot" in _stop(repo, "same-size")
