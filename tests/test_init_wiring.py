"""The ``mcp`` and ``hooks`` pieces of ``init``: the MCP server entry, Claude Code's hooks, what they keep, how
they move on an upgrade, and each written line through ``sh`` with a fake ``uvx``."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import fake_uvx as fake_uvx_script
import pytest
from fixture_repo import hermetic_git, write
from init_repos import committed_repo, earlier_release, scratch_repo, snapshot
from markdown_it import MarkdownIt

from stack_intel import launcher, repo_init, template_snapshots, ts_bridge, wiring_json
from stack_intel.config import CONFIG_REL, parse_config
from stack_intel.launcher import Launcher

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
        "alias.stack-intel-mcp=!exec uv run --no-project --python 3.14 --with-requirements "
        ".stack-intel/requirements.txt stack-intel mcp",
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
        monkeypatch.setattr(launcher, "prove", lambda value: None)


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
    assert wiring_json.APPROVE not in second
    return out


def servers(at: Launcher) -> dict[str, object]:
    return {"mcpServers": {"stack-intel": wiring_json.mcp_entry(at)}}


# ── First run ────────────────────────────────────────────────────────────


def test_without_the_files_both_are_created_and_the_server_is_to_be_approved(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    out = set_up_twice(repo, capsys)
    assert data(repo, ".mcp.json") == servers(L)
    assert read(repo, ".mcp.json").startswith('{\n  "mcpServers": {\n    "stack-intel": {\n      "command": "sh",')
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    assert not (repo / ".github").exists() and not (repo / ".vscode").exists()
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None and agents.tools == "mcp"
    assert "  created       .mcp.json (stack-intel server)\n" in out
    assert "  created       .claude/settings.json (4 hooks)\n" in out
    assert "Claude Code: approve the stack-intel MCP server when it asks" in out
    assert "First check: 0 findings" in out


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
    files = {".github/mcp.json": "{}\n", ".vscode/mcp.json": '{\n\t"servers": {}\n}\n'}
    repo = repo_with(tmp_path, files)
    set_up_twice(repo, capsys)
    assert data(repo, ".github/mcp.json") == servers(L)
    assert read(repo, ".vscode/mcp.json").startswith('{\n\t"servers": {\n\t\t"stack-intel": {\n\t\t\t"type": "stdio",')
    assert data(repo, ".vscode/mcp.json") == {"servers": {"stack-intel": wiring_json.vscode_entry(L)}}


def test_a_copilot_file_with_a_bare_map_of_servers_gets_one_more(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/mcp.json": '{"db": {"command": "db-mcp"}}\n'})
    set_up_twice(repo, capsys)
    assert data(repo, ".github/mcp.json") == {"db": {"command": "db-mcp"}, "stack-intel": wiring_json.mcp_entry(L)}


def test_a_file_with_comments_is_left_alone_and_the_entry_given(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vscode = '{\n  // ours\n  "servers": {},\n}\n'
    repo = repo_with(tmp_path, {".vscode/mcp.json": vscode})
    out = set_up_twice(repo, capsys)
    assert read(repo, ".vscode/mcp.json") == vscode
    assert ".vscode/mcp.json was not changed: it is not plain JSON (" in out
    assert 'add "stack-intel": {\n' in out and "to servers by hand" in out
    assert data(repo, ".mcp.json") == servers(L)


def test_an_mcp_json_with_comments_is_left_alone_and_the_entry_given(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mcp = '{\n  // ours\n  "mcpServers": {},\n}\n'
    repo = repo_with(tmp_path, {".mcp.json": mcp})
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert ".mcp.json was not changed: it is not plain JSON (" in out and "to mcpServers by hand" in out
    assert wiring_json.APPROVE not in out


@pytest.mark.parametrize("target", ["outside", "nowhere"])
def test_an_mcp_json_symlink_that_escapes_skips_the_piece_and_the_rest_is_written(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    repo = repo_with(tmp_path)
    outside = write(tmp_path / "elsewhere.json", "{}\n")
    (repo / ".mcp.json").symlink_to(outside if target == "outside" else tmp_path / "missing.json")
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "  mcp: .mcp.json is a symlink that leads outside the repository or nowhere" in out
    assert outside.read_text() == "{}\n"
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None and agents.tools == "cli"


def test_a_dry_run_plans_the_launched_pieces_and_writes_nothing(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    before = snapshot(repo)
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert snapshot(repo) == before
    assert "  would create  .mcp.json (stack-intel server)\n" in out
    assert "  would create  .claude/settings.json (4 hooks)\n" in out
    assert wiring_json.APPROVE not in out


def test_an_unknown_piece_names_every_piece(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--skip", "bogus") == 2
    assert "unknown piece 'bogus' (pieces: agents, mcp, hooks, git-hooks, ci)" in capsys.readouterr().err


# ── What is kept (D11) ───────────────────────────────────────────────────


def test_the_documented_git_alias_entry_and_its_pin_keep_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mcp = json.dumps({"mcpServers": {"stack-intel": GIT_ALIAS}}, indent=2) + "\n"
    files = {**README, ".mcp.json": mcp, ".stack-intel/requirements.txt": "stack-intel==0.3.0\n"}
    repo = committed_repo(tmp_path / "repo", files)
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert not (repo / SETTINGS).exists()
    assert "  mcp: the repository runs stack-intel its own way (see Notes)" in out
    assert "  hooks: the repository runs stack-intel its own way (see Notes)" in out


def test_an_ignored_foreign_server_is_one_persons_and_kept_beside_inits_lines(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git ignores the file, so no teammate gets it: it is no evidence, and init writes its hooks; the server
    is kept and no second one is added beside it."""
    mcp = '{"mcpServers": {"stack-intel": {"command": "stack-intel", "args": ["mcp"]}}}\n'
    repo = committed_repo(tmp_path / "repo", {**README, ".gitignore": ".mcp.json\n"})
    write(repo / ".mcp.json", mcp)
    out = set_up_twice(repo, capsys)
    assert read(repo, ".mcp.json") == mcp
    assert "  .mcp.json: the 'stack-intel' server runs stack-intel its own way, so init kept it as it is." in out
    assert data(repo, SETTINGS) == wiring_json.settings(L)
    assert wiring_json.APPROVE not in out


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
    assert agents is not None and L.text not in agents.launcher
    assert "  .mcp.json: the MCP server 'docs' runs stack-intel without init's launcher" in out
    assert "  hooks: the repository runs stack-intel its own way (see Notes)" in out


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
    assert f"  {SETTINGS}: a hook runs stack-intel without init's launcher: " in out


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
    assert f"  {SETTINGS}: a hook runs stack-intel without init's launcher: " in out


