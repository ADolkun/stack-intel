"""The Claude Code hooks (``stack-intel hook``) over a hermetic git repository."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli, hooks, ts_bridge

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
class Printer:
    def save(self, force: bool = False):
        return 1


def render_page():
    return "page"


def render_list():
    return "list"
"""

DOC = """\
# API

- `Printer.save` stores a printer.
- `render_page()` renders a page, and `render_list()` a list.
- The code lives in `backend/svc/models.py`.
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str = "c") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "backend/svc/__init__.py", "")
    _put(root, "backend/svc/main.py", MAIN)
    _put(root, "backend/svc/models.py", MODELS)
    _put(root, "docs/api.md", DOC)
    _put(root, "docs/other.md", "# Other\n\nNothing about the code here.\n")
    _put(root, "AGENTS.md", "# Agents\n\nRead `docs/api.md`.\n")
    _commit(root, "base")
    return Path(_git(root, "rev-parse", "--show-toplevel"))


def _payload(repo: Path, event: str, **fields: Any) -> dict[str, Any]:
    return {"session_id": "s1", "cwd": str(repo), "hook_event_name": event, **fields}


def start(repo: Path) -> None:
    assert hooks.respond("session-start", _payload(repo, "SessionStart", source="startup")) is None


def edit(repo: Path, rel: str) -> dict[str, Any] | None:
    payload = _payload(repo, "PostToolUse", tool_name="Edit", tool_input={"file_path": str(repo / rel)})
    return hooks.respond("post-edit", payload)


def stop(repo: Path, *, active: bool = False) -> dict[str, Any] | None:
    return hooks.respond("stop", _payload(repo, "Stop", stop_hook_active=active))


def _context(out: dict[str, Any] | None) -> str:
    assert out is not None
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    return out["hookSpecificOutput"]["additionalContext"]


def _remove_render_page(repo: Path) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n\n\n', ""))


# ── post-edit ───────────────────────────────────────────────────────────


def test_a_new_broken_path_on_an_edited_doc_line_is_reported(repo: Path) -> None:
    start(repo)
    _put(repo, "docs/api.md", DOC + "- Settings are read in `backend/svc/settings.py`.\n")
    started = time.monotonic()
    text = _context(edit(repo, "docs/api.md"))
    assert time.monotonic() - started < hooks.GIVE_UP_S["post-edit"]
    assert "docs/api.md:6" in text
    assert "backend/svc/settings.py" in text
    assert "Fix:" in text
    assert len(text) <= hooks.POST_EDIT_CHARS


def test_an_old_broken_path_on_an_unedited_line_is_silent(repo: Path) -> None:
    _put(repo, "docs/api.md", DOC + "- Settings are read in `backend/svc/settings.py`.\n")
    _commit(repo)
    start(repo)
    _put(repo, "docs/api.md", DOC.replace("# API", "# The API") + "- Settings are read in `backend/svc/settings.py`.\n")
    assert edit(repo, "docs/api.md") is None


def test_a_removed_function_is_reported_once(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    text = _context(edit(repo, "backend/svc/models.py"))
    assert "docs/api.md:4" in text
    assert "render_page" in text
    assert "render_list" not in text
    assert edit(repo, "backend/svc/models.py") is None


def test_a_file_outside_the_docs_and_code_loads_no_analysis(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("analyzed")

    monkeypatch.setattr(hooks, "_analyze", refuse)
    start(repo)
    _put(repo, "notes.txt", "scratch\n")
    assert edit(repo, "notes.txt") is None
    assert (
        hooks.respond("post-edit", _payload(repo, "PostToolUse", tool_input={"file_path": "/elsewhere/x.md"})) is None
    )


def test_a_repository_without_a_config_gets_nothing(repo: Path) -> None:
    (repo / ".stack-intel" / "config.toml").unlink()
    start(repo)
    _remove_render_page(repo)
    assert edit(repo, "backend/svc/models.py") is None
    assert stop(repo) is None


# ── stop ────────────────────────────────────────────────────────────────


def test_a_doc_moved_through_bash_blocks_the_stop(repo: Path) -> None:
    start(repo)
    _git(repo, "mv", "docs/api.md", "docs/reference.md")
    out = stop(repo)
    assert out is not None and out["decision"] == "block"
    assert "AGENTS.md:3" in out["reason"]
    assert "docs/reference.md" in out["reason"]
    assert len(out["reason"]) <= hooks.STOP_CHARS
    assert len(out["reason"].splitlines()) <= hooks.STOP_LINES


def test_a_committed_removal_blocks_the_stop(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    _commit(repo, "remove render_page")
    out = stop(repo)
    assert out is not None and out["decision"] == "block"
    assert "render_page" in out["reason"]


def test_a_second_edit_to_a_modified_file_is_checked_again(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    first = stop(repo)
    assert first is not None and "render_list" not in first["reason"]
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    second = stop(repo, active=True)
    assert second is not None and second["decision"] == "block"
    assert "render_list" in second["reason"]


def test_unchanged_since_the_last_stop_analyzes_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    analyze = hooks._analyze

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return analyze(*args, **kwargs)

    monkeypatch.setattr(hooks, "_analyze", counted)
    start(repo)
    _remove_render_page(repo)
    assert stop(repo) is not None
    assert stop(repo, active=True) is None
    assert len(calls) == 1


def test_work_found_at_session_start_and_left_alone_is_not_reported(repo: Path) -> None:
    _remove_render_page(repo)
    start(repo)
    _put(repo, "docs/other.md", "# Other\n\nStill nothing about the code.\n")
    assert stop(repo) is None


def test_the_same_finding_set_is_not_blocked_twice(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    assert stop(repo) is not None
    _put(repo, "docs/other.md", "# Other\n\nAn unrelated edit.\n")
    assert stop(repo, active=True) is None


def test_a_changed_signature_only_tells_the_user(repo: Path) -> None:
    start(repo)
    _put(
        repo, "backend/svc/models.py", MODELS.replace("force: bool = False", "force: bool = False, quiet: bool = True")
    )
    out = stop(repo)
    assert out is not None
    assert "decision" not in out
    message = out["systemMessage"]
    assert "docs/api.md:3" in message
    assert "\n" not in message and len(message) <= hooks.MESSAGE_CHARS


def test_without_a_baseline_the_stop_measures_from_head(repo: Path) -> None:
    _remove_render_page(repo)
    out = stop(repo)
    assert out is not None and out["decision"] == "block"


def test_the_analysis_root_is_the_worktree_the_hook_runs_in(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    _remove_render_page(worktree)
    out = stop(Path(_git(worktree, "rev-parse", "--show-toplevel")))
    assert out is not None and out["decision"] == "block"
    assert stop(repo) is None


# ── State, failures, lifecycle ──────────────────────────────────────────


def test_a_baseline_is_kept_through_resume(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    hooks.respond("session-start", _payload(repo, "SessionStart", source="resume"))
    out = stop(repo)
    assert out is not None and out["decision"] == "block"


def test_concurrent_writers_lose_no_event(repo: Path, tmp_path: Path) -> None:
    script = (
        "import sys\nfrom pathlib import Path\nfrom stack_intel.hooks import Session\n"
        "s = Session(Path(sys.argv[1]), Path(sys.argv[2]))\n"
        "for i in range(50):\n    s.append('reported', [f'{sys.argv[3]}-{i}' * 40])\n"
    )
    folder = tmp_path / "session"
    procs = [subprocess.Popen([sys.executable, "-c", script, str(folder), str(repo), str(n)]) for n in range(8)]
    assert all(proc.wait(timeout=60) == 0 for proc in procs)
    values = hooks.Session(folder, repo).events("reported")
    assert len(values) == 400
    assert len({value[0] for value in values}) == 400


def test_an_unreadable_state_file_counts_as_empty(repo: Path, tmp_path: Path) -> None:
    start(repo)
    session = hooks.Session.open("s1", repo)
    assert session is not None
    (session.folder / "events.jsonl").write_bytes(b"\xff{not json\n")
    for baseline in session.folder.glob("baseline-*.json"):
        baseline.write_text("[", encoding="utf-8")
    _remove_render_page(repo)
    out = stop(repo)
    assert out is not None and out["decision"] == "block"


def test_old_session_folders_are_deleted_at_session_start(repo: Path, tmp_path: Path) -> None:
    old = tmp_path / "cache" / "hooks" / "old-session"
    old.mkdir(parents=True)
    (old / "events.jsonl").write_text("", encoding="utf-8")
    stale = time.time() - (hooks.SESSION_DAYS + 1) * 86_400
    os.utime(old / "events.jsonl", (stale, stale))
    os.utime(old, (stale, stale))
    start(repo)
    assert not old.exists()
    assert (tmp_path / "cache" / "hooks" / "s1").is_dir()


@pytest.mark.parametrize("event", sorted(hooks.GIVE_UP_S))
def test_an_error_in_any_entry_point_exits_zero_with_no_output(
    event: str, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(hooks, "_give_up_after", lambda seconds: None)
    monkeypatch.setattr(hooks, "respond", fail)
    for stdin in (json.dumps(_payload(repo, "X")).encode(), b"{not json"):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
        assert cli.main(["hook", event]) == 0
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""


def test_debug_prints_the_error_to_stderr(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(hooks, "_give_up_after", lambda seconds: None)
    monkeypatch.setenv(hooks.DEBUG_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{not json")))
    assert cli.main(["hook", "stop"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "JSONDecodeError" in captured.err


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_hung_git_is_killed_and_the_hook_exits_zero_in_time(repo: Path, tmp_path: Path) -> None:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    pids = tmp_path / "pids"
    fake = bin_dir / "git"
    fake.write_text(f'#!/bin/sh\necho $$ >> "{pids}"\nexec sleep 60\n', encoding="utf-8")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    event = "session-start"
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "stack_intel.cli", "hook", event],
        input=json.dumps(_payload(repo, "SessionStart")).encode(),
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    elapsed = time.monotonic() - started
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")
    # The interpreter's start comes on top of the hook's own allowance.
    assert elapsed < hooks.GIVE_UP_S[event] + 0.5 + 1.0
    started_pids = [int(line) for line in pids.read_text(encoding="utf-8").split()]
    assert started_pids
    time.sleep(0.2)
    for pid in started_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# ── route-context ───────────────────────────────────────────────────────


def test_route_paths_are_read_from_a_search() -> None:
    assert hooks.route_paths(r"/api/printers/\{id\}") == ["/api/printers/{id}"]
    assert hooks.route_paths("rg -n '/api/printers' web/src") == ["/api/printers"]
    assert hooks.route_paths("rg foo src/app.py") == []
    assert hooks.route_paths("/a") == []


def test_route_context_is_off_without_the_flag(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("analyzed")

    monkeypatch.setattr(hooks, "route_context", refuse)
    payload = _payload(repo, "PreToolUse", tool_name="Grep", tool_input={"pattern": "/api/printers"})
    assert hooks.respond("route-context", payload) is None


def test_route_context_gives_the_match_within_its_cap(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from stack_intel import presenters, queries
    from stack_intel.analysis_runtime import AnalysisRuntime

    _put(repo, ".stack-intel/config.toml", CONFIG + '\n[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n')

    class Matches:
        pass

    asked = []

    def route_match(data: object, **query: Any) -> Matches:
        asked.append(query["path"])
        return Matches()

    block = "GET /api/printers\n  Backend:  list_printers()  [backend/svc/main.py:6]\n  Frontend: GET '/printers'"
    monkeypatch.setattr(AnalysisRuntime, "get_routes", lambda self: {})
    monkeypatch.setattr(queries, "RouteMatches", Matches)
    monkeypatch.setattr(queries, "route_match", route_match)
    monkeypatch.setattr(presenters, "route_match", lambda result, budget: SimpleNamespace(text=block * 20))
    payload = _payload(repo, "PreToolUse", tool_name="Bash", tool_input={"command": "rg -n '/api/printers' web"})
    out = hooks.respond("route-context", payload, experimental=True)
    assert out is not None
    text = out["hookSpecificOutput"]["additionalContext"]
    assert asked == ["/api/printers"]
    assert text.startswith("stack-intel route_match:\nGET /api/printers\n  Backend:")
    assert len(text) <= hooks.ROUTE_CHARS
