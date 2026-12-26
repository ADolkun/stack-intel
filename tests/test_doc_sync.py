"""``stack-intel doc-sync``: what it writes, what it never touches, and how it
refuses an unsafe target.
"""

from __future__ import annotations

import io
import os
import re
import stat
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import agent_card, cli, doc_sync, generated_record, launcher
from stack_intel.config import CONFIG_REL, INIT_COMMAND, Config, parse_config

CONFIG_TEXT = '[docs]\nscope = ["docs/**/*.md"]\n'
BEGIN = "<!-- stack-intel:begin agents -->"
END = "<!-- stack-intel:end agents -->"
STALE = f"{BEGIN}\nold text\n{END}\n"
FIX = "run stack-intel doc-sync"
RECORD = generated_record.RECORD_REL
UPDATED_RECORD = f"{RECORD}: updated record"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")


def make_repo(tmp_path: Path, files: dict[str, str | bytes] | None = None) -> Path:
    root = git_init(tmp_path / "repo")
    config = root / CONFIG_REL
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(CONFIG_TEXT)
    # The scope of CONFIG_TEXT has to match a doc, or the docs check could not run.
    files = files or {}
    if not any(rel.startswith("docs/") for rel in files):
        files = {"docs/empty.md": "# Empty\n", **files}
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return root


def config_of(root: Path) -> Config:
    return parse_config((root / CONFIG_REL).read_text(), CONFIG_REL)


