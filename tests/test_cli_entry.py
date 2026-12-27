"""The console script ``entry()``: a one-shot run leaves with the status and output ``sys.exit(main())``
gives, keeps the facts it computed, and so do the hooks, whose child ends with ``os._exit``.
"""

from __future__ import annotations

import gc
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fact_cache_repo import Checkout, run_check
from fixture_repo import git_init, hermetic_git
from hook_runs import UNHURRIED

from stack_intel import analysis_runtime, cli, fact_store, ts_bridge
from stack_intel.code_paths import RACY_WINDOW_NS, bytes_digest

CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[docs]
scope = ["docs/**/*.md", "AGENTS.md"]
route_prefixes = ["/api"]
"""

MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/api/printers")
def list_printers():
    return []
"""

MODELS = """\
def render_page():
    return "page"
"""

DOC = """\
# API

- `GET /api/printers` lists the printers.
- `render_page()` renders a page, in `backend/svc/models.py`.
"""

# What a console script ran before `entry()`.
MAIN_SCRIPT = "import sys\nfrom stack_intel import cli\nsys.exit(cli.main())\n"
ENTRY_SCRIPT = "from stack_intel import cli\ncli.entry()\n"
RAISES = "from stack_intel import cli\ndef boom(args):\n    raise RuntimeError('boom')\ncli._run = boom\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    root = git_init(tmp_path / "repo")
    for rel, text in {
        ".stack-intel/config.toml": CONFIG,
        "backend/svc/__init__.py": "",
        "backend/svc/main.py": MAIN,
        "backend/svc/models.py": MODELS,
        "docs/api.md": DOC,
        "AGENTS.md": "# Agents\n\nRead `docs/api.md`.\n",
    }.items():
        _put(root, rel, text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return Path(_git(root, "rev-parse", "--show-toplevel"))


def _run(
    script: str, *args: str, cache: Path | None = None, stdin: bytes = b"", stdout: Any = subprocess.PIPE
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    if cache is not None:
        env[ts_bridge.CACHE_ENV] = str(cache)
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        input=stdin,
        stdout=stdout,
        stderr=subprocess.PIPE,
        env=env,
        timeout=120,
        check=False,
    )


def _both(*args: str, prelude: str = "", tmp_path: Path) -> tuple[subprocess.CompletedProcess[bytes], ...]:
    """The run as ``sys.exit(main())`` and as ``entry()``, each with an empty store of its own."""
    return tuple(
        _run(prelude + script, *args, cache=tmp_path / name)
        for name, script in (("main-cache", MAIN_SCRIPT), ("entry-cache", ENTRY_SCRIPT))
    )


def _same(old: subprocess.CompletedProcess[bytes], new: subprocess.CompletedProcess[bytes]) -> None:
    assert (new.returncode, new.stdout, new.stderr) == (old.returncode, old.stdout, old.stderr)


def _rows(cache: Path, extractor: str | None = None) -> set[tuple[str, str, str]]:
    path = cache / fact_store.FILE_NAME
    if not path.exists():
        return set()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT extractor, content, value FROM facts").fetchall()
    return {row for row in rows if extractor is None or row[0] == extractor}


def test_a_clean_doc_check_leaves_as_main_does(repo: Path, tmp_path: Path) -> None:
    old, new = _both("doc-check", "--repo-root", str(repo), tmp_path=tmp_path)
    assert old.returncode == 0
    _same(old, new)


def test_a_failing_doc_check_leaves_as_main_does(repo: Path, tmp_path: Path) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/gone.py`.\n")
    old, new = _both("doc-check", "--repo-root", str(repo), tmp_path=tmp_path)
    assert old.returncode == 1
    _same(old, new)


def test_json_output_over_64_kib_is_written_whole(repo: Path, tmp_path: Path) -> None:
    long = "a_long_file_name_part_that_does_not_exist_" * 4
    _put(repo, "docs/api.md", DOC + "".join(f"\nSee `backend/svc/{long}gone_{n}.py`.\n" for n in range(200)))
    old, new = _both("doc-check", "--repo-root", str(repo), "--json", tmp_path=tmp_path)
    assert len(old.stdout) > 64 * 1024
    json.loads(new.stdout)
    _same(old, new)


def test_a_command_that_raises_prints_its_traceback_with_status_2(repo: Path, tmp_path: Path) -> None:
    old, new = _both("doc-check", "--repo-root", str(repo), prelude=RAISES, tmp_path=tmp_path)
    assert old.returncode == 2
    assert b"RuntimeError: boom" in old.stderr
    _same(old, new)


@pytest.mark.parametrize("args", [["no-such-command"], ["doc-check", "--no-such-option"], ["--version"], ["--help"]])
def test_argparse_exits_leave_as_main_does(args: list[str], tmp_path: Path) -> None:
    old, new = _both(*args, tmp_path=tmp_path)
    _same(old, new)


def _without_frames(stderr: bytes) -> list[bytes]:
    """A traceback's lines without its frames, which name `main` or `entry`, and without object addresses."""
    return [re.sub(rb"0x[0-9a-f]+", b"0x", line) for line in stderr.splitlines() if not line.startswith(b" ")]


def test_a_closed_read_end_leaves_as_main_does(repo: Path, tmp_path: Path) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/gone.py`.\n")
    runs = []
    for script in (MAIN_SCRIPT, ENTRY_SCRIPT):
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            runs.append(_run(script, "doc-check", "--repo-root", str(repo), stdout=write_end))
        finally:
            os.close(write_end)
    old, new = runs
    assert b"BrokenPipeError" in old.stderr
    assert new.returncode == old.returncode
    assert _without_frames(new.stderr) == _without_frames(old.stderr)


@pytest.mark.skipif(os.name == "nt", reason="closes a descriptor through sh")
@pytest.mark.parametrize("fd", [1, 2])
def test_a_closed_standard_stream_leaves_as_main_does(repo: Path, fd: int) -> None:
    """With the descriptor closed at start-up the stream is None, and `_main`'s escaping wrapper raises on it
    before `entry()` flushes anything, so this covers `_main`'s path, which both entry points share.
    """
    runs = [
        subprocess.run(
            ["sh", "-c", f'exec "$0" -c "$1" doc-check --repo-root "$2" {fd}>&-', sys.executable, script, str(repo)],
            capture_output=True,
            timeout=120,
            check=False,
        )
        for script in (MAIN_SCRIPT, ENTRY_SCRIPT)
    ]
    old, new = runs
    assert new.returncode == old.returncode
    assert (new.stdout, _without_frames(new.stderr)) == (old.stdout, _without_frames(old.stderr))


def _past_the_racy_window(repo: Path) -> None:
    """Return once no file in ``repo`` changed within the racy window. A run stores no route rows built
    from a file that recent, so without the wait whether they are stored depends on how long it took to start.
    """
    paths = [path for path in repo.rglob("*") if ".git" not in path.relative_to(repo).parts]
    newest = max(max(st.st_mtime_ns, st.st_ctime_ns) for st in (path.stat() for path in paths))
    time.sleep(max(0, newest + RACY_WINDOW_NS - time.time_ns()) / 1e9 + 0.1)


@pytest.mark.os_dependent
def test_a_run_keeps_the_rows_it_computed(repo: Path, tmp_path: Path) -> None:
    _past_the_racy_window(repo)
    _both("doc-check", "--repo-root", str(repo), tmp_path=tmp_path)
    kept = _rows(tmp_path / "entry-cache")
    assert _rows(tmp_path / "entry-cache", analysis_runtime.DOC_DI_ROWS)
    assert kept == _rows(tmp_path / "main-cache")


def test_mcp_keeps_the_default_collector_and_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(sys, "argv", ["stack-intel", "mcp"])
    monkeypatch.setattr(cli, "_main", lambda args: 0)
    monkeypatch.setattr(gc, "set_threshold", lambda *args: calls.append("threshold"))
    monkeypatch.setattr(os, "_exit", lambda status: calls.append("_exit"))
    with pytest.raises(SystemExit) as exit_info:
        cli.entry()
    assert (exit_info.value.code, calls) == (0, [])


def test_a_one_shot_command_raises_the_threshold_and_exits_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    class Exited(Exception):
        pass

    def fast_exit(status: int) -> None:
        calls.append(("_exit", status))
        raise Exited

    monkeypatch.setattr(sys, "argv", ["stack-intel", "doc-check"])
    monkeypatch.setattr(cli, "_main", lambda args: 3)
    monkeypatch.setattr(gc, "set_threshold", lambda *args: calls.append(("threshold", args)))
    monkeypatch.setattr(os, "_exit", fast_exit)
    with pytest.raises(Exited):
        cli.entry()
    assert calls == [("threshold", (200_000, 50, 100)), ("_exit", 3)]


def test_python_dash_m_goes_through_entry(repo: Path) -> None:
    script = (
        "import os, runpy, sys\n"
        "real = os._exit\n"
        "def fast_exit(status):\n"
        "    os.write(2, b'fast exit %d' % status)\n"
        "    real(status)\n"
        "os._exit = fast_exit\n"
        "sys.argv[0] = 'stack_intel.cli'\n"
        "runpy.run_module('stack_intel.cli', run_name='__main__', alter_sys=True)\n"
    )
    proc = _run(script, "doc-check", "--repo-root", str(repo))
    assert proc.returncode == 0
    assert proc.stderr.endswith(b"\nfast exit 0")


def _hook(repo: Path, event: str, payload: dict[str, Any]) -> subprocess.CompletedProcess[bytes]:
    payload = {"session_id": "s1", "cwd": str(repo), "hook_event_name": payload.pop("name"), **payload}
    proc = _run(UNHURRIED + ENTRY_SCRIPT, "hook", event, stdin=json.dumps(payload).encode())
    assert proc.returncode == 0, proc.stderr
    return proc


def _route_change(repo: Path) -> None:
    _hook(repo, "session-start", {"name": "SessionStart", "source": "startup"})
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers", "/api/printer-list"))


def _stop(repo: Path) -> None:
    out = _hook(repo, "stop", {"name": "Stop", "stop_hook_active": False}).stdout
    assert b"/api/printers" in out


def test_a_hook_run_keeps_the_per_file_rows_it_computed(repo: Path, tmp_path: Path) -> None:
    _route_change(repo)
    _stop(repo)
    digest = bytes_digest((repo / "backend/svc/main.py").read_bytes())
    assert digest in {content for _, content, _ in _rows(tmp_path / "cache")}


def test_a_hook_run_keeps_the_route_rows_and_a_fresh_check_builds_no_backend(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route_change(repo)
    _past_the_racy_window(repo)
    before = _rows(tmp_path / "cache", analysis_runtime.DOC_DI_ROWS)
    _stop(repo)
    assert _rows(tmp_path / "cache", analysis_runtime.DOC_DI_ROWS) - before

    monkeypatch.setattr(fact_store, "default_path", lambda: tmp_path / "cache" / fact_store.FILE_NAME)
    checkout = Checkout(repo, monkeypatch)
    with checkout.process() as runtime:
        result = run_check(runtime, "docs/api.md")
    assert result.code == 1
    assert checkout.counts.backend_models == 0


HELP_COMMANDS = sorted(
    {(), ("config-check",)}
    | {tuple(name.split()) for name in cli.COMMANDS}
    | {(name.split()[0],) for name in cli.COMMANDS if " " in name}
)


@pytest.mark.parametrize("command", HELP_COMMANDS, ids=lambda command: " ".join(command) or "stack-intel")
def test_help_shows_no_rest_markup(command: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main([*command, "--help"])
    text = capsys.readouterr().out
    assert text.startswith("usage: stack-intel")
    assert not re.search(r"``|:(?:func|class|mod|meth|ref):`", text), text
