"""Tests for the ``init`` core: ``[docs]`` detection, the config it writes, when it writes nothing, and how it
runs a piece (a stand-in; the real pieces have their own tests).
"""

from __future__ import annotations

import builtins
import io
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import fake_uvx
import pytest
from fixture_repo import (
    BACKEND_ONLY_CONFIG,
    DOCS_ONLY_CONFIG,
    FRONTEND_ONLY_CONFIG,
    FULL_CONFIG,
    MINIMAL_CONFIG,
    hermetic_git,
    write,
)
from init_repos import (
    committed_repo,
    flat,
    no_markdown,
    readme_only,
    scratch_repo,
    snapshot,
    vitepress_outside_docs,
    with_docs,
)
from test_config import CAPTURE_CONFIG

from stack_intel import (
    agent_card,
    cli,
    config_text,
    doc_sync,
    generated_record,
    launcher,
    repo_init,
    repo_shape,
    repo_wiring,
    template_snapshots,
    ts_bridge,
    wiring_git,
    wiring_json,
)
from stack_intel.config import CONFIG_REL, DocsConfig, parse_config
from stack_intel.init_text import Item
from stack_intel.launcher import Launcher

CONFIG_SHAPES = {
    "full": FULL_CONFIG,
    "minimal": MINIMAL_CONFIG,
    "backend-only": BACKEND_ONLY_CONFIG,
    "frontend-only": FRONTEND_ONLY_CONFIG,
    "docs-only": DOCS_ONLY_CONFIG,
    "agents-only": "[agents]\n",
    "capture": CAPTURE_CONFIG,
    "capture-file-and-env": MINIMAL_CONFIG
    + '\n[backend.capture]\npython = "py"\nfile = "x/cap.json"\nenv = { B_KEY = "2", A_KEY = "" }\n',
    "client-defaults": MINIMAL_CONFIG
    + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\n'
    + '\n[[frontend.clients]]\nkind = "instance"\nmodule = "frontend/api.ts"\nexport = "api"\n',
    "npm-package-clients": MINIMAL_CONFIG
    + '\n[[frontend.clients]]\nkind = "instance"\npackage = "axios"\n'
    + '\n[[frontend.clients]]\nkind = "instance"\npackage = "ky"\nexport = "ky"\nbase_path = "/api"\n',
    "explicit-client-values": MINIMAL_CONFIG
    + '\n[[frontend.clients]]\nkind = "call"\nmodule = "m.ts"\nexport = "f"\nurl_arg = 2\ninit_arg = 0\n'
    + 'default_method = "POST"\n'
    + '\n[[frontend.clients]]\nkind = "options"\nmodule = "m.ts"\nexport = "g"\noptions_arg = 1\n'
    + 'url_property = "path"\n',
    "next-app-pages": MINIMAL_CONFIG + '\n[frontend.pages]\nkind = "next-app"\npublic_dir = "frontend/public"\n',
    "public-dir-only": MINIMAL_CONFIG + '\n[frontend.pages]\npublic_dir = "frontend/public"\n',
    "commands-rules": MINIMAL_CONFIG
    + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = ["commands"]\nreason = "r"\n'
    + '[[docs.ignore]]\nfile = "a.md"\nkind = "command"\ntext = "make deploy"\nreason = "r"\n',
    "docs-tuning-only": '[docs]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = ["links"]\nreason = "r"\n',
    "agents-every-key": '[agents]\nskill_dirs = ["skills/", "./more/skills"]\nstrict = true\n'
    'launcher = "uvx -p 3.14 \'stack-intel[locked]@0.3.0\'"\ntools = "cli"\n'
    '[agents.instruction_map]\nfile = "AGENTS.md"\nheading = "Map"\n',
    "strings-to-escape": '[docs]\nscope = ["a.md"]\n[[docs.ignore]]\nfile = "a.md"\nkind = "route"\n'
    'text = "say \\"hi\\" \\\\ there\\ttab\\u007f\\u0001 é ✓"\nreason = "line one\\nline two"\n',
}


@pytest.mark.parametrize("text", CONFIG_SHAPES.values(), ids=CONFIG_SHAPES.keys())
def test_rendering_a_config_gives_the_same_config_back(text: str) -> None:
    config = parse_config(text, "cfg.toml", Path("/repo/cfg.toml"))
    rendered = config_text.render(config)
    assert parse_config(rendered, "cfg.toml", Path("/repo/cfg.toml")) == config
    assert config_text.render(parse_config(rendered, "cfg.toml", Path("/repo/cfg.toml"))) == rendered


