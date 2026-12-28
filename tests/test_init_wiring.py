"""The ``mcp`` and ``hooks`` pieces of ``init``: the MCP server entry, Claude Code's hooks, what they keep, how
they move on an upgrade, and each written line through ``sh`` with a fake ``uvx``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import fake_uvx as fake_uvx_script
import pytest
from fixture_repo import hermetic_git, write
from init_repos import committed_repo, earlier_release, flat, scratch_repo, snapshot
from markdown_it import MarkdownIt

from stack_intel import (
    agent_json,
    cli,
    doc_sync,
    init_output,
    launcher,
    repo_init,
    repo_shape,
    repo_wiring,
    template_snapshots,
    ts_bridge,
    wiring_git,
    wiring_json,
)
from stack_intel.config import CONFIG_REL, AgentsConfig, parse_config
from stack_intel.init_text import Item
from stack_intel.launcher import Launcher
from stack_intel.repo_files import RepoFiles, list_repo_files

L = Launcher()
NEW = Launcher("3.15")
README = {"README.md": "# Shop\n"}
SETTINGS = ".claude/settings.json"
LOCAL = ".claude/settings.local.json"
OTHER_SERVER = '{\n  "mcpServers": {\n    "db": {"command": "db-mcp", "args": ["--port", "5432"]}\n  }\n}\n'
GIT_ALIAS = {
    "command": "git",
    "args": [
        "-c",
        (
            "alias.stack-intel-mcp=!exec uv run --no-project --python 3.14 --with-requirements "
            ".stack-intel/requirements.txt stack-intel mcp"
        ),
        "stack-intel-mcp",
    ],
}
VENV = (
    'b="$CLAUDE_PROJECT_DIR/tools/stack-intel/.venv/bin/stack-intel"; [ -x "$b" ] || '
    'b="$CLAUDE_PROJECT_DIR/.venv/bin/stack-intel"; [ -x "$b" ] && "$b" hook {}; exit 0'
)


class Release:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.version = "1.0.0"
        self.python = launcher.BASE
        monkeypatch.setattr(launcher, "running_version", lambda: self.version)
        monkeypatch.setattr(launcher, "python_for", lambda root, config: self.python)
        monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Release:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return Release(monkeypatch)


def init(repo: Path, *args: str) -> int:
    return repo_init.main(["--repo-root", str(repo), "--yes", *args])


def repo_with(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    return scratch_repo(tmp_path / "repo", {**README, **(files or {})})


def read(repo: Path, rel: str) -> str:
    return (repo / rel).read_text(encoding="utf-8")


def data(repo: Path, rel: str) -> object:
    return json.loads(read(repo, rel))


def set_up_twice(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    """``init``, then ``init`` again: the second run writes nothing. The first run's output."""
    assert init(repo, *args) == 0
    out = capsys.readouterr().out
    after = snapshot(repo)
    assert init(repo, *args) == 0
    assert snapshot(repo) == after
    second = capsys.readouterr().out
    assert "Nothing to write." in second
    asked = any("mcp" in arg.split(",") for arg in args)
    assert (wiring_json.APPROVE.text in flat(second)) == (asked and wiring_json.APPROVE.text in flat(out)), (
        "asked again only on --add mcp"
    )
    assert "GitHub Copilot CLI" not in second, "nothing added, nothing for Copilot CLI to pick up"
    return out


COPILOT_STEP = "In GitHub Copilot CLI, trust this folder when it asks at the start of a session. It then {uses}."


def servers(at: Launcher) -> dict[str, object]:
    return {"mcpServers": {"stack-intel": wiring_json.mcp_entry(at)}}


def test_without_the_files_both_are_created_and_the_server_is_to_be_approved(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    out = set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == servers(L)
    assert read(repo, ".mcp.json").startswith('{\n  "mcpServers": {\n    "stack-intel": {\n      "command": "sh",')
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    assert not (repo / ".github").exists()
    assert not (repo / ".vscode").exists()
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None
    assert agents.tools == "mcp"
    assert ".mcp.json new, with the stack-intel MCP server" in flat(out)
    assert ".claude/settings.json new, with 4 agent hooks" in flat(out)
    assert (
        "In Claude Code, approve the stack-intel MCP server when it asks. Until then, claude mcp list shows "
        "it as pending."
    ) in flat(out)
    assert COPILOT_STEP.format(
        uses="runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server"
    ) in flat(out)
    assert "Docs check: no problems" in flat(out)


@pytest.mark.parametrize("blank", ["", "\n  \n"])
def test_a_blank_mcp_file_gets_the_server(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], blank: str
) -> None:
    repo = repo_with(tmp_path, {".mcp.json": blank, SETTINGS: blank})
    set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == servers(L)
    assert data(repo, SETTINGS) == wiring_json.settings(L)


def test_other_servers_and_hooks_are_kept_byte_for_byte(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = (
        '{\n    "permissions": {"allow": ["Bash(make lint)"]},\n    "hooks": {\n        "Stop": [\n'
        '            {"hooks": [{"type": "command", "command": "./notify.sh"}]}\n        ]\n    }\n}\n'
    )
    repo = repo_with(tmp_path, {".mcp.json": OTHER_SERVER, SETTINGS: settings})
    set_up_twice(repo, capsys)
    mcp = read(repo, ".mcp.json")
    assert mcp.startswith(OTHER_SERVER[: OTHER_SERVER.index('"5432"]}') + len('"5432"]}')] + ",\n    ")
    assert data(repo, ".mcp.json") == {
        "mcpServers": {**json.loads(OTHER_SERVER)["mcpServers"], "stack-intel": wiring_json.mcp_entry(L)}
    }
    new = read(repo, SETTINGS)
    assert new.startswith(settings[: settings.index("./notify.sh") + len('./notify.sh"}]}')] + ",\n            {\n")
    hooks = json.loads(new)["hooks"]
    assert hooks["Stop"][0] == {"hooks": [{"type": "command", "command": "./notify.sh"}]}
    assert hooks["Stop"][1] == wiring_json.HOOKS[3].group(L)
    assert list(hooks) == ["Stop", "SessionStart", "SubagentStart", "PostToolUse"]


def test_the_copilot_and_vscode_files_get_the_server_only_when_they_exist(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {".mcp.json": "{}\n", ".github/mcp.json": "{}\n", ".vscode/mcp.json": '{\n\t"servers": {}\n}\n'}
    repo = repo_with(tmp_path, files)
    out = set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == servers(L)
    assert read(repo, ".github/mcp.json") == "{}\n", "Copilot CLI ignores it here"
    assert IGNORED in flat(out), "no server to keep"
    assert MOVE_STEP not in flat(out), "no server to keep"
    assert "starts the stack-intel MCP server." in flat(out)
    assert "claude mcp add-json" not in flat(out)
    assert read(repo, ".vscode/mcp.json").startswith('{\n\t"servers": {\n\t\t"stack-intel": {\n\t\t\t"type": "stdio",')
    assert data(repo, ".vscode/mcp.json") == {"servers": {"stack-intel": wiring_json.vscode_entry(L)}}


MOVE_STEP = "Copilot CLI ignores .github/mcp.json because .mcp.json is beside it:"
IGNORED = (
    "Copilot CLI ignores .github/mcp.json, since the repository root has a .mcp.json, which Claude Code and "
    "Copilot CLI both read; init left it as it is."
)


@pytest.mark.parametrize(
    "copilot",
    [
        '{"mcpServers": {"gh-srv": {"command": "g"}}}\n',
        '{"gh-srv": {"command": "g"}}\n',
        '{\n  // c\n  "mcpServers": {"gh-srv": {"command": "g"}},\n}\n',
        '{"mcpServers": {"root-srv": {"command": "g"}, "gh-srv": {"command": "g"}}}\n',
        json.dumps({"mcpServers": {"stack-intel": wiring_json.mcp_entry(NEW), "gh-srv": {"command": "g"}}}) + "\n",
    ],
    ids=["wrapped", "bare", "jsonc", "one-held", "beside-inits-entry-that-init-adds"],
)
def test_a_copilot_file_beside_mcp_json_is_left_with_the_way_to_keep_its_servers(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], copilot: str
) -> None:
    """Copilot CLI 1.0.129 loads only .mcp.json's root-srv here, whatever .github/mcp.json holds."""
    root = '{"mcpServers": {"root-srv": {"command": "r"}}}\n'
    repo = repo_with(tmp_path, {".mcp.json": root, ".github/mcp.json": copilot})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == copilot
    assert data(repo, ".mcp.json") == {
        "mcpServers": {"root-srv": {"command": "r"}, "stack-intel": wiring_json.mcp_entry(L)}
    }
    assert f"{MOVE_STEP} move `gh-srv` into .mcp.json and delete this file." in flat(out)
    assert IGNORED not in flat(out)


def test_a_copilot_file_beside_mcp_json_with_no_server_of_its_own_gets_no_move_step(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".mcp.json": OTHER_SERVER, ".github/mcp.json": '{"db": {"command": "other"}}\n'})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert IGNORED in flat(out)
    assert MOVE_STEP not in flat(out)


