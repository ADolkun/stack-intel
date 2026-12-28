"""Generated text that another stack-intel release wrote for the same config is a note, not a finding.

Another release is stood in for by patching the generator's wording: a text it wrote, recorded in
``.stack-intel/generated.toml``, differs from what the real generator writes only by that wording.
"""

from __future__ import annotations

import io
import subprocess
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import agent_card, cli, doc_sync, generated_record, launcher
from stack_intel.config import CONFIG_REL, parse_config

CONFIG_TEXT = '[docs]\nscope = ["docs/**/*.md"]\n'
FRONTEND = '[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n'
CLIENT = '[[frontend.clients]]\nkind = "global"\nname = "fetch"\n'
EMPTY_REGION = "<!-- stack-intel:begin agents -->\n<!-- stack-intel:end agents -->\n"
RECORD = generated_record.RECORD_REL
AGENTS_KEY = generated_record.region_key("AGENTS.md", "agents")
FIX = "run stack-intel doc-sync"
NOTE = f"{generated_record.OTHER_RELEASE}. Fix: {FIX}"
STALE = "stale generated text: agents region"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> Callable[..., AbstractContextManager[None]]:
    """Run the body under another release's wording of the routing block (and, with ``cards``, of the cards)."""

    @contextmanager
    def other(*, cards: bool = False) -> Generator[None]:
        with monkeypatch.context() as patch:
            patch.setattr(agent_card, "_RG", "A literal or a known identifier: `rg`, given a path.")
            if cards:
                patch.setattr(agent_card, "_RG_BRIEF", "Literal or known identifier: `rg`.")
            yield

    return other


def make_repo(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    root = git_init(tmp_path / "repo")
    # The scope of CONFIG_TEXT has to match a doc, or the docs check is incomplete.
    base = {CONFIG_REL: CONFIG_TEXT, "AGENTS.md": f"# Agents\n\n{EMPTY_REGION}", "docs/a.md": "# A\n"}
    for rel, text in {**base, **(files or {})}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (root / "frontend").mkdir(exist_ok=True)
    (root / "frontend/tsconfig.json").write_text("{}\n")
    return root


def set_config(root: Path, text: str) -> None:
    (root / CONFIG_REL).write_text(text)


def sync(root: Path, *docs: str, check: bool = False) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    config = parse_config((root / CONFIG_REL).read_text(), CONFIG_REL)
    code = doc_sync.sync(root, config, list(docs), check=check, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def doc_check(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["doc-check", "--repo-root", str(root)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def notes(err: str) -> list[str]:
    """The note lines of doc-check's standard error: neither the summary nor the limitations."""
    return [line for line in err.splitlines() if not line.startswith(("doc-check:", "ⓘ", "  •"))]


def commit(root: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "sync"], cwd=root, check=True)


def entries(root: Path) -> dict[str, str]:
    return generated_record.read(root, {RECORD})


def test_current_recorded_text_is_ok_without_a_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_repo(tmp_path)
    sync(root)
    code, out, err = doc_check(root, capsys)
    assert (code, out, notes(err)) == (0, "", [])
    assert "note" not in err
    assert sync(root, check=True) == (0, "", "")


def test_text_another_release_wrote_for_the_same_config_is_a_note_everywhere(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path)
    with patched():
        sync(root)
    commit(root)
    code, out, err = doc_check(root, capsys)
    assert (code, out) == (0, "")
    assert notes(err) == [f"AGENTS.md:3: {NOTE}"]
    assert err.splitlines()[-1].endswith("; 1 note")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    assert cli.main(["doc-impact", "--repo-root", str(root), "--staged", "--fail-on-broken"]) == 0
    assert sync(root, check=True) == (0, "", f"AGENTS.md:3: {NOTE}\n")


def test_cards_another_release_wrote_are_notes_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path)
    with patched(cards=True):
        sync(root)
    code, out, err = doc_check(root, capsys)
    assert (code, out) == (0, "")
    assert notes(err) == [*sorted(f"{rel}:1: {NOTE}" for rel in agent_card.CARD_FILES), f"AGENTS.md:3: {NOTE}"]
    code, out, err = sync(root, check=True)
    assert (code, out) == (0, "")
    assert sorted(err.splitlines()) == sorted(
        [f"AGENTS.md:3: {NOTE}", *(f"{rel}:1: {NOTE}" for rel in agent_card.CARD_FILES)]
    )


def test_text_a_newer_release_wrote_is_a_note_under_the_current_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path)
    sync(root)
    with patched():
        code, out, err = doc_check(root, capsys)
        assert (code, out, notes(err)) == (0, "", [f"AGENTS.md:3: {NOTE}"])
        assert sync(root, check=True) == (0, "", f"AGENTS.md:3: {NOTE}\n")


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(f"{CONFIG_TEXT}{FRONTEND}", id="frontend-added"),
        pytest.param(f"{CONFIG_TEXT}{FRONTEND}{CLIENT}", id="client-added"),
        pytest.param(f'{CONFIG_TEXT}[agents]\nlauncher = "uv run stack-intel"\n', id="launcher"),
        pytest.param(f'{CONFIG_TEXT}[agents]\ntools = "cli"\n', id="tools"),
    ],
)
def test_another_release_s_text_is_stale_once_the_config_changed(
    tmp_path: Path, patched: Callable[..., AbstractContextManager[None]], config: str
) -> None:
    root = make_repo(tmp_path)
    with patched():
        sync(root)
    set_config(root, config)
    code, out, _ = sync(root, check=True)
    assert code == 1
    assert "AGENTS.md:3: stale generated agents region. Fix: " in out