def test_pinned_hook_lines_keep_every_launched_piece_off(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pinned = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "uvx stack-intel@0.3.0 hook stop"}]}]}}
    settings = json.dumps(pinned, indent=2) + "\n"
    repo = committed_repo(tmp_path / "repo", {**README, SETTINGS: settings})
    out = set_up_twice(repo, capsys)
    assert read(repo, SETTINGS) == settings
    assert not (repo / ".mcp.json").exists()
    assert f"  {SETTINGS}: a hook runs stack-intel without init's launcher: uvx stack-intel@0.3.0 hook stop" in out


def test_a_hook_in_settings_local_counts_as_there(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": L.hook("hook stop")}]}]}}
    repo = repo_with(tmp_path, {LOCAL: json.dumps(local)})
    out = set_up_twice(repo, capsys)
    written = data(repo, SETTINGS)
    assert isinstance(written, dict) and set(written["hooks"]) == {"SessionStart", "SubagentStart", "PostToolUse"}
    assert f"Stop: the hook is in {LOCAL}, which is yours only, so init did not add it to {SETTINGS}" in out


def test_skip_mcp_leaves_the_mcp_files_and_tools_alone(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys, "--skip", "mcp")
    assert not (repo / ".mcp.json").exists() and (repo / SETTINGS).exists()
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None and agents.tools == "cli"


# ── Later runs ───────────────────────────────────────────────────────────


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
    expected = wiring_json.settings(NEW)
    assert isinstance(expected["hooks"], dict)
    del expected["hooks"]["Stop"]
    assert data(repo, SETTINGS) == expected
    assert "  updated       .mcp.json (launcher moved)\n" in out
    assert "  updated       .claude/settings.json (launcher moved)\n" in out
    assert wiring_json.APPROVE not in out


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
    assert "Not set up\n  mcp: stack-intel init --add mcp\n  hooks: stack-intel init --add hooks\n" in out
    assert not (repo / ".mcp.json").exists() and not (repo / SETTINGS).exists()
    out = set_up_twice(repo, capsys, "--add", "mcp,hooks")
    assert data(repo, ".mcp.json") == servers(L) and data(repo, SETTINGS) == wiring_json.settings(L)
    assert wiring_json.APPROVE in out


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
    assert "  .mcp.json: server 'stack-intel' was edited, so init moved its launcher and kept the rest as it is." in out


@pytest.mark.parametrize(
    "layout",
    [
        lambda value: json.dumps(value),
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
    assert "server 'stack-intel' updated" in out and "the Stop hook updated" in out
    assert "was edited" not in out


def test_an_edited_entry_whose_command_an_earlier_release_wrote_takes_todays_command(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """rc6's SessionStart hook and server fetched a newer release only when nothing was cached; with only a
    timeout or an env edited, each would stay on the cached release for good."""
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
    assert "server 'stack-intel' was edited, so init replaced only the command an earlier release wrote" in out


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


# ── Each written line through sh with a fake uvx ─────────────────────────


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
    assert isinstance(settings, dict) and isinstance(mcp, dict)
    found = {event: groups[0]["hooks"][0]["command"] for event, groups in settings["hooks"].items()}
    server = mcp["mcpServers"]["stack-intel"]
    assert server["command"] == "sh" and server["args"][0] == "-c"
    return {**found, "mcp": server["args"][1]}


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


@pytest.mark.parametrize(("event", "args"), [("PostToolUse", "hook post-edit"), ("Stop", "hook stop")])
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
    hook = [f"{OFFLINE} hook session-start"] if ran else []
    assert calls(tmp_path, len(hook) + 2) == [*hook, LEARN, PROBE]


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
        ("Stop", "hook stop"),
    ):
        out = sh(lines[event], tmp_path, fake_uvx, LOCKED_FAILS="1")
        assert (out.returncode, out.stdout, out.stderr) == (
            0,
            f"ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 {args}\n",
            NOTE,
        ), event
    out = sh(lines["mcp"], tmp_path, fake_uvx, LOCKED_FAILS="1")
    assert (out.stdout, out.stderr) == ("ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 mcp\n", NOTE)


def test_the_server_runs_the_locked_release_from_the_cache_and_refreshes(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path
) -> None:
    fetched(tmp_path)
    out = sh(lines["mcp"], tmp_path, fake_uvx)
    assert (out.stdout, out.stderr) == (f"ran locked 1.0.1: {OFFLINE} mcp\n", "")
    found = calls(tmp_path, 4)
    assert found[0] == f"{OFFLINE} --version"
    assert sorted(found[1:]) == sorted([LEARN, PROBE, f"{OFFLINE} mcp"]), "REFRESH beside the server"


@pytest.mark.parametrize("cached", [(), ("locked-1.0.0",)], ids=["empty", "older-cached-without-record"])
@pytest.mark.parametrize("locked_fails", [False, True], ids=["locked", "unlocked"])
def test_without_a_record_the_server_fetches_the_newest_release_once_in_the_foreground(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, locked_fails: bool, cached: tuple[str, ...]
) -> None:
    cache(tmp_path, *cached)
    out = sh(lines["mcp"], tmp_path, fake_uvx, **({"LOCKED_FAILS": "1"} if locked_fails else {}))
    if locked_fails:
        assert (out.stdout, out.stderr) == ("ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 mcp\n", NOTE)
    else:
        assert (out.stdout, out.stderr) == (f"ran locked 1.0.1: {OFFLINE} mcp\n", "")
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


# ── No `${` in any line ──────────────────────────────────────────────────

# Claude Code's expansion of an MCP entry's command and args
# (https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcp-json, and so 2.1.353 does): `${VAR}`
# is the variable's value, even an empty one, and stays as written when it is unset; `${VAR:-default}` is the
# value, else the default. Other forms (`${m%/*}`, a bare `$VAR`) stay. The Copilot command-line tool (1.0.129)
# does the same in `.mcp.json` and `.github/mcp.json`, and also replaces a bare `$VAR` that is set.
_BRACED_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-)([^}]*))?\}")
_BARE_REFERENCE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def claude_code_expanded(text: str, env: dict[str, str]) -> str:
    def one(match: re.Match[str]) -> str:
        name, default, fallback = match.groups()
        return env[name] if name in env else fallback if default else match[0]

    return _BRACED_REFERENCE.sub(one, text)