def test_a_config_is_rendered_with_only_what_was_decided() -> None:
    text = MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = 0\n'
    assert config_text.render(parse_config(text)) == (
        '[backend]\nroot = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n\n'
        '[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n\n'
        '[[frontend.clients]]\nkind = "global"\nname = "fetch"\n'
    )


REAL_PIECES = repo_wiring.PIECES


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(launcher, "running_version", lambda: "1.0.0")
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
    # The core's behaviour, with the one piece that is not launched; the others have tests of their own.
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(),))
    return tmp_path


def init(repo: Path, *args: str) -> int:
    return repo_init.main(["--repo-root", str(repo), *args])


def config_of(repo: Path) -> str:
    return (repo / CONFIG_REL).read_text(encoding="utf-8")


# What the agents piece adds to every config init creates.
AGENTS_TABLE = '\n[agents]\nlauncher = "uvx -p 3.14 \'stack-intel[locked]@latest\'"\ntools = "cli"\n'


@pytest.mark.parametrize(
    ("build", "config"),
    [
        (readme_only, '[docs]\nscope = ["README.md"]\n'),
        (with_docs, '[docs]\nscope = ["README.md", "docs/**/*.md"]\n'),
        (vitepress_outside_docs, '[docs]\nscope = ["Readme.md", "website/**/*.md"]\n'),
    ],
    ids=["readme", "docs", "vitepress"],
)
def test_the_docs_scope_is_the_markdown_git_sees(isolated: Path, build: Callable[[Path], Path], config: str) -> None:
    repo = build(isolated / "repo")
    assert init(repo, "--yes") == 0
    assert config_of(repo) == config + AGENTS_TABLE
    assert (repo / launcher.RECORD_REL).read_text() == launcher.record_text("1.0.0")