@pytest.mark.parametrize(
    "config", [f'{CONFIG_TEXT}[agents]\nlauncher = "uv run stack-intel"\n', f'{CONFIG_TEXT}[agents]\ntools = "cli"\n']
)
def test_the_docs_check_fails_another_release_s_text_once_the_agents_table_changed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched: Callable[..., AbstractContextManager[None]],
    config: str,
) -> None:
    root = make_repo(tmp_path)
    with patched():
        sync(root)
    set_config(root, config)
    code, out, _ = doc_check(root, capsys)
    assert code == 1
    assert f"AGENTS.md:3: {STALE}" in out


def test_a_hand_edit_of_another_release_s_text_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path)
    with patched():
        sync(root)
    agents = root / "AGENTS.md"
    agents.write_text(agents.read_text().replace("given a path", "with a path, always"))
    code, out, _ = doc_check(root, capsys)
    assert code == 1
    assert f"AGENTS.md:3: {STALE}" in out
    assert sync(root, check=True)[0] == 1


def test_a_hand_edit_under_the_same_wording_is_stale(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_repo(tmp_path)
    sync(root)
    agents = root / "AGENTS.md"
    agents.write_text(agents.read_text().replace("`rg` with a path", "grep"))
    code, out, _ = doc_check(root, capsys)
    assert code == 1
    assert f"AGENTS.md:3: {STALE}" in out


@pytest.mark.parametrize("record", ["none", "other-inputs", "v2"])
def test_without_a_matching_entry_another_release_s_text_is_stale(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched: Callable[..., AbstractContextManager[None]],
    record: str,
) -> None:
    root = make_repo(tmp_path)
    with patched():
        sync(root)
    region = (root / "AGENTS.md").read_text().split("\n", 2)[2]
    body = region.split("\n", 1)[1].rsplit("<!--", 1)[0]
    if record == "none":
        (root / RECORD).unlink()
    elif record == "other-inputs":
        other = agent_card.inputs(parse_config(f'{CONFIG_TEXT}[agents]\ntools = "cli"\n', CONFIG_REL))
        (root / RECORD).write_text(generated_record.render({AGENTS_KEY: generated_record.region_entry(other, body)}))
    else:
        entry = generated_record.region_entry(agent_card.inputs(parse_config(CONFIG_TEXT, CONFIG_REL)), body)
        assert entries(root)[AGENTS_KEY] == entry
        (root / RECORD).write_text(generated_record.render({AGENTS_KEY: "v2:" + entry.removeprefix("v1:")}))
    code, out, _ = doc_check(root, capsys)
    assert code == 1
    assert f"AGENTS.md:3: {STALE}" in out
    assert sync(root, check=True)[0] == 1


def test_of_two_copies_of_the_region_only_the_edited_one_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path, {"CLAUDE.md": f"# Claude\n\n{EMPTY_REGION}"})
    with patched():
        sync(root)
    claude = root / "CLAUDE.md"
    claude.write_text(claude.read_text().replace("given a path", "with a path, always"))
    code, out, err = doc_check(root, capsys)
    assert code == 1
    assert f"CLAUDE.md:3: {STALE}" in out
    assert "AGENTS.md" not in out
    assert notes(err) == [f"AGENTS.md:3: {NOTE}"]