def copilot_cli_expanded(text: str, env: dict[str, str]) -> str:
    text = claude_code_expanded(text, env)
    return _BARE_REFERENCE.sub(lambda match: env.get(match[1], match[0]), text)


# The parts builds between 0.3.0rc6 and 0.3.0rc7 spelled with `${…}`, as they spelled them.
_BRACED = (
    (L.record, 'm="${STACK_INTEL_CACHE_DIR:-$HOME/.cache/stack-intel}/latest-3.14"'),
    ('case "$UV_OFFLINE" in', "case ${UV_OFFLINE:-} in"),
    ('mkdir -p "$d"', 'mkdir -p "${m%/*}"'),
)


def braced(text: str) -> str:
    """``text`` with ``init``'s lines spelled as those builds spelled them, in YAML and in JSON text alike."""
    for new, old in _BRACED:
        text = text.replace(new, old).replace(json.dumps(new)[1:-1], json.dumps(old)[1:-1])
    return text


WIRED = {
    **README,
    ".vscode/mcp.json": '{"servers": {}}\n',
    ".github/mcp.json": '{"mcpServers": {}}\n',
    ".github/workflows/build.yml": "on: push\njobs: {}\n",
}
LAUNCHING = {".mcp.json", ".github/mcp.json", ".vscode/mcp.json", SETTINGS, ".stack-intel/lefthook.yml"}


