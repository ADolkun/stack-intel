"""The ``agents`` piece of ``init``: the routing block's markers in ``AGENTS.md``, Claude Code's import of it,
``[agents]`` in the config, and the block and cards ``doc-sync`` writes after.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from fixture_repo import hermetic_git, write
from init_repos import flat, scratch_repo, snapshot

from stack_intel import agent_card, cli, launcher, repo_init, repo_wiring, ts_bridge
from stack_intel.config import CONFIG_REL, parse_config
from stack_intel.init_text import Item
from stack_intel.launcher import Launcher

BEGIN, END = "<!-- stack-intel:begin agents -->", "<!-- stack-intel:end agents -->"
L = Launcher()
README = {"README.md": "# Shop\n"}


@dataclass
class McpPiece:
    """A stand-in for the ``mcp`` piece: launched, and present when ``.mcp.json`` exists."""

    name: str = "mcp"
    launched: bool = True

    def applies(self, setup: repo_wiring.Setup) -> Item | None:
        return None

    def present(self, setup: repo_wiring.Setup) -> bool:
        return setup.text(".mcp.json") is not None

    def plan(self, setup: repo_wiring.Setup) -> Sequence[repo_wiring.Change]:
        return () if self.present(setup) else (repo_wiring.Change(".mcp.json", "{}\n"),)

    def finish(self, setup: repo_wiring.Setup) -> Sequence[str]:
        return ()


class Release:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.version = "1.0.0"
        self.python = launcher.BASE
        self.proved: list[str] = []
        monkeypatch.setattr(launcher, "running_version", lambda: self.version)
        monkeypatch.setattr(launcher, "python_for", lambda root, config: self.python)

        def prove(value: Launcher) -> launcher.Proof:
            self.proved.append(value.text)
            return launcher.Proof()

        monkeypatch.setattr(launcher, "prove", prove)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Release:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(),))
    return Release(monkeypatch)


@pytest.fixture
def with_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(), McpPiece()))


def init(repo: Path, *args: str) -> int:
    return repo_init.main(["--repo-root", str(repo), "--yes", *args])


def repo_with(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    return scratch_repo(tmp_path / "repo", {**README, **(files or {})})


def read(repo: Path, rel: str) -> str:
    return (repo / rel).read_text(encoding="utf-8")


def agents_table(repo: Path) -> tuple[str, str]:
    agents = parse_config(read(repo, CONFIG_REL)).agents
    assert agents is not None
    return agents.launcher, agents.tools


def no_import(repo: Path) -> bool:
    return not any("@AGENTS.md" in path.read_text() for path in repo.rglob("*.md") if path.is_file())


def block_in(repo: Path, rel: str) -> bool:
    text = read(repo, rel)
    return text.count(BEGIN) == 1 and L.text in text


def set_up_twice(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    """``init``, then ``init`` again: the second run writes nothing. The first run's output."""
    assert init(repo, *args) == 0
    out = capsys.readouterr().out
    after = snapshot(repo)
    assert init(repo, *args) == 0
    assert snapshot(repo) == after
    second = capsys.readouterr()
    assert "Nothing to write." in second.out
    assert "stale" not in second.out + second.err
    return out