def test_current_text_without_a_record_is_a_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_repo(tmp_path)
    sync(root)
    (root / RECORD).unlink()
    code, out, err = doc_check(root, capsys)
    assert (code, out) == (0, "")
    texts = [f"{rel}:1" for rel in agent_card.CARD_FILES] + ["AGENTS.md:3"]
    assert notes(err) == [generated_record.unrecorded_note(sorted(texts), FIX)]
    code, out, err = sync(root, check=True)
    assert (code, out) == (0, "")
    names = sorted([*agent_card.CARD_FILES, AGENTS_KEY])
    assert err == generated_record.unrecorded_note([generated_record.text_name(key) for key in names], FIX) + "\n"


def test_doc_sync_writes_the_texts_and_the_record_and_a_second_run_writes_nothing(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, out, err = sync(root)
    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == f"{RECORD}: updated record"
    config = parse_config(CONFIG_TEXT, CONFIG_REL)
    inputs = agent_card.inputs(config)
    expected = {
        AGENTS_KEY: generated_record.region_entry(inputs, agent_card.routing_body(config)),
        **{rel: generated_record.digest(inputs, text) for rel, text in agent_card.generated(config).files},
    }
    assert entries(root) == expected
    assert (root / RECORD).read_text().startswith("# Written by stack-intel doc-sync")
    assert sync(root) == (0, "", "")


def test_doc_sync_writes_the_record_alone_when_only_it_differs(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    recorded = (root / RECORD).read_text()
    (root / RECORD).unlink()
    assert sync(root) == (0, f"{RECORD}: updated record\n", "")
    assert (root / RECORD).read_text() == recorded


def test_a_run_with_docs_updates_only_their_entries(
    tmp_path: Path, patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path)
    with patched(cards=True):
        sync(root)
    before = entries(root)
    assert sync(root, "AGENTS.md")[0] == 0
    after = entries(root)
    assert after[AGENTS_KEY] != before[AGENTS_KEY]
    assert {key: value for key, value in after.items() if key != AGENTS_KEY} == {
        key: value for key, value in before.items() if key != AGENTS_KEY
    }
    assert sync(root, agent_card.CARD_SESSION)[0] == 0
    assert entries(root)[agent_card.CARD_SUBAGENT] == before[agent_card.CARD_SUBAGENT]
    assert entries(root)[agent_card.CARD_SESSION] != before[agent_card.CARD_SESSION]


def test_doc_sync_rewrites_another_release_s_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path)
    with patched(cards=True):
        sync(root)
    code, out, _ = sync(root)
    assert code == 0
    assert "AGENTS.md: updated agents region" in out
    assert f"{RECORD}: updated record" in out
    assert doc_check(root, capsys)[:2] == (0, "")
    assert sync(root, check=True) == (0, "", "")


def test_syncing_one_copy_of_the_region_leaves_the_other_s_proof_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched: Callable[..., AbstractContextManager[None]]
) -> None:
    root = make_repo(tmp_path, {"CLAUDE.md": f"# Claude\n\n{EMPTY_REGION}"})
    with patched():
        sync(root)
    commit(root)
    assert sync(root, "CLAUDE.md")[0] == 0
    code, out, err = doc_check(root, capsys)
    assert (code, out) == (0, "")
    assert notes(err) == [f"AGENTS.md:3: {NOTE}"]
    assert sync(root, check=True) == (0, "", f"AGENTS.md:3: {NOTE}\n")


@pytest.mark.parametrize("rules", [".gitignore", ".git/info/exclude"])
def test_a_record_git_ignores_is_read_by_neither_command_and_doc_sync_says_so(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched: Callable[..., AbstractContextManager[None]],
    rules: str,
) -> None:
    root = make_repo(tmp_path, {})
    (root / rules).write_text(f"{RECORD}\n", encoding="utf-8")
    with patched():
        code, _, err = sync(root)
    assert code == 0
    assert generated_record.ignored_note(FIX) in err
    assert (root / RECORD).is_file()
    code, out, _ = doc_check(root, capsys)
    assert code == 1
    assert f"AGENTS.md:3: {STALE}" in out
    code, out, err = sync(root, check=True)
    assert code == 1
    assert "AGENTS.md:3: stale generated agents region. Fix: " in out
    assert generated_record.ignored_note(FIX) in err


def test_a_current_repository_whose_record_git_ignores_gets_the_ignore_note_not_the_record_note(
    tmp_path: Path,
) -> None:
    root = make_repo(tmp_path, {".gitignore": f"{RECORD}\n"})
    sync(root)
    assert sync(root, check=True) == (0, "", generated_record.ignored_note(FIX) + "\n")