def test_an_unreadable_copilot_file_beside_mcp_json_is_not_said_to_hold_no_server(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot = '{"mcpServers": {"gh-srv": {"command": "g"}\n'
    repo = repo_with(tmp_path, {".mcp.json": OTHER_SERVER, ".github/mcp.json": copilot})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == copilot
    assert f"{MOVE_STEP} this file could not be read, so its servers are unknown;" in flat(out)
    assert IGNORED not in flat(out)


def test_a_copilot_file_beside_mcp_json_holding_only_inits_entry_gets_no_move_step(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot = json.dumps({"mcpServers": {"stack-intel": wiring_json.mcp_entry(NEW)}}) + "\n"
    repo = repo_with(tmp_path, {".mcp.json": "{}\n", ".github/mcp.json": copilot})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == copilot, "not even its launcher moves"
    assert IGNORED in flat(out)
    assert MOVE_STEP not in flat(out)


@pytest.mark.os_dependent
@pytest.mark.parametrize("link", [".mcp.json", ".github/mcp.json"])
def test_mcp_files_linked_either_way_are_one_file_written_once(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], link: str
) -> None:
    """Copilot CLI 1.0.129 loads the file through either link."""
    text = '{\n  "mcpServers": {"db": {"command": "db-mcp"}}\n}\n'
    target = ".github/mcp.json" if link == ".mcp.json" else ".mcp.json"
    repo = repo_with(tmp_path, {target: text})
    (repo / link).parent.mkdir(exist_ok=True)
    (repo / link).symlink_to(Path(os.path.relpath(repo / target, (repo / link).parent)))
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert (repo / link).is_symlink()
    assert data(repo, target) == {"mcpServers": {"db": {"command": "db-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}}
    assert read(repo, target).count('"stack-intel"') == 1
    assert "Copilot CLI ignores" not in flat(out)
    assert "add-json" not in flat(out)
    assert ".mcp.json the stack-intel MCP server" in flat(out)
    assert ".github/mcp.json (" not in flat(out)


@pytest.mark.os_dependent
def test_a_dangling_mcp_json_link_leaves_copilot_reading_the_copilot_file(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copilot CLI 1.0.129 reads .github/mcp.json when .mcp.json leads nowhere."""
    repo = repo_with(tmp_path, {".github/mcp.json": '{"mcpServers": {"db": {"command": "db-mcp"}}}\n'})
    (repo / ".mcp.json").symlink_to("missing.json")
    assert init(repo, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    assert init(repo, "--skip", "hooks") == 0
    assert "Nothing to write." in capsys.readouterr().out
    assert (repo / ".mcp.json").is_symlink()
    assert not (repo / "missing.json").exists()
    assert data(repo, ".github/mcp.json") == {
        "mcpServers": {"db": {"command": "db-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}
    }
    assert ".mcp.json is a symlink that leads nowhere, so Copilot CLI reads .github/mcp.json" in flat(out)
    assert "Copilot CLI ignores .github/mcp.json," not in flat(out)
    assert _claude_entry(out, repo) == wiring_json.mcp_entry(L)


CLAUDE_COMMAND = (
    ' && { claude mcp remove -s local stack-intel 2>/dev/null; claude mcp add-json -s local stack-intel "$e"; }'
)
READ_COMMITTED = '"$(uv run --no-project python -c \'import json; print(json.dumps(json.load(open(".github/mcp.json"))'


def _claude_line(out: str) -> str:
    """The line the Next step gives to add the server to Claude Code."""
    return next(line.strip() for line in out.splitlines() if line.strip().startswith("e="))


def _run_claude_line(line: str, cwd: Path, bin_dir: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """``line`` run by sh from ``cwd`` against a ``claude`` that logs each call, fails to remove a server that is
    not there, as Claude Code's does, and prints what it is asked to add; ``uv run --no-project python`` is
    this interpreter. The result, and the ``claude`` subcommands called.
    """
    log = bin_dir / "claude.log"
    claude = (
        f'#!/bin/sh\necho "$2" >> "{log}"\n'
        'if [ "$2" = remove ]; then echo "No MCP server named $5" >&2; exit 1; fi\nprintf %s "$6"\n'
    )
    uv = f'#!/bin/sh\n[ "$1 $2 $3" = "run --no-project python" ] || exit 9\nshift 3\nexec "{sys.executable}" "$@"\n'
    for name, script in (("claude", claude), ("uv", uv)):
        write(bin_dir / name, script).chmod(0o755)
    log.unlink(missing_ok=True)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    ran = subprocess.run(["sh", "-c", line], cwd=cwd, capture_output=True, text=True, env=env, check=False)
    return ran, log.read_text().split() if log.exists() else []


def _claude_entry(out: str, repo: Path) -> object:
    """The entry the Next step's line gives Claude Code, run from the repository root."""
    line = _claude_line(out)
    assert line.endswith(CLAUDE_COMMAND)
    ran, calls = _run_claude_line(line, repo, repo.parent / "fake-bin")
    assert (ran.returncode, ran.stderr, calls) == (0, "", ["remove", "add-json"])
    return json.loads(ran.stdout)


@pytest.mark.parametrize(
    "copilot",
    ['{\n  "mcpServers": {"db": {"command": "db-mcp"}}\n}\n', '{"db": {"command": "db-mcp"}}\n'],
    ids=["wrapped", "bare"],
)
def test_a_copilot_file_alone_gets_the_server_and_no_mcp_json_hides_it(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], copilot: str
) -> None:
    """Copilot CLI ignores a directory's .github/mcp.json once that directory has a .mcp.json."""
    repo = repo_with(tmp_path, {".github/mcp.json": copilot})
    out = set_up_twice(repo, capsys)
    assert not (repo / ".mcp.json").exists()
    db = {"db": {"command": "db-mcp"}}
    expected = (
        {"mcpServers": {**db, "stack-intel": wiring_json.mcp_entry(L)}}
        if "mcpServers" in copilot
        else {
            **db,
            "stack-intel": wiring_json.mcp_entry(L),
        }
    )
    assert data(repo, ".github/mcp.json") == expected
    assert wiring_json.APPROVE.text not in flat(out)
    assert "so stack-intel is in .github/mcp.json and init created no .mcp.json" in flat(out)
    uses = "runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server from .github/mcp.json"
    assert COPILOT_STEP.format(uses=uses) in flat(out)
    assert READ_COMMITTED in flat(out)
    assert _claude_entry(out, repo) == wiring_json.mcp_entry(L), "the entry the file holds, read from it"


def test_the_line_removes_nothing_when_it_cannot_read_the_entry(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/mcp.json": "{}\n"})
    out = set_up_twice(repo, capsys)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    ran, calls = _run_claude_line(_claude_line(out), elsewhere, tmp_path / "fake-bin")
    assert ran.returncode != 0
    assert "No such file or directory" in ran.stderr
    assert calls == [], "no remove before the entry is read"


KEYED = {
    "empty": '{\n  "servers": {}\n}\n',
    "servers": '{\n  "servers": {\n    "db": {"command": "db-mcp"}\n  }\n}\n',
    "jsonc": '{\n  // VS Code\n  "servers": {"db": {"command": "db-mcp"}},\n}\n',
    "null": '{\n  "servers": null\n}\n',
    "string": '{\n  "servers": "x"\n}\n',
    "list": '{\n  "servers": []\n}\n',
}


def _with_mcp_servers(text: str) -> tuple[str, dict[str, object]]:
    """The file as its step says to fix it, its servers in an ``mcpServers`` object in place of ``servers``, and
    those servers.
    """
    data = json.loads(agent_json.strip_jsonc(text))
    servers = data.pop("servers")
    servers = servers if isinstance(servers, dict) else {}
    return json.dumps({**data, "mcpServers": servers}, indent=2) + "\n", servers


@pytest.mark.parametrize("text", KEYED.values(), ids=KEYED.keys())
@pytest.mark.parametrize(
    ("rel", "readers"), [(".github/mcp.json", "Copilot CLI loads"), (".mcp.json", "Claude Code and Copilot CLI load")]
)
def test_a_file_keyed_by_servers_is_left_and_its_step_followed_adds_the_server(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, rel: str, readers: str
) -> None:
    """Copilot CLI 1.0.129 finds such a file malformed ("mcpServers: Required"), Claude Code too ("Missing
    mcpServers"): init adds nothing to it, never stack-intel at its top level nor an mcpServers beside it.
    """
    repo = repo_with(tmp_path, {rel: text})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, rel) == text
    assert not (repo / (".mcp.json" if rel != ".mcp.json" else ".github/mcp.json")).exists()
    args = _rerun(
        out, f"{readers} no server from {rel}, because it has VS Code's servers key. Rename the key to mcpServers"
    )
    assert args == ["--skip", "hooks", "--add", "mcp"]
    if rel == ".github/mcp.json":
        assert READ_COMMITTED not in flat(out)
        assert _claude_entry(out, repo) == wiring_json.mcp_entry(L)
    fixed, servers = _with_mcp_servers(text)
    write(repo / rel, fixed)
    assert init(repo, *args) == 0
    assert data(repo, rel) == {"mcpServers": {**servers, "stack-intel": wiring_json.mcp_entry(L)}}


EARLIER = '{{\n  "servers": {{\n    "db": {{"command": "db-mcp"}}\n  }},\n  "stack-intel": {entry}\n}}\n'


def test_the_entry_an_earlier_init_put_beside_servers_stays_and_the_rename_followed_moves_it(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copilot CLI 1.0.129 reads such a file as a bare map and loads stack-intel from it, so it stays; once the key
    is renamed, it loads only mcpServers, so init moves stack-intel under it.
    """
    text = EARLIER.format(entry=json.dumps(wiring_json.mcp_entry(L), indent=2).replace("\n", "\n  "))
    repo = repo_with(tmp_path, {".github/mcp.json": text})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == text
    assert "Copilot CLI loads the servers at the top level of .github/mcp.json but none under its servers key" in flat(
        out
    )
    assert READ_COMMITTED in flat(out)
    assert _claude_entry(out, repo) == wiring_json.mcp_entry(L)
    args = _rerun(out, "Rename that key to mcpServers")
    assert args == ["--skip", "hooks", "--add", "mcp"]
    write(repo / ".github" / "mcp.json", text.replace('"servers"', '"mcpServers"', 1))
    assert init(repo, *args) == 0
    out = capsys.readouterr().out
    assert ".github/mcp.json the misplaced stack-intel entry removed, the stack-intel MCP server added" in flat(out)
    assert data(repo, ".github/mcp.json") == {
        "mcpServers": {"db": {"command": "db-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}
    }
    assert read(repo, ".github/mcp.json").count('"stack-intel"') == 1


def test_the_entry_beside_mcp_servers_in_jsonc_is_left_with_a_note(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        '{\n  // ours\n  "mcpServers": {"db": {"command": "db-mcp"}},\n  "stack-intel": '
        + json.dumps(wiring_json.mcp_entry(L))
        + "\n}\n"
    )
    repo = repo_with(tmp_path, {".github/mcp.json": text})
    assert init(repo, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    assert read(repo, ".github/mcp.json") == text
    assert (
        ".github/mcp.json: init's 'stack-intel' at its top level is not read beside `mcpServers`; it is not plain JSON"
    ) in flat(out)


def test_a_jsonc_file_with_the_entry_beside_servers_is_moved_by_hand_as_printed(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """init edits no file with comments, so the rename step asks for the move by hand and names no init run."""
    entry = json.dumps(wiring_json.mcp_entry(L))
    text = '{\n  // ours\n  "servers": {"db": {"command": "db-mcp"}},\n  "stack-intel": ' + entry + "\n}\n"
    repo = repo_with(tmp_path, {".github/mcp.json": text})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == text
    step = flat(out)
    step = step[step.index("Copilot CLI loads the servers at the top level") :]
    step = step[: step.index("trailing commas.") + len("trailing commas.")]
    assert "move every top-level server into it, stack-intel's too. init does not edit a file with comments" in step
    assert launcher.UPGRADE not in step
    moved = '{\n  // ours\n  "mcpServers": {"db": {"command": "db-mcp"}, "stack-intel": ' + entry + "}\n}\n"
    write(repo / ".github" / "mcp.json", moved)
    after = snapshot(repo)
    assert init(repo, "--skip", "hooks") == 0
    assert snapshot(repo) == after
    assert "servers key" not in capsys.readouterr().out


def test_a_servers_list_beside_top_level_servers_gets_no_rename_step(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copilot CLI 1.0.129 loads the top-level servers and skips ``servers``; renamed, ``mcpServers: []`` would make
    it reject the whole file (Expected object).
    """
    text = json.dumps(
        {"servers": [], "other": {"command": "other-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}, indent=2
    )
    repo = repo_with(tmp_path, {".github/mcp.json": text + "\n"})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == text + "\n"
    assert "Rename" not in flat(out)


def test_the_entry_beside_an_mcp_servers_that_is_no_object_stays(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = json.dumps({"mcpServers": [], "stack-intel": wiring_json.mcp_entry(L)}, indent=2) + "\n"
    repo = repo_with(tmp_path, {".github/mcp.json": text})
    assert init(repo, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    assert read(repo, ".github/mcp.json") == text
    assert "misplaced" not in flat(out)


def test_a_servers_keyed_copilot_file_beside_mcp_json_is_ignored_and_gets_no_rename_step(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copilot CLI reads .mcp.json there and lists the same servers before and after a rename of .github/mcp.json's
    key (1.0.129).
    """
    copilot = KEYED["servers"]
    repo = repo_with(tmp_path, {".mcp.json": OTHER_SERVER, ".github/mcp.json": copilot})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == copilot
    assert IGNORED in flat(out)
    assert MOVE_STEP not in flat(out)
    assert "servers key" not in flat(out)
    assert "add-json" not in flat(out)
    assert data(repo, ".mcp.json") == {
        "mcpServers": {"db": {"command": "db-mcp", "args": ["--port", "5432"]}, "stack-intel": wiring_json.mcp_entry(L)}
    }


def test_a_copilot_file_with_no_server_gets_the_server_under_mcp_servers(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """At its top level Copilot CLI 1.0.129 would warn each session: Skipping invalid MCP server "inputs"."""
    repo = repo_with(tmp_path, {".github/mcp.json": '{"inputs": []}\n'})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert data(repo, ".github/mcp.json") == {"inputs": [], "mcpServers": {"stack-intel": wiring_json.mcp_entry(L)}}
    assert _claude_entry(out, repo) == wiring_json.mcp_entry(L)


def test_a_bare_map_mcp_json_gets_the_server_in_the_map_and_claude_code_its_ways(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copilot CLI loads a bare map from .mcp.json and would drop the team's servers beside an added mcpServers;
    Claude Code loads no server from a bare map.
    """
    db = {"db": {"command": "db-mcp"}}
    repo = repo_with(tmp_path, {".mcp.json": json.dumps(db) + "\n"})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert data(repo, ".mcp.json") == {**db, "stack-intel": wiring_json.mcp_entry(L)}
    assert "Claude Code loads no server from .mcp.json while its servers are at the top level" in flat(out)
    assert wiring_json.APPROVE.text not in flat(out)
    assert """json.load(open(".mcp.json"))["stack-intel"]""" in flat(out)
    assert _claude_entry(out, repo) == wiring_json.mcp_entry(L)
    args = _rerun(out, "Or put the servers in an mcpServers object")
    assert args == ["--skip", "hooks", "--add", "mcp"]
    write(repo / ".mcp.json", json.dumps({"mcpServers": data(repo, ".mcp.json")}, indent=2) + "\n")
    assert init(repo, *args, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    assert data(repo, ".mcp.json") == {"mcpServers": {**db, "stack-intel": wiring_json.mcp_entry(L)}}
    assert "bare map" not in flat(out)
    assert wiring_json.APPROVE.text in flat(out), "Claude Code asks for the server it had not loaded"


def test_the_entry_left_in_a_bare_map_mcp_json_moves_under_mcp_servers_with_the_teams_servers(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = {"db": {"command": "db-mcp"}}
    repo = repo_with(tmp_path, {".mcp.json": json.dumps(db) + "\n"})
    assert init(repo, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    args = _rerun(out, "Or put the servers in an mcpServers object")
    entry = json.dumps(wiring_json.mcp_entry(L))
    write(repo / ".mcp.json", '{\n  "mcpServers": {"db": {"command": "db-mcp"}},\n  "stack-intel": ' + entry + "\n}\n")
    assert init(repo, *args, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    assert ".mcp.json the misplaced stack-intel entry removed, the stack-intel MCP server added" in flat(out)
    assert data(repo, ".mcp.json") == {"mcpServers": {**db, "stack-intel": wiring_json.mcp_entry(L)}}
    assert read(repo, ".mcp.json").count('"stack-intel"') == 1
    assert wiring_json.APPROVE.text in flat(out)


def test_a_bare_map_mcp_json_with_comments_gets_the_entry_to_paste_at_its_top_level(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pasted under an added mcpServers, the entry would make Copilot CLI drop the team's servers."""
    text = '{\n  // team\n  "db": {"command": "db-mcp"},\n}\n'
    repo = repo_with(tmp_path, {".mcp.json": text})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".mcp.json") == text
    assert ".mcp.json was not changed: it is not plain JSON" in flat(out)
    assert "to the top level by hand" in flat(out)
    assert "to mcpServers by hand" not in flat(out)
    assert "Claude Code loads no server from .mcp.json while its servers are at the top level" in flat(out)


def test_a_bare_map_with_a_server_named_servers_gets_the_server_as_before(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copilot CLI reads it as a bare map and loads a server named servers: it is not keyed by servers."""
    repo = repo_with(tmp_path, {".github/mcp.json": '{\n  "servers": {"command": "npx", "args": ["x"]}\n}\n'})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert data(repo, ".github/mcp.json") == {
        "servers": {"command": "npx", "args": ["x"]},
        "stack-intel": wiring_json.mcp_entry(L),
    }
    assert "servers key" not in flat(out)


def test_an_entry_beside_servers_that_is_not_inits_is_left_and_the_piece_skipped(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = EARLIER.format(entry='{"command": "stack-intel", "args": ["mcp"]}')
    repo = repo_with(tmp_path, {".github/mcp.json": text})
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert read(repo, ".github/mcp.json") == text
    assert (
        "Not set up agent hooks, git hooks this repository already runs stack-intel its own way, so init sets "
        "up nothing that starts it:"
    ) in flat(out)
    assert (
        "Left as it is MCP server this repository already runs stack-intel its own way, so init sets up "
        "nothing that starts it:"
    ) in flat(out)
    assert ".github/mcp.json: the MCP server 'stack-intel' runs stack-intel without init's launcher" in flat(out)


def test_without_hooks_the_copilot_step_names_no_release(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/mcp.json": "{}\n"})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert COPILOT_STEP.format(uses="starts the stack-intel MCP server from .github/mcp.json") in flat(out)


def test_a_copilot_file_init_cannot_edit_gets_the_claude_step_with_the_entry(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot = '{\n  // ours\n  "mcpServers": {},\n}\n'
    repo = repo_with(tmp_path, {".github/mcp.json": copilot})
    out = set_up_twice(repo, capsys, "--skip", "hooks")
    assert read(repo, ".github/mcp.json") == copilot
    assert not (repo / ".mcp.json").exists()
    assert "and init could not add stack-intel to .github/mcp.json" in flat(out)
    assert READ_COMMITTED not in flat(out), "the entry is in no file to read, so it is inline"
    assert _claude_entry(out, repo) == wiring_json.mcp_entry(L)
    assert "GitHub Copilot CLI" not in flat(out)


def test_a_file_with_comments_is_left_alone_and_the_entry_given(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vscode = '{\n  // ours\n  "servers": {},\n}\n'
    repo = repo_with(tmp_path, {".vscode/mcp.json": vscode})
    out = set_up_twice(repo, capsys)
    assert read(repo, ".vscode/mcp.json") == vscode
    assert ".vscode/mcp.json was not changed: it is not plain JSON (" in flat(out)
    assert 'add "stack-intel": {' in flat(out)
    assert "to servers by hand" in flat(out)
    assert data(repo, ".mcp.json") == servers(L)


def test_an_mcp_json_with_comments_is_left_alone_and_the_entry_given(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mcp = '{\n  // ours\n  "mcpServers": {},\n}\n'
    repo = repo_with(tmp_path, {".mcp.json": mcp})
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert ".mcp.json was not changed: it is not plain JSON (" in flat(out)
    assert "to mcpServers by hand" in flat(out)
    assert wiring_json.APPROVE.text not in flat(out)


@pytest.mark.os_dependent
@pytest.mark.parametrize("target", ["outside", "nowhere"])
def test_an_mcp_json_symlink_that_escapes_skips_the_piece_and_the_rest_is_written(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    repo = repo_with(tmp_path)
    outside = write(tmp_path / "elsewhere.json", "{}\n")
    (repo / ".mcp.json").symlink_to(outside if target == "outside" else tmp_path / "missing.json")
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "MCP server .mcp.json is a symlink that leads outside the repository or nowhere" in flat(out)
    assert outside.read_text() == "{}\n"
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None
    assert agents.tools == "cli"


def test_a_dry_run_plans_the_launched_pieces_and_writes_nothing(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    before = snapshot(repo)
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert snapshot(repo) == before
    assert ".mcp.json new, with the stack-intel MCP server" in flat(out)
    assert ".claude/settings.json new, with 4 agent hooks" in flat(out)
    assert wiring_json.APPROVE.text not in flat(out)


def test_an_unknown_piece_names_every_piece(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--skip", "bogus") == 2
    assert "unknown piece 'bogus' (pieces: agents, mcp, hooks, git-hooks, ci)" in capsys.readouterr().err


# D11: what init keeps


def test_the_documented_git_alias_entry_and_its_pin_keep_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mcp = json.dumps({"mcpServers": {"stack-intel": GIT_ALIAS}}, indent=2) + "\n"
    files = {**README, ".mcp.json": mcp, ".stack-intel/requirements.txt": "stack-intel==0.3.0\n"}
    repo = committed_repo(tmp_path / "repo", files)
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert not (repo / SETTINGS).exists()
    assert (
        "Not set up agent hooks, git hooks this repository already runs stack-intel its own way, so init sets "
        "up nothing that starts it:"
    ) in flat(out)
    assert (
        "Left as it is MCP server this repository already runs stack-intel its own way, so init sets up "
        "nothing that starts it:"
    ) in flat(out)


def test_an_ignored_foreign_server_is_one_persons_and_kept_beside_inits_lines(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git ignores the file, so no teammate gets it: it is no evidence, and init writes its hooks; the server
    is kept and no second one is added beside it.
    """
    mcp = '{"mcpServers": {"stack-intel": {"command": "stack-intel", "args": ["mcp"]}}}\n'
    repo = committed_repo(tmp_path / "repo", {**README, ".gitignore": ".mcp.json\n"})
    write(repo / ".mcp.json", mcp)
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert ".mcp.json: the 'stack-intel' server runs stack-intel its own way, so init kept it as it is." in flat(out)
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    assert wiring_json.APPROVE.text not in flat(out)


@pytest.mark.parametrize(
    "mcp",
    [
        '{"mcpServers": {"docs": {"command": "stack-intel", "args": ["mcp"]}}}\n',
        '{\n  // ours\n  "mcpServers": {"docs": {"command": "stack-intel", "args": ["mcp"]},},\n}\n',
    ],
    ids=["json", "jsonc"],
)
@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
def test_a_server_git_sees_that_runs_stack_intel_its_own_way_keeps_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], mcp: str, tracked: bool
) -> None:
    make = committed_repo if tracked else scratch_repo
    repo = make(tmp_path / "repo", {**README, ".mcp.json": mcp})
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert not (repo / SETTINGS).exists()
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None
    assert L.text not in agents.launcher
    assert ".mcp.json: the MCP server 'docs' runs stack-intel without init's launcher" in flat(out)
    assert (
        "Not set up agent hooks, git hooks this repository already runs stack-intel its own way, so init sets "
        "up nothing that starts it:"
    ) in flat(out)
    assert (
        "Left as it is MCP server this repository already runs stack-intel its own way, so init sets up "
        "nothing that starts it:"
    ) in flat(out)


def test_tracked_venv_hooks_keep_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hooks = {
        "SessionStart": [{"hooks": [{"type": "command", "command": VENV.format("session-start")}]}],
        "PostToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": VENV.format("post-edit")}]}],
    }
    settings = json.dumps({"hooks": hooks}, indent=2) + "\n"
    repo = committed_repo(tmp_path / "repo", {**README, SETTINGS: settings})
    out = set_up_twice(repo, capsys)
    assert read(repo, SETTINGS) == settings
    assert not (repo / ".mcp.json").exists()
    assert f"{SETTINGS}: a hook runs stack-intel without init's launcher: " in flat(out)


@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
def test_venv_hooks_git_sees_keep_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], tracked: bool
) -> None:
    """init asks for .claude/settings.json to be committed, so an untracked one counts as a tracked one would."""
    hooks = {
        "PostToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": VENV.format("post-edit")}]}]
    }
    settings = json.dumps({"hooks": hooks}, indent=2) + "\n"
    make = committed_repo if tracked else scratch_repo
    repo = make(tmp_path / "repo", {**README, SETTINGS: settings})
    out = set_up_twice(repo, capsys)
    assert read(repo, SETTINGS) == settings
    assert not (repo / ".mcp.json").exists()
    assert f"{SETTINGS}: a hook runs stack-intel without init's launcher: " in flat(out)


def test_pinned_hook_lines_keep_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pinned = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "uvx stack-intel@0.3.0 hook stop"}]}]}}
    settings = json.dumps(pinned, indent=2) + "\n"
    repo = committed_repo(tmp_path / "repo", {**README, SETTINGS: settings})
    out = set_up_twice(repo, capsys)
    assert read(repo, SETTINGS) == settings
    assert not (repo / ".mcp.json").exists()
    assert f"{SETTINGS}: a hook runs stack-intel without init's launcher: uvx stack-intel@0.3.0 hook stop" in flat(out)