def run(root: Path, *docs: str, check: bool = False, config: Config | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = doc_sync.sync(root, config or config_of(root), list(docs), check=check, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def block() -> str:
    return agent_card.render_routing(parse_config(CONFIG_TEXT, CONFIG_REL))


def snapshot(root: Path) -> dict[str, tuple[bytes, int, int]]:
    found = {}
    for path in sorted(root.rglob("*")):
        if ".git" in path.parts or not path.is_file() or path.is_symlink():
            continue
        info = path.stat()
        found[path.relative_to(root).as_posix()] = (path.read_bytes(), info.st_mtime_ns, stat.S_IMODE(info.st_mode))
    return found


def test_a_stale_region_and_the_card_files_are_written_and_nothing_else(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\nBefore.\n\n{STALE}\nAfter.\n", "docs/a.md": "# A\n"})
    before = snapshot(root)
    code, out, err = run(root)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"{agent_card.CARD_SESSION}: updated file",
        f"{agent_card.CARD_SUBAGENT}: updated file",
        "AGENTS.md: updated agents region",
        UPDATED_RECORD,
    ]
    assert (root / "AGENTS.md").read_text() == f"# Agents\n\nBefore.\n\n{block()}\nAfter.\n"
    after = snapshot(root)
    assert set(after) - set(before) == {*agent_card.CARD_FILES, RECORD}
    assert {rel for rel in before if after[rel] != before[rel]} == {"AGENTS.md"}
    assert (root / agent_card.CARD_SESSION).read_text() == agent_card.render_card(config_of(root), "session")


def test_a_second_run_changes_nothing_and_says_nothing(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{STALE}"})
    assert run(root)[0] == 0
    settled = snapshot(root)
    code, out, err = run(root)
    assert (code, out, err) == (0, "", "")
    assert snapshot(root) == settled
    assert run(root, check=True) == (0, "", "")


def test_check_reports_each_stale_part_with_the_fix_and_writes_nothing(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{STALE}", agent_card.CARD_SESSION: "hand written\n"})
    before = snapshot(root)
    code, out, err = run(root, check=True)
    assert code == 1
    assert err == ""
    assert out.splitlines() == [
        f"{agent_card.CARD_SESSION}:1: stale generated file. Fix: {FIX}",
        f"AGENTS.md:3: stale generated agents region. Fix: {FIX}",
    ]
    assert snapshot(root) == before


def test_check_passes_once_everything_is_written(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"{STALE}"})
    run(root)
    assert run(root, check=True) == (0, "", "")


def test_check_does_not_report_card_files_that_were_never_generated(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{block()}"})
    assert run(root, check=True) == (
        0,
        "",
        generated_record.unrecorded_note(["the agents region of AGENTS.md"], FIX) + "\n",
    )
    assert not any((root / rel).exists() for rel in agent_card.CARD_FILES)


def test_check_reports_a_stale_card_and_not_the_missing_one(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {agent_card.CARD_SESSION: "hand written\n"})
    assert run(root, check=True) == (1, f"{agent_card.CARD_SESSION}:1: stale generated file. Fix: {FIX}\n", "")


def test_check_reports_a_missing_card_named_as_a_doc(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    assert run(root, agent_card.CARD_SESSION, check=True) == (
        1,
        f"{agent_card.CARD_SESSION}:1: stale generated file. Fix: {FIX}\n",
        "",
    )


def test_check_skips_a_stale_card_git_ignores(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {".gitignore": ".stack-intel/agent-card*\n", agent_card.CARD_SESSION: "hand written\n"})
    assert run(root, check=True) == (0, "", "")


def test_check_reports_a_directory_at_a_card_path_as_the_write_would_refuse_it(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    (root / agent_card.CARD_SESSION).mkdir(parents=True)
    code, _, err = run(root, check=True)
    assert code == 2
    assert err.startswith(f"{agent_card.CARD_SESSION}:")
    assert run(root)[0] == 2


def test_without_check_both_missing_cards_are_created(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, out, _ = run(root)
    assert code == 0
    assert out.splitlines() == [*(f"{rel}: updated file" for rel in agent_card.CARD_FILES), UPDATED_RECORD]
    assert all((root / rel).is_file() for rel in agent_card.CARD_FILES)
    assert run(root, check=True) == (0, "", "")


def test_only_the_regions_that_differ_change_when_a_doc_holds_two(tmp_path: Path) -> None:
    text = f"# A\n\n{block()}\nBetween.\n\n{STALE}\nEnd.\n"
    root = make_repo(tmp_path, {"AGENTS.md": text})
    code, out, _ = run(root, "AGENTS.md")
    assert code == 0
    assert out == f"AGENTS.md: updated agents region\n{UPDATED_RECORD}\n"
    assert (root / "AGENTS.md").read_text() == f"# A\n\n{block()}\nBetween.\n\n{block()}\nEnd.\n"


def test_a_region_inside_a_code_fence_is_never_written(tmp_path: Path) -> None:
    text = f"# A\n\n```md\n{STALE}```\n"
    root = make_repo(tmp_path, {"AGENTS.md": text})
    assert run(root, "AGENTS.md") == (0, "", "")
    assert (root / "AGENTS.md").read_text() == text


def test_a_doc_in_scope_may_hold_a_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"docs/guide.md": f"# Guide\n\n{STALE}"})
    assert run(root)[0] == 0
    assert block() in (root / "docs/guide.md").read_text()


def test_a_doc_outside_the_scope_is_not_written_unless_named(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"notes/x.md": f"# X\n\n{STALE}"})
    assert run(root)[0] == 0
    assert (root / "notes/x.md").read_text().endswith(STALE)
    assert run(root, "notes/x.md")[0] == 0
    assert block() in (root / "notes/x.md").read_text()


def test_naming_a_doc_syncs_only_that_doc(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": STALE, "docs/guide.md": STALE})
    assert run(root, "docs/guide.md")[0] == 0
    assert (root / "AGENTS.md").read_text() == STALE
    assert not (root / agent_card.CARD_SESSION).exists()


def test_a_card_file_can_be_named(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    assert run(root, agent_card.CARD_SESSION)[1] == f"{agent_card.CARD_SESSION}: updated file\n{UPDATED_RECORD}\n"
    assert not (root / agent_card.CARD_SUBAGENT).exists()


def test_a_card_file_is_rewritten_whole(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {agent_card.CARD_SESSION: "hand written\n"})
    run(root)
    assert (root / agent_card.CARD_SESSION).read_text() == agent_card.render_card(config_of(root), "session")


def recorded_card(tmp_path: Path, line_end: str) -> Path:
    """A repository whose session card holds what is generated, with ``line_end`` line ends, and is recorded."""
    root = make_repo(tmp_path)
    config = config_of(root)
    text = agent_card.render_card(config, "session")
    (root / agent_card.CARD_SESSION).write_bytes(text.replace("\n", line_end).encode())
    entry = generated_record.digest(agent_card.inputs(config), text)
    (root / RECORD).write_text(generated_record.render({agent_card.CARD_SESSION: entry}))
    return root


def test_a_card_file_with_crlf_line_ends_that_otherwise_matches_is_current(tmp_path: Path) -> None:
    assert run(recorded_card(tmp_path, "\r\n"), agent_card.CARD_SESSION, check=True) == (0, "", "")


def test_without_an_agents_region_it_says_how_to_add_one(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": "# Agents\n"})
    code, _, err = run(root)
    assert code == 0
    assert f"AGENTS.md has no agents region; add `{BEGIN}` and `{END}` on lines of their own" in err
    assert run(root, check=True)[2] == ""
    assert run(root) == (0, "", "")
    root2 = make_repo(tmp_path / "two", {"AGENTS.md": STALE})
    assert run(root2)[2] == ""


def test_a_card_over_its_budget_warns_and_still_writes(tmp_path: Path) -> None:
    launcher = f"uv run --project tools/{'x' * 200}/stack-intel --frozen stack-intel"
    root = make_repo(tmp_path)
    layout = '[backend]\nroot = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n'
    layout += '[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n'
    config = parse_config(f'{layout}{CONFIG_TEXT}[agents]\nlauncher = "{launcher}"\n', CONFIG_REL)
    code, _, err = run(root, config=config)
    assert code == 0
    assert re.search(
        rf"{re.escape(agent_card.CARD_SUBAGENT)} is \d+ characters, over its 600 budget; shorten \[agents\] launcher",
        err,
    )
    assert (root / agent_card.CARD_SUBAGENT).is_file()
    assert run(make_repo(tmp_path / "ok"))[2] == ""


def test_a_crlf_file_with_a_bom_keeps_both_and_everything_outside_the_region(tmp_path: Path) -> None:
    text = f"# Agents\r\n\r\n{BEGIN}\r\nold text\r\n{END}\r\n\r\nAfter.\r\n"
    raw = b"\xef\xbb\xbf" + text.encode()
    root = make_repo(tmp_path, {"AGENTS.md": raw})
    assert run(root, "AGENTS.md")[0] == 0
    written = (root / "AGENTS.md").read_bytes()
    assert written.startswith(b"\xef\xbb\xbf# Agents\r\n\r\n" + BEGIN.encode() + b"\r\n")
    assert written.endswith(b"\r\n" + END.encode() + b"\r\n\r\nAfter.\r\n")
    body = written.split(BEGIN.encode() + b"\r\n")[1].split(b"\r\n" + END.encode())[0]
    assert body.decode().split("\r\n") == agent_card.routing_body(config_of(root)).split("\n")
    assert b"\n" not in written.replace(b"\r\n", b"")
    assert run(root, "AGENTS.md", check=True)[0] == 0


def test_a_file_without_a_final_newline_keeps_that(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"{BEGIN}\nold\n{END}"})
    run(root, "AGENTS.md")
    assert (root / "AGENTS.md").read_text() == block().rstrip("\n")


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o755])
def test_a_file_keeps_its_mode(tmp_path: Path, mode: int) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": STALE})
    (root / "AGENTS.md").chmod(mode)
    run(root, "AGENTS.md")
    assert stat.S_IMODE((root / "AGENTS.md").stat().st_mode) == mode


def test_a_new_card_file_is_world_readable(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    run(root)
    assert stat.S_IMODE((root / agent_card.CARD_SESSION).stat().st_mode) == 0o644


@pytest.mark.os_dependent
def test_a_symlinked_claude_md_updates_agents_md_once_and_stays_a_link(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": STALE})
    (root / "CLAUDE.md").symlink_to("AGENTS.md")
    code, out, err = run(root)
    assert (code, err) == (0, "")
    assert [line for line in out.splitlines() if "region" in line] == ["AGENTS.md: updated agents region"]
    assert (root / "CLAUDE.md").is_symlink()
    assert str((root / "CLAUDE.md").readlink()) == "AGENTS.md"
    assert (root / "AGENTS.md").read_text() == block()
    assert run(root, "CLAUDE.md", check=True)[0] == 0


def test_a_file_that_is_not_utf8_is_refused_and_left_alone(tmp_path: Path) -> None:
    raw = BEGIN.encode() + b"\nold \xff\xfe\n" + END.encode() + b"\n"
    root = make_repo(tmp_path, {"AGENTS.md": raw})
    code, out, err = run(root, "AGENTS.md")
    assert code == 2
    assert out == ""
    assert err == (
        "AGENTS.md:2: is not UTF-8 text, so doc-sync does not touch it. Fix: save it as UTF-8, or keep "
        "generated regions out of it\n"
    )
    assert (root / "AGENTS.md").read_bytes() == raw


def test_a_file_with_bare_cr_line_ends_is_refused(tmp_path: Path) -> None:
    raw = f"{BEGIN}\rold\r{END}\r".encode()
    root = make_repo(tmp_path, {"AGENTS.md": raw})
    code, _, err = run(root, "AGENTS.md")
    assert code == 2
    assert "has line ends other than LF and CRLF" in err
    assert (root / "AGENTS.md").read_bytes() == raw


def test_a_doc_with_an_invalid_region_is_refused_with_the_marker_fix_and_the_others_still_sync(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"{BEGIN}\nunclosed\n", "docs/ok.md": STALE})
    code, out, err = run(root)
    assert code == 2
    assert err == (
        "AGENTS.md:1: has an invalid generated region (the 'agents' region is never closed). "
        "Fix: add `<!-- stack-intel:end agents -->` after its text\n"
    )
    assert (root / "AGENTS.md").read_text() == f"{BEGIN}\nunclosed\n"
    assert "docs/ok.md: updated agents region" in out
    assert block() in (root / "docs/ok.md").read_text()


@pytest.mark.os_dependent
def test_a_symlink_that_leaves_the_repository_is_refused_and_the_target_is_untouched(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(STALE)
    root = make_repo(tmp_path)
    (root / "AGENTS.md").symlink_to(outside)
    code, _, err = run(root, "AGENTS.md")
    assert code == 2
    assert "AGENTS.md:1: is a symlink that points outside the repository" in err
    assert outside.read_text() == STALE


def test_a_path_outside_the_repository_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(STALE)
    root = make_repo(tmp_path)
    for named in (str(outside), "../outside.md"):
        code, _, err = run(root, named)
        assert code == 2
        assert "is outside the repository" in err
    assert outside.read_text() == STALE


def test_a_missing_doc_is_refused(tmp_path: Path) -> None:
    code, _, err = run(make_repo(tmp_path), "nope.md")
    assert code == 2
    assert err == "nope.md:1: does not exist. Fix: name an existing file\n"


@pytest.mark.os_dependent
def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    os.mkfifo(root / "AGENTS.md")
    code, _, err = run(root, "AGENTS.md")
    assert code == 2
    assert "is a FIFO" in err
    assert run(root)[0] == 0


@pytest.mark.os_dependent
def test_a_card_directory_that_leads_outside_the_repository_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    root = make_repo(tmp_path)
    (root / ".stack-intel" / "config.toml").rename(tmp_path / "config.toml")
    (root / ".stack-intel").rmdir()
    (root / ".stack-intel").symlink_to(outside)
    config = parse_config(CONFIG_TEXT, CONFIG_REL)
    code, _, err = run(root, config=config)
    assert code == 2
    assert "leads outside the repository" in err
    assert list(outside.iterdir()) == []


def test_a_target_that_changes_while_it_is_written_is_left_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": STALE})
    real_fsync = os.fsync

    def edit_then_sync(fd: int) -> None:
        (root / "AGENTS.md").write_text(f"{STALE}\nsomeone else's edit\n")
        real_fsync(fd)

    monkeypatch.setattr(doc_sync.os, "fsync", edit_then_sync)
    code, _, err = run(root, "AGENTS.md")
    assert code == 2
    assert err == f"AGENTS.md:1: it changed while it was being written, so it was left as it is. Fix: {FIX}\n"
    assert (root / "AGENTS.md").read_text() == f"{STALE}\nsomeone else's edit\n"
    assert sorted(path.name for path in root.iterdir() if path.name.startswith(".AGENTS")) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only directory")
def test_a_directory_that_cannot_be_written_is_refused_with_a_fix_and_the_rest_still_syncs(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": STALE, "docs/a.md": f"# A\n\n{STALE}"})
    locked = root / "docs"
    locked.chmod(0o500)
    try:
        code, out, err = run(root)
    finally:
        locked.chmod(0o700)
    assert code == 2
    assert err == (
        "docs/a.md:1: cannot be written (Permission denied). "
        "Fix: make the file and its directory writable, then run doc-sync again\n"
    )
    assert (root / "AGENTS.md").read_text() == block()
    assert "AGENTS.md: updated agents region" in out
    assert (root / "docs/a.md").read_text() == f"# A\n\n{STALE}"
    assert sorted(path.name for path in locked.iterdir()) == ["a.md"]


def test_a_region_a_formatter_spaced_out_is_current_and_is_not_rewritten(tmp_path: Path) -> None:
    spaced = block().replace("\n- ", "\n\n- ")
    squeezed = "\n".join(line for line in block().split("\n") if line.strip()) + "\n"
    for name, text in {"AGENTS.md": spaced, "docs/a.md": squeezed}.items():
        root = make_repo(tmp_path / name.replace("/", "-"), {name: f"# T\n\n{text}"})
        assert run(root)[1].splitlines() == [*(f"{rel}: updated file" for rel in agent_card.CARD_FILES), UPDATED_RECORD]
        assert (root / name).read_text() == f"# T\n\n{text}"
        before = snapshot(root)
        assert run(root, check=True) == (0, "", "")
        assert run(root) == (0, "", "")
        assert snapshot(root) == before


def test_the_stale_fix_names_the_launcher(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": STALE})
    config = parse_config(f'{CONFIG_TEXT}[agents]\nlauncher = "uv run stack-intel"\n', CONFIG_REL)
    code, out, _ = run(root, check=True, config=config)
    assert code == 1
    assert out.splitlines()[0].endswith("Fix: run uv run stack-intel doc-sync")
    assert all("Fix: run uv run stack-intel doc-sync" in line for line in out.splitlines())


def test_the_stale_fix_of_a_launcher_at_another_release_moves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0rc7")
    root = make_repo(tmp_path, {"AGENTS.md": STALE})
    rc6 = "uvx -p 3.14 'stack-intel[locked]@0.3.0rc6'"
    config = parse_config(f'{CONFIG_TEXT}[agents]\nlauncher = "{rc6}"\n', CONFIG_REL)
    code, out, _ = run(root, check=True, config=config)
    assert code == 1
    assert out
    assert all(
        line.endswith(f"Fix: run {INIT_COMMAND} (it moves [agents] launcher off stack-intel 0.3.0rc6)")
        for line in out.splitlines()
    )


def test_a_card_file_with_bare_cr_line_ends_that_otherwise_matches_is_current(tmp_path: Path) -> None:
    assert run(recorded_card(tmp_path, "\r"), agent_card.CARD_SESSION, check=True) == (0, "", "")


def test_the_command_is_registered_and_the_docs_check_agrees_after_it_ran(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{STALE}"})
    args = ["--repo-root", str(root)]
    assert cli.main(["doc-check", *args]) == 1
    assert "stale generated text: agents region" in capsys.readouterr().out
    assert cli.main(["doc-sync", "--check", *args]) == 1
    capsys.readouterr()
    assert cli.main(["doc-sync", *args]) == 0
    capsys.readouterr()
    assert cli.main(["doc-check", *args]) == 0
    assert cli.main(["doc-sync", "--check", *args]) == 0
    assert capsys.readouterr().out == ""


def test_a_hand_edit_inside_a_region_makes_the_docs_check_fail_and_doc_sync_restores_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{STALE}"})
    args = ["--repo-root", str(root)]
    cli.main(["doc-sync", *args])
    agents = root / "AGENTS.md"
    synced = agents.read_text()
    agents.write_text(synced.replace("`rg` with a path", "grep"))
    capsys.readouterr()
    assert cli.main(["doc-check", *args]) == 1
    assert (
        "AGENTS.md:3: stale generated text: agents region (differs from what stack-intel generates for this "
        f"repository). Fix: {FIX}"
    ) in capsys.readouterr().out
    assert cli.main(["doc-sync", *args]) == 0
    assert agents.read_text() == synced
    capsys.readouterr()
    assert cli.main(["doc-check", *args]) == 0


def test_an_edited_card_file_makes_the_docs_check_fail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{STALE}"})
    args = ["--repo-root", str(root)]
    cli.main(["doc-sync", *args])
    card = root / agent_card.CARD_SUBAGENT
    card.write_text(card.read_text().replace("Use stack-intel MCP", "Use it"))
    capsys.readouterr()
    assert cli.main(["doc-check", *args]) == 1
    assert f"{agent_card.CARD_SUBAGENT}:1: stale generated text: {agent_card.CARD_SUBAGENT}" in capsys.readouterr().out


def test_a_cli_config_syncs_clean_and_changing_the_key_makes_the_block_and_the_cards_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_repo(tmp_path, {"AGENTS.md": f"# Agents\n\n{STALE}"})
    config = root / CONFIG_REL
    config.write_text(f'{CONFIG_TEXT}[agents]\nlauncher = "uv run stack-intel"\ntools = "cli"\n')
    args = ["--repo-root", str(root)]
    assert cli.main(["doc-sync", *args]) == 0
    assert "`doc-check`" in (root / "AGENTS.md").read_text()
    capsys.readouterr()
    assert cli.main(["doc-check", *args]) == 0
    assert cli.main(["doc-sync", "--check", *args]) == 0
    assert capsys.readouterr().out == ""
    config.write_text(f'{CONFIG_TEXT}[agents]\nlauncher = "uv run stack-intel"\n')
    assert cli.main(["doc-sync", "--check", *args]) == 1
    stale = capsys.readouterr().out.splitlines()
    assert sorted(line.split(":", 1)[0] for line in stale) == sorted(["AGENTS.md", *agent_card.CARD_FILES])
    assert all(line.endswith("Fix: run uv run stack-intel doc-sync") for line in stale)
    assert cli.main(["doc-check", *args]) == 1
    assert "stale generated text: agents region" in capsys.readouterr().out


def test_the_strict_flag_is_registered_and_changes_only_the_exit_code_for_an_ungenerated_region(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = "<!-- stack-intel:begin commands file=Makefile -->\n<!-- stack-intel:end commands -->\n"
    root = make_repo(tmp_path, {"docs/guide.md": doc})
    args = ["--repo-root", str(root)]
    assert cli.main(["doc-sync", *args]) == 0
    assert "commands region not generated: Makefile is not a tracked file" in capsys.readouterr().err
    assert cli.main(["doc-sync", "--strict", *args]) == 3
    assert cli.main(["doc-sync", "--check", "--strict", *args]) == 3
    assert (root / "docs/guide.md").read_text() == doc
