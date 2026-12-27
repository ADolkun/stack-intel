"""The hooks (``stack-intel hook``) over a hermetic git repository, with Claude Code's and Copilot CLI's payloads."""

from __future__ import annotations

import ast
import contextlib
import io
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git
from hook_runs import BUDGET_S, UNHURRIED

from stack_intel import cli, git_history, hooks, repo_files, ts_bridge
from stack_intel.analysis_runtime import AnalysisRuntime

pytestmark = pytest.mark.os_dependent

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


# A run's own alarm ends it `ceil(GIVE_UP_S) + 2` s after the fork. Pushed past the 300 s the fake gits and
# the stuck call last, it cannot be what ends a run within `BUDGET_S`: only the deadline or a signal can.
ALARM_PUSHED_S = 300
PUSH_ALARM = f"import signal; alarm = signal.alarm; signal.alarm = lambda s: alarm(s and s + {ALARM_PUSHED_S}); "
# The budget of a test that ends the run at its limit. It starts once the run is where the test wants it
# (`_deadline_after`), so it has no start-up to cover.
DEADLINE_S = 1.0
# git's own timeout (`git_history._GIT_TIMEOUT_S`, 10 s) kills a hung git and lets the run end by itself, leaving
# whatever that git started: a deadline test lifts it, or the two limits race.
NO_GIT_TIMEOUT = "from stack_intel import git_history; git_history._GIT_TIMEOUT_S = 600; "


def _deadline_after(path: Path, words: int) -> str:
    """Script lines that start the run's deadline once ``path`` holds ``words`` words, so load cannot spend it
    before the run gets there: the run's wait for its child is held back until then, or until the child ends.
    """
    return (
        "import pathlib, select, time\n"
        "wait = select.select\n"
        "def held(read, write, error, timeout):\n"
        f"    path, until = pathlib.Path({str(path)!r}), time.monotonic() + {BUDGET_S}\n"
        "    while not wait(read, [], [], 0.02)[0] and time.monotonic() < until:\n"
        f"        if path.exists() and len(path.read_text().split()) >= {words}:\n"
        "            break\n"
        "    return wait(read, write, error, timeout)\n"
        "select.select = held\n"
    )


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


@pytest.mark.parametrize("event", ["post-edit", "stop"])
def test_a_command_a_doc_already_names_is_not_new_in_a_config(repo: Path, event: str) -> None:
    _put(repo, "docs/build.md", "Run `make shine`.\n")
    _put(repo, "Makefile", "build:\n\ttrue\n")
    _commit_before_the_session(repo, "a doc that fails already")
    start(repo)
    _put(repo, ".claude/settings.json", '{"permissions": {"allow": ["Bash(make shine)"]}}\n')
    assert (edit(repo, ".claude/settings.json") if event == "post-edit" else stop(repo)) is None


def test_a_line_written_in_a_linked_doc_is_reported_once(repo: Path) -> None:
    agents = "# Agents\n\nCall `render_page()`.\n"
    _put(repo, "AGENTS.md", agents)
    (repo / "CLAUDE.md").symlink_to("AGENTS.md")
    _commit_before_the_session(repo, "agent files")
    start(repo)
    _put(repo, "AGENTS.md", agents + "See `backend/svc/settings.py`.\n")
    # The removed name is what brings the link into the check.
    _remove_render_page(repo)
    out = stop(repo)
    assert out is not None
    assert ("AGENTS.md:4" in out["reason"], "CLAUDE.md:4" in out["reason"]) == (True, False), out


@pytest.mark.parametrize("event", ["post-edit", "stop"])
def test_a_script_outside_the_frontend_that_drops_a_claimed_name_is_reported(repo: Path, event: str) -> None:
    _put(repo, "tools/build.mjs", "export function bundle() {}\n")
    _put(repo, "docs/build.md", "`bundle` lives in `tools/build.mjs`.\n")
    _commit_before_the_session(repo, "a script")
    start(repo)
    _put(repo, "tools/build.mjs", "export function pack() {}\n")
    out = edit(repo, "tools/build.mjs") if event == "post-edit" else stop(repo)
    assert "bundle is no longer in tools/build.mjs" in json.dumps(out)


@pytest.mark.parametrize(("limit", "room"), [("SNAPSHOT_FILES", 1), ("SNAPSHOT_BYTES", 4_100)])
def test_scripts_outside_the_frontend_leave_the_snapshot_to_the_docs(
    repo: Path, monkeypatch: pytest.MonkeyPatch, limit: str, room: int
) -> None:
    monkeypatch.setattr(hooks, limit, room)
    _put(repo, "assets/app.js", "x".ljust(4_000) + "\n")
    _put(repo, "docs/api.md", DOC + "- More to come.\n")
    start(repo)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    assert stop(repo) is not None


def test_stop_reports_a_moved_script_that_is_past_the_snapshot(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "SNAPSHOT_FILES", 0)
    _put(repo, "tools/build.js", "export function bundle() {}\n")
    _put(repo, "tools/notes.txt", "kept\n")
    _put(repo, "docs/build.md", "Run `tools/build.js`.\n")
    _commit_before_the_session(repo, "a script")
    start(repo)
    (repo / "scripts").mkdir()
    (repo / "tools/build.js").rename(repo / "scripts/build.js")
    out = stop(repo)
    assert out is not None
    assert "scripts/build.js" in out["reason"]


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


ROUTE_LINE = "- `GET /api/printers` lists the printers.\n"


