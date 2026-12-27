"""The Claude Code hook lines in docs/agents.md, run exactly as documented: without stack-intel
they print nothing and exit 0, and with it they run the hook they name. The snippet is the one
``init`` writes.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from markdown_it import MarkdownIt

from stack_intel import hooks, process_group, wiring_json
from stack_intel.launcher import Launcher

pytestmark = pytest.mark.os_dependent

ROOT = Path(__file__).resolve().parent.parent
AGENTS_DOC = ROOT / "docs" / "agents.md"
SECTION = "Claude Code and Copilot CLI hooks"
SYSTEM_PATH = "/usr/bin:/bin"
EVENTS = {"SessionStart": "session-start", "PostToolUse": "post-edit", "Stop": "stop", "PreToolUse": "route-context"}
DOC_LAUNCHER = Launcher()
_FLAGS = {"stop": ["--rewake"], "route-context": ["--experimental"]}


def _fences() -> list[tuple[str, str]]:
    tokens = MarkdownIt("commonmark").parse(AGENTS_DOC.read_text(encoding="utf-8"))
    heading = ""
    fences = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            heading = tokens[index + 1].content
        elif heading == SECTION and token.type == "fence":
            fences.append((token.info.strip(), token.content))
    return fences


def _settings() -> list[dict[str, Any]]:
    return [json.loads(content) for info, content in _fences() if info == "json"]


def _handlers() -> list[tuple[str, str | None, dict[str, Any]]]:
    """``(event, matcher, handler)`` for every handler of every documented settings snippet."""
    return [
        (event, group.get("matcher"), handler)
        for settings in _settings()
        for event, groups in settings["hooks"].items()
        for group in groups
        for handler in group["hooks"]
    ]


def _lines() -> list[str]:
    commands = [handler["command"] for _, _, handler in _handlers()]
    shell = [line for info, content in _fences() if info == "sh" for line in content.splitlines() if line.strip()]
    return [*commands, *shell]


def _run(line: str, project: Path, path: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", line],
        input="{}",
        capture_output=True,
        text=True,
        cwd=cwd,
        env={"PATH": path, "CLAUDE_PROJECT_DIR": str(project), "HOME": str(cwd)},
        timeout=30,
        check=False,
    )


def _fake(directory: Path, body: str, name: str = "stack-intel") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / name
    binary.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    binary.chmod(0o755)
    return binary


def test_the_default_snippet_has_the_four_hooks_with_their_matchers_and_timeouts() -> None:
    default = _settings()[0]["hooks"]
    assert set(default) == {"SessionStart", "SubagentStart", "PostToolUse", "Stop"}
    assert default["SubagentStart"][0]["matcher"] == "Explore|Plan"
    assert default["PostToolUse"][0]["matcher"] == "Write|Edit"
    for event, _, handler in _handlers():
        if event in EVENTS:
            # The longest a run that gives up takes: its limit, the grace, the repeated kill on macOS, then the wait
            # for its child. Stop's runs in the background, for as long as its check may take.
            limit = hooks.CHECK_S if event == "Stop" else hooks.GIVE_UP_S[EVENTS[event]]
            assert handler["timeout"] > limit + hooks.GRACE_S + 2 * process_group.KILL_S, event
    assert default["Stop"][0]["hooks"][0]["asyncRewake"] is True


def test_the_default_snippet_is_what_init_writes() -> None:
    assert _settings()[0] == wiring_json.settings(DOC_LAUNCHER)


def test_the_route_context_entry_runs_only_for_rg() -> None:
    entries = [(matcher, handler) for event, matcher, handler in _handlers() if event == "PreToolUse"]
    assert [matcher for matcher, _ in entries] == ["Grep", "Bash"]
    assert entries[1][1]["if"] == "Bash(rg *)"
    assert all(handler["command"] == DOC_LAUNCHER.hook("hook route-context --experimental") for _, handler in entries)


@pytest.mark.parametrize("state", ["no venv", "no project directory", "a binary that exits 3"])
@pytest.mark.parametrize("line", _lines())
def test_every_line_is_silent_and_exits_zero_without_a_working_stack_intel(
    line: str, state: str, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    path = SYSTEM_PATH
    if state == "no project directory":
        project = tmp_path / "missing"
    elif state == "a binary that exits 3":
        _fake(project / ".venv" / "bin", "exit 3")
        _fake(tmp_path / "tools", "exit 3")
        _fake(tmp_path / "tools", "exit 3", "uvx")
        path = f"{tmp_path / 'tools'}:{SYSTEM_PATH}"
    proc = _run(line, project, path, tmp_path)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")


@pytest.mark.parametrize("line", [line for line in _lines() if "uvx" in line])
def test_every_uvx_line_runs_the_hook_it_names_from_uvs_cache(line: str, tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    tools = _fake(tmp_path / "tools", f'printf "%s\\n" "$*" >> "{calls}"', "uvx").parent
    (tmp_path / ".cache" / "stack-intel").mkdir(parents=True)
    (tmp_path / ".cache" / "stack-intel" / "latest-3.14").write_text("1.0.1 locked\n", encoding="utf-8")
    proc = _run(line, tmp_path, f"{tools}:{SYSTEM_PATH}", tmp_path)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    # The first call: SessionStart's detached REFRESH may log a second one at any time.
    argv = calls.read_text(encoding="utf-8").splitlines()[0].split()
    assert argv[:4] == ["--offline", "-p", "3.14", "stack-intel[locked]==1.0.1"]
    assert argv[4] == "hook"
    assert argv[5] in hooks.GIVE_UP_S
    assert argv[6:] == _FLAGS.get(argv[5], [])


@pytest.mark.parametrize("line", [line for line in _lines() if "stack-intel hook" in line or '"$b" hook' in line])
def test_every_line_runs_the_hook_it_names(line: str, tmp_path: Path) -> None:
    project = tmp_path / "project"
    calls = tmp_path / "calls"
    record = f'printf "%s\\n" "$*" >> "{calls}"'
    _fake(project / ".venv" / "bin", record)
    _fake(tmp_path / "tools", record)
    proc = _run(line, project, f"{tmp_path / 'tools'}:{SYSTEM_PATH}", tmp_path)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    # The first call: SessionStart's detached REFRESH may log a second one at any time.
    argv = calls.read_text(encoding="utf-8").splitlines()[0].split()
    assert argv[0] == "hook"
    assert argv[1] in hooks.GIVE_UP_S
    assert argv[2:] == _FLAGS.get(argv[1], [])


@pytest.mark.parametrize("code", [0, 1, 2, 3, 42])
@pytest.mark.parametrize("line", [line for line in _lines() if "--rewake" in line])
def test_only_the_wake_code_wakes_the_agent(line: str, code: int, tmp_path: Path) -> None:
    body = f'[ "$1" = "--version" ] && exit 0; case "$*" in *"hook stop"*) exit {code};; esac'
    tools = _fake(tmp_path / "tools", body, "uvx").parent
    _fake(tmp_path / "tools", body)
    _fake(tmp_path / "project" / ".venv" / "bin", body)
    (tmp_path / ".cache" / "stack-intel").mkdir(parents=True)
    (tmp_path / ".cache" / "stack-intel" / "latest-3.14").write_text("1.0.1 locked\n", encoding="utf-8")

    proc = _run(line, tmp_path / "project", f"{tools}:{SYSTEM_PATH}", tmp_path)

    assert proc.returncode == (2 if code == 42 else 0)
    # Claude Code throws a background hook's output away unless it wakes, and Copilot CLI shows it.
    said = "uvx" in line and code not in (0, 42)
    assert ("could not run" in proc.stdout) == said


def test_the_subagent_line_prints_the_card(tmp_path: Path) -> None:
    (line,) = [handler["command"] for event, _, handler in _handlers() if event == "SubagentStart"]
    project = tmp_path / "project"
    (project / ".stack-intel").mkdir(parents=True)
    card = ROOT / ".stack-intel" / "agent-card-subagent.json"
    shutil.copy(card, project / ".stack-intel" / card.name)
    proc = _run(line, project, SYSTEM_PATH, tmp_path)
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert json.loads(proc.stdout)["hookSpecificOutput"]["hookEventName"] == "SubagentStart"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")
def test_a_uv_run_launcher_would_fail_the_guard(tmp_path: Path) -> None:
    """The check above has teeth: the ``uv run --no-sync`` form fails without an environment."""
    uv_dir = str(Path(shutil.which("uv") or "").parent)
    proc = _run("uv run --no-sync stack-intel hook stop", tmp_path, f"{uv_dir}:{SYSTEM_PATH}", tmp_path)
    assert (proc.returncode, proc.stdout, proc.stderr) != (0, "", "")


TOOLS_BIN = ("tools", "stack-intel", ".venv", "bin")
VENV_BIN = (".venv", "bin")


@pytest.mark.parametrize(
    ("installed", "expected"),
    [((TOOLS_BIN,), "tools"), ((VENV_BIN,), "venv"), ((TOOLS_BIN, VENV_BIN), "tools"), ((), None)],
    ids=["tools only", "venv only", "both: tools wins", "neither"],
)
@pytest.mark.parametrize("line", [line for line in _lines() if '"$b" hook' in line])
def test_every_guarded_line_prefers_the_tools_project_over_the_root_venv(
    line: str, installed: tuple[tuple[str, ...], ...], expected: str | None, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    calls = tmp_path / "calls"
    for parts in installed:
        label = "tools" if parts == TOOLS_BIN else "venv"
        _fake(project.joinpath(*parts), f'printf "{label}\\n" >> "{calls}"')
    proc = _run(line, project, SYSTEM_PATH, tmp_path)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    ran = calls.read_text(encoding="utf-8").split() if calls.exists() else []
    assert ran == ([expected] if expected else [])