def test_without_instruction_files_only_agents_md_is_created_and_the_check_is_clean(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    out = set_up_twice(repo, capsys)
    agents = read(repo, "AGENTS.md")
    assert agents.startswith(f"# Agent instructions\n\n{BEGIN}\n")
    assert agents.endswith(f"\n{END}\n")
    assert block_in(repo, "AGENTS.md")
    assert not (repo / "CLAUDE.md").exists()
    assert not (repo / ".claude").exists()
    assert agents_table(repo) == (L.text, "cli")
    for rel in agent_card.CARD_FILES:
        assert L.text in read(repo, rel)
    assert "AGENTS.md new, with the routing block" in flat(out)
    assert ("agent-card.md, agent-card-subagent.json, generated.toml") in flat(out)
    assert out.count("routing block") == 1
    assert out.count("generated.toml") == 1
    assert "Docs check: no problems" in out
    assert "stale" not in out
    assert release.proved == [L.text, L.text]


def test_the_plan_names_the_cards_and_a_dry_run_writes_neither(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    before = snapshot(repo)
    assert init(repo, "--dry-run", "--verbose") == 0
    out = flat(capsys.readouterr().out)
    for rel in agent_card.CARD_FILES:
        assert f"{rel} new" in out
    assert ".stack-intel/generated.toml new" in out
    assert snapshot(repo) == before
    assert repo_init.main(["--repo-root", str(repo), "--verbose"]) == 2
    plan = flat(capsys.readouterr().out)
    for rel in agent_card.CARD_FILES:
        assert f"{rel} new" in plan


def test_markers_are_appended_to_an_agents_md_keeping_its_bytes(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    original = b"\xef\xbb\xbf# Rules\r\n\r\nBe brief.\r\nNo newline at end"
    (repo / "AGENTS.md").write_bytes(original)
    set_up_twice(repo, capsys)
    data = (repo / "AGENTS.md").read_bytes()
    assert data.startswith(original + b"\r\n\r\n" + BEGIN.encode() + b"\r\n")
    assert data.endswith(END.encode() + b"\r\n")
    assert b"\n" not in data.replace(b"\r\n", b""), "every line keeps CRLF"
    assert L.text.encode() in data
    assert not (repo / "CLAUDE.md").exists()


def test_a_region_already_in_agents_md_stays_where_it_is(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head, tail = "# Rules\n\nBefore.\n\n", "\nAfter.\n"
    repo = repo_with(tmp_path, {"AGENTS.md": f"{head}{BEGIN}\n{END}\n{tail}"})
    set_up_twice(repo, capsys)
    agents = read(repo, "AGENTS.md")
    assert agents.startswith(f"{head}{BEGIN}\n")
    assert agents.endswith(f"{END}\n{tail}")
    assert block_in(repo, "AGENTS.md")


@pytest.mark.parametrize("rel", ["CLAUDE.md", ".claude/CLAUDE.md"])
def test_a_claude_file_alone_gets_the_block_and_no_agents_md(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    repo = repo_with(tmp_path, {rel: "# Claude\n\nRun the tests."})
    out = set_up_twice(repo, capsys)
    assert read(repo, rel).startswith(f"# Claude\n\nRun the tests.\n\n{BEGIN}\n")
    assert block_in(repo, rel)
    assert not (repo / "AGENTS.md").exists()
    assert no_import(repo)
    assert f"{rel} the routing block" in flat(out)


@pytest.mark.parametrize(
    "claude",
    ["# Claude\n\nSee @./AGENTS.md for the rest.\n", "﻿@AGENTS.md\n"],
    ids=["import", "import-after-a-bom"],
)
def test_a_claude_md_that_imports_agents_md_leaves_the_block_to_agents_md(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], claude: str
) -> None:
    repo = repo_with(tmp_path, {"CLAUDE.md": claude, "AGENTS.md": "# Agents\n"})
    set_up_twice(repo, capsys)
    assert read(repo, "CLAUDE.md") == claude
    assert block_in(repo, "AGENTS.md")


@pytest.mark.parametrize("importer", ["CLAUDE.md", ".claude/rules/r.md"])
def test_agents_md_imported_through_another_file_gets_the_only_block(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], importer: str
) -> None:
    back = "../" * importer.count("/")
    files = {"CLAUDE.md": "# Claude\n", "AGENTS.md": "# Agents\n", "notes/mid.md": "@../AGENTS.md\n"}
    files[importer] = f"@{back}notes/mid.md\n"
    repo = repo_with(tmp_path, files)
    set_up_twice(repo, capsys)
    assert block_in(repo, "AGENTS.md")
    assert read(repo, "CLAUDE.md") == files["CLAUDE.md"]


@pytest.mark.parametrize("rel", ["CLAUDE.md", "CLAUDE.local.md"])
def test_an_ignored_claude_file_that_imports_agents_md_gets_no_note(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    repo = repo_with(tmp_path, {".gitignore": f"{rel}\n", "AGENTS.md": "# Agents\n"})
    write(repo / rel, "@AGENTS.md\n")
    out = flat(set_up_twice(repo, capsys))
    assert "reads AGENTS.md only if" not in out
    assert "stops Claude Code from reading" not in out


@pytest.mark.os_dependent
def test_a_linked_rules_folder_that_imports_agents_md_gets_no_second_block(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"CLAUDE.md": "# Claude\n", "AGENTS.md": "# Agents\n", "shared/r.md": "@../AGENTS.md\n"})
    (repo / ".claude").mkdir(exist_ok=True)
    (repo / ".claude/rules").symlink_to("../shared")
    set_up_twice(repo, capsys)
    assert read(repo, "CLAUDE.md") == "# Claude\n"


@pytest.mark.os_dependent
@pytest.mark.parametrize(("link", "target"), [("CLAUDE.md", "AGENTS.md"), ("AGENTS.md", "CLAUDE.md")])
def test_a_file_symlinked_to_the_other_is_written_once(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], link: str, target: str
) -> None:
    repo = repo_with(tmp_path, {target: "# Rules\n"})
    (repo / link).symlink_to(target)
    out = set_up_twice(repo, capsys)
    assert os.readlink(repo / link) == target  # noqa: PTH115 -- `Path` would tidy the link's text
    assert read(repo, target).startswith(f"# Rules\n\n{BEGIN}\n")
    assert block_in(repo, target)
    assert no_import(repo)
    assert "changed while" not in out


def test_two_unlinked_files_each_get_the_same_block(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": "# Agents\n", "CLAUDE.md": "# Claude\n"})
    set_up_twice(repo, capsys)
    assert block_in(repo, "AGENTS.md")
    assert block_in(repo, "CLAUDE.md")
    assert no_import(repo)
    assert read(repo, "AGENTS.md").removeprefix("# Agents\n") == read(repo, "CLAUDE.md").removeprefix("# Claude\n")


def test_a_claude_local_md_is_never_written_and_its_effect_is_noted(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"CLAUDE.local.md": "# Mine\n"})
    out = set_up_twice(repo, capsys)
    assert read(repo, "CLAUDE.local.md") == "# Mine\n"
    assert block_in(repo, "AGENTS.md")
    assert not (repo / "CLAUDE.md").exists()
    assert "CLAUDE.local.md stops Claude Code from reading AGENTS.md for whoever has it" in out


@pytest.mark.parametrize("hidden", ["ignored", "directory"])
def test_a_claude_md_git_does_not_see_counts_as_absent(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], hidden: str
) -> None:
    repo = repo_with(tmp_path, {".gitignore": "CLAUDE.md\n"} if hidden == "ignored" else {})
    if hidden == "ignored":
        (repo / "CLAUDE.md").write_text("# Mine\n")
    else:
        (repo / "CLAUDE.md").mkdir()
    out = set_up_twice(repo, capsys)
    assert block_in(repo, "AGENTS.md")
    assert not (repo / ".claude").exists()
    if hidden == "ignored":
        assert read(repo, "CLAUDE.md") == "# Mine\n"
        assert "CLAUDE.md is ignored by git, so init does not write it." in out
    else:
        assert "CLAUDE.md is a directory, not an instruction file, so init left it alone." in out


def test_a_region_in_copilot_instructions_stays_and_agents_md_gets_one_too(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot = ".github/copilot-instructions.md"
    repo = repo_with(tmp_path, {copilot: f"# Copilot\n\n{BEGIN}\n{END}\n"})
    out = set_up_twice(repo, capsys)
    assert block_in(repo, copilot)
    assert block_in(repo, "AGENTS.md")
    assert no_import(repo)
    assert f"{copilot} holds the routing block too, and GitHub Copilot reads both it and AGENTS.md" in flat(out)


def test_an_unclosed_code_fence_refuses_the_run(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": "# Agents\n\n```sh\nmake test\n"})
    before = snapshot(repo)
    assert init(repo) == 2
    assert snapshot(repo) == before
    assert (
        "AGENTS.md: the routing block added at its end would not read as a generated block" in capsys.readouterr().err
    )


def test_skip_agents_writes_no_agent_file(release: Release, tmp_path: Path) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--skip", "agents") == 0
    assert not (repo / "AGENTS.md").exists()
    assert not (repo / "CLAUDE.md").exists()
    assert parse_config(read(repo, CONFIG_REL)).agents is None
    assert not any((repo / rel).exists() for rel in agent_card.CARD_FILES)


def test_tools_name_mcp_only_when_the_mcp_piece_is_set_up(
    release: Release, with_mcp: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    served = repo_with(tmp_path / "served")
    set_up_twice(served, capsys)
    assert agents_table(served) == (L.text, "mcp")
    skipped = repo_with(tmp_path / "skipped")
    set_up_twice(skipped, capsys, "--skip", "mcp")
    assert agents_table(skipped) == (L.text, "cli")
    config = read(skipped, CONFIG_REL)
    assert init(skipped, "--add", "mcp") == 0
    assert agents_table(skipped) == (L.text, "mcp")
    assert read(skipped, CONFIG_REL) == config.replace('tools = "cli"', 'tools = "mcp"')


def test_an_existing_config_without_agents_gets_the_table_appended(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = '# mine\n[docs]\nscope = ["README.md"]  # the readme\n'
    repo = repo_with(tmp_path, {CONFIG_REL: config})
    set_up_twice(repo, capsys)
    assert read(repo, CONFIG_REL) == f'{config}\n[agents]\nlauncher = "{L.text}"\ntools = "cli"\n'


def test_an_agents_table_without_a_launcher_is_kept_and_the_line_given(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = '[docs]\nscope = ["README.md"]\n\n[agents]\nstrict = true\n'
    repo = repo_with(tmp_path, {CONFIG_REL: config})
    out = set_up_twice(repo, capsys)
    assert read(repo, CONFIG_REL) == config
    assert f'To run the release init proved, add: launcher = "{L.text}"' in flat(out)


def test_a_foreign_launcher_is_kept(release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    own = "uv run --with-requirements .stack-intel/requirements.txt stack-intel"
    config = f'[docs]\nscope = ["README.md"]\n\n[agents]\nlauncher = "{own}"\n'
    repo = repo_with(tmp_path, {CONFIG_REL: config})
    out = set_up_twice(repo, capsys)
    assert read(repo, CONFIG_REL) == config
    assert release.proved == []
    assert own in read(repo, "AGENTS.md")
    assert own in read(repo, agent_card.CARD_SESSION)
    assert "This repository already runs stack-intel its own way" in flat(out)


def test_an_upgrade_moves_the_launcher_and_syncs_the_block_and_cards(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    set_up_twice(repo, capsys)
    release.python = "3.15"
    new = Launcher("3.15").text
    out = set_up_twice(repo, capsys)
    assert agents_table(repo) == (new, "cli")
    assert "config.toml ([agents] launcher updated)" in flat(out)
    for rel in ("AGENTS.md", *agent_card.CARD_FILES):
        text = read(repo, rel)
        assert new in text
        assert L.text not in text
    card = json.loads(read(repo, agent_card.CARD_SUBAGENT))
    assert new in card["hookSpecificOutput"]["additionalContext"]


def test_a_repository_without_docs_gets_an_agents_only_config(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = scratch_repo(tmp_path / "repo", {"main.py": "print('hi')\n"})
    set_up_twice(repo, capsys)
    assert read(repo, CONFIG_REL) == f'[agents]\nlauncher = "{L.text}"\ntools = "cli"\n'
    assert BEGIN in read(repo, "AGENTS.md")


def test_without_a_launcher_the_table_has_none_and_says_so(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof("uvx is not on PATH"))
    repo = repo_with(tmp_path)
    out = set_up_twice(repo, capsys)
    assert agents_table(repo) == ("stack-intel", "cli")
    assert "[agents] in .stack-intel/config.toml has no launcher" in flat(out)


def test_a_dry_run_writes_no_agent_file(release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = repo_with(tmp_path)
    before = snapshot(repo)
    assert repo_init.main(["--repo-root", str(repo), "--dry-run"]) == 0
    assert snapshot(repo) == before
    assert "AGENTS.md new, with the routing block" in flat(capsys.readouterr().out)


@pytest.mark.parametrize(
    "agents",
    [f"# Agents\n\n{END}\n", f"# Agents\n\n<!--\n{BEGIN}\n{END}\n-->\n"],
    ids=["stray-end", "inside-a-comment"],
)
def test_a_file_whose_regions_would_be_invalid_stops_the_run(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], agents: str
) -> None:
    repo = repo_with(tmp_path, {"AGENTS.md": agents})
    before = snapshot(repo)
    assert init(repo) == 2
    assert snapshot(repo) == before
    assert capsys.readouterr().err.startswith("stack-intel init: AGENTS.md:")


def test_an_existing_tools_value_is_never_turned_to_cli(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = "uvx -p 3.14 'stack-intel[locked]@0.9.0'"
    config = f'[docs]\nscope = ["README.md"]\n\n[agents]\nlauncher = "{old}"\ntools = "mcp"\n'
    repo = repo_with(tmp_path, {CONFIG_REL: config, ".mcp.json": "{}\n"})
    out = set_up_twice(repo, capsys)
    assert read(repo, CONFIG_REL) == config.replace(old, L.text)
    assert "config.toml ([agents] launcher updated)" in flat(out)


def test_an_import_in_either_claude_file_links_agents_md(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"AGENTS.md": "# Agents\n", "CLAUDE.md": "# Claude\n", ".claude/CLAUDE.md": "@../AGENTS.md\n"}
    repo = repo_with(tmp_path, files)
    set_up_twice(repo, capsys)
    assert block_in(repo, "AGENTS.md")
    assert read(repo, "CLAUDE.md") == "# Claude\n"
    assert read(repo, ".claude/CLAUDE.md") == "@../AGENTS.md\n"


@pytest.mark.parametrize(
    ("holder", "files"),
    [
        (".claude/rules/stack-intel.md", {}),
        (".claude/rules/tools/stack-intel.md", {}),
        ("docs/agents.md", {"CLAUDE.md": "# Claude\n\n@docs/agents.md\n"}),
    ],
    ids=["rule", "nested-rule", "imported"],
)
def test_a_block_claude_code_already_loads_gets_no_new_copy(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], holder: str, files: dict[str, str]
) -> None:
    repo = repo_with(tmp_path, {holder: f"# Stack\n\n{BEGIN}\n{END}\n", **files})
    before = {rel: read(repo, rel) for rel in files}
    set_up_twice(repo, capsys)
    assert block_in(repo, holder)
    assert not (repo / "AGENTS.md").exists() or holder == "AGENTS.md"
    assert {rel: read(repo, rel) for rel in files} == before


@pytest.mark.parametrize(
    ("holder", "head"),
    [
        ("backend/AGENTS.md", ""),
        ("backend/CLAUDE.md", ""),
        (".claude/rules/stack-intel.md", '---\npaths: ["backend/**"]\n---\n'),
    ],
    ids=["nested-agents-md", "nested-claude-md", "rule-with-paths"],
)
def test_a_block_only_a_subtree_loads_does_not_serve_a_session_at_the_root(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str], holder: str, head: str
) -> None:
    repo = repo_with(tmp_path, {holder: f"{head}# Stack\n\n{BEGIN}\n{END}\n"})
    set_up_twice(repo, capsys)
    assert block_in(repo, "AGENTS.md")
    assert block_in(repo, holder)


def test_a_routing_block_git_ignores_is_neither_written_nor_recorded(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """doc-sync never reads a file git ignores, so init writing or recording it would undo each other."""
    ignored = f"# Mine\n\n{BEGIN}\nAn outdated block.\n{END}\n"
    repo = repo_with(tmp_path, {".gitignore": "AGENTS.md\n", "AGENTS.md": ignored})
    assert init(repo) == 0
    capsys.readouterr()
    assert read(repo, "AGENTS.md") == ignored
    assert "AGENTS.md#" not in read(repo, ".stack-intel/generated.toml")
    before = snapshot(repo)
    assert cli.main(["doc-sync", "--repo-root", str(repo)]) == 0
    assert snapshot(repo) == before
    assert capsys.readouterr().err == ""


def test_a_record_git_ignores_is_noted(release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = repo_with(tmp_path, {".gitignore": ".stack-intel/generated.toml\n"})
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert ".stack-intel/generated.toml: git ignores it, so neither doc-check nor doc-sync reads it" in out


def test_a_doc_with_markers_that_is_not_utf8_is_refused_with_the_reason(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    guide = f"# Caf\xe9\n\n{BEGIN}\n{END}\n".encode("latin-1")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_bytes(guide)
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "docs/guide.md:1: is not UTF-8 text, so doc-sync does not touch it" in out
    assert (repo / "docs" / "guide.md").read_bytes() == guide