def _route_reads(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The calls that read the routes for the docs check (from the fact store or a model build)."""
    reads: list[object] = []
    doc_di = AnalysisRuntime._doc_di

    def counted(self: AnalysisRuntime, *args: Any, **kwargs: Any) -> Any:
        reads.append(args)
        return doc_di(self, *args, **kwargs)

    monkeypatch.setattr(AnalysisRuntime, "_doc_di", counted)
    return reads


def test_a_code_edit_that_cannot_break_a_route_reads_no_routes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, "docs/api.md", DOC + ROUTE_LINE)
    _commit(repo)
    reads = _route_reads(monkeypatch)
    start(repo)
    _remove_render_page(repo)
    text = _context(edit(repo, "backend/svc/models.py"))
    assert "docs/api.md:4" in text
    assert "render_page" in text
    assert reads == []
    stop(repo)
    assert reads == []


@pytest.mark.parametrize(
    ("before", "after", "cause"),
    [
        ('@app.get("/api/printers")', '@app.get("/api/devices")', "the route path /api/printers was removed"),
        ('@app.get("/api/printers")', '@app.post("/api/printers")', "no longer serves GET"),
    ],
    ids=["path", "method"],
)
def test_an_edit_of_a_route_declaration_still_reports_the_route_it_breaks(
    repo: Path, monkeypatch: pytest.MonkeyPatch, before: str, after: str, cause: str
) -> None:
    _put(repo, "docs/api.md", DOC + ROUTE_LINE)
    _commit(repo)
    reads = _route_reads(monkeypatch)
    start(repo)
    _put(repo, "backend/svc/main.py", MAIN.replace(before, after))
    text = _context(edit(repo, "backend/svc/main.py"))
    assert "docs/api.md:6: GET /api/printers" in text
    assert cause in text
    assert reads != []


def test_a_backend_that_does_not_build_silences_only_an_edit_that_can_break_a_route(
    repo: Path, analysis_fails: Callable[..., None]
) -> None:
    _put(repo, "docs/api.md", DOC + ROUTE_LINE)
    _commit(repo)
    analysis_fails("_doc_di")
    start(repo)
    _remove_render_page(repo)
    text = _context(edit(repo, "backend/svc/models.py"))
    assert "docs/api.md:4" in text
    assert "render_page" in text
    _put(repo, "backend/svc/main.py", MAIN.replace('"/api/printers"', '"/api/devices"'))
    assert edit(repo, "backend/svc/main.py") is None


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


# Copilot CLI's changelog (1.0.62) says Claude-format payloads carry Claude's tool name; its own names are
# covered too, since that is unconfirmed by a run.
EDIT_NAMES = ["Edit", "edit"]
CREATE_NAMES = ["Write", "create"]


def _copilot_edit(
    repo: Path, tool_name: str, tool_input: dict[str, Any], *, cwd: Path | None = None
) -> dict[str, Any] | None:
    payload = _payload(repo, "PostToolUse", tool_name=tool_name, tool_input=tool_input)
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return hooks.respond("post-edit", payload)


def _top_level(out: dict[str, Any] | None) -> str:
    assert out is not None
    assert set(out) == {"additionalContext"}
    return out["additionalContext"]


@pytest.mark.parametrize("tool_name", EDIT_NAMES)
def test_copilot_edit_gets_the_claude_code_text_at_the_top_level(repo: Path, tool_name: str) -> None:
    copilot = {"session_id": "s2"}
    start(repo)
    assert hooks.respond("session-start", _payload(repo, "SessionStart", source="startup") | copilot) is None
    _remove_render_page(repo)
    claude = _context(edit(repo, "backend/svc/models.py"))
    tool_input = {"path": str(repo / "backend/svc/models.py"), "old_str": "def render_page", "new_str": ""}
    payload = _payload(repo, "PostToolUse", tool_name=tool_name, tool_input=tool_input) | copilot
    assert hooks.respond("post-edit", payload) == {"additionalContext": claude}


@pytest.mark.parametrize("tool_name", CREATE_NAMES)
@pytest.mark.parametrize(("cwd", "path"), [("", "docs/new.md"), ("docs", "new.md")])
def test_copilot_create_resolves_a_relative_path_from_cwd(repo: Path, tool_name: str, cwd: str, path: str) -> None:
    start(repo)
    _put(repo, "docs/new.md", "# New\n\nSee `backend/svc/settings.py`.\n")
    text = _top_level(_copilot_edit(repo, tool_name, {"path": path, "file_text": "…"}, cwd=repo / cwd))
    assert "docs/new.md:3" in text
    assert "backend/svc/settings.py" in text


def test_a_payload_with_file_path_and_path_gets_the_claude_code_shape(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    rel = "backend/svc/models.py"
    out = _copilot_edit(repo, "Edit", {"file_path": str(repo / rel), "path": str(repo / rel)})
    assert "render_page" in _context(out)


def test_copilot_view_gets_nothing_and_its_next_edit_is_reported(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    path = str(repo / "backend/svc/models.py")
    assert _copilot_edit(repo, "Edit", {"command": "view", "path": path}) is None
    text = _top_level(_copilot_edit(repo, "Edit", {"command": "str_replace", "path": path, "old_str": "x"}))
    assert "render_page" in text


def test_copilot_apply_patch_and_a_path_outside_the_repository_get_nothing(repo: Path, tmp_path: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    outside = tmp_path / "outside" / "backend/svc/models.py"
    _put(tmp_path / "outside", "backend/svc/models.py", MODELS)
    patch = "*** Begin Patch\n*** Update File: backend/svc/models.py\n*** End Patch\n"
    assert _copilot_edit(repo, "apply_patch", {"input": patch}) is None
    assert _copilot_edit(repo, "Edit", {"path": str(outside)}) is None
    assert _copilot_edit(repo, "Edit", {"path": os.path.relpath(outside, repo)}) is None
    assert "render_page" in _top_level(_copilot_edit(repo, "Edit", {"path": "backend/svc/models.py"}))


def test_a_repository_without_a_config_gets_nothing(repo: Path) -> None:
    (repo / ".stack-intel" / "config.toml").unlink()
    start(repo)
    _remove_render_page(repo)
    assert edit(repo, "backend/svc/models.py") is None
    assert stop(repo) is None


def test_a_doc_moved_through_bash_blocks_the_stop(repo: Path) -> None:
    start(repo)
    _git(repo, "mv", "docs/api.md", "docs/reference.md")
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"
    assert "AGENTS.md:3" in out["reason"]
    assert "docs/reference.md" in out["reason"]
    assert len(out["reason"]) <= hooks.STOP_CHARS
    assert len(out["reason"].splitlines()) <= hooks.STOP_LINES


def test_a_committed_removal_blocks_the_stop(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    _commit(repo, "remove render_page")
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"
    assert "render_page" in out["reason"]


def test_a_second_edit_to_a_modified_file_is_checked_again(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    first = stop(repo)
    assert first is not None
    assert "render_list" not in first["reason"]
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    second = stop(repo, active=True)
    assert second is not None
    assert second["decision"] == "block"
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


def test_a_finding_is_blocked_once_and_a_later_one_comes_alone(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    assert stop(repo) is not None
    _put(repo, "docs/other.md", "# Other\n\nAn unrelated edit.\n")
    assert stop(repo, active=True) is None
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    later = stop(repo, active=True)
    assert later is not None
    assert "render_list" in later["reason"]
    assert "render_page" not in later["reason"]


@pytest.mark.parametrize("names", [[f"render_{n}" for n in range(10)], ["render_a"] * 5 + ["render_b"] * 5])
@pytest.mark.parametrize("fix_the_named", [True, False], ids=["fixed", "left"])
def test_findings_a_block_had_no_room_for_come_at_the_next_stop(
    repo: Path, names: list[str], fix_the_named: bool
) -> None:
    _put(repo, "backend/svc/pages.py", "".join(f"def {name}():\n    return 1\n\n\n" for name in dict.fromkeys(names)))
    lines = [f"`{name}()` draws one." for name in names]
    _put(repo, "docs/pages.md", "\n".join(lines) + "\n")
    _commit(repo)
    start(repo)
    _put(repo, "backend/svc/pages.py", "")

    def named(out: dict[str, Any] | None) -> set[int]:
        assert out is not None
        return {int(n) for n in re.findall(r"docs/pages\.md:(\d+):", out["reason"])}

    first = named(stop(repo))
    assert 0 < len(first) < len(names)
    if fix_the_named:
        _put(
            repo, "docs/pages.md", "\n".join("Gone." if n in first else line for n, line in enumerate(lines, 1)) + "\n"
        )
    else:
        _put(repo, "docs/other.md", "# Other\n\nAn unrelated edit.\n")
    assert named(stop(repo, active=True)) == set(range(1, len(names) + 1)) - first


def test_a_failed_analysis_keeps_what_was_told(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel.doc_impact import ImpactReport

    start(repo)
    _remove_render_page(repo)
    assert stop(repo) is not None
    failed = ImpactReport("base", None, limitations=({"kind": "analysis_unavailable"},))
    with monkeypatch.context() as patched:
        patched.setattr(hooks, "_analyze", lambda *_: failed)
        _put(repo, "docs/other.md", "# Other\n\nAn unrelated edit.\n")
        assert stop(repo) is None
    _put(repo, "docs/other.md", "# Other\n\nAnother.\n")
    assert stop(repo) is None


def test_a_stop_whose_repository_listing_failed_checks_again(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel import repo_files

    def fail(*_: object) -> bytes:
        raise repo_files.RepoFilesError(("git", "ls-files"), "index file corrupt", 128)

    start(repo)
    _remove_render_page(repo)
    with monkeypatch.context() as patched:
        patched.setattr(repo_files, "_run_git", fail)
        assert stop(repo) is None
    again = stop(repo)
    assert again is not None
    assert "render_page" in again["reason"]


@pytest.mark.parametrize(
    ("changed", "old", "new", "told"),
    [
        pytest.param(
            "backend/svc/models.py",
            'def render_page():\n    return "page"\n\n\n',
            "",
            "render_page",
            id="removed",
        ),
        pytest.param(
            "docs/api.md", "# API\n", "# API\n\nSee `backend/svc/settings.py`.\n", "settings.py", id="written"
        ),
        pytest.param("backend/svc/main.py", '"/api/printers"', '"/api/scanners"', "/api/printers", id="route"),
    ],
)
@pytest.mark.parametrize(
    "commit", [(), ("-am", "x"), ("--amend", "-a", "--no-edit", "--allow-empty")], ids=["open", "commit", "amend"]
)
def test_a_stop_in_which_one_git_call_failed_tells_by_the_next(
    repo: Path, monkeypatch: pytest.MonkeyPatch, changed: str, old: str, new: str, told: str, commit: tuple[str, ...]
) -> None:
    from stack_intel import code_paths, repo_files

    _put(repo, "docs/routes.md", "# Routes\n\n`GET /api/printers` lists them.\n")
    _commit(repo, "routes")
    real, before = code_paths.spawn_git, (repo / changed).read_text(encoding="utf-8")
    assert old in before
    silent: list[str] = []
    for number in itertools.count():
        calls: list[str] = []

        def spawn(
            directory: Path, *args: str, calls: list[str] = calls, fail: int = number + 1, **options: Any
        ) -> subprocess.CompletedProcess[bytes]:
            calls.append(" ".join(args))
            if len(calls) == fail:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: simulated")
            return real(directory, *args, **options)

        payload = {"session_id": f"sweep-{number}", "cwd": str(repo)}
        assert hooks.respond("session-start", {**payload, "source": "startup"}) is None
        _put(repo, changed, before.replace(old, new))
        if commit:
            _git(repo, "commit", "-q", *commit)
        replies: list[object] = []
        with monkeypatch.context() as patched:
            for module in (code_paths, git_history, repo_files):
                patched.setattr(module, "spawn_git", spawn)
            with contextlib.suppress(Exception):
                replies.append(hooks.respond("stop", payload))
        replies.append(hooks.respond("stop", payload))
        _put(repo, changed, before)
        if commit:
            _commit(repo, "back")
        if len(calls) <= number:
            break
        if told not in str(replies):
            silent.append(calls[number])

    assert number > 3
    assert silent == []


def test_a_finding_fixed_and_then_broken_again_is_told_again(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    assert stop(repo) is not None
    _put(repo, "backend/svc/models.py", MODELS)
    assert stop(repo) is None
    _remove_render_page(repo)
    again = stop(repo)
    assert again is not None
    assert "render_page" in again["reason"]


def test_a_changed_signature_says_nothing(repo: Path) -> None:
    start(repo)
    _put(
        repo, "backend/svc/models.py", MODELS.replace("force: bool = False", "force: bool = False, quiet: bool = True")
    )
    assert stop(repo) is None


def test_a_launcher_with_braces_keeps_the_hooks_speaking(repo: Path) -> None:
    _put(repo, ".stack-intel/config.toml", f'{CONFIG}\n[agents]\nlauncher = "${{STACK_INTEL:-stack-intel}}"\n')
    _commit(repo)
    start(repo)
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    context = _context(edit(repo, "backend/svc/models.py"))
    assert "render_page" in context
    assert "render_list" in context
    out = stop(repo, active=True)
    assert out is not None
    assert "render_page" in out["reason"]
    assert "render_list" in out["reason"]


def test_the_more_line_names_the_command_as_given() -> None:
    lines = [f"- line {n}" for n in range(5)]
    text, shown = hooks._fit("head", lines, 3, 1_000, "${X:-stack-intel} doc-impact")
    assert shown == 1
    assert text.splitlines()[-1] == "- … 4 more: `${X:-stack-intel} doc-impact` lists them"


def test_a_hook_names_the_latest_release_for_inits_launcher_at_another_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stack_intel import launcher
    from stack_intel.config import parse_config

    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0rc7")
    config = parse_config(f"{CONFIG}\n[agents]\nlauncher = \"uvx -p 3.14 'stack-intel[locked]@0.3.0rc6'\"\n")
    assert hooks._doc_impact(config) == "uvx -p 3.14 'stack-intel[locked]@latest' doc-impact"
    assert hooks._doc_impact(parse_config(CONFIG), "0123456789abcdef") == "stack-intel doc-impact --base 0123456789ab"


def test_a_session_start_cut_in_its_snapshot_still_leaves_a_start(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def cut(*args: object) -> None:
        raise SystemExit("ended at the limit")

    with monkeypatch.context() as patched:
        patched.setattr(hooks, "_take_start", cut)
        with pytest.raises(SystemExit):
            start(repo)
    _remove_render_page(repo)
    assert edit(repo, "backend/svc/models.py") is None
    _commit(repo)
    out = stop(repo)
    assert out is not None
    assert "render_page" in out["reason"]
    assert "its start was cut short" in out["reason"]


@pytest.mark.parametrize(
    ("source", "told"), [("startup", False), ("clear", False), ("resume", True), ("compact", True)]
)
def test_a_start_first_taken_at_a_resume_or_compaction_is_said_at_stop(repo: Path, source: str, told: bool) -> None:
    _remove_render_page(repo)
    _commit(repo)
    hooks.respond("session-start", _payload(repo, "SessionStart", source=source))
    out = stop(repo)
    assert (out is not None) == told
    assert out is None or "no record of this session" in out["reason"]
    assert stop(repo, active=True) is None


def test_the_unchecked_note_of_one_work_tree_is_said_in_another(repo: Path, tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    worktree = Path(_git(worktree, "rev-parse", "--show-toplevel"))
    _put(repo, "notes.txt", "scratch\n")
    assert edit(repo, "notes.txt") is None
    out = stop(worktree)
    assert out is not None
    assert "no record of this session" in out["reason"]
    assert stop(repo) is None


def test_a_stop_without_a_start_says_so_before_it_takes_a_snapshot(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def cut(*args: object) -> None:
        raise SystemExit("ended at the limit")

    said: list[dict[str, Any]] = []
    with monkeypatch.context() as patched:
        patched.setattr(hooks, "_take_start", cut)
        with pytest.raises(SystemExit):
            hooks.respond("stop", _payload(repo, "Stop"), emit=said.append)
    assert "no record of this session" in said[0]["reason"]
    _remove_render_page(repo)
    later = stop(repo)
    assert later is not None
    assert "render_page" in later["reason"]
    assert "first checked this session" in later["reason"]
    assert "cut short" not in later["reason"]


@pytest.mark.parametrize("edited", [False, True], ids=["shell", "edit"])
def test_what_is_done_about_the_unchecked_note_is_checked(repo: Path, edited: bool) -> None:
    out = stop(repo)
    assert out is not None
    assert "no record of this session" in out["reason"]
    _remove_render_page(repo)
    if edited:
        assert "render_page" in _context(edit(repo, "backend/svc/models.py"))
    later = stop(repo, active=True)
    assert later is not None
    assert "render_page" in later["reason"]


def test_a_stop_without_a_start_says_once_that_the_session_was_not_checked(repo: Path) -> None:
    _remove_render_page(repo)
    _commit(repo)
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"
    assert "no record of this session" in out["reason"]
    assert "stack-intel doc-check" in out["reason"]
    assert stop(repo, active=True) is None


def test_a_start_taken_by_an_edit_is_said_at_stop_and_what_follows_it_is_checked(repo: Path) -> None:
    _remove_render_page(repo)
    assert edit(repo, "backend/svc/models.py") is None
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    first = stop(repo)
    assert first is not None
    assert "no record of this session" in first["reason"]
    out = stop(repo, active=True)
    assert out is not None
    assert "render_list" in out["reason"]
    assert "render_page" not in out["reason"]


def test_a_stop_in_another_repository_with_uncommitted_work_is_silent(repo: Path, tmp_path: Path) -> None:
    other = git_init(tmp_path / "other")
    for rel, text in (
        (".stack-intel/config.toml", CONFIG),
        ("backend/svc/__init__.py", ""),
        ("backend/svc/models.py", MODELS),
        ("docs/api.md", DOC),
    ):
        _put(other, rel, text)
    _commit(other)
    start(repo)
    _remove_render_page(other)
    other_root = Path(_git(other, "rev-parse", "--show-toplevel"))
    assert stop(other_root) is None
    assert stop(other_root) is None


def test_the_analysis_root_is_the_worktree_the_hook_runs_in(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    worktree = Path(_git(worktree, "rev-parse", "--show-toplevel"))
    start(repo)
    start(worktree)
    _remove_render_page(worktree)
    out = stop(worktree)
    assert out is not None
    assert out["decision"] == "block"
    assert stop(repo) is None


def test_a_baseline_is_kept_through_resume(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    hooks.respond("session-start", _payload(repo, "SessionStart", source="resume"))
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


def test_concurrent_writers_lose_no_event(repo: Path, tmp_path: Path) -> None:
    script = (
        "import sys\nfrom pathlib import Path\nfrom stack_intel.hooks import Repo, Session\n"
        "s = Session(Path(sys.argv[1]), Repo.find(sys.argv[2]))\n"
        "for i in range(50):\n    s.append('reported', [f'{sys.argv[3]}-{i}' * 40])\n"
    )
    folder = tmp_path / "session"
    procs = [subprocess.Popen([sys.executable, "-c", script, str(folder), str(repo), str(n)]) for n in range(8)]
    assert all(proc.wait(timeout=60) == 0 for proc in procs)
    found = hooks.Repo.find(str(repo))
    assert found is not None
    values = hooks.Session(folder, found).events("reported")
    assert len(values) == 400
    assert len({value[0] for value in values}) == 400


def _session(repo: Path) -> hooks.Session:
    found = hooks.Repo.find(str(repo))
    assert found is not None
    session = hooks.Session.open("s1", found)
    assert session is not None
    return session


def test_unreadable_events_count_as_none(repo: Path) -> None:
    start(repo)
    (_session(repo).folder / "events.jsonl").write_bytes(b"\xff{not json\n")
    _remove_render_page(repo)
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


def test_an_unreadable_start_is_taken_again_silently(repo: Path) -> None:
    start(repo)
    for recorded in _session(repo).folder.glob("start-*.json"):
        recorded.write_text("[", encoding="utf-8")
    _remove_render_page(repo)
    assert stop(repo) is None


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

    monkeypatch.setattr(hooks, "_watch", lambda seconds, work: work())
    monkeypatch.setattr(hooks, "respond", fail)
    for stdin in (json.dumps(_payload(repo, "X")).encode(), b"{not json"):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
        assert cli.main(["hook", event]) == 0
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""


def test_debug_prints_the_error_to_stderr(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(hooks, "_watch", lambda seconds, work: work())
    monkeypatch.setenv(hooks.DEBUG_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{not json")))
    assert cli.main(["hook", "stop"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "JSONDecodeError" in captured.err


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads thread signal masks from /proc")
def test_sigterm_can_reach_only_the_thread_that_works_in_a_hook_run(tmp_path: Path) -> None:
    out = tmp_path / "masks"
    script = (
        "import os, signal, sys, threading\n"
        "from stack_intel import hooks\n"
        "def work():\n"
        "    working, others = [], []\n"
        "    for tid in os.listdir('/proc/self/task'):\n"
        "        with open(f'/proc/self/task/{tid}/status') as status:\n"
        "            blocked = next(line for line in status if line.startswith('SigBlk:')).split()[1]\n"
        "        held = str(int(blocked, 16) >> (signal.SIGTERM - 1) & 1)\n"
        "        (working if int(tid) == threading.get_native_id() else others).append(held)\n"
        "    with open(sys.argv[1], 'w') as f:\n"
        "        f.write(','.join(working) + ' ' + ','.join(others))\n"
        "hooks._watch(5, work)\n"
    )
    subprocess.run([sys.executable, "-c", script, str(out)], check=True, timeout=30)
    # The thread that waits for the work and the one on the lifeline hold it back.
    assert out.read_text(encoding="utf-8") == "0 1,1"


@pytest.mark.skipif(os.name == "nt", reason="fork")
def test_a_hook_run_works_without_collecting_and_as_awaited(tmp_path: Path) -> None:
    out = tmp_path / "run"
    script = (
        "import ctypes, gc, sys\n"
        "from stack_intel import hooks\n"
        "def work():\n"
        "    awaited = ctypes.CDLL(None).qos_class_self() if sys.platform == 'darwin' else 0x19\n"
        "    with open(sys.argv[1], 'w') as f:\n"
        "        f.write(f'{gc.isenabled()} {awaited:#x}')\n"
        "hooks._watch(600, work)\n"
    )
    subprocess.run([sys.executable, "-c", script, str(out)], check=True, timeout=BUDGET_S)
    assert out.read_text(encoding="utf-8") == "False 0x19"


@pytest.mark.skipif(os.name == "nt", reason="fork")
def test_a_sigterm_held_back_by_a_reply_ends_the_run_once_the_reply_is_done(tmp_path: Path) -> None:
    out = tmp_path / "steps"
    script = (
        "import os, signal, sys, time\n"
        "from stack_intel import hooks\n"
        "def note(step):\n"
        "    with open(sys.argv[1], 'a') as f:\n"
        "        f.write(step + '\\n')\n"
        "def work():\n"
        "    with hooks._uninterrupted():\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "        time.sleep(0.2)\n"
        "        note('replied')\n"
        "    time.sleep(60)\n"
        "    note('went on')\n"
        "hooks._watch(600, work)\n"
    )
    subprocess.run([sys.executable, "-c", script, str(out)], check=True, timeout=BUDGET_S)
    assert out.read_text(encoding="utf-8") == "replied\n"


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_hung_git_that_ignores_sigterm_is_killed_with_everything_it_started(repo: Path, tmp_path: Path) -> None:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    pids = tmp_path / "pids"
    fake = bin_dir / "git"
    fake.write_text(
        f'#!/bin/sh\ntrap \'\' TERM\necho $$ >> "{pids}"\nsleep 300 &\necho $! >> "{pids}"\nwait\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    event = "session-start"
    run = (
        f"{PUSH_ALARM}{NO_GIT_TIMEOUT}{_deadline_after(pids, 2)}"
        f"import sys; from stack_intel import cli, hooks; hooks.GIVE_UP_S['{event}'] = {DEADLINE_S}; "
        f"sys.argv[1:] = ['hook', '{event}']; cli.entry()"
    )
    with _hook_run(run, env, pids) as guard:
        # Far under the fake git's 300 s: returning at all is the hook giving up.
        out, err = guard.communicate(json.dumps(_payload(repo, "SessionStart")).encode(), timeout=BUDGET_S)
        assert (guard.returncode, out, err) == (0, b"", b"")
        assert len(_recorded(pids)) >= 2
        _assert_gone(_recorded(pids))


@pytest.mark.skipif(os.name == "nt", reason="process groups")
@pytest.mark.parametrize("event", sorted(hooks.GIVE_UP_S))
def test_a_run_waits_its_events_limit_then_gives_its_group_the_grace(event: str) -> None:
    """The two waits of a run that gives up, read as the numbers it passes: a wall clock on a loaded machine cannot
    tell a limit from a much longer one. The wait for the child is reported as over at once.
    """
    script = (
        "import json, select, sys\n"
        "from stack_intel import cli, hooks\n"
        "waits, end = [], hooks.end_group\n"
        "def over(read, write, error, timeout):\n"
        "    waits.append(timeout)\n"
        "    return [], [], []\n"
        "def ended(group, grace_s):\n"
        "    waits.append(grace_s)\n"
        "    end(group, 0.0)\n"
        "select.select, hooks.end_group, hooks._serve = over, ended, lambda *a, **k: None\n"
        f"cli.main(['hook', {event!r}])\n"
        "print(json.dumps(waits))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=BUDGET_S, check=True)
    assert json.loads(proc.stdout) == [hooks.GIVE_UP_S[event], hooks.GRACE_S]


# CPython runs a signal handler only between bytecodes: a signal that lands after its last check and before
# `select`'s system call leaves that wait to end by itself. Two calls made from C, with no bytecode between, put
# the signal there; `os.kill` would not do, as it runs the handler before it returns.
@pytest.mark.skipif(os.name == "nt", reason="process groups")
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_that_lands_as_the_wait_begins_ends_the_run(sig: str) -> None:
    script = (
        "import functools, operator, os, select, signal, time\n"
        "from stack_intel import cli, hooks\n"
        "wait = select.select\n"
        "def signalled(*args):\n"
        f"    calls = [functools.partial(os.killpg, os.getpgrp(), signal.{sig}), functools.partial(wait, *args)]\n"
        "    return list(map(operator.call, calls))[1]\n"
        "select.select = signalled\n"
        "hooks.GIVE_UP_S['session-start'] = 600\n"
        "hooks._serve = lambda *a, **k: time.sleep(600)\n"
        "cli.main(['hook', 'session-start'])\n"
    )
    # The run and its limit last 600 s: returning at all is the signal ending it. The run has a process group of
    # its own, so the signal reaches nothing else.
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=BUDGET_S, check=False, start_new_session=True
    )
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_run_does_not_wait_without_end_for_a_child_its_kill_did_not_end() -> None:
    script = (
        "import select, time\n"
        "from stack_intel import cli, hooks\n"
        "select.select = lambda *args: ([], [], [])\n"
        "hooks.end_group = lambda *args: None\n"
        "hooks.GIVE_UP_S['session-start'] = 600\n"
        "hooks._serve = lambda *a, **k: time.sleep(600)\n"
        "cli.main(['hook', 'session-start'])\n"
    )
    # The child sleeps 600 s and holds the output; the run's own end closes its lifeline, which ends it.
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=BUDGET_S, check=False)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")


@pytest.mark.skipif(os.name == "nt", reason="process groups")
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_before_the_handlers_are_set_ends_the_run_with_its_grace(sig: str, tmp_path: Path) -> None:
    ended = tmp_path / "ended"
    # The parent's first step after the fork is `setpgid`: there it waits for the run to be at work, then is
    # signalled, long before it has a handler.
    script = (
        "import os, pathlib, signal, time\n"
        "from stack_intel import cli, hooks\n"
        f"ended = pathlib.Path({str(ended)!r})\n"
        "ready, at_work = os.pipe()\n"
        "def work(*a, **k):\n"
        "    signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])\n"
        "    os.write(at_work, b'.')\n"
        "    signal.sigwait([signal.SIGTERM])\n"
        "    ended.touch()\n"
        "setpgid = os.setpgid\n"
        "def signalled(pid, group):\n"
        "    setpgid(pid, group)\n"
        "    if pid:\n"
        "        os.read(ready, 1)\n"
        f"        os.killpg(os.getpgrp(), signal.{sig})\n"
        "os.setpgid = signalled\n"
        "sleep = time.sleep\n"
        "def grace(seconds):\n"
        "    while seconds == hooks.GRACE_S and not ended.exists():\n"
        "        sleep(0.01)\n"
        "    sleep(seconds)\n"
        "time.sleep = grace\n"
        "hooks.GIVE_UP_S['session-start'] = 600\n"
        "hooks._serve = work\n"
        "cli.main(['hook', 'session-start'])\n"
    )
    # The grace lasts until the run has acted on its SIGTERM, so load cannot spend it. The run waits for the signal
    # instead of handling it, as a handler could miss one that lands as a sleep begins. It holds the output open until
    # it ends: returning at all is nothing left running.
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=BUDGET_S, check=False, start_new_session=True
    )
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")
    # The run had its SIGTERM, not only the SIGKILL of its lifeline.
    assert ended.exists()


@pytest.mark.skipif(os.name == "nt", reason="process groups")
@pytest.mark.parametrize("blocked", [[], ["SIGHUP"], ["SIGINT", "SIGUSR1"]], ids=["none", "SIGHUP", "SIGINT-SIGUSR1"])
def test_a_run_and_what_it_starts_block_only_the_signals_the_hook_was_started_with(
    blocked: list[str], tmp_path: Path
) -> None:
    out = tmp_path / "masks"
    mask = "sorted(s.name for s in signal.pthread_sigmask(signal.SIG_BLOCK, []))"
    child = f"import signal; print({mask})"
    # The masks of the thread that works, of a thread it starts (git runs on one), and of a process it starts.
    script = (
        "import signal, subprocess, sys, threading\n"
        "from stack_intel import hooks\n"
        f"signal.pthread_sigmask(signal.SIG_BLOCK, [getattr(signal, name) for name in {blocked!r}])\n"
        "def work():\n"
        f"    masks = [{mask}]\n"
        f"    thread = threading.Thread(target=lambda: masks.append({mask}))\n"
        "    thread.start()\n"
        "    thread.join()\n"
        f"    started = subprocess.run([sys.executable, '-c', {child!r}], capture_output=True, text=True)\n"
        "    with open(sys.argv[1], 'w') as f:\n"
        "        f.write(f'{masks[0]}\\n{masks[1]}\\n{started.stdout}')\n"
        "hooks._watch(600, work)\n"
    )
    subprocess.run([sys.executable, "-c", script, str(out)], check=True, timeout=BUDGET_S)
    assert out.read_text(encoding="utf-8").splitlines() == [str(sorted(blocked))] * 3


def _status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain", "--ignored")


def _sequence(repo: Path) -> list[dict[str, Any] | None]:
    start(repo)
    _remove_render_page(repo)
    return [edit(repo, "backend/svc/models.py"), stop(repo)]


def test_a_cache_directory_inside_the_repository_keeps_the_session_state_outside_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _sequence(repo)
    assert all(out is not None for out in outside)
    _put(repo, "backend/svc/models.py", MODELS)

    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(repo / ".stack-cache"))
    start(repo)
    _remove_render_page(repo)
    before = _status(repo)
    inside = [edit(repo, "backend/svc/models.py"), stop(repo)]
    assert inside == outside
    assert _status(repo) == before
    assert not (repo / ".stack-cache").exists()
    assert (tmp_path / "home" / ".cache" / "stack-intel" / "hooks" / "s1").is_dir()


def test_hooks_with_no_cache_directory_outside_the_repository_do_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(repo / ".stack-cache"))
    monkeypatch.setenv("HOME", str(repo))
    before = _status(repo)
    start(repo)
    assert [edit(repo, "backend/svc/models.py"), stop(repo)] == [None, None]
    _remove_render_page(repo)
    assert [edit(repo, "backend/svc/models.py"), stop(repo)] == [None, None]
    assert not (repo / ".stack-cache").exists()
    assert not (repo / ".cache").exists()
    assert [line for line in _status(repo).splitlines() if "models.py" not in line] == before.splitlines()


def test_the_hooks_git_settings_win_over_git_dash_c_and_keep_the_other_entries(repo: Path) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_PARAMETERS": "'core.fsmonitor'='true' 'gc.auto'='5' 'user.name'='it'\\''s me' 'legacy.key=old'",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "true",
        "GIT_CONFIG_KEY_1": "from.count",
        "GIT_CONFIG_VALUE_1": "kept",
    }
    env.update(hooks._git_settings(env))

    def seen(key: str) -> list[str]:
        out = subprocess.run(
            ["git", "config", "--get-all", key], cwd=repo, env=env, capture_output=True, text=True, check=False
        )
        return out.stdout.splitlines()

    assert seen("core.fsmonitor")[-1] == "false"
    assert seen("gc.auto")[-1] == "0"
    assert seen("maintenance.auto") == ["false"]
    assert seen("user.name") == ["it's me"]
    assert seen("legacy.key") == ["old"]
    assert seen("from.count") == ["kept"]
    assert hooks._git_settings({}) == {
        "GIT_CONFIG_PARAMETERS": "'core.fsmonitor'='false' 'gc.auto'='0' 'maintenance.auto'='false'"
    }


@pytest.mark.parametrize("how", ["repository config", "git -c"])
def test_the_hooks_start_no_fsmonitor_daemon(repo: Path, how: str) -> None:
    status = subprocess.run(
        ["git", "fsmonitor--daemon", "status"], cwd=repo, capture_output=True, text=True, check=False
    )
    if status.returncode == 128 or "not supported" in status.stderr:
        pytest.skip("git has no builtin fsmonitor here")
    env = {**os.environ, hooks.DEBUG_ENV: "1"}
    if how == "git -c":
        env["GIT_CONFIG_PARAMETERS"] = "'core.fsmonitor'='true'"
    else:
        _git(repo, "config", "core.fsmonitor", "true")
    script = UNHURRIED + "import sys\nfrom stack_intel import cli\nsys.exit(cli.main(['hook', sys.argv[1]]))\n"
    try:
        runs = []
        for event, payload in [
            ("session-start", _payload(repo, "SessionStart")),
            ("post-edit", _payload(repo, "PostToolUse", tool_input={"file_path": str(repo / "docs/api.md")})),
            ("stop", _payload(repo, "Stop")),
        ]:
            if event == "post-edit":
                _remove_render_page(repo)
            done = subprocess.run(
                [sys.executable, "-c", script, event],
                input=json.dumps(payload).encode(),
                capture_output=True,
                timeout=BUDGET_S + 30,
                check=False,
                env=env,
            )
            runs.append((event, done.returncode, done.stdout.decode(), done.stderr.decode()))
        assert [run[1] for run in runs] == [0, 0, 0], runs
        assert '"decision": "block"' in runs[-1][2], runs
        status = subprocess.run(
            ["git", "fsmonitor--daemon", "status"], cwd=repo, capture_output=True, text=True, check=False
        )
        assert status.returncode != 0, (status.stdout, status.stderr)
    finally:
        subprocess.run(["git", "fsmonitor--daemon", "stop"], cwd=repo, capture_output=True, check=False)


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_hook_stuck_in_one_call_that_holds_the_gil_is_ended_silently(repo: Path, tmp_path: Path) -> None:
    # A backtracking regex holds the GIL for its whole match, so no thread of the run could end it.
    began = tmp_path / "began"
    stuck = (
        f"{PUSH_ALARM}{_deadline_after(began, 1)}import os, pathlib, re, sys; from stack_intel import cli, hooks; "
        f"hooks.GIVE_UP_S['session-start'] = {DEADLINE_S}; "
        f"hooks.respond = lambda *a, **k: (pathlib.Path({str(began)!r}).write_text(str(os.getpid())), "
        "re.match('(a*)*b', 'a' * 40)); "
        "sys.exit(cli.main(['hook', 'session-start']))"
    )
    with _hook_run(stuck, None, began) as guard:
        # The match takes hours and holds the output open: returning at all is the run being ended.
        out, err = guard.communicate(json.dumps(_payload(repo, "SessionStart")).encode(), timeout=BUDGET_S)
        assert (guard.returncode, out, err) == (0, b"", b"")
        assert _recorded(began)
        _assert_gone(_recorded(began))


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _assert_gone(pids: list[int]) -> None:
    """Each of ``pids`` ends. A killed orphan stays until launchd or init reaps it, which load can delay; wait
    for that far less than the 300 s an unkilled one sleeps.
    """
    deadline = time.monotonic() + BUDGET_S
    while not all(_gone(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [pid for pid in pids if not _gone(pid)] == []


def _recorded(pids: Path) -> list[int]:
    return [int(pid) for pid in pids.read_text(encoding="utf-8").split()] if pids.exists() else []


@contextmanager
def _hook_run(script: str, env: dict[str, str] | None, pids: Path) -> Generator[subprocess.Popen[bytes]]:
    """``script`` run as the documented command runs a hook, whose `exit 0` hides the SIGKILL a run ends with, in a
    process group of its own, as Claude Code signals it. On the way out that group and every pid in ``pids`` are
    killed, so a test that fails leaves nothing running.
    """
    with subprocess.Popen(
        ["sh", "-c", f'"{sys.executable}" -c "{script}"; exit 0'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    ) as guard:
        try:
            yield guard
        finally:
            with suppress(OSError):
                os.killpg(guard.pid, signal.SIGKILL)
            for pid in _recorded(pids):
                with suppress(OSError):
                    os.kill(pid, signal.SIGKILL)


def _wait_for_git(guard: subprocess.Popen[bytes], pids: Path, count: int) -> None:
    """Wait for the fake git to have recorded ``count`` pids. A hook that gave up or failed before it reached git
    fails here with what it printed, instead of looking like a git that was only slow.
    """
    deadline = time.monotonic() + BUDGET_S
    while len(_recorded(pids)) < count:
        if guard.poll() is not None:
            if len(_recorded(pids)) >= count:
                return
            out, err = guard.communicate(timeout=5)
            pytest.fail(
                f"the hook exited with {guard.returncode} before it ran git (exit 0 with no output means it gave up): "
                f"stdout={out!r} stderr={err!r}"
            )
        assert time.monotonic() < deadline, "the hook was still running, but had not run git"
        time.sleep(0.02)


@pytest.mark.skipif(os.name == "nt", reason="process groups")
@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM], ids=["SIGKILL", "SIGTERM"])
def test_a_hook_cancelled_by_a_signal_to_its_shell_leaves_nothing_running(
    sig: signal.Signals, repo: Path, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    pids = tmp_path / "pids"
    fake = bin_dir / "git"
    fake.write_text(
        f'#!/bin/sh\ntrap \'\' TERM\necho $PPID $$ >> "{pids}"\nsleep 300 &\necho $! >> "{pids}"\nwait\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", hooks.DEBUG_ENV: "1"}
    # The signal is the subject, not the budget: a run that gave up first would never reach git.
    script = UNHURRIED + "import sys\nfrom stack_intel import cli\nsys.exit(cli.main(['hook', 'session-start']))\n"
    with _hook_run(script, env, pids) as guard:
        assert guard.stdin is not None
        guard.stdin.write(json.dumps(_payload(repo, "SessionStart")).encode())
        guard.stdin.close()
        _wait_for_git(guard, pids, 3)
        time.sleep(1.0)
        # Claude Code cancels a hook by signalling its process group.
        os.killpg(guard.pid, sig)
        guard.wait(timeout=BUDGET_S)
        _assert_gone(_recorded(pids))


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_stop_that_gives_up_before_replying_records_nothing(repo: Path, tmp_path: Path) -> None:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake = bin_dir / "git"
    hung = tmp_path / "hung"
    # The analysis's `git grep` hangs; everything else is git.
    fake.write_text(
        (
            f'#!/bin/sh\ncase " $* " in *" grep "*) echo $$ >> "{hung}"; exec sleep 30;; esac\n'
            f'exec "{shutil.which("git")}" "$@"\n'
        ),
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    shorter = (
        f"{PUSH_ALARM}{NO_GIT_TIMEOUT}{_deadline_after(hung, 1)}from stack_intel import cli, hooks; "
        f"hooks.GIVE_UP_S['stop'] = {DEADLINE_S}; cli.main(['hook', 'stop'])"
    )
    start(repo)
    _remove_render_page(repo)
    with _hook_run(shorter, env, hung) as guard:
        out, err = guard.communicate(json.dumps(_payload(repo, "Stop")).encode(), timeout=BUDGET_S)
        assert (guard.returncode, err) == (0, b"")
        said = json.loads(out)
        assert said["decision"] == "block"
        assert "did not finish" in said["reason"]
        head = _git(repo, "rev-parse", "HEAD")[:12]
        assert f"doc-impact --base {head}" in said["reason"]
        assert _recorded(hung)
    session = _session(repo)
    assert session.events("unfinished_told") == [True]
    assert session.events("blocked") == []
    assert session.events("stop_digest") == []
    _put(repo, "docs/other.md", "# Other\n\nA later edit.\n")
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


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


FRONTEND_WITH_CLIENT = (
    '\n[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n\n[[frontend.clients]]\nkind = "global"\n'
    'name = "fetch"\n'
)


def test_route_context_is_off_without_a_client(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel.analysis_runtime import AnalysisRuntime

    def refuse(self: object) -> None:
        raise AssertionError("analyzed")

    _put(repo, ".stack-intel/config.toml", CONFIG + '\n[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n')
    monkeypatch.setattr(AnalysisRuntime, "get_routes", refuse)
    payload = _payload(repo, "PreToolUse", tool_name="Grep", tool_input={"pattern": "/api/printers"})
    assert hooks.respond("route-context", payload, experimental=True) is None


def test_route_context_gives_the_match_within_its_cap(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from stack_intel import presenters, queries
    from stack_intel.analysis_runtime import AnalysisRuntime

    _put(repo, ".stack-intel/config.toml", CONFIG + FRONTEND_WITH_CLIENT)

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


BROKEN_LINE = "- Settings are read in `backend/svc/settings.py`.\n"


def test_a_users_broken_line_in_a_doc_the_agent_edits_is_not_the_agents(repo: Path) -> None:
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    start(repo)
    _put(repo, "docs/api.md", DOC.replace("stores a printer", "stores one printer") + BROKEN_LINE)
    assert edit(repo, "docs/api.md") is None
    assert stop(repo) is None


def test_a_users_removal_in_a_file_the_agent_edits_is_not_the_agents(repo: Path) -> None:
    _remove_render_page(repo)
    start(repo)
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    text = _context(edit(repo, "backend/svc/models.py"))
    assert "render_list" in text
    assert "render_page" not in text
    out = stop(repo)
    assert out is not None
    assert "render_list" in out["reason"]
    assert "render_page" not in out["reason"]


def test_a_changed_file_past_the_snapshot_is_never_reported(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "SNAPSHOT_FILES", 0)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    _remove_render_page(repo)
    start(repo)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE + "- And `backend/svc/missing.py`.\n")
    _put(repo, "backend/svc/models.py", "class Printer:\n    def save(self, force: bool = False):\n        return 1\n")
    assert edit(repo, "docs/api.md") is None
    assert edit(repo, "backend/svc/models.py") is None
    assert stop(repo) is None


def test_big_untracked_binaries_are_not_copied_and_a_doc_break_beside_them_is_reported(
    repo: Path, tmp_path: Path
) -> None:
    def binaries(name: str) -> None:
        for index in range(4):
            (repo / f"{name}-{index}.bin").write_bytes(os.urandom(3 << 20))

    binaries("before")
    start(repo)
    binaries("during")
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    started = time.monotonic()
    assert "docs/api.md:6" in _context(edit(repo, "docs/api.md"))
    out = stop(repo)
    assert time.monotonic() - started < hooks.GIVE_UP_S["post-edit"]
    assert out is not None
    assert out["decision"] == "block"
    assert "docs/api.md:6" in out["reason"]
    folder = tmp_path / "cache" / "hooks" / "s1"
    assert sum(path.stat().st_size for path in folder.rglob("*") if path.is_file()) < 1 << 20


def test_the_same_broken_text_written_again_on_another_line_is_reported_again(repo: Path) -> None:
    start(repo)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    assert "docs/api.md:6" in _context(edit(repo, "docs/api.md"))
    _put(repo, "docs/api.md", DOC + BROKEN_LINE + "\nAgain: " + BROKEN_LINE)
    assert "docs/api.md:8" in _context(edit(repo, "docs/api.md"))
    _put(repo, "docs/api.md", "# Moved down\n\n" + DOC + BROKEN_LINE + "\nAgain: " + BROKEN_LINE)
    assert edit(repo, "docs/api.md") is None


def _commit_before_the_session(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    env = {**os.environ, "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z"}
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, check=True, env=env)


def test_a_fast_forward_to_older_commits_is_not_the_sessions(repo: Path) -> None:
    _git(repo, "switch", "-q", "-c", "teammate")
    _remove_render_page(repo)
    _commit_before_the_session(repo, "teammate removes render_page")
    _git(repo, "switch", "-q", "-")
    start(repo)
    _git(repo, "merge", "-q", "--ff-only", "teammate")
    assert stop(repo) is None
    assert stop(repo) is None


def test_a_checkout_of_another_branch_is_not_the_sessions(repo: Path) -> None:
    _git(repo, "switch", "-q", "-c", "feature")
    _remove_render_page(repo)
    _commit_before_the_session(repo, "remove render_page")
    _git(repo, "switch", "-q", "-")
    _put(repo, "docs/other.md", "# Other\n\nMain moved on.\n")
    _commit(repo, "main moves")
    start(repo)
    _git(repo, "switch", "-q", "feature")
    assert stop(repo) is None


def test_a_teammates_commit_made_during_the_session_and_fast_forwarded_is_not_the_sessions(
    repo: Path, tmp_path: Path
) -> None:
    teammate = tmp_path / "teammate"
    start(repo)
    _git(repo, "worktree", "add", "-q", "-b", "teammate", str(teammate))
    _remove_render_page(teammate)
    _commit(teammate, "teammate removes render_page")
    _git(repo, "merge", "-q", "--ff-only", "teammate")
    assert stop(repo) is None
    assert stop(repo) is None


def test_an_amend_of_the_commit_the_session_started_on_is_the_sessions(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "--no-edit")
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"
    assert "render_page" in out["reason"]


def test_an_amend_of_the_sessions_own_commit_is_the_sessions(repo: Path) -> None:
    start(repo)
    _put(repo, "docs/other.md", "# Other\n\nA session edit.\n")
    _commit(repo, "session edit")
    _remove_render_page(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "--no-edit")
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


def test_a_pull_that_rebases_onto_a_teammates_commit_is_not_the_sessions(repo: Path, tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    _git(tmp_path, "clone", "-q", str(repo), str(upstream))
    start(repo)
    _remove_render_page(upstream)
    _commit(upstream, "teammate removes render_page")
    _put(repo, "docs/other.md", "# Other\n\nA session edit.\n")
    _commit(repo, "session edit")
    _git(repo, "pull", "-q", "--rebase", str(upstream), "HEAD")
    assert stop(repo) is None
    assert stop(repo) is None


def test_without_a_reflog_a_moved_head_starts_again_silently(repo: Path) -> None:
    _git(repo, "config", "core.logAllRefUpdates", "false")
    shutil.rmtree(repo / ".git" / "logs")
    start(repo)
    _remove_render_page(repo)
    _commit(repo, "remove render_page")
    assert stop(repo) is None
    assert stop(repo) is None


class Killed(BaseException):
    pass


def test_a_stop_that_was_cut_is_run_again_on_the_same_changes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    analyze = hooks._analyze
    calls = []

    def killed(*args: Any, **kwargs: Any) -> Any:
        raise Killed

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return analyze(*args, **kwargs)

    start(repo)
    _remove_render_page(repo)
    monkeypatch.setattr(hooks, "_analyze", killed)
    with pytest.raises(Killed):
        stop(repo)
    monkeypatch.setattr(hooks, "_analyze", counted)
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"
    assert len(calls) == 1
    assert stop(repo) is None
    assert len(calls) == 1


@pytest.mark.skipif(os.name == "nt", reason="fork")
@pytest.mark.parametrize("event", ["post-edit", "stop"])
def test_a_check_that_fails_is_said_unfinished_once_a_session(
    repo: Path, monkeypatch: pytest.MonkeyPatch, event: str, capfd: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    start(repo)
    _remove_render_page(repo)
    monkeypatch.setattr(hooks, "_analyze", broken)
    payload = _payload(repo, "Stop", tool_input={"file_path": str(repo / "backend/svc/models.py")})
    said = []
    for _ in range(2):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
        assert cli.main(["hook", event]) == 0
        said.append(capfd.readouterr().out)
    reply = json.loads(said[0])
    text = reply["reason"] if event == "stop" else reply["hookSpecificOutput"]["additionalContext"]
    assert "did not finish" in text
    assert "stack-intel doc-impact --base " in text
    assert said[1] == ""


def _hook(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], event: str, **tool_input: str
) -> list[dict[str, Any]]:
    """What ``stack-intel hook event`` prints, one object a line, through the process that watches the run."""
    name = {"stop": "Stop", "post-edit": "PostToolUse"}[event]
    payload = _payload(repo, name, tool_input=tool_input or {"file_path": str(repo / "backend/svc/models.py")})
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    assert cli.main(["hook", event]) == 0
    return [json.loads(line) for line in capfd.readouterr().out.splitlines()]


def _fail_the_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(hooks, "_analyze", broken)


@pytest.mark.skipif(os.name == "nt", reason="fork")
@pytest.mark.parametrize("event", ["post-edit", "stop"])
def test_a_check_that_finishes_prints_its_reply_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], event: str
) -> None:
    start(repo)
    _put(repo, "backend/svc/models.py", MODELS + "\n")
    assert _hook(repo, monkeypatch, capfd, event) == []
    _remove_render_page(repo)
    (reply,) = _hook(repo, monkeypatch, capfd, event)
    assert "did not finish" not in json.dumps(reply)


@pytest.mark.skipif(os.name == "nt", reason="fork")
def test_copilot_reads_the_unfinished_note_at_the_top_level(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    start(repo)
    _remove_render_page(repo)
    _fail_the_analysis(monkeypatch)
    (reply,) = _hook(repo, monkeypatch, capfd, "post-edit", path=str(repo / "backend/svc/models.py"))
    assert "did not finish" in reply["additionalContext"]


@pytest.mark.skipif(os.name == "nt", reason="fork")
def test_a_git_that_cannot_say_what_changed_is_not_taken_for_a_clean_check(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    start(repo)
    _remove_render_page(repo)
    monkeypatch.setattr(hooks, "_worktree_changes", lambda root: None)
    (reply,) = _hook(repo, monkeypatch, capfd, "stop")
    assert "did not finish" in reply["reason"]


@pytest.mark.skipif(os.name == "nt", reason="fork")
def test_a_note_that_cannot_be_recorded_does_not_send_every_stop_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    start(repo)
    _remove_render_page(repo)
    _fail_the_analysis(monkeypatch)
    events = _session(repo).folder / "events.jsonl"
    events.unlink(missing_ok=True)
    events.mkdir()
    assert _hook(repo, monkeypatch, capfd, "stop") == []


def test_the_unfinished_note_of_a_start_without_a_commit_names_doc_check() -> None:
    reply = hooks._unfinished_reply({"event": "stop", "copilot": False, "since": None, "launcher": None})
    assert "stack-intel doc-check`" in reply["reason"]


def test_a_block_that_was_never_printed_is_not_recorded(repo: Path) -> None:
    def broken_pipe(out: dict[str, Any]) -> None:
        raise BrokenPipeError

    start(repo)
    _remove_render_page(repo)
    with pytest.raises(BrokenPipeError):
        hooks.respond("stop", _payload(repo, "Stop"), emit=broken_pipe)
    _put(repo, "docs/other.md", "# Other\n\nA later edit.\n")
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


def test_the_hooks_never_write_the_index(repo: Path) -> None:
    index = repo / ".git" / "index"
    os.utime(repo / "backend" / "svc" / "main.py", (2_000_000_000, 2_000_000_000))
    before = (index.stat().st_mtime_ns, index.read_bytes())
    start(repo)
    _remove_render_page(repo)
    assert edit(repo, "backend/svc/models.py") is not None
    assert stop(repo) is not None
    assert (index.stat().st_mtime_ns, index.read_bytes()) == before
    assert not (repo / ".git" / "index.lock").exists()


def test_an_untracked_file_outside_a_sparse_checkout_leaves_the_hooks_working(repo: Path) -> None:
    _put(repo, "tools/run.py", "print(1)\n")
    _commit(repo, "tools")
    _git(repo, "sparse-checkout", "set", "--cone", ".stack-intel", "backend", "docs")
    _put(repo, "tools/extra.py", "print(2)\n")
    start(repo)
    _put(repo, "tools/later.py", "print(3)\n")
    _put(repo, "tools/run.py", "print(4)\n")
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    assert "docs/api.md:6" in _context(edit(repo, "docs/api.md"))
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


@pytest.mark.parametrize("dirty_before", [False, True])
def test_a_tracked_doc_in_an_ignored_directory_leaves_the_hooks_working(repo: Path, *, dirty_before: bool) -> None:
    _put(repo, "docs/kept/rules.md", "Old.\n")
    _commit(repo, "kept")
    _put(repo, ".gitignore", "docs/kept/\n")
    _commit(repo, "ignore")
    if dirty_before:
        _put(repo, "docs/kept/rules.md", "Changed before the session.\n")
    start(repo)
    _put(repo, "docs/kept/rules.md", "Changed in the session.\n")
    _remove_render_page(repo)
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


@pytest.mark.parametrize("moved_before", [False, True])
def test_a_directory_moved_behind_a_link_leaves_the_hooks_working(repo: Path, *, moved_before: bool) -> None:
    _put(repo, "docs/notes/rules.md", "Old.\n")
    _commit(repo, "notes")

    def move() -> None:
        (repo / "kept").mkdir()
        (repo / "docs/notes").rename(repo / "kept/notes")
        (repo / "docs/notes").symlink_to("../kept/notes")

    if moved_before:
        move()
    start(repo)
    if not moved_before:
        move()
    _remove_render_page(repo)
    out = stop(repo)
    assert out is not None
    assert out["decision"] == "block"


def _fake_git(monkeypatch: pytest.MonkeyPatch, outcomes: dict[str, Any]) -> list[str]:
    """Make ``git_bytes`` answer the subcommands in ``outcomes`` instead of running them: an exception is
    raised, a float is the seconds to sleep before answering ``(0, b"")``, and anything else is the
    ``(code, output)`` pair to return. Returns the subcommands answered, in the order they ended.
    """
    from stack_intel import git_history

    ended: list[str] = []
    real = git_history.git_bytes

    def fake(root: Path, *args: str, **kwargs: Any) -> Any:
        outcome = outcomes.get(args[0])
        if outcome is None:
            return real(root, *args, **kwargs)
        if isinstance(outcome, float):
            time.sleep(outcome)
            ended.append(args[0])
            return 0, b""
        ended.append(args[0])
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(git_history, "git_bytes", fake)
    return ended


def test_the_worktree_changes_list_modified_deleted_and_untracked_paths_in_git_order(repo: Path) -> None:
    assert hooks._worktree_changes(repo) == ([], [])
    _put(repo, "docs/other.md", "# Other\n\nChanged.\n")
    _put(repo, "backend/svc/models.py", "x = 1\n")
    (repo / "AGENTS.md").unlink()
    _put(repo, "zeta.txt", "z\n")
    _put(repo, "alpha/new.txt", "a\n")
    nested = repo / "scratch"
    nested.mkdir()
    _git(nested, "init", "-q")
    _put(repo, "scratch/file.txt", "n\n")
    assert hooks._worktree_changes(repo) == (
        ["AGENTS.md", "backend/svc/models.py", "docs/other.md"],
        ["alpha/new.txt", "zeta.txt"],
    )


@pytest.mark.parametrize("failing", ["diff", "ls-files"])
def test_the_worktree_changes_are_none_when_either_git_call_fails(
    failing: str, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(monkeypatch, {failing: (128, b"")})
    assert hooks._worktree_changes(repo) is None


def test_the_worktree_changes_are_none_when_both_calls_fail_even_if_the_second_raises(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended = _fake_git(monkeypatch, {"diff": (128, b""), "ls-files": RuntimeError("never asked for")})
    assert hooks._worktree_changes(repo) is None
    assert sorted(ended) == ["diff", "ls-files"]


@pytest.mark.parametrize("raising", ["diff", "ls-files"])
def test_an_exception_in_either_worktree_call_surfaces_as_it_would_in_sequence(
    raising: str, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(monkeypatch, {raising: RuntimeError("boom")})
    with pytest.raises(RuntimeError, match=r"^boom$"):
        hooks._worktree_changes(repo)


def test_both_worktree_calls_have_ended_when_the_listing_returns(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ended = _fake_git(monkeypatch, {"diff": (128, b""), "ls-files": 0.3})
    assert hooks._worktree_changes(repo) is None
    assert ended == ["diff", "ls-files"]
    assert [t.name for t in threading.enumerate() if t.name.startswith("ThreadPoolExecutor")] == []


@pytest.mark.parametrize("event", ["session-start", "post-edit"])
def test_a_worktree_call_that_raises_in_its_worker_ends_the_hook_silently_with_exit_zero(
    event: str, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if event == "post-edit":
        start(repo)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    _fake_git(monkeypatch, {"ls-files": RuntimeError("boom")})
    monkeypatch.setattr(hooks, "_watch", lambda seconds, work: work())
    stdin = json.dumps(_payload(repo, "PostToolUse", tool_input={"file_path": str(repo / "docs/api.md")}))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode())))
    assert cli.main(["hook", event]) == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    assert not (tmp_path / "cache" / "hooks" / "s1").exists() or _session(repo).events("reported") == []
    if event == "session-start":
        # The first run left `HEAD` as the start, which a second one keeps.
        shutil.rmtree(tmp_path / "cache" / "hooks" / "s1")
    monkeypatch.setenv(hooks.DEBUG_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode())))
    assert cli.main(["hook", event]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.rstrip().endswith("RuntimeError: boom")


@pytest.mark.skipif(os.name == "nt", reason="process groups")
@pytest.mark.parametrize("how", ["deadline", "SIGTERM"])
def test_a_git_hung_in_the_worker_of_the_worktree_listing_ends_with_the_group(
    how: str, repo: Path, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    pids = tmp_path / "pids"
    fake = bin_dir / "git"
    # Only the untracked listing hangs, and ignores SIGTERM; it runs in the worker while `diff` ends in the main thread.
    fake.write_text(
        f'#!/bin/sh\ncase " $* " in *" --others "*) trap \'\' TERM; echo $$ >> "{pids}"; exec sleep 300;; esac\n'
        f'exec "{shutil.which("git")}" "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    budget = DEADLINE_S if how == "deadline" else BUDGET_S
    shorter = (
        f"{PUSH_ALARM}{NO_GIT_TIMEOUT}{_deadline_after(pids, 1)}from stack_intel import cli, hooks; "
        f"hooks.GIVE_UP_S['session-start'] = {budget}; cli.main(['hook', 'session-start'])"
    )
    with _hook_run(shorter, env, pids) as guard:
        assert guard.stdin is not None
        guard.stdin.write(json.dumps(_payload(repo, "SessionStart")).encode())
        guard.stdin.close()
        _wait_for_git(guard, pids, 1)
        if how == "SIGTERM":
            os.killpg(guard.pid, signal.SIGTERM)
        out, err = guard.communicate(timeout=BUDGET_S)
        assert guard.returncode == (0 if how == "deadline" else -signal.SIGTERM)
        assert (out, err) == (b"", b"")
        _assert_gone(_recorded(pids))


def test_a_post_edit_of_a_code_file_loads_neither_the_symbol_index_nor_the_backend_model(repo: Path) -> None:
    start(repo)
    _put(repo, "backend/svc/models.py", MODELS + "\n\ndef added():\n    return 1\n")
    payload = _payload(
        repo, "PostToolUse", tool_name="Edit", tool_input={"file_path": str(repo / "backend/svc/models.py")}
    )
    probe = (
        "import json, sys\n"
        "from stack_intel import cli, hooks\n"
        f"print(json.dumps(hooks.respond('post-edit', {payload!r})))\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('stack_intel.') or m == "
        "'importlib.metadata')))\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    reply, loaded = (json.loads(line) for line in done.stdout.splitlines())
    assert reply is None
    assert {"stack_intel.doc_impact_facts", "stack_intel.py_index"} <= set(loaded)
    assert [
        module
        for module in (
            "stack_intel.symbol_resolve",
            "stack_intel.result_types",
            "stack_intel.backend_model",
            "stack_intel.app_routes",
            "stack_intel.fact_store",
            "importlib.metadata",
        )
        if module in loaded
    ] == []


LARGE_BLOCK = '''

class Ledger{i}:
    """Entries of ledger {i}."""

    def __init__(self, entries: list[int]) -> None:
        self.entries = entries

    def total(self) -> int:
        return sum(entry for entry in self.entries if entry > {i})


def balance_{i}(ledger: Ledger{i}) -> int:
    return ledger.total() - {i}
'''


def test_removing_a_documented_name_from_a_large_module_parses_it_once_per_reader(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit's base and work-tree text are each parsed once for the code delta, whatever it reads
    from them, and the work-tree text once more for the symbol index.
    """
    module = "from __future__ import annotations\n" + "".join(LARGE_BLOCK.format(i=i) for i in range(360))
    assert module.count("\n") >= 5000
    _put(repo, "backend/svc/ledgers.py", module)
    _put(repo, "docs/ledgers.md", "# Ledgers\n\n`balance_7()` gives a balance.\n")
    _commit(repo)
    start(repo)
    _put(repo, "backend/svc/ledgers.py", module.replace("def balance_7(", "def balance_seven("))
    edited = (repo / "backend/svc/ledgers.py").read_text(encoding="utf-8")
    sides = {module: "base", edited: "work tree"}
    parsed: list[str] = []
    real = ast.parse

    def counting(source: Any, *args: Any, **kwargs: Any) -> Any:
        if source in sides:
            parsed.append(sides[source])
        return real(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting)
    out = edit(repo, "backend/svc/ledgers.py")
    assert "docs/ledgers.md:3" in _context(out)
    assert sorted(parsed) == ["base", "work tree", "work tree"]


def test_a_doc_edit_is_checked_without_what_only_its_unchanged_lines_read(
    repo: Path, analysis_fails: Callable[..., None]
) -> None:
    """The doc names symbols on the lines the edit leaves alone, and the edit writes a path: neither
    the symbol index nor the backend model is built, so neither can fail the check.
    """
    analysis_fails("_doc_symbols", "_doc_di")
    start(repo)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE)
    assert "backend/svc/settings.py" in _context(edit(repo, "docs/api.md"))
    out = stop(repo)
    assert out is not None
    assert "backend/svc/settings.py" in out["reason"]