def test_markdown_outside_the_scope_and_a_computed_site_are_noted(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert init(vitepress_outside_docs(isolated / "repo"), "--yes") == 0
    out = capsys.readouterr().out
    assert "\nDetected\n  docs      Readme.md, website/**/*.md\n" in out
    assert "other/.vitepress/config.ts: the VitePress site's source directory is not a literal path." in flat(out)
    assert "Markdown outside the docs scope: other/\n    Add any that is documentation to [docs] scope.\n" in out
    assert "Wrote 6 files\n  .stack-intel/  config.toml, init.toml," in out


def test_root_markdown_outside_the_scope_is_named_beside_the_directories(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = scratch_repo(
        isolated / "repo", {"README.md": "# Shop\n", "CONTRIBUTING.md": "# Contributing\n", "notes/a.md": "# A\n"}
    )
    assert init(repo, "--yes") == 0
    out = capsys.readouterr().out
    assert "Markdown outside the docs scope: CONTRIBUTING.md, notes/\n" in out


def test_the_readmes_of_agent_folders_are_in_the_docs_scope(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    theirs = {
        ".claude/plugins/acme/README.md": "[guide](docs/guide.md)\n",
        ".agents/templates/service/README.md": "[api](docs/api.md)\n",
        ".claude/skills/pack/README.md": "[install](docs/install.md)\n",
    }
    ours = {".claude/docs/README.md": "# Notes\n", ".claude/pr-watch/README.md": "# Watch\n\n[gone](nowhere.md)\n"}
    files = {"README.md": "# Shop\n"} | ours | theirs
    repo = scratch_repo(isolated / "repo", files)
    assert init(repo, "--yes") == 0
    assert 'scope = ["README.md", ".claude/docs/README.md", ".claude/pr-watch/README.md"]' in config_of(repo)
    capsys.readouterr()
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    assert ".claude/pr-watch/README.md:3:" in capsys.readouterr().out


def test_markdown_that_agents_load_is_not_noted_as_outside_the_scope(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        "README.md": "# Shop\n",
        "skills/x/SKILL.md": "---\nname: x\ndescription: Does x.\n---\n# X\n",
        "pkg/AGENTS.md": "# Package\n",
        CONFIG_REL: '[agents]\nskill_dirs = ["skills"]\n',
    }
    assert init(scratch_repo(isolated / "repo", files), "--yes") == 0
    assert "Markdown outside the docs scope" not in capsys.readouterr().out


def test_a_repository_without_markdown_gets_only_the_agents_piece(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = no_markdown(isolated / "repo")
    assert init(repo, "--yes") == 0
    assert config_of(repo) == AGENTS_TABLE.lstrip("\n")
    assert (repo / "AGENTS.md").is_file()
    assert not (repo / "CLAUDE.md").exists()
    out = capsys.readouterr().out
    assert "\nDetected\n  docs      no README.md, docs/ or docs site, so only the agent files are checked\n" in out


def test_without_markdown_or_pieces_nothing_is_written(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = no_markdown(isolated / "repo")
    before = snapshot(repo)
    assert init(repo, "--yes", "--skip", "agents") == 0
    assert snapshot(repo) == before
    assert "Nothing to write." in capsys.readouterr().out


def test_a_second_run_writes_nothing(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = with_docs(isolated / "repo")
    assert init(repo, "--yes") == 0
    after_first = snapshot(repo)
    capsys.readouterr()
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == after_first
    out = capsys.readouterr().out
    assert "\nUsing .stack-intel/config.toml\n  docs      README.md, docs/**/*.md\n" in out
    assert "Already set up: routing block. Nothing to write." in out
    assert "Docs check: no problems (3 docs, 1 agent file)" in out


def test_an_existing_config_is_kept_and_what_it_lacks_is_noted(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n", CONFIG_REL: "[agents]\nstrict = true\n"})
    before = snapshot(repo)
    assert init(repo, "--yes", "--skip", "agents") == 0
    assert snapshot(repo) == {**before, launcher.RECORD_REL: launcher.record_text("1.0.0").encode()}
    out = capsys.readouterr().out
    assert (
        "\nUsing .stack-intel/config.toml\n  docs      not set\n            init found README.md. To use it, add:\n"
        '              [docs]\n              scope = ["README.md"]\n'
    ) in out
    assert "Next\n  1. To use what init found, add it to .stack-intel/config.toml, then run:\n" in out


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("[docs]\nscope = 3\n", "'scope' in [docs] must be a list of non-empty strings"),
        ('[agents]\nskill_dirs = ["nowhere"]\n', 'agents.skill_dirs = "nowhere" does not exist in this checkout'),
    ],
    ids=["invalid", "missing-path"],
)
def test_an_invalid_existing_config_stops_init(
    isolated: Path, capsys: pytest.CaptureFixture[str], config: str, message: str
) -> None:
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n", CONFIG_REL: config})
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    err = capsys.readouterr().err
    assert err.startswith(f"stack-intel init: {CONFIG_REL}: ")
    assert message in err


def test_a_config_under_the_old_name_stops_init_with_the_rename(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n", ".code-intel/config.toml": DOCS_ONLY_CONFIG})
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    assert "code-intel was renamed stack-intel in 0.3.0" in capsys.readouterr().err


def test_a_dry_run_writes_nothing_and_shows_the_first_findings(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = with_docs(isolated / "repo")
    write(repo / "docs" / "broken.md", "# Broken\n\nSee [gone](gone.md).\n")
    before = snapshot(repo)
    assert init(repo, "--dry-run") == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert out.splitlines()[0].endswith(" · dry run (writes nothing in the repository)")
    assert "Would write 6 files\n  .stack-intel/  config.toml, init.toml," in out
    assert "Docs check, against the config init would write: 1 problem (3 docs, 0 agent files)" in out
    assert "  docs/broken.md:3: broken link: gone.md" in out


def test_a_dry_run_names_the_agent_files_it_has_not_written_and_the_written_run_counts_them(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = readme_only(isolated / "repo")
    assert init(repo, "--dry-run") == 0
    out = flat(capsys.readouterr().out)
    assert "Docs check, against the config init would write: no problems (1 doc, 0 agent files)" in out
    assert "Not read yet, as init has not written them: AGENTS.md (new)" in out
    assert init(repo, "--yes") == 0
    written = flat(capsys.readouterr().out)
    assert "Not read yet" not in written
    assert re.search(r"Docs check: no problems \(\d+ docs?, [1-9]\d* agent files?", written), written


def test_without_a_terminal_or_yes_the_plan_is_printed_and_nothing_written(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = readme_only(isolated / "repo")
    before = snapshot(repo)
    assert init(repo) == 2
    assert snapshot(repo) == before
    captured = capsys.readouterr()
    assert "Would write 6 files\n  .stack-intel/  config.toml, init.toml," in captured.out
    assert captured.err == repo_init.NOT_A_TERMINAL + "\n"


def test_outside_a_git_work_tree_init_stops(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plain = isolated / "plain"
    write(plain / "README.md", "# x\n")
    assert init(plain, "--yes") == 2
    assert capsys.readouterr().err.startswith("stack-intel init: `git ")
    assert not (plain / CONFIG_REL).exists()


def test_an_unknown_piece_is_refused(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = readme_only(isolated / "repo")
    assert init(repo, "--yes", "--skip", "ci") == 2
    assert capsys.readouterr().err == (
        "stack-intel init: unknown piece 'ci' (pieces: agents)\nstack-intel init: nothing was written\n"
    )


def test_a_dry_run_with_every_real_piece_plans_them_and_writes_nothing(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The one run here with the real pieces, not the fixture's agents piece alone."""
    monkeypatch.setattr(repo_wiring, "PIECES", REAL_PIECES)
    repo = readme_only(isolated / "repo")
    before = snapshot(repo)
    assert init(repo, "--dry-run", "--yes") == 0
    out = capsys.readouterr().out
    assert snapshot(repo) == before
    assert "  .mcp.json              new, with the stack-intel MCP server\n" in out
    assert "  .claude/settings.json  new, with 4 agent hooks\n" in out
    assert "generated.toml, mcp.sh, lefthook.yml\n" in out
    assert "  lefthook.yml           new\n" in out
    assert "  CI workflow  not a GitHub repository" in out
    assert "Copilot" not in out
    assert init(repo, "--yes", "--skip", "bogus") == 2
    assert "(pieces: agents, mcp, hooks, git-hooks, ci)" in capsys.readouterr().err


@pytest.fixture
def slow_uvx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``isolated``, with the real proof through a fake uvx that takes a while, as a cold download does."""
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(launcher, "running_version", lambda: "1.0.0")
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(),))
    bin_dir = fake_uvx.install(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("UVX_LOG", str(tmp_path / "uvx.log"))
    monkeypatch.setenv("STACK_INTEL_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("SLEEP", "0.1")
    return tmp_path


def _timed_phases(err: str) -> list[str]:
    lines = err.splitlines()
    rows = [line.split() for line in lines[lines.index("timings:") + 1 :]]
    return [" ".join(row[: row.index("s") - 1]) for row in rows]


INIT_PHASES = ["list files", "detect", "plan", "launcher proof", "write", "first check"]


def test_progress_and_timings_go_to_standard_error_and_leave_standard_output_as_it_was(
    slow_uvx: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, timed = with_docs(slow_uvx / "plain"), with_docs(slow_uvx / "timed")
    assert init(plain, "--yes") == 0
    first = capsys.readouterr()
    assert init(timed, "--yes", "--timings") == 0
    second = capsys.readouterr()
    assert second.out.replace(str(timed), str(plain)) == first.out
    assert "stack-intel init: checking that the latest release starts" not in first.out
    assert "timings:" not in first.out + first.err
    progress = [line for line in first.err.splitlines() if line.startswith("stack-intel init: ")]
    assert progress == ["stack-intel init: checking that the latest release starts (a first run downloads it)…"]
    phases = _timed_phases(second.err)
    assert phases[: len(INIT_PHASES)] == INIT_PHASES, "each phase once, in order"
    assert "agent report" in phases[len(INIT_PHASES) : -1], "the first check's own phases, after it"
    assert phases[-1] == "total"


def test_a_dry_run_times_the_phases_it_runs(slow_uvx: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = with_docs(slow_uvx / "repo")
    before = snapshot(repo)
    assert init(repo, "--dry-run", "--timings") == 0
    assert snapshot(repo) == before
    phases = _timed_phases(capsys.readouterr().err)
    assert phases[:5] == ["list files", "detect", "plan", "launcher proof", "first check"]
    assert "write" not in phases


def _scopes(reason: str) -> repo_shape.Detector:
    def detect(survey: repo_shape.Survey) -> Iterable[repo_shape.Row[DocsConfig]]:
        candidates = tuple(DocsConfig((scope,), (), None, (), ()) for scope in ("README.md", "notes/**/*.md"))
        yield repo_shape.Row("docs", repo_shape.LeftOut(reason, candidates), lambda c, v: replace(c, docs=v))

    return detect


_two_scopes = _scopes("two readings")


@pytest.fixture
def ambiguous(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(repo_shape, "DETECTORS", (repo_shape.detect_docs, _two_scopes))
    return scratch_repo(isolated / "repo", {"README.md": "# Shop\n", "notes/a.md": "# A\n", "docs/g.md": "# G\n"})


def test_with_yes_an_ambiguity_is_left_out_and_written_as_a_comment(ambiguous: Path) -> None:
    assert init(ambiguous, "--yes") == 0
    text = config_of(ambiguous)
    assert text == (
        '[docs]\nscope = ["README.md", "docs/**/*.md"]\n'
        f"{AGENTS_TABLE}\n"
        "# Left out, not proven. Uncomment a table when it is right.\n"
        "# docs: two readings\n"
        '# [docs]\n# scope = ["README.md"]\n'
        '# [docs]\n# scope = ["notes/**/*.md"]\n'
    )


def test_on_a_terminal_each_ambiguity_is_a_numbered_question(
    ambiguous: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("9\n2\n\n"))
    assert init(ambiguous) == 0
    assert config_of(ambiguous) == '[docs]\nscope = ["notes/**/*.md"]\n' + AGENTS_TABLE
    out = capsys.readouterr().out
    assert "\n  docs      left out: two readings\n              1. README.md\n              2. notes/**/*.md\n" in out
    assert "\nWhich [docs] should the config use? Choose 1-2, or 0 to leave it out: " in out
    assert "Answer a number from 0 to 2." in out
    assert "\nWith your choice\n  docs      notes/**/*.md\n" in out


def test_on_a_terminal_declining_writes_nothing(ambiguous: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("0\nn\n"))
    before = snapshot(ambiguous)
    assert init(ambiguous) == 0
    assert snapshot(ambiguous) == before


def test_with_yes_each_candidate_is_printed_to_paste(ambiguous: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert init(ambiguous, "--yes") == 0
    out = capsys.readouterr().out
    assert (
        "Choose the docs: uncomment one of its 2 candidates in .stack-intel/config.toml, then run:\n"
        "       uvx stack-intel@latest init\n"
    ) in out
    assert "\n  docs      left out: two readings\n              1. README.md\n              2. notes/**/*.md\n" in out


def test_candidates_are_printed_when_nothing_is_proven(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_shape, "DETECTORS", (_two_scopes,))
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n"})
    before = snapshot(repo)
    assert init(repo, "--yes", "--skip", "agents") == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert "\n  docs      left out: two readings\n              1. README.md\n              2. notes/**/*.md\n" in out
    assert "Nothing to write." in out


def test_a_reason_over_several_lines_stays_a_comment(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_shape, "DETECTORS", (repo_shape.detect_docs, _scopes('two\n[backend]\nroot = "."')))
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n"})
    assert init(repo, "--yes") == 0
    text = config_of(repo)
    head, _, comments = text.partition("\n\n# Left out")
    assert head == '[docs]\nscope = ["README.md"]\n' + AGENTS_TABLE.rstrip("\n")
    assert all(line.startswith("#") for line in comments.splitlines()[1:])
    assert '# [backend]\n# root = "."\n' in comments
    assert parse_config(text).tables == ("docs", "agents")


def test_a_config_that_would_not_read_back_is_not_written(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_shape, "DETECTORS", (repo_shape.detect_docs, _scopes("a control \x01 character")))
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n"})
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    assert "does not read back as the one it detected" in capsys.readouterr().err


@pytest.mark.parametrize(("error", "code"), [(EOFError, 2), (KeyboardInterrupt, 130)], ids=["eof", "ctrl-c"])
def test_no_answer_at_proceed_writes_nothing(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: type[BaseException],
    code: int,
) -> None:
    repo = readme_only(isolated / "repo")
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)

    def no_answer(prompt: str = "") -> str:
        raise error

    monkeypatch.setattr(builtins, "input", no_answer)
    before = snapshot(repo)
    assert init(repo) == code
    assert snapshot(repo) == before
    err = capsys.readouterr().err
    assert "nothing was written" in err
    assert "Traceback" not in err


def test_a_target_changed_after_the_plan_is_left_as_it_is(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = readme_only(isolated / "repo")
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)

    def someone_writes() -> bool:
        write(repo / CONFIG_REL, "[agents]\n")
        return True

    monkeypatch.setattr(repo_init, "_confirm", someone_writes)
    assert init(repo) == 2
    assert config_of(repo) == "[agents]\n"


def test_a_dry_run_over_an_existing_config_checks_it(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    readme = "# Shop\n\nSee [gone](gone.md).\n"
    repo = scratch_repo(isolated / "repo", {"README.md": readme, CONFIG_REL: '[docs]\nscope = ["README.md"]\n'})
    before = snapshot(repo)
    assert init(repo, "--dry-run") == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert "\nUsing .stack-intel/config.toml\n  docs      README.md\n" in out
    assert "  README.md:3: broken link: gone.md" in out


@dataclass
class FakePiece:
    name: str = "fake"
    launched: bool = False
    refuse: str | None = None
    finished: list[str] = field(default_factory=list)

    def applies(self, setup: repo_wiring.Setup) -> Item | None:
        if self.refuse is not None:
            raise repo_wiring.Stop(self.refuse)
        return None

    def present(self, setup: repo_wiring.Setup) -> bool:
        return True

    def plan(self, setup: repo_wiring.Setup) -> Sequence[repo_wiring.Change]:
        setup.notes.append(Item("a note", block=("with a line of its own",)))
        setup.next_steps.append(Item("Approve the server"))
        text = setup.text(CONFIG_REL) or ""
        if "[docs]" in text:
            return ()
        return (repo_wiring.Change(CONFIG_REL, text + '\n[docs]\nscope = ["README.md"]\n', "docs"),)

    def finish(self, setup: repo_wiring.Setup) -> Sequence[str]:
        self.finished.append(str(setup.root))
        return ["fake finished"]


@pytest.fixture
def piece(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> FakePiece:
    fake = FakePiece()
    monkeypatch.setattr(repo_wiring, "PIECES", (fake,))
    return fake


def piece_repo(root: Path) -> Path:
    return scratch_repo(root, {"README.md": "# Shop\n\nSee [gone](gone.md).\n", CONFIG_REL: "[agents]\n"})


def test_a_dry_run_checks_the_config_as_the_pieces_leave_it(
    isolated: Path, piece: FakePiece, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = piece_repo(isolated / "repo")
    before = snapshot(repo)
    assert init(repo, "--dry-run") == 0
    assert snapshot(repo) == before
    assert piece.finished == []
    out = capsys.readouterr().out
    assert "Would write 2 files\n  .stack-intel/  init.toml, config.toml (docs)\n" in out
    assert "Docs check, against the config init would write: 1 problem (1 doc, 0 agent files)\n" in out
    assert "  README.md:3: broken link: gone.md" in out
    assert "Worth a look\n  a note\n    with a line of its own\n" in out
    assert "Next\n  1. To use what init found, add it to .stack-intel/config.toml, then run:\n" in out
    assert "  2. Fix each problem in its doc.\n" in out
    assert "  4. Approve the server\n" in out


def test_pieces_finish_after_writing_and_when_nothing_is_written(
    isolated: Path, piece: FakePiece, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = piece_repo(isolated / "repo")
    assert init(repo, "--yes") == 0
    assert config_of(repo) == '[agents]\n\n[docs]\nscope = ["README.md"]\n'
    out = capsys.readouterr().out
    assert "Wrote 2 files\n  .stack-intel/  init.toml, config.toml (docs)\nfake finished\n" in out
    assert "  4. Review and commit what init wrote:\n       git status\n  5. Approve the server\n" in out
    assert init(repo, "--yes") == 0
    assert "\nNothing to write.\nfake finished\n" in capsys.readouterr().out
    assert len(piece.finished) == 2


def test_a_piece_can_stop_the_run(isolated: Path, piece: FakePiece, capsys: pytest.CaptureFixture[str]) -> None:
    piece.refuse = "this repository was set up with stack-intel 9.0; run uvx stack-intel@9.0 init"
    repo = piece_repo(isolated / "repo")
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    assert capsys.readouterr().err == f"stack-intel init: {piece.refuse}\nstack-intel init: nothing was written\n"


def test_setup_text_keeps_a_byte_order_mark(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {})
    (repo / "AGENTS.md").write_bytes(b"\xef\xbb\xbf# Agents\n")
    setup = repo_wiring.Setup(repo, repo_init.list_repo_files(repo), None, True, True)
    text = setup.text("AGENTS.md")
    assert text == "\ufeff# Agents\n"
    plan = doc_sync.plan_card(repo, "AGENTS.md", text + "more\n")
    assert plan is not None
    assert plan.after == b"\xef\xbb\xbf# Agents\nmore\n"


RC6 = "0.3.0rc6"
RC6_LOCKED = f"uvx -p 3.14 'stack-intel[locked]@{RC6}'"
RC6_OFFLINE = f"uvx --offline -p 3.14 'stack-intel[locked]@{RC6}'"
RC6_UNLOCKED = f"uvx -p 3.14 stack-intel@{RC6}"
RC6_WARM = f"{RC6_OFFLINE} --version >/dev/null 2>&1 || {RC6_LOCKED} --version >/dev/null 2>&1"
RC6_SKIPPED = (
    "{ echo 'stack-intel: could not start (no uv, offline before the first download, or its locked dependencies "
    "cannot be installed: run uvx stack-intel@latest init); skipped'; exit 0; }"
)
RC6_LEFTHOOK = (
    "# Written by stack-intel init, which rewrites it: run uvx stack-intel@latest init to update it.\n"
    "pre-commit:\n  commands:\n    stack-intel-doc-impact:\n      run: |\n"
    f"        {RC6_WARM} || {RC6_SKIPPED}; {RC6_OFFLINE} doc-impact --staged --fail-on-broken\n"
    "pre-push:\n  commands:\n    stack-intel-doc-check:\n      run: |\n"
    f"        {RC6_WARM} || {RC6_SKIPPED}; out=$({RC6_OFFLINE} doc-check 2>&1) || "
    "{ printf '%s\\n' \"$out\"; exit 1; }\n"
)
VERSIONED = re.compile(r"stack-intel(?:\[locked\])?(?:@|==)\d")


def as_rc6_wrote_it(text: str) -> str:
    current = Launcher()
    for new, old in ((current.text, RC6_LOCKED), (current.offline, RC6_OFFLINE), (current.unlocked, RC6_UNLOCKED)):
        text = text.replace(new, old)
    return text


def rc6_repository(isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    """A repository as ``init`` 0.3.0rc6 left it: its entries and workflow from rc6's snapshot (the VS Code
    server edited by hand), its ``lefthook.yml``, the routing block and cards naming its launcher, no
    ``generated.toml``, and its record.
    """
    repo = readme_only(isolated / "repo")
    write(repo / ".vscode" / "mcp.json", "{}\n")
    write(repo / ".github" / "workflows" / "build.yml", "on: push\njobs: {}\n")
    assert init(repo, "--yes") == 0
    capsys.readouterr()
    entries = json.loads((template_snapshots.DIRECTORY / RC6 / template_snapshots.ENTRIES).read_text())
    write(repo / ".mcp.json", json.dumps({"mcpServers": {"stack-intel": entries["mcp"]}}, indent=2) + "\n")
    edited = {**entries["mcp-vscode"], "env": {"A": "1"}}
    write(repo / ".vscode" / "mcp.json", json.dumps({"servers": {"stack-intel": edited}}, indent=2) + "\n")
    hooks = {event: [entries[event]] for event in ("SessionStart", "SubagentStart", "PostToolUse", "Stop")}
    write(repo / wiring_json.SETTINGS, json.dumps({"hooks": hooks}, indent=2) + "\n")
    rc6_workflow = (template_snapshots.DIRECTORY / RC6 / template_snapshots.WORKFLOW).read_text()
    write(repo / wiring_git.WORKFLOW_REL, rc6_workflow.replace("  push:\n    branches: [main]\n", ""))
    write(repo / wiring_git.LEFTHOOK_REL, RC6_LEFTHOOK)
    for rel in (CONFIG_REL, "AGENTS.md", *agent_card.CARD_FILES):
        write(repo / rel, as_rc6_wrote_it((repo / rel).read_text(encoding="utf-8")))
    (repo / generated_record.RECORD_REL).unlink()
    write(repo / launcher.RECORD_REL, launcher.record_text(RC6))
    return repo


def test_a_repository_rc6_set_up_moves_in_one_run(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_wiring, "PIECES", REAL_PIECES)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # no lefthook: the run must not install hooks in the scratch repo
    repo = rc6_repository(isolated, monkeypatch, capsys)
    managed = [
        rel
        for rel, data in snapshot(repo).items()
        if data is not None and rel != launcher.RECORD_REL and RC6 in data.decode("utf-8")
    ]
    assert sorted(managed) == sorted(
        [
            CONFIG_REL,
            "AGENTS.md",
            *agent_card.CARD_FILES,
            ".mcp.json",
            ".vscode/mcp.json",
            wiring_json.SETTINGS,
            wiring_git.WORKFLOW_REL,
            wiring_git.LEFTHOOK_REL,
        ]
    )

    assert init(repo, "--yes") == 0
    capsys.readouterr()
    current = Launcher()
    after = snapshot(repo)
    for rel in managed:
        text = (after[rel] or b"").decode("utf-8")
        assert VERSIONED.search(text) is None, f"{rel} still names a release"
    assert json.loads((repo / ".mcp.json").read_text()) == {
        "mcpServers": {"stack-intel": wiring_json.mcp_entry(current)}
    }
    assert json.loads((repo / wiring_json.SETTINGS).read_text()) == wiring_json.settings(current)
    vscode = json.loads((repo / ".vscode" / "mcp.json").read_text())["servers"]["stack-intel"]
    entries = json.loads((template_snapshots.DIRECTORY / RC6 / template_snapshots.ENTRIES).read_text())
    assert entries["mcp-vscode"]["args"] != current.mcp(), "rc6's server line, which never fetched a newer release"
    assert vscode == {**wiring_json.vscode_entry(current), "env": {"A": "1"}}, "the command is today's, the env kept"
    assert (repo / wiring_git.WORKFLOW_REL).read_text() == wiring_git.workflow_text(current, None)
    assert (repo / wiring_git.LEFTHOOK_REL).read_text() == wiring_git.hooks_text(current)
    config = parse_config((repo / CONFIG_REL).read_text())
    assert config.agents is not None
    assert config.agents.launcher == current.text
    assert current.text in (repo / "AGENTS.md").read_text()
    assert (repo / generated_record.RECORD_REL).is_file()
    assert launcher.read_record(repo) == "1.0.0"

    assert init(repo, "--yes") == 0
    assert snapshot(repo) == after
    assert "Nothing to write." in capsys.readouterr().out


def _file_list(out: str, heading: str) -> dict[str, str]:
    """The files under ``heading`` (run with ``--verbose``, so one to a line), each with what the run does to it."""
    block = out.split(f"\n{heading} ", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
    files: dict[str, str] = {}
    last = ""
    for line in block:
        if line.startswith("    "):
            files[last] = f"{files[last]} {line.strip()}".strip()
        else:
            last, _, how = line.strip().partition("  ")
            files[last] = how.strip()
    return files


@pytest.mark.parametrize("moved", [False, True], ids=["first-run", "from-rc6"])
def test_the_dry_run_lists_each_file_the_run_writes_once(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], moved: bool
) -> None:
    repo = rc6_repository(isolated, monkeypatch, capsys) if moved else readme_only(isolated / "repo")
    monkeypatch.setattr(repo_wiring, "PIECES", REAL_PIECES)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert init(repo, "--dry-run", "--verbose") == 0
    planned = _file_list(capsys.readouterr().out, "Would write")
    assert init(repo, "--yes", "--verbose") == 0
    out = capsys.readouterr().out
    wrote = _file_list(out, "Wrote")
    assert wrote == planned
    assert out.count("\n  AGENTS.md ") == 1
    assert wrote["AGENTS.md"] == ("the routing block updated" if moved else "new, with the routing block")


def test_a_later_run_brings_every_generated_region_up_to_date_and_lists_each_file_once(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guide = "# Guide\n\n<!-- stack-intel:begin commands file=Makefile -->\n<!-- stack-intel:end commands -->\n"
    repo = committed_repo(
        isolated / "repo", {"README.md": "# Shop\n", "Makefile": "test:\n\tpytest\n", "docs/guide.md": guide}
    )
    assert init(repo, "--yes") == 0
    capsys.readouterr()
    agents = (repo / "AGENTS.md").read_text(encoding="utf-8")
    begin = agents.index("<!-- stack-intel:begin agents")
    body = agents.index("\n", begin) + 1
    write(
        repo / "AGENTS.md",
        agents[:body] + "An outdated routing block.\n" + agents[agents.index("<!-- stack-intel:end agents") :],
    )
    assert "make test" in (repo / "docs" / "guide.md").read_text(encoding="utf-8")
    write(repo / "docs" / "guide.md", guide)
    for argv in (["git", "add", "-A"], ["git", "commit", "-q", "-m", "stale"]):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True)
    assert init(repo, "--dry-run", "--verbose") == 0
    planned = _file_list(capsys.readouterr().out, "Would write")
    assert init(repo, "--yes", "--verbose") == 0
    out = capsys.readouterr().out
    wrote = _file_list(out, "Wrote")
    assert wrote == planned
    assert wrote["AGENTS.md"] == "the routing block updated"
    assert wrote["docs/guide.md"] == "commands region updated"
    assert out.count("\n  AGENTS.md ") == 1
    assert out.count("\n  docs/guide.md ") == 1
    assert "Docs check: no problems" in out
    assert "make test" in (repo / "docs" / "guide.md").read_text(encoding="utf-8")
    assert cli.main(["doc-sync", "--check", "--repo-root", str(repo)]) == 0