def test_a_hook_in_settings_local_counts_as_there(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": L.hook("hook stop")}]}]}}
    repo = repo_with(tmp_path, {LOCAL: json.dumps(local)})
    out = set_up_twice(repo, capsys)
    written = data(repo, SETTINGS)
    assert isinstance(written, dict)
    assert set(written["hooks"]) == {"SessionStart", "SubagentStart", "PostToolUse"}
    assert (
        f"The Stop hook is in {LOCAL}, which is yours only, so init did not add it to {SETTINGS} and "
        "teammates do not get it."
    ) in flat(out)


def test_hooks_only_in_settings_local_are_not_listed_as_set_up(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys, "--skip", "hooks,git-hooks")
    local = {"hooks": {hook.event: [hook.group(L)] for hook in wiring_json.HOOKS}}
    write(repo / LOCAL, json.dumps(local))
    assert init(repo, "--skip", "git-hooks") == 0
    assert "\nAlready set up: routing block, MCP server. Nothing to write.\n" in capsys.readouterr().out
    assert not (repo / SETTINGS).exists()


def test_a_piece_whose_plan_adds_a_note_is_not_listed_as_set_up(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys, "--skip", "git-hooks")
    settings = data(repo, SETTINGS)
    assert isinstance(settings, dict)
    stop = settings["hooks"].pop("Stop")
    write(repo / SETTINGS, json.dumps(settings, indent=2) + "\n")
    write(repo / LOCAL, json.dumps({"hooks": {"Stop": stop}}))
    assert init(repo, "--skip", "git-hooks") == 0
    out = flat(capsys.readouterr().out)
    assert "Already set up: routing block, MCP server. Nothing to write." in out
    assert f"Worth a look The Stop hook is in {LOCAL}, which is yours only" in out


def test_skipping_pieces_of_an_earlier_run_names_the_files_that_stay(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/ci.yml": "on: push\njobs: {}\n"})
    assert init(repo) == 0
    write(repo / wiring_git.PRE_COMMIT_REL, "repos: []\n")
    capsys.readouterr()
    assert init(repo, "--skip", "mcp,git-hooks,ci") == 0
    out = flat(capsys.readouterr().out)
    said = "left out with --skip, which removes nothing"
    assert f"MCP server {said} " in f"{out} "
    assert f"git hooks {said}: {wiring_git.LEFTHOOK_REL} stays " in f"{out} "
    assert f"CI workflow {said}: {wiring_git.WORKFLOW_REL} stays " in f"{out} "
    assert wiring_git.PRE_COMMIT_REL not in out


def test_skipping_a_hook_file_another_manager_replaced_keeps_the_managers_reason(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    (repo / wiring_git.LEFTHOOK_MAIN).unlink()
    write(repo / ".husky" / "pre-commit", "npm test\n")
    capsys.readouterr()
    assert init(repo, "--skip", "git-hooks") == 0
    out = flat(capsys.readouterr().out)
    assert "runs this repository's git hooks" in out
    assert "removes nothing" not in out


def test_a_dry_run_prints_no_copilot_step_and_a_run_that_writes_does(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--dry-run") == 0
    dry = capsys.readouterr().out
    assert "Would write" in dry
    assert "GitHub Copilot CLI" not in dry
    assert init(repo) == 0
    assert "It then runs the agent hooks (release 1.0.115 or later)" in flat(capsys.readouterr().out)


def test_skip_mcp_leaves_the_mcp_files_and_tools_alone(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys, "--skip", "mcp")
    assert not (repo / ".mcp.json").exists()
    assert (repo / SETTINGS).exists()
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None
    assert agents.tools == "cli"


def test_a_later_run_moves_inits_entries_and_adds_nothing_deleted(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys)
    settings = data(repo, SETTINGS)
    assert isinstance(settings, dict)
    del settings["hooks"]["Stop"]
    write(repo / SETTINGS, json.dumps(settings, indent=2) + "\n")
    release.python = "3.15"
    out = set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == servers(NEW)
    assert read(repo, wiring_json.MCP_SCRIPT_REL) == wiring_json.mcp_script_text(NEW)
    expected = wiring_json.settings(NEW)
    assert isinstance(expected["hooks"], dict)
    del expected["hooks"]["Stop"]
    assert data(repo, SETTINGS) == expected
    assert ".claude/settings.json stack-intel command updated" in flat(out)
    assert wiring_json.APPROVE.text not in flat(out)


def test_a_new_release_moves_nothing_but_the_record(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys)
    before = snapshot(repo)
    release.version = "1.1.0"
    set_up_twice(repo, capsys)
    after = snapshot(repo)
    assert {rel for rel in after if after[rel] != before.get(rel)} == {launcher.RECORD_REL}


def test_a_later_run_without_the_pieces_lists_them_and_adds_them_only_when_asked(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys)
    (repo / ".mcp.json").unlink()
    (repo / SETTINGS).unlink()
    out = set_up_twice(repo, capsys)
    assert (
        "Not set up MCP server, agent hooks not set up by stack-intel here. To add them, run: "
        "uvx stack-intel@latest init --add mcp,hooks"
    ) in flat(out)
    assert not (repo / ".mcp.json").exists()
    assert not (repo / SETTINGS).exists()
    out = set_up_twice(repo, capsys, "--add", "mcp,hooks")
    assert data(repo, ".mcp.json") == servers(L)
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    assert wiring_json.APPROVE.text in flat(out)


def test_a_hand_edited_entry_has_its_launcher_moved_and_keeps_its_shape(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys)
    edited = {"command": "sh", "args": ["-c", f"cd sub && exec {L.offline} mcp --verbose"], "env": {"A": "1"}}
    text = json.dumps({"mcpServers": {"stack-intel": edited}}, indent=4) + "\n"
    write(repo / ".mcp.json", text)
    release.python = "3.15"
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == text.replace(L.offline, NEW.offline)
    assert (
        ".mcp.json: server 'stack-intel' was edited, so init updated its stack-intel command and kept the "
        "rest as it is."
    ) in flat(out)


@pytest.mark.parametrize(
    "layout",
    [
        json.dumps,
        lambda value: json.dumps(value, indent="\t"),
        lambda value: json.dumps(value, indent=3, sort_keys=True),
    ],
    ids=["one-line", "tabs", "keys-reordered"],
)
def test_an_entry_equal_to_an_earlier_template_but_reformatted_is_replaced(
    release: Release,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    layout: object,
) -> None:
    def old_mcp(at: Launcher) -> dict[str, object]:
        return {"args": ["-c", f"exec {at.offline} mcp"], "command": "sh"}

    def old_stop(at: Launcher) -> dict[str, object]:
        return {"hooks": [{"type": "command", "command": at.hook("hook stop"), "timeout": 30}]}

    assert callable(layout)
    old = Launcher("3.15")
    earlier_release(monkeypatch, tmp_path / "templates", "0.9.0", {"mcp": old_mcp(old), "Stop": old_stop(old)})
    settings = wiring_json.settings(old)
    assert isinstance(settings["hooks"], dict)
    settings["hooks"]["Stop"] = [old_stop(old)]
    repo = repo_with(
        tmp_path,
        {
            ".mcp.json": layout({"mcpServers": {"stack-intel": old_mcp(old)}}) + "\n",
            SETTINGS: layout(settings) + "\n",
            launcher.RECORD_REL: launcher.record_text("0.9.0"),
        },
    )
    out = set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == servers(L)
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    assert ".mcp.json stack-intel command updated" in flat(out)
    assert f"{SETTINGS} stack-intel command updated" in flat(out)
    assert "server 'stack-intel' updated" not in flat(out)
    assert "the Stop hook updated" not in flat(out)
    assert "was edited" not in flat(out)


def test_an_edited_entry_whose_command_an_earlier_release_wrote_takes_todays_command(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """rc6's SessionStart hook and server fetched a newer release only when nothing was cached; with only a
    timeout or an env edited, each would stay on the cached release for good.
    """
    rc6 = json.loads((template_snapshots.DIRECTORY / "0.3.0rc6" / template_snapshots.ENTRIES).read_text())
    start = rc6["SessionStart"]
    start["hooks"][0]["timeout"] = 30
    server = {**rc6["mcp"], "env": {"A": "1"}}
    settings = wiring_json.settings(L)
    assert isinstance(settings["hooks"], dict)
    settings["hooks"]["SessionStart"] = [start]
    repo = repo_with(
        tmp_path,
        {
            ".mcp.json": json.dumps({"mcpServers": {"stack-intel": server}}, indent=2) + "\n",
            SETTINGS: json.dumps(settings, indent=2) + "\n",
            launcher.RECORD_REL: launcher.record_text("0.3.0rc6"),
        },
    )
    out = set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == {"mcpServers": {"stack-intel": {**wiring_json.mcp_entry(L), "env": {"A": "1"}}}}
    hooks = data(repo, SETTINGS)
    assert isinstance(hooks, dict)
    assert hooks["hooks"]["SessionStart"] == [
        {"hooks": [{"type": "command", "command": L.session_start("hook session-start"), "timeout": 30}]}
    ]
    assert "server 'stack-intel' was edited, so init replaced only the command an earlier release wrote" in flat(out)


@pytest.mark.parametrize("timeout", [None, 30], ids=["as written", "timeout edited"])
@pytest.mark.parametrize("version", template_snapshots.versions(template_snapshots.DIRECTORY)[:-1])
def test_an_earlier_releases_stop_hook_runs_in_the_background_unless_edited(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str, timeout: int | None
) -> None:
    snapshot = template_snapshots.DIRECTORY / version / template_snapshots.ENTRIES
    stop = json.loads(snapshot.read_text(encoding="utf-8"))["Stop"]
    if timeout is not None:
        stop["hooks"][0]["timeout"] = timeout
    settings = wiring_json.settings(L)
    assert isinstance(settings["hooks"], dict)
    today = settings["hooks"]["Stop"]
    assert (today[0]["hooks"][0]["asyncRewake"], today[0]["hooks"][0]["timeout"]) == (True, 130)
    settings["hooks"]["Stop"] = [stop]
    repo = repo_with(
        tmp_path,
        {SETTINGS: json.dumps(settings, indent=2) + "\n", launcher.RECORD_REL: launcher.record_text(version)},
    )

    set_up_twice(repo, capsys)

    hooks = data(repo, SETTINGS)
    assert isinstance(hooks, dict)
    # A hook that is waited for must not get `--rewake`, which would hold the turn until the check ends.
    waited = [{"hooks": [{"type": "command", "command": L.hook("hook stop"), "timeout": timeout}]}]
    assert hooks["hooks"]["Stop"] == (today if timeout is None else waited)


def test_a_waited_stop_hook_beside_one_that_runs_in_the_background_stays_waited(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = template_snapshots.DIRECTORY / "0.3.0rc12" / template_snapshots.ENTRIES
    stop = json.loads(snapshot.read_text(encoding="utf-8"))["Stop"]
    notify = {"type": "command", "command": "./notify.sh", "asyncRewake": True}
    stop["hooks"].append(notify)
    settings = wiring_json.settings(L)
    assert isinstance(settings["hooks"], dict)
    settings["hooks"]["Stop"] = [stop]
    record = launcher.record_text("0.3.0rc12")
    repo = repo_with(tmp_path, {SETTINGS: json.dumps(settings, indent=2) + "\n", launcher.RECORD_REL: record})

    set_up_twice(repo, capsys)

    hooks = data(repo, SETTINGS)
    assert isinstance(hooks, dict)
    handler = hooks["hooks"]["Stop"][0]["hooks"][0]
    assert handler["command"] == L.hook("hook stop")
    assert hooks["hooks"]["Stop"][0]["hooks"][1] == notify


def test_an_edited_stop_hook_that_runs_in_the_background_keeps_its_line(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = wiring_json.settings(L)
    assert isinstance(settings["hooks"], dict)
    handler = settings["hooks"]["Stop"][0]["hooks"][0]
    assert "hook stop --rewake" in handler["command"]
    handler["timeout"] = 200
    text = json.dumps(settings, indent=2) + "\n"
    repo = repo_with(tmp_path, {SETTINGS: text})

    set_up_twice(repo, capsys)

    assert read(repo, SETTINGS) == text


def test_an_entry_equal_to_the_current_template_but_reformatted_is_left_alone(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = json.dumps(servers(L)) + "\n"
    repo = repo_with(tmp_path, {".mcp.json": text})
    set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == text


def test_the_documented_mcp_entry_is_what_init_writes() -> None:
    install = (Path(__file__).resolve().parent.parent / "docs" / "install.md").read_text(encoding="utf-8")
    tokens = MarkdownIt("commonmark").parse(install)
    entries = [json.loads(t.content) for t in tokens if t.type == "fence" and '"command": "sh"' in t.content]
    assert entries == [servers(L)]


def test_an_entry_that_held_the_whole_program_becomes_the_short_one_and_its_script(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = {"mcpServers": {"stack-intel": {"command": "sh", "args": NEW.mcp()}}}
    repo = repo_with(tmp_path, {".mcp.json": json.dumps(held, indent=2) + "\n"})
    assert init(repo) == 0
    assert data(repo, ".mcp.json") == servers(L)
    assert read(repo, wiring_json.MCP_SCRIPT_REL) == wiring_json.mcp_script_text(L)


@pytest.mark.parametrize("edited", [False, True], ids=["unchanged", "edited"])
def test_the_script_rc12_wrote_becomes_todays_unless_edited(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], edited: bool
) -> None:
    written = (template_snapshots.DIRECTORY / "0.3.0rc12" / template_snapshots.MCP_SCRIPT).read_text(encoding="utf-8")
    if edited:
        written += "# ours\n"
    repo = repo_with(tmp_path, {wiring_json.MCP_SCRIPT_REL: written})
    release.python = "3.15"
    assert init(repo) == 0
    expected = launcher.move(written, NEW) if edited else wiring_json.mcp_script_text(NEW)
    assert read(repo, wiring_json.MCP_SCRIPT_REL) == expected
    assert (f"{wiring_json.MCP_SCRIPT_REL} was edited" in flat(capsys.readouterr().out)) is edited


def test_a_root_below_the_top_names_the_script_where_it_is(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    top = repo_with(tmp_path, {"sub project/README.md": "# Sub\n"})
    root = top / "sub project"
    assert init(root) == 0
    mcp = data(root, ".mcp.json")
    assert isinstance(mcp, dict)
    command = mcp["mcpServers"]["stack-intel"]["args"][1]
    assert command == 'exec sh "$(git rev-parse --show-toplevel)/sub project/.stack-intel/mcp.sh"'
    capsys.readouterr()
    assert init(root) == 0
    assert "Nothing to write." in capsys.readouterr().out
    assert data(root, ".mcp.json") == mcp


MCP_AT = {
    ".mcp.json": ("mcpServers", "command"),
    ".github/mcp.json": ("mcpServers", "command"),
    ".vscode/mcp.json": ("servers", "type"),
}


def held_entry(rel: str, form: str) -> dict[str, object]:
    entry: dict[str, object] = {"command": "sh", "args": NEW.mcp()}
    if rel == ".vscode/mcp.json":
        entry = {"type": "stdio", **entry}
    return {**entry, "env": {"A": "1"}} if form == "edited" else entry


def script_named(root: Path, rel: str) -> Path:
    servers = json.loads(read(root, rel))[MCP_AT[rel][0]]
    command = servers["stack-intel"]["args"][1]
    named = re.fullmatch(r'exec sh "\$\(git rev-parse --show-toplevel\)/(.+)"', command)
    assert named, command
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True, check=True)
    return Path(top.stdout.strip()) / named[1]


@pytest.mark.os_dependent
@pytest.mark.parametrize("place", ["top", "below", "moved"])
@pytest.mark.parametrize("form", ["release", "edited"])
@pytest.mark.parametrize("rel", list(MCP_AT))
def test_every_upgraded_entry_names_the_script_init_wrote(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str, form: str, place: str
) -> None:
    held = {MCP_AT[rel][0]: {"stack-intel": held_entry(rel, form)}}
    folder = "" if place == "top" else "ren/"
    top = repo_with(tmp_path, {f"{folder}{rel}": json.dumps(held, indent=2) + "\n"})
    root = top / folder
    assert init(root, "--add", "mcp") == 0
    if place == "moved":
        root = root.rename(top / "ren2")
        assert init(root) == 0
    assert script_named(root, rel).is_file()
    assert script_named(root, rel).parent.parent == root.resolve()


@pytest.mark.parametrize(
    "files",
    [
        {".github/mcp.json": '{"servers": {}}\n'},
        {".github/mcp.json": '{"mcpServers": {},}\n'},
        {".mcp.json": '// ours\n{"mcpServers": {}}\n'},
    ],
    ids=["servers-key", "copilot-trailing-comma", "claude-comment"],
)
def test_a_run_that_only_prints_the_entry_writes_the_script_it_starts(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
) -> None:
    top = repo_with(tmp_path, {f"sub/{rel}": text for rel, text in files.items()})
    assert init(top / "sub") == 0
    out = capsys.readouterr().out
    assert "sub/.stack-intel/mcp.sh" in out
    script = top / "sub" / wiring_json.MCP_SCRIPT_REL
    assert script.is_file()
    # A later run prints it again only where --add asks for the server.
    script.unlink()
    assert init(top / "sub", "--add", "mcp") == 0
    assert script.is_file()


@pytest.mark.parametrize("rel", [".github/mcp.json", ".vscode/mcp.json"])
def test_a_later_run_that_says_to_change_an_entry_by_hand_writes_the_script(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    (repo / ".mcp.json").unlink()
    (repo / wiring_json.MCP_SCRIPT_REL).unlink()
    held = {MCP_AT[rel][0]: {"stack-intel": held_entry(rel, "release")}}
    write(repo / rel, "// ours\n" + json.dumps(held) + "\n")
    capsys.readouterr()
    assert init(repo) == 0
    assert 'set "args" to:' in flat(capsys.readouterr().out)
    assert (repo / wiring_json.MCP_SCRIPT_REL).is_file()


def test_a_line_someone_changed_in_a_file_init_does_not_edit_gets_no_args_to_set(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    changed = [NEW.mcp()[0], NEW.mcp()[1] + " --repo-root ."]
    held = json.dumps({"servers": {"stack-intel": {"command": "sh", "args": changed}}})
    write(repo / ".vscode/mcp.json", f"// ours\n{held}\n")
    assert init(repo) == 0
    assert 'set "args" to:' not in flat(capsys.readouterr().out)


@pytest.fixture
def fake_uvx(tmp_path: Path) -> Path:
    return fake_uvx_script.install(tmp_path / "bin")


@pytest.fixture
def lines(release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    """Each caller's ``sh`` script, read from the files ``init`` wrote."""
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    capsys.readouterr()
    settings = data(repo, SETTINGS)
    mcp = data(repo, ".mcp.json")
    assert isinstance(settings, dict)
    assert isinstance(mcp, dict)
    found = {event: groups[0]["hooks"][0]["command"] for event, groups in settings["hooks"].items()}
    server = mcp["mcpServers"]["stack-intel"]
    assert server["command"] == "sh"
    assert server == wiring_json.mcp_entry(Launcher())
    return {**found, "mcp": read(repo, wiring_json.MCP_SCRIPT_REL)}


# The server's line runs here as ``sh -c``, so the script's folder reads as sh's own.
SERVER = "mcp --repo-root /"


def sh(line: str, tmp_path: Path, bin_dir: Path | None, **env: str) -> subprocess.CompletedProcess[str]:
    path = f"{bin_dir}:/usr/bin:/bin" if bin_dir is not None else "/usr/bin:/bin"
    full = {
        "PATH": path,
        "UVX_LOG": str(tmp_path / "uvx.log"),
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "user-cache"),
        "CLAUDE_PROJECT_DIR": "/nowhere",
    }
    return subprocess.run(
        ["/bin/sh", "-c", line],
        capture_output=True,
        text=True,
        env={**full, **env},
        stdin=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )


def calls(tmp_path: Path, count: int = 0) -> list[str]:
    return fake_uvx_script.calls(tmp_path / "uvx.log", count)


def cache(tmp_path: Path, *entries: str) -> None:
    fake_uvx_script.cache(tmp_path / "uvx.log", *entries)


def fetched(tmp_path: Path) -> None:
    """What an earlier fetch leaves: 1.0.1 locked in uv's cache, and its record."""
    cache(tmp_path, "locked-1.0.1")
    write(tmp_path / "user-cache" / "latest-3.14", "1.0.1 locked\n")


LEARN = fake_uvx_script.learn_call()
PROBE = "-p 3.14 stack-intel[locked]==1.0.1 --version"
OFFLINE = "--offline -p 3.14 stack-intel[locked]==1.0.1"
NOTE = "stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked\n"
HOOK_EVENTS = ("SessionStart", "SubagentStart", "PostToolUse", "Stop")


@pytest.mark.parametrize("event", HOOK_EVENTS)
def test_without_uv_every_hook_is_silent(lines: dict[str, str], tmp_path: Path, event: str) -> None:
    out = sh(lines[event], tmp_path, None)
    assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


@pytest.mark.parametrize("event", HOOK_EVENTS)
def test_a_failing_uvx_leaves_every_hook_quiet_on_stdout(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, event: str
) -> None:
    out = sh(lines[event], tmp_path, fake_uvx, FAILS="1")
    assert (out.returncode, out.stdout) == (0, "")


# Without a record, a release in uv's cache may be older than the newest (0.3.0rc6 and earlier wrote none).
WARMTH = {"warm": True, "empty": False, "older-cached-without-record": False}


def warm_up(tmp_path: Path, name: str) -> None:
    if name == "warm":
        fetched(tmp_path)
    elif name == "older-cached-without-record":
        cache(tmp_path, "locked-1.0.0")


@pytest.mark.parametrize(("event", "args"), [("PostToolUse", "hook post-edit"), ("Stop", "hook stop --rewake")])
@pytest.mark.parametrize("warmth", WARMTH)
def test_an_edit_hook_runs_from_the_cache_and_never_goes_online(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, event: str, args: str, warmth: str
) -> None:
    warm_up(tmp_path, warmth)
    out = sh(lines[event], tmp_path, fake_uvx)
    assert (out.returncode, out.stdout) == (0, f"ran locked 1.0.1: {OFFLINE} {args}\n" if WARMTH[warmth] else "")
    subprocess.run(["sleep", "0.2"], check=True)
    assert calls(tmp_path) == ([f"{OFFLINE} {args}"] if WARMTH[warmth] else [])


@pytest.mark.parametrize("warmth", WARMTH)
def test_session_start_runs_the_hook_from_the_cache_and_refreshes_on_every_start(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, warmth: str
) -> None:
    warm_up(tmp_path, warmth)
    out = sh(lines["SessionStart"], tmp_path, fake_uvx)
    ran = WARMTH[warmth]
    assert (out.returncode, out.stdout) == (0, f"ran locked 1.0.1: {OFFLINE} hook session-start\n" if ran else "")
    hook = f"{OFFLINE} hook session-start"
    assert calls(tmp_path, 3) == ([hook, LEARN, PROBE] if ran else [LEARN, PROBE, hook])


def test_the_subagent_hook_prints_the_card(lines: dict[str, str], tmp_path: Path) -> None:
    card = write(tmp_path / "project" / ".stack-intel" / "agent-card-subagent.json", '{"card": 1}\n')
    out = sh(lines["SubagentStart"], tmp_path, None, CLAUDE_PROJECT_DIR=str(card.parent.parent))
    assert (out.returncode, out.stdout) == (0, '{"card": 1}\n')


def test_when_the_newest_locked_set_cannot_be_installed_every_line_runs_the_newest_release_unlocked(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path
) -> None:
    """An older release's locked set in the cache is never run once a refresh has seen the newer one."""
    cache(tmp_path, "locked-1.0.0")
    record = tmp_path / "user-cache" / "latest-3.14"
    sh(lines["SessionStart"], tmp_path, fake_uvx, LOCKED_FAILS="1")
    calls(tmp_path, 3)
    for _ in range(200):
        if record.exists():
            break
        subprocess.run(["sleep", "0.05"], check=True)
    assert record.read_text() == "1.0.1 unlocked\n"
    for event, args in (
        ("SessionStart", "hook session-start"),
        ("PostToolUse", "hook post-edit"),
        ("Stop", "hook stop --rewake"),
    ):
        out = sh(lines[event], tmp_path, fake_uvx, LOCKED_FAILS="1")
        assert (out.returncode, out.stdout, out.stderr) == (
            0,
            f"ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 {args}\n",
            NOTE,
        ), event
    out = sh(lines["mcp"], tmp_path, fake_uvx, LOCKED_FAILS="1")
    assert (out.stdout, out.stderr) == (f"ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 {SERVER}\n", NOTE)


def test_the_server_runs_the_locked_release_from_the_cache_and_refreshes(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path
) -> None:
    fetched(tmp_path)
    out = sh(lines["mcp"], tmp_path, fake_uvx)
    assert (out.stdout, out.stderr) == (f"ran locked 1.0.1: {OFFLINE} {SERVER}\n", "")
    found = calls(tmp_path, 4)
    assert found[0] == f"{OFFLINE} --version"
    assert sorted(found[1:]) == sorted([LEARN, PROBE, f"{OFFLINE} {SERVER}"]), "REFRESH beside the server"


@pytest.mark.parametrize("cached", [(), ("locked-1.0.0",)], ids=["empty", "older-cached-without-record"])
@pytest.mark.parametrize("locked_fails", [False, True], ids=["locked", "unlocked"])
def test_without_a_record_the_server_fetches_the_newest_release_once_in_the_foreground(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, locked_fails: bool, cached: tuple[str, ...]
) -> None:
    cache(tmp_path, *cached)
    out = sh(lines["mcp"], tmp_path, fake_uvx, **({"LOCKED_FAILS": "1"} if locked_fails else {}))
    if locked_fails:
        assert (out.stdout, out.stderr) == (
            f"ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 {SERVER}\n",
            NOTE,
        )
    else:
        assert (out.stdout, out.stderr) == (f"ran locked 1.0.1: {OFFLINE} {SERVER}\n", "")
    assert calls(tmp_path, 5)[:2] == [LEARN, PROBE]


def test_the_server_exits_saying_why_when_nothing_starts_offline(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path
) -> None:
    out = sh(lines["mcp"], tmp_path, fake_uvx, OFFLINE_FAILS="1", LEARN_FAILS="1")
    assert (out.returncode, out.stdout) == (1, "")
    assert out.stderr.endswith(
        "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it\n"
    )


def test_without_uv_the_server_does_not_start(lines: dict[str, str], tmp_path: Path) -> None:
    assert sh(lines["mcp"], tmp_path, None).returncode != 0


# Claude Code's expansion of an MCP entry's command and args
# (https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcp-json, and so 2.1.353 does): `${VAR}`
# is the variable's value, even an empty one, and stays as written when it is unset; `${VAR:-default}` is the
# value, else the default. Other forms (`${m%/*}`, a bare `$VAR`) stay. The Copilot command-line tool (1.0.129)
# does the same in `.mcp.json` and `.github/mcp.json`, in one pass, and also replaces a bare `$VAR`, the longest
# ASCII name, when it is set; a `$` before anything else stays, with no escape (as VS Code's port of it,
# `src/vs/platform/mcp/common/envVarResolution.ts`, does). Neither expands a hook's command.
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_BRACED_REFERENCE = re.compile(rf"\$\{{({_NAME})(?:(:-)([^}}]*))?\}}")
_REFERENCE = re.compile(rf"{_BRACED_REFERENCE.pattern}|\$({_NAME})")


def _braced(match: re.Match[str], env: dict[str, str]) -> str:
    name, default, fallback = match.group(1, 2, 3)
    return env[name] if name in env else fallback if default else match[0]


def claude_code_expanded(text: str, env: dict[str, str]) -> str:
    return _BRACED_REFERENCE.sub(lambda match: _braced(match, env), text)


def copilot_cli_expanded(text: str, env: dict[str, str]) -> str:
    def one(match: re.Match[str]) -> str:
        if match[4] is None:
            return _braced(match, env)
        return env.get(match[4], match[0])

    return _REFERENCE.sub(one, text)


# What `init` wrote in the two forms main's lines held `${…}` in, per build, Python and file: 6953ab2 (#158)
# through 3f6d8c7, then #173 through bbb27b8. Three repositories: `.vscode/mcp.json`, `.github/mcp.json`, and
# `.pre-commit-config.yaml` with one entry, each beside a README.
BRACED_INIT: dict[str, dict[str, dict[str, str]]] = json.loads(
    (Path(__file__).parent / "init_braced.json").read_text(encoding="utf-8")
)
LEFTHOOK = ".stack-intel/lefthook.yml"
PRE_COMMIT_OWN = (
    "repos:\n  - repo: local\n    hooks:\n      - id: lint\n        entry: make lint\n        language: system\n"
)
SHAPES = {
    "vscode": ({".vscode/mcp.json": '{"servers": {}}\n'}, (".mcp.json", ".vscode/mcp.json", SETTINGS, LEFTHOOK)),
    "github": ({".github/mcp.json": '{"mcpServers": {}}\n'}, (".github/mcp.json",)),
    "pre-commit": ({".pre-commit-config.yaml": PRE_COMMIT_OWN}, (".pre-commit-config.yaml",)),
}


def _commands(rel: str, text: str) -> set[str]:
    """Each line of ``text`` that runs stack-intel: a JSON file's strings, another file's lines, unindented."""
    if rel.endswith(".json"):
        found: set[str] = set()
        stack: list[object] = [json.loads(text)]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                stack += value.values()
            elif isinstance(value, list):
                stack += value
            elif isinstance(value, str):
                found.add(value)
    else:
        found = {line.strip() for line in text.splitlines()}
    return {line for line in found if "uvx --offline" in line}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_no_file_init_writes_holds_a_brace_expansion(release: Release, tmp_path: Path, shape: str) -> None:
    files, rels = SHAPES[shape]
    repo = repo_with(tmp_path, files)
    assert init(repo) == 0
    for rel in rels:
        text = read(repo, rel)
        assert "${" not in text, rel
        # A server's entry only starts the script, which holds the lines.
        if "hooks" in rel or "settings" in rel:
            assert _commands(rel, text), rel
    assert "${" not in read(repo, wiring_json.MCP_SCRIPT_REL)


@pytest.mark.parametrize("python", ["3.14", "3.15"])
def test_the_braced_lines_init_recognises_are_those_it_wrote(python: str) -> None:
    written = {
        command
        for files in BRACED_INIT.values()
        for rel, text in files[python].items()
        for command in _commands(rel, text)
    }
    data = json.loads(launcher.BRACED_LINES.read_text(encoding="utf-8"))
    assert written == {item["line"].replace("3.14", python) for item in data}


@pytest.mark.parametrize("python", ["3.14", "3.15"])
@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("build", list(BRACED_INIT))
def test_one_init_moves_the_braced_lines_to_what_it_writes_now(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], build: str, shape: str, python: str
) -> None:
    files, rels = SHAPES[shape]
    fresh = repo_with(tmp_path / "fresh", files)
    assert init(fresh) == 0
    repo = repo_with(tmp_path / "braced", files)
    for rel in rels:
        write(repo / rel, BRACED_INIT[build][python][rel])
    capsys.readouterr()
    assert init(repo) == 0

    def held(root: Path, rel: str) -> object:
        # A replaced entry is laid out anew.
        return json.loads(read(root, rel)) if rel.endswith("mcp.json") else read(root, rel)

    assert {rel: held(repo, rel) for rel in rels} == {rel: held(fresh, rel) for rel in rels}


# Lines of someone's own that read like the braced ones, in the files bbb27b8's `init` wrote: each stays as it is.
OWN_HOOKS = {
    "pre-commit-mkdir": (
        "      - id: report\n        name: report\n        entry: sh -c\n        args:\n          - |-\n"
        '            m="$PWD/out/report.txt"; mkdir -p "${m%/*}" && '
        "uvx -p 3.14 'stack-intel[locked]@latest' doc-check > \"$m\"\n"
        "        language: system\n"
    ),
    "pre-commit-two-lines": (
        "      - id: pinned\n        name: pinned\n        entry: sh -c\n        args:\n          - |-\n"
        "            v=$(cat .si-version)\n"
        "            uvx --offline -p 3.14 'stack-intel[locked]=='\"$v\" doc-check\n"
        "        language: system\n"
    ),
}
OWN_STOP = {
    "type": "command",
    "command": 'v=1.0.0; uvx --offline -p 3.14 \'stack-intel[locked]==\'"$v" hook stop; echo "$m"',
}


@pytest.mark.parametrize("case", list(OWN_HOOKS))
def test_init_leaves_someones_own_pre_commit_line_that_reads_like_a_braced_one(
    release: Release, tmp_path: Path, case: str
) -> None:
    rel = ".pre-commit-config.yaml"
    braced = BRACED_INIT["bbb27b8"]["3.14"][rel]
    lint = "        entry: make lint\n        language: system\n"
    text = braced.replace(lint, lint + OWN_HOOKS[case], 1)
    repo = repo_with(tmp_path, {rel: text})
    assert init(repo) == 0
    after = read(repo, rel)
    assert OWN_HOOKS[case] in after
    assert "${" not in after.replace(OWN_HOOKS[case], "")


def test_init_leaves_someones_own_stop_hook_that_reads_like_a_braced_one(release: Release, tmp_path: Path) -> None:
    braced = json.loads(BRACED_INIT["bbb27b8"]["3.14"][SETTINGS])
    braced["hooks"]["Stop"].append({"hooks": [OWN_STOP]})
    repo = repo_with(tmp_path, {SETTINGS: json.dumps(braced, indent=2) + "\n"})
    assert init(repo) == 0
    after = data(repo, SETTINGS)
    assert isinstance(after, dict)
    assert {"hooks": [OWN_STOP]} in after["hooks"]["Stop"]
    assert "${" not in json.dumps(after).replace(json.dumps(OWN_STOP), "")


EXPANSIONS = {"claude-code": claude_code_expanded, "copilot-cli": copilot_cli_expanded}


@pytest.mark.parametrize(
    ("event", "client"),
    [*((event, "claude-code") for event in ("mcp", "SessionStart", "PostToolUse", "Stop")), ("mcp", "copilot-cli")],
)
def test_each_line_runs_after_a_clients_expansion(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, event: str, client: str
) -> None:
    """With ``UV_OFFLINE`` set to nothing, which both clients read as empty (``${UV_OFFLINE:-}`` left
    ``case  in``), a cache directory whose path holds a space, and junk in every name a line could have used
    for a variable of its own, which Copilot CLI would put in place of a bare ``$v``.
    """
    cache = tmp_path / "user cache"
    fake_uvx_script.cache(tmp_path / "uvx.log", "locked-1.0.1")
    write(cache / "latest-3.14", "1.0.1 locked\n")
    junk = {"v": "JUNK", "how": "JUNK", "m": "JUNK", "d": "a b", "r": "JUNK", "e": "1", "out": "JUNK", "rc": "x"}
    env = {"HOME": str(tmp_path / "home"), "STACK_INTEL_CACHE_DIR": str(cache), "UV_OFFLINE": "", **junk}
    line = EXPANSIONS[client](lines[event], env)
    for shell in ("/bin/sh", shutil.which("dash")):
        if shell is not None:
            checked = subprocess.run([shell, "-n", "-c", line], capture_output=True, text=True, check=False)
            assert checked.returncode == 0, (shell, checked.stderr)
    out = sh(line, tmp_path, fake_uvx, **env)
    assert out.stdout.startswith("ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 "), out.stderr


# A `uvx` that is the recorded release: `--version` names it, and anything else answers MCP's requests on stdin.
MCP_STAND_IN = """#!/bin/sh
case " $* " in *" --version "*) echo "stack-intel 1.0.1"; exit 0;; esac
exec python3 -c '
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message["method"]
    result = {}
    if method == "initialize":
        info = {"name": "stand-in", "version": "1.0.1"}
        result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, \
"serverInfo": info}
    elif method == "tools/list":
        result = {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
'
"""


@pytest.mark.os_dependent
@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code is not installed")
@pytest.mark.parametrize("offline", [None, "", "1"], ids=["unset", "empty", "set"])
def test_claude_code_connects_to_the_server_init_writes(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], offline: str | None
) -> None:
    """Claude Code itself, with a home of its own that trusts the repository and approves the server."""
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    capsys.readouterr()
    bin_dir = tmp_path / "bin"
    write(bin_dir / "uvx", MCP_STAND_IN)
    (bin_dir / "uvx").chmod(0o755)
    cache = tmp_path / "user-cache"
    write(cache / "latest-3.14", "1.0.1 locked\n")
    home = tmp_path / "claude-home"
    project = {"hasTrustDialogAccepted": True, "enabledMcpjsonServers": ["stack-intel"]}
    write(home / ".claude.json", json.dumps({"projects": {str(repo.resolve()): project}}))
    env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "STACK_INTEL_CACHE_DIR": str(cache)}
    if offline is not None:
        env["UV_OFFLINE"] = offline
    listed = subprocess.run(
        [str(shutil.which("claude")), "mcp", "list"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    status = listed.stdout.rpartition(" - ")[2].strip()
    assert status == "✔ Connected", listed.stdout[-500:] + listed.stderr


def _rerun(out: str, after: str) -> list[str]:
    """The arguments of the ``init`` command the step that holds ``after`` prints, which must be the launcher's."""
    step = flat(out)
    step = step[step.index(after) :]
    command = re.search(rf"{re.escape(launcher.UPGRADE)}((?: --[a-z]+ [\w,-]+)*)", step)
    assert command is not None, step
    return command.group(1).split()


def _moved_to_mcp_json(repo: Path, key: str) -> None:
    """The servers of ``.github/mcp.json`` moved into a ``.mcp.json`` under ``mcpServers``, as the step says."""
    servers = json.loads(agent_json.strip_jsonc(read(repo, ".github/mcp.json")))[key]
    write(repo / ".mcp.json", json.dumps({"mcpServers": servers}, indent=2) + "\n")
    (repo / ".github" / "mcp.json").unlink()


COMMENTED = '{\n  // ours\n  "mcpServers": {"db": {"command": "db-mcp"}},\n}\n'
SERVERS = '{\n  "servers": {\n    "db": {"command": "db-mcp"}\n  }\n}\n'


@pytest.mark.parametrize(
    ("copilot", "key"), [(COMMENTED, "mcpServers"), (SERVERS, "servers")], ids=["uneditable", "servers"]
)
def test_moving_the_copilot_servers_into_mcp_json_as_printed_gives_claude_code_the_server(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], copilot: str, key: str
) -> None:
    repo = repo_with(tmp_path, {".github/mcp.json": copilot})
    assert init(repo, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    args = _rerun(out, "Or move the servers of .github/mcp.json into a .mcp.json")
    assert args == ["--skip", "hooks", "--add", "mcp"]
    _moved_to_mcp_json(repo, key)
    assert init(repo, *args) == 0
    assert data(repo, ".mcp.json") == {
        "mcpServers": {"db": {"command": "db-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}
    }


def test_fixing_an_uneditable_mcp_json_as_printed_gives_claude_code_the_server(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".mcp.json": COMMENTED, ".github/mcp.json": "{}\n"})
    assert init(repo, "--skip", "hooks") == 0
    out = capsys.readouterr().out
    assert read(repo, ".github/mcp.json") == "{}\n"
    args = _rerun(out, "Or fix .mcp.json and run")
    assert args == ["--skip", "hooks", "--add", "mcp"]
    write(repo / ".mcp.json", '{\n  "mcpServers": {"db": {"command": "db-mcp"}}\n}\n')
    assert init(repo, *args) == 0
    servers = {"db": {"command": "db-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}
    assert data(repo, ".mcp.json") == {"mcpServers": servers}


def test_a_deleted_hook_comes_back_only_with_add(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    settings = json.loads(read(repo, SETTINGS))
    del settings["hooks"]["Stop"]
    write(repo / SETTINGS, json.dumps(settings, indent=2) + "\n")
    assert init(repo) == 0
    assert "Stop" not in json.loads(read(repo, SETTINGS))["hooks"]
    assert init(repo, "--add", "hooks") == 0
    assert json.loads(read(repo, SETTINGS))["hooks"]["Stop"] == [wiring_json.HOOKS[3].group(L)]


def test_add_mcp_gives_a_vscode_file_without_the_server_the_server(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    write(repo / ".vscode" / "mcp.json", '{\n  "servers": {}\n}\n')
    assert init(repo) == 0
    assert data(repo, ".vscode/mcp.json") == {"servers": {}}
    assert init(repo, "--add", "mcp") == 0
    assert data(repo, ".vscode/mcp.json") == {"servers": {"stack-intel": wiring_json.vscode_entry(L)}}


def _setup(tmp_path: Path) -> repo_wiring.Setup:
    repo = repo_with(tmp_path)
    return repo_wiring.Setup(repo, list_repo_files(repo), None, True, True, launcher=L)


def test_the_copilot_step_reads_the_hooks_the_run_adds_not_the_display_text(tmp_path: Path) -> None:
    setup = _setup(tmp_path)
    assert wiring_json.copilot_step(setup) is None
    setup.added_hooks = ("SessionStart",)
    step = wiring_json.copilot_step(setup)
    assert isinstance(step, Item)
    assert step.text == "In GitHub Copilot CLI, trust this folder when it asks at the start of a session."
    assert step.after == f"It then runs the agent hooks (release {wiring_json.COPILOT_HOOKS} or later)."
    assert setup.pending == {}


def test_the_copilot_step_reads_the_server_files_the_run_adds(tmp_path: Path) -> None:
    setup = _setup(tmp_path)
    setup.added_servers = {agent_json.COPILOT_MCP}
    step = wiring_json.copilot_step(setup)
    assert step is not None
    assert step.after == f"It then starts the stack-intel MCP server from {agent_json.COPILOT_MCP}."


def test_the_mcp_piece_asks_for_the_approval_when_this_run_adds_the_server(tmp_path: Path) -> None:
    setup = _setup(tmp_path)
    entry = json.dumps({"mcpServers": {"stack-intel": wiring_json.mcp_entry(L)}})
    setup.pending[agent_json.CLAUDE_MCP] = repo_wiring.Change(agent_json.CLAUDE_MCP, entry + "\n")
    piece = wiring_json.McpPiece()
    piece.finish(setup)
    assert setup.next_steps == []
    setup.added_servers.add(agent_json.CLAUDE_MCP)
    piece.finish(setup)
    assert setup.next_steps == [wiring_json.APPROVE]


HAND_ROUTING = "# Agent instructions\n\n## Which tool answers what\n\n- Anything: `grep`.\n"


BLOCK = "<!-- stack-intel:begin agents -->\n<!-- stack-intel:end agents -->\n"


@pytest.mark.parametrize(
    "files",
    [
        {"AGENTS.md": HAND_ROUTING},
        {"AGENTS.md": HAND_ROUTING.replace("what\n", "what?\n")},
        {"CLAUDE.md": HAND_ROUTING + "\n@AGENTS.md\n", "AGENTS.md": "# Notes\n"},
        {"CLAUDE.md": "@docs/routing.md\n", "docs/routing.md": HAND_ROUTING},
        {"CLAUDE.md": "# C\n", ".claude/rules/tools.md": HAND_ROUTING},
    ],
    ids=["agents", "question-mark", "claude-that-imports-agents", "imported-file", "rule"],
)
def test_a_hand_written_routing_section_gets_no_second_one(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
) -> None:
    servers_file = json.dumps({"mcpServers": {"other-docs": {"command": "x"}}})
    repo = repo_with(tmp_path, {**files, ".mcp.json": servers_file})
    out = set_up_twice(repo, capsys, "--yes")
    assert {rel: read(repo, rel) for rel in files} == files
    held = next(rel for rel, text in files.items() if "Which tool" in text)
    assert f"{held}:3 already says which tool answers what" in " ".join(out.split())
    assert ".mcp.json also serves other-docs, which the stack-intel block would not name." in " ".join(out.split())


def test_a_block_already_beside_a_hand_written_section_is_said(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": HAND_ROUTING + "\n" + BLOCK})
    said = " ".join(set_up_twice(repo, capsys, "--yes").split())
    assert "AGENTS.md:3 says which tool answers what, and so does the stack-intel block in AGENTS.md" in said
    assert "Keep one: delete your own section, or the block" in said
    assert read(repo, "AGENTS.md").count("stack-intel:begin agents") == 1


@pytest.mark.parametrize("held", ["AGENTS.md", "CLAUDE.md"])
def test_a_handed_over_section_becomes_the_only_block(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: str
) -> None:
    files = {"CLAUDE.md": "@AGENTS.md\n", "AGENTS.md": "# Notes\n"}
    files[held] = HAND_ROUTING + "\n" + files[held]
    repo = repo_with(tmp_path, files)
    set_up_twice(repo, capsys, "--yes")
    (repo / held).write_text(files[held].replace(HAND_ROUTING, "# Agent instructions\n\n" + BLOCK), encoding="utf-8")
    set_up_twice(repo, capsys, "--yes")
    both = read(repo, "AGENTS.md") + read(repo, "CLAUDE.md")
    assert both.count("stack-intel:begin agents") == 1
    assert both.count("## Which tool answers what") == 1


@pytest.mark.parametrize("kind", ["agents", "routes"])
def test_a_broken_block_in_a_loaded_file_stops_init(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    broken = f"<!-- stack-intel:begin {kind} -->\n\n" + HAND_ROUTING + "\n@AGENTS.md\n"
    repo = repo_with(tmp_path, {"CLAUDE.md": broken, "AGENTS.md": "# A\n"})
    assert init(repo, "--yes") == 2
    assert "CLAUDE.md" in "".join(capsys.readouterr())
    assert read(repo, "AGENTS.md") == "# A\n"


@pytest.mark.parametrize("held", [".claude/CLAUDE.md", ".claude/rules/tools.md"])
def test_doc_sync_suggests_no_markers_beside_a_hand_written_section(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: str
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": "# A\n", held: HAND_ROUTING})
    set_up_twice(repo, capsys, "--yes")
    (repo / ".stack-intel/agent-card.md").write_text("stale\n", encoding="utf-8")
    config = parse_config(read(repo, CONFIG_REL), CONFIG_REL, repo / CONFIG_REL)
    doc_sync.sync(repo, config, [], check=False, out=sys.stdout, err=sys.stderr)
    said = capsys.readouterr()
    assert "agent-card.md" in said.out + said.err
    assert "has no agents region" not in said.err


def test_an_unclosed_block_still_stops_init(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "<!-- stack-intel:begin agents -->\n## Which tool answers what\n"
    repo = repo_with(tmp_path, {"AGENTS.md": text})
    assert init(repo, "--yes") == 2
    assert "already says" not in capsys.readouterr().out
    assert read(repo, "AGENTS.md") == text


# tracked file: the folder init takes for skills, or None
SKILL_FILES: dict[str, str | None] = {
    "skills/tidy/SKILL.md": "skills",
    "plugins/notes/skills/tidy/SKILL.md": "plugins/notes/skills",
    "my skills/tidy/SKILL.md": "my skills",
    "skills/group/tidy/SKILL.md": "skills/group",
    "SKILL.md": None,
    "tidy/SKILL.md": None,
    "skills/SKILL.md": None,
    "skills/tidy/skill.md": None,
    "skills/tidy/README.md": None,
    ".claude/skills/tidy/SKILL.md": None,
    ".agents/skills/tidy/SKILL.md": None,
    "tool/.hidden/tidy/SKILL.md": None,
    "tests/fixtures/skills/tidy/SKILL.md": None,
    "examples/skills/tidy/SKILL.md": None,
    "vendor/pack/skills/tidy/SKILL.md": None,
    "node_modules/pack/skills/tidy/SKILL.md": None,
    "templates/skills/tidy/SKILL.md": None,
    "docs/skills/tidy/SKILL.md": None,
    "lib/theirs/skills/tidy/SKILL.md": None,
}


@pytest.mark.parametrize(("rel", "folder"), SKILL_FILES.items(), ids=SKILL_FILES.keys())
def test_which_folders_hold_skills(rel: str, folder: str | None) -> None:
    files = RepoFiles(
        repo_root=Path(),
        files=frozenset({rel}),
        tracked=frozenset({rel}),
        dirs=frozenset(),
        submodules=frozenset({"lib/theirs"}),
    )
    assert repo_shape.skill_folders(files, AgentsConfig()) == ((folder,) if folder else ())
    assert repo_shape.skill_folders(files, AgentsConfig(skill_dirs=(folder,) if folder else ())) == ()


def shown(out: str, first: str, count: int) -> str:
    lines = [line.strip() for line in out.splitlines()]
    start = next(index for index, line in enumerate(lines) if line.startswith(first))
    return "".join(f"{line}\n" for line in lines[start : start + count])


def test_a_skill_folder_is_proposed_as_skills(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill = "---\nname: tidy\ndescription: Tidy up.\n---\n\nRun [it](../../src/missing.py).\n"
    repo = repo_with(
        tmp_path, {"skills/tidy/SKILL.md": skill, "examples/skills/demo/SKILL.md": skill, "scripts/real.py": ""}
    )
    out = set_up_twice(repo, capsys, "--yes")
    config = read(repo, CONFIG_REL)
    assert "skill_dirs" not in config
    assert "Not checked as skills: skills/" in flat(out)
    assert "outside the docs scope: examples/" in flat(out)
    pasted = config.replace("[agents]\n", "[agents]\n" + shown(out, "skill_dirs", 1))
    write(repo / CONFIG_REL, f"{pasted}\n{shown(out, '[[docs.rules]]', 4)}")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    assert "src/missing.py" in capsys.readouterr().out


def test_skills_the_docs_scope_covers_are_not_proposed(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"skills/tidy/SKILL.md": "x\n", CONFIG_REL: '[docs]\nscope = ["skills/**/*.md"]\n'})
    assert init(repo, "--yes") == 0
    assert "Not checked as skills" not in flat(capsys.readouterr().out)


def test_a_folder_the_docs_scope_covers_in_part_is_proposed(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = '[docs]\nscope = ["**/README.md", "skills/tidy/**"]\n'
    files = {"skills/README.md": "x\n", "skills/tidy/SKILL.md": "x\n", "skills/other/SKILL.md": "x\n"}
    repo = repo_with(tmp_path, {**files, CONFIG_REL: config})
    assert init(repo, "--yes") == 0
    assert "Not checked as skills: skills/" in flat(capsys.readouterr().out)


def test_a_template_inside_a_skill_is_not_a_skill_folder() -> None:
    rels = frozenset({"skills/maker/SKILL.md", "skills/maker/assets/start/SKILL.md"})
    files = RepoFiles(repo_root=Path(), files=rels, tracked=rels, dirs=frozenset())
    assert repo_shape.skill_folders(files, AgentsConfig()) == ("skills",)


def test_a_kept_agents_table_is_told_of_a_skill_folder(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"skills/tidy/SKILL.md": "x\n", CONFIG_REL: "[agents]\n"})
    assert init(repo, "--yes") == 0
    out = capsys.readouterr().out
    assert "Not checked as skills: skills/" in flat(out)
    assert 'skill_dirs = ["skills"]' in out


CODE_SEARCH = "# Agent instructions\n\n## Code search\n\n- Anything: `rg`.\n"


@pytest.mark.parametrize(
    ("files", "held"),
    [
        ({"AGENTS.md": CODE_SEARCH}, "AGENTS.md"),
        ({"AGENTS.md": CODE_SEARCH.replace("Code search", "Code Search & Navigation")}, "AGENTS.md"),
        ({"AGENTS.md": CODE_SEARCH.replace("Code search", "Code navigation")}, "AGENTS.md"),
        ({"AGENTS.md": CODE_SEARCH.replace("Code search", "Code intelligence")}, "AGENTS.md"),
        (
            {
                "AGENTS.md": "# Notes\n\n## Finding your way in the code\n\n"
                "Before grepping, ask `route_match` who calls an endpoint.\n"
            },
            "AGENTS.md",
        ),
        ({"CLAUDE.md": "# C\n\n## Tools\n\nUse LSP to find the callers of a function.\n"}, "CLAUDE.md"),
        ({"AGENTS.md": "# A\n\n## Tools\n\n`mcp__serena__find_symbol` finds a definition.\n"}, "AGENTS.md"),
        ({"CLAUDE.md": CODE_SEARCH}, "CLAUDE.md"),
        ({"CLAUDE.md": "@docs/search.md\n", "docs/search.md": CODE_SEARCH}, "docs/search.md"),
        ({"CLAUDE.md": "# C\n", ".claude/rules/tools.md": "# Code search\n\n- `rg`.\n"}, ".claude/rules/tools.md"),
        ({"AGENTS.md": CODE_SEARCH, "pkg/AGENTS.md": BLOCK}, "AGENTS.md"),
    ],
    ids=[
        "agents",
        "and-navigation",
        "navigation",
        "intelligence",
        "names-a-tool",
        "names-lsp",
        "names-a-full-tool-name",
        "claude",
        "imported-file",
        "rule",
        "nested-block",
    ],
)
def test_a_section_on_searching_the_code_gets_no_block_until_it_is_asked_for(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], held: str
) -> None:
    repo = repo_with(tmp_path, files)
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert f"{held}:" in out
    assert "on searching the code" in flat(out)
    assert read(repo, held) == files[held]
    assert all("## Which tool answers what" not in read(repo, rel) for rel in files if rel != "pkg/AGENTS.md")
    assert f"{launcher.UPGRADE} --add agents" in out

    assert init(repo, "--add", "agents") == 0
    roots = [rel for rel in ("AGENTS.md", "CLAUDE.md") if (repo / rel).is_file()]
    assert any("## Which tool answers what" in read(repo, rel) for rel in roots)
    after = snapshot(repo)
    assert init(repo) == 0
    assert snapshot(repo) == after


def test_a_block_in_one_file_is_not_added_beside_a_section_in_another(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": f"# A\n\n{BLOCK}", "CLAUDE.md": CODE_SEARCH})
    assert init(repo) == 0
    assert "## Which tool answers what" in read(repo, "AGENTS.md")
    assert read(repo, "CLAUDE.md") == CODE_SEARCH
    assert 'CLAUDE.md:3 ("Code search") has its own section' in flat(capsys.readouterr().out)


@pytest.mark.parametrize(
    "heading",
    [
        "## Code search service",
        "# Code search",
        "## Route tests\n\nThe `route_match` tests are slow.",
        "## Lint\n\nCI runs ast-grep.",
        "## Architecture\n\n```\nsrc/server/        # LSP server\n    references.ts  # Find references\n```",
    ],
    ids=["passing", "title", "tool-as-subject", "linter", "fenced-file-tree"],
)
def test_a_heading_that_is_no_section_on_searching_the_code_gets_the_block(
    release: Release, tmp_path: Path, heading: str
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": f"{heading}\n\nRanks results.\n"})
    assert init(repo) == 0
    assert "## Which tool answers what" in read(repo, "AGENTS.md")


def test_a_marker_line_in_a_note_is_not_broken() -> None:
    marker = "<!-- stack-intel:begin agents -->"
    lines = init_output.wrap(f"{'word ' * 15}`{marker}` and more", "", 2)
    assert any(marker in line for line in lines)


@pytest.mark.parametrize("held", [None, "*.log\n"], ids=["none", "own"])
def test_a_script_an_ignore_rule_names_is_taken_back(release: Release, tmp_path: Path, held: str | None) -> None:
    files = {".gitignore": "mcp*.*\n"} | ({".stack-intel/.gitignore": held} if held else {})
    repo = repo_with(tmp_path, files)
    assert init(repo) == 0
    assert read(repo, ".stack-intel/.gitignore") == (f"{held}\n" if held else "") + "!mcp.sh\n"
    listed = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert wiring_json.MCP_SCRIPT_REL in listed.stdout.splitlines()


def test_a_script_in_an_ignored_folder_asks_to_stop_ignoring_the_folder(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".gitignore": ".*\n"})
    assert init(repo) == 0
    out = flat(capsys.readouterr().out)
    assert "git ignores .stack-intel/, so a teammate's clone has neither the config nor the server's script" in out
    assert "git add -f" not in out

    (repo / ".stack-intel" / "agent-card.md").touch()
    subprocess.run(["git", "add", "-f", ".stack-intel/agent-card.md"], cwd=repo, check=True)
    assert init(repo) == 0
    assert "git add -f" not in capsys.readouterr().out


def test_a_script_the_user_s_own_rule_hides_is_taken_back(release: Release, tmp_path: Path) -> None:
    excludes = tmp_path / "home" / ".config" / "git" / "ignore"
    excludes.parent.mkdir(parents=True)
    excludes.write_text("mcp*.*\n", encoding="utf-8")
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    assert read(repo, ".stack-intel/.gitignore") == "!mcp.sh\n"


@pytest.mark.parametrize("held", ["ignored", "not-text"])
def test_a_script_no_rule_of_ours_can_take_back_is_named_with_the_way_to_add_it(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: str
) -> None:
    top = repo_with(tmp_path, {"sub/.gitignore": "mcp*.*\n" + (".gitignore\n" if held == "ignored" else "")})
    rules = top / "sub" / ".stack-intel" / ".gitignore"
    if held == "not-text":
        rules.parent.mkdir()
        rules.write_bytes(b"# f\xfcr\n")
    assert init(top / "sub") == 0
    assert f"git add -f sub/{wiring_json.MCP_SCRIPT_REL}" in capsys.readouterr().out
    assert rules.read_bytes() == b"# f\xfcr\n" if held == "not-text" else not rules.exists()


# The line that starts the server in the script ``init`` writes.
SERVER_LINE = 'exec "$@" mcp --repo-root "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"'


def served(tmp_path: Path, command: list[str], cwd: Path) -> Path:
    """The project the script names to the server, started by ``command`` with a ``uvx`` that prints its arguments."""
    uvx = tmp_path / "bin" / "uvx"
    write(uvx, "#!/bin/sh\nfor arg; do printf '%s\\n' \"$arg\"; done\n")
    uvx.chmod(0o755)
    write(tmp_path / "cache" / "latest-3.14", "1.0 locked\n")
    env = os.environ | {
        "PATH": f"{uvx.parent}{os.pathsep}{os.environ['PATH']}",
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache"),
        "UV_OFFLINE": "1",
    }
    ran = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=True)
    args = ran.stdout.splitlines()
    [root] = args[args.index("--repo-root") + 1 :]
    return cwd / root


@pytest.mark.os_dependent
@pytest.mark.parametrize("called", ["entry", "relative", "relative-cdpath"])
@pytest.mark.parametrize("linked", [False, True], ids=["folder", "linked-folder"])
def test_the_script_serves_the_project_it_sits_in(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool, called: str
) -> None:
    top = repo_with(tmp_path, {"apps/shop/README.md": "# Shop\n"})
    project = top / "apps" / "shop"
    assert init(project) == 0
    if linked:
        shared = top / "shared" / "shop-intel"
        shared.parent.mkdir()
        (project / ".stack-intel").rename(shared)
        (project / ".stack-intel").symlink_to(shared)
    if called == "entry":
        entry = json.loads(read(project, ".mcp.json"))["mcpServers"]["stack-intel"]
        found = served(tmp_path, [entry["command"], *entry["args"]], top)
    else:
        if called == "relative-cdpath":
            monkeypatch.setenv("CDPATH", ".")
        found = served(tmp_path, ["sh", wiring_json.MCP_SCRIPT_REL], project)
    assert found.resolve() == project.resolve()


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("below", "server", "added", "named"),
    [
        ("apps/shop", 'exec "$@" mcp', "# ours\n", True),
        ("apps/shop", 'exec "$@" mcp', "# add --repo-root here?\n", True),
        ("apps/shop", 'exec "$@" mcp --repo-root "$(dirname -- "$0")/.."', "# ours\n", False),
        ("apps/shop", 'exec "$@" mcp', "", False),
        (".", 'exec "$@" mcp', "# ours\n", False),
    ],
    ids=["no-project", "only-a-comment-names-it", "own-project", "unedited", "at-the-top"],
)
def test_an_edited_script_that_names_no_project_is_told_the_line(
    release: Release,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    below: str,
    server: str,
    added: str,
    named: bool,
) -> None:
    released = (template_snapshots.DIRECTORY / "0.3.0rc12" / template_snapshots.MCP_SCRIPT).read_text(encoding="utf-8")
    written = released.replace('exec "$@" mcp', server) + added
    top = repo_with(tmp_path, {"apps/shop/README.md": "# Shop\n"})
    root = top / below
    script = root / wiring_json.MCP_SCRIPT_REL
    write(script, written)
    assert init(root) == 0
    assert (SERVER_LINE in capsys.readouterr().out) is named
    assert (read(root, wiring_json.MCP_SCRIPT_REL) == written) is (written != released)
    if named:
        write(script, written.replace(server, SERVER_LINE))
        assert init(root) == 0
        assert SERVER_LINE not in capsys.readouterr().out
        assert served(tmp_path, ["sh", str(script)], top).resolve() == root.resolve()