@pytest.mark.parametrize("part", [None, "_doc_symbols", "_doc_di"])
def test_a_doc_edit_is_silent_when_what_a_changed_line_reads_fails(
    repo: Path, analysis_fails: Callable[..., None], part: str | None
) -> None:
    start(repo)
    _put(repo, "docs/api.md", DOC + BROKEN_LINE + "- Call `Printer.flush()` and `GET /api/nowhere`.\n")
    if part is None:
        text = _context(edit(repo, "docs/api.md"))
        assert all(name in text for name in ("backend/svc/settings.py", "Printer.flush()", "GET /api/nowhere"))
        return
    analysis_fails(part)
    assert edit(repo, "docs/api.md") is None
    assert stop(repo) is None


@pytest.mark.os_dependent
@pytest.mark.parametrize("event", ["post-edit through the link", "post-edit of the target", "stop"])
def test_an_edit_of_the_file_a_linked_doc_points_at_is_checked(repo: Path, event: str) -> None:
    _put(repo, "notes/real.md", "Nothing yet.\n")
    (repo / "docs/link.md").symlink_to("../notes/real.md")
    _commit(repo, "link")
    start(repo)
    _put(repo, "notes/real.md", "See [the guide](gone.md).\n")

    if event == "stop":
        out = stop(repo)
    else:
        out = edit(repo, "docs/link.md" if event == "post-edit through the link" else "notes/real.md")

    assert "docs/link.md:1" in json.dumps(out), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("made", ["before the session", "in the session"])