def test_a_release_that_changes_a_default_reads_text_of_the_old_default_as_another_release_s(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path)
    sync(root)
    monkeypatch.setattr(agent_card, "DEFAULT_LAUNCHER", "uvx stack-intel")
    code, out, err = doc_check(root, capsys)
    assert (code, out) == (0, "")
    assert f"AGENTS.md:3: {NOTE.replace('run stack-intel', 'run uvx stack-intel')}" in notes(err)


RC6 = "uvx -p 3.14 'stack-intel[locked]@0.3.0rc6'"


@pytest.fixture
def running_rc7(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0rc7")


def test_doc_check_gives_inits_launcher_at_another_release_the_fix_that_moves_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], running_rc7: None
) -> None:
    root = make_repo(tmp_path, {CONFIG_REL: f'{CONFIG_TEXT}[agents]\nlauncher = "{RC6}"\n'})
    sync(root)
    (root / "AGENTS.md").write_text((root / "AGENTS.md").read_text().replace("`rg` with a path", "`rg`, given a path"))
    code, out, _ = doc_check(root, capsys)
    assert code == 1
    assert (
        f"AGENTS.md:3: {STALE} (differs from what stack-intel generates for this repository). "
        "Fix: run uvx stack-intel@latest init (it moves [agents] launcher off stack-intel 0.3.0rc6)"
    ) in out.splitlines()


INIT_FIX = "run uvx stack-intel@latest init (it moves [agents] launcher off stack-intel 0.3.0rc6)"
OLDER_FIX = "move [agents] launcher from stack-intel 0.2.0 to 0.3.0rc7, then run it with doc-sync"


@pytest.mark.parametrize(
    ("given", "fix", "record_fix"),
    [
        ("stack-intel", "run stack-intel doc-sync", "run stack-intel doc-sync"),
        (RC6, INIT_FIX, INIT_FIX),
        ("uvx stack-intel==0.2.0", OLDER_FIX, OLDER_FIX),
        (
            "uvx stack-intel==0.4.0",
            (
                "run uvx stack-intel==0.4.0 doc-check: this release (0.3.0rc7) is older than the stack-intel 0.4.0 "
                "[agents] launcher runs"
            ),
            "run uvx stack-intel==0.4.0 doc-sync",
        ),
    ],
    ids=["plain", "init", "older", "newer"],
)
def test_the_notes_hold_every_form_of_the_fix(running_rc7: None, given: str, fix: str, record_fix: str) -> None:
    generated = agent_card.generated(parse_config(f'{CONFIG_TEXT}[agents]\nlauncher = "{given}"\n', CONFIG_REL))
    assert (generated.fix, generated.record_fix) == (fix, record_fix)
    assert generated_record.unrecorded_note(["AGENTS.md:3"], record_fix) == (
        f"{RECORD}: no entry for the current generated text of AGENTS.md:3, so a later release's wording would "
        f"read as a change. Fix: {record_fix}"
    )
    assert generated_record.ignored_note(record_fix).endswith(
        f"Fix: remove it from the ignore rules; {record_fix}; commit it"
    )
    assert generated_record.other_release_note("AGENTS.md", 3, fix).endswith(f". Fix: {fix}")


def test_a_record_git_ignores_names_the_newer_launchers_doc_sync(tmp_path: Path, running_rc7: None) -> None:
    root = make_repo(
        tmp_path,
        {".gitignore": f"{RECORD}\n", CONFIG_REL: f'{CONFIG_TEXT}[agents]\nlauncher = "uvx stack-intel==0.4.0"\n'},
    )
    code, _, err = sync(root)
    assert code == 0
    assert generated_record.ignored_note("run uvx stack-intel==0.4.0 doc-sync") in err


def test_the_first_protocol_class_is_a_note_and_never_fails_the_docs_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_repo(tmp_path, {"pkg/a.py": "def run():\n    return 1\n"})
    commit(root)
    sync(root)
    assert "protocol_implementers" not in (root / "AGENTS.md").read_text()
    commit(root)
    (root / "pkg/b.py").write_text("from typing import Protocol\n\n\nclass Store(Protocol):\n    pass\n")
    commit(root)
    code, out, err = doc_check(root, capsys)
    assert (code, out) == (0, "")
    assert f"AGENTS.md:3: {NOTE}" in notes(err)
    sync(root)
    assert "protocol_implementers" in (root / "AGENTS.md").read_text()
