"""Tests for ``init`` without pieces: ``[docs]`` detection, the config it writes, and when it writes nothing."""

from __future__ import annotations

import io
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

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
from init_repos import no_markdown, readme_only, scratch_repo, snapshot, vitepress_outside_docs, with_docs
from test_config import CAPTURE_CONFIG

from stack_intel import config_text, repo_init, repo_shape, ts_bridge
from stack_intel.config import CONFIG_REL, DocsConfig, parse_config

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
    + 'launcher = "uvx \'stack-intel[locked]@0.3.0\'"\ntools = "cli"\n'
    + '[agents.instruction_map]\nfile = "AGENTS.md"\nheading = "Map"\n',
    "strings-to-escape": '[docs]\nscope = ["a.md"]\n[[docs.ignore]]\nfile = "a.md"\nkind = "route"\n'
    + 'text = "say \\"hi\\" \\\\ there\\ttab\\u007f\\u0001 é ✓"\nreason = "line one\\nline two"\n',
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


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return tmp_path


def init(repo: Path, *args: str) -> int:
    return repo_init.main(["--repo-root", str(repo), *args])


def config_of(repo: Path) -> str:
    return (repo / CONFIG_REL).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("build", "config"),
    [
        (readme_only, '[docs]\nscope = ["README.md"]\n'),
        (with_docs, '[docs]\nscope = ["README.md", "docs/**/*.md"]\n'),
        (vitepress_outside_docs, '[docs]\nscope = ["Readme.md", "website/**/*.md"]\n'),
    ],
    ids=["readme", "docs", "vitepress"],
)
def test_the_docs_scope_is_the_markdown_git_sees(isolated: Path, build, config: str) -> None:
    repo = build(isolated / "repo")
    assert init(repo, "--yes") == 0
    assert config_of(repo) == config


def test_markdown_outside_the_scope_and_a_computed_site_are_noted(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert init(vitepress_outside_docs(isolated / "repo"), "--yes") == 0
    out = capsys.readouterr().out
    assert "docs   Readme.md, website/**/*.md · 3 files" in out
    assert "other/.vitepress/config.ts: VitePress site whose source directory is not a literal path" in out
    assert "Markdown also under other/: add what is documentation to scope" in out
    assert "  created       .stack-intel/config.toml" in out


def test_a_repository_without_markdown_gets_no_config(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = no_markdown(isolated / "repo")
    before = snapshot(repo)
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert "Not found\n  docs   no README.md, docs/ or docs site; the agent files are checked regardless" in out
    assert "Nothing to write." in out


def test_a_second_run_writes_nothing(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = with_docs(isolated / "repo")
    assert init(repo, "--yes") == 0
    after_first = snapshot(repo)
    capsys.readouterr()
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == after_first
    out = capsys.readouterr().out
    assert "Kept .stack-intel/config.toml" in out and "Nothing to write." in out
    assert "First check: 0 findings in 2 docs" in out


def test_an_existing_config_is_kept_and_what_it_lacks_is_noted(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = scratch_repo(isolated / "repo", {"README.md": "# Shop\n", CONFIG_REL: "[agents]\nstrict = true\n"})
    before = snapshot(repo)
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert 'it has no [docs]; this was detected:\n    [docs]\n    scope = ["README.md"]\n' in out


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
    assert err.startswith(f"stack-intel init: {CONFIG_REL}: ") and message in err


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
    assert "Would write\n  would create  .stack-intel/config.toml\n" in out
    assert "First check: 1 finding in 3 docs" in out
    assert "  docs/broken.md:3: broken link: gone.md" in out


def test_without_a_terminal_or_yes_the_plan_is_printed_and_nothing_written(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = readme_only(isolated / "repo")
    before = snapshot(repo)
    assert init(repo) == 2
    assert snapshot(repo) == before
    captured = capsys.readouterr()
    assert "Plan\n  create        .stack-intel/config.toml\n" in captured.out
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
    assert capsys.readouterr().err == "stack-intel init: unknown piece 'ci' (pieces: none)\n"


# ── Ambiguities: a detector that leaves a table out with candidates ─────


def _two_scopes(survey: repo_shape.Survey) -> Iterable[repo_shape.Row[DocsConfig]]:
    candidates = tuple(DocsConfig((scope,), (), None, (), ()) for scope in ("README.md", "notes/**/*.md"))
    yield repo_shape.Row("docs", repo_shape.LeftOut("two readings", candidates), lambda c, v: replace(c, docs=v))


@pytest.fixture
def ambiguous(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(repo_shape, "DETECTORS", (repo_shape.detect_docs, _two_scopes))
    return scratch_repo(isolated / "repo", {"README.md": "# Shop\n", "notes/a.md": "# A\n", "docs/g.md": "# G\n"})


def test_with_yes_an_ambiguity_is_left_out_and_written_as_a_comment(ambiguous: Path) -> None:
    assert init(ambiguous, "--yes") == 0
    text = config_of(ambiguous)
    assert text == (
        '[docs]\nscope = ["README.md", "docs/**/*.md"]\n\n'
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
    assert config_of(ambiguous) == '[docs]\nscope = ["notes/**/*.md"]\n'
    out = capsys.readouterr().out
    assert 'docs: two readings. Which one?\n  1.  [docs]\n      scope = ["README.md"]\n' in out
    assert "  0.  none\n" in out and "Answer a number from 0 to 2." in out


def test_on_a_terminal_declining_writes_nothing(ambiguous: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("0\nn\n"))
    before = snapshot(ambiguous)
    assert init(ambiguous) == 0
    assert snapshot(ambiguous) == before