def test_a_link_git_does_not_track_yet_leads_to_its_target(repo: Path, made: str) -> None:
    _put(repo, "notes/real.md", "Nothing yet.\n")
    _commit(repo, "notes")

    def link() -> None:
        (repo / "docs/link.md").symlink_to("../notes/real.md")

    if made == "before the session":
        link()
    start(repo)
    if made == "in the session":
        link()
    _put(repo, "notes/real.md", "See [the guide](gone.md).\n")

    out = edit(repo, "notes/real.md")

    assert "docs/link.md:1" in json.dumps(out), out


def test_a_start_that_could_not_list_the_repository_still_keeps_what_a_doc_may_be_read_from(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "CLAUDE.md", "@notes/real.md\n")
    _put(repo, "notes/real.md", "Nothing yet.\n")
    _commit(repo, "notes")
    _put(repo, "notes/real.md", "Changed before the session.\n")

    def unlisted(*args: Any, **kwargs: Any) -> Any:
        raise repo_files.RepoFilesError(("ls-files",), "git could not list the files")

    with monkeypatch.context() as patch:
        patch.setattr(repo_files, "list_repo_files", unlisted)
        start(repo)
    _put(repo, "notes/real.md", "See [the guide](gone.md).\n")

    out = edit(repo, "notes/real.md")

    assert "notes/real.md:1" in json.dumps(out), out


def test_an_unrelated_edit_ends_early_beside_an_imported_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, "CLAUDE.md", "@notes/real.md\n")
    _put(repo, "notes/real.md", "Nothing yet.\n")
    _commit(repo, "notes")
    start(repo)
    _put(repo, "LICENSE", "Terms.\n")
    checked: list[str] = []
    monkeypatch.setattr(hooks, "session_changes", lambda *args: checked.append("compared") or [])

    assert edit(repo, "LICENSE") is None
    assert not checked


def test_stop_names_a_symbol_the_session_wrote_that_the_code_does_not_have(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The search of history for the name is `doc-check`'s: it can outlast a hook's limit.
    monkeypatch.setattr(git_history, "names_never_in_code", lambda *_, **__: pytest.fail("a hook searched history"))
    start(repo)
    _put(repo, "docs/api.md", DOC + "\nCall `mirror_partner_rows()` first.\n")
    out = stop(repo)
    assert out is not None
    assert "`mirror_partner_rows()`" in out["reason"]