def launching(repo: Path) -> dict[str, str]:
    """Each file ``init`` wrote a line into that runs stack-intel."""
    found = {rel: body.decode() for rel, body in snapshot(repo).items() if body is not None and rel != "README.md"}
    return {rel: text for rel, text in found.items() if "uvx" in text}


def test_no_file_init_writes_holds_a_brace_expansion(release: Release, tmp_path: Path) -> None:
    repo = repo_with(tmp_path, WIRED)
    assert init(repo) == 0
    written = launching(repo)
    assert LAUNCHING <= set(written)
    for rel, text in written.items():
        assert all("${" not in line for line in text.splitlines() if "uvx" in line), rel


def test_one_init_moves_the_braced_lines_of_a_build_before_rc7(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, WIRED)
    assert init(repo) == 0
    now = snapshot(repo)
    olds = {rel: braced(text) for rel, text in launching(repo).items()}
    assert {rel for rel, old in olds.items() if "${UV_OFFLINE:-}" in old} == LAUNCHING
    for rel, old in olds.items():
        write(repo / rel, old)
    capsys.readouterr()
    assert init(repo) == 0
    assert snapshot(repo) == now


EXPANSIONS = {"claude-code": claude_code_expanded, "copilot-cli": copilot_cli_expanded}


@pytest.mark.parametrize("client", list(EXPANSIONS))
@pytest.mark.parametrize("event", ["mcp", "SessionStart", "PostToolUse", "Stop"])
def test_each_line_runs_after_a_clients_expansion(
    lines: dict[str, str], fake_uvx: Path, tmp_path: Path, event: str, client: str
) -> None:
    """With ``UV_OFFLINE`` set to nothing, which both clients read as empty (``${UV_OFFLINE:-}`` left
    ``case  in``), and a cache directory whose path holds a space."""
    cache = tmp_path / "user cache"
    fake_uvx_script.cache(tmp_path / "uvx.log", "locked-1.0.1")
    write(cache / "latest-3.14", "1.0.1 locked\n")
    env = {"HOME": str(tmp_path / "home"), "STACK_INTEL_CACHE_DIR": str(cache), "UV_OFFLINE": ""}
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
        result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": info}
    elif method == "tools/list":
        result = {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
'
"""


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
