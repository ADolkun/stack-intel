"""Agent instruction files are reference-checked on every run: always in
scope, never under a default rule, with skill-relative paths and the agent
and skill names they hand work to resolved."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fixture_repo import write
from mcp_fixtures import CONFIG_FILE, FakeAnalyzers, make_runtime

from stack_intel import doc_check

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

NO_DOCS = "[agents]\n"
DOCS = '[docs]\nscope = ["docs/**"]\n'
SKILL = "---\nname: deploy\ndescription: Ship.\n---\n\n# Deploy\n"
MAKEFILE = ".PHONY: lint\nlint:\n\truff check .\n"


def run(root: Path, *, as_json: bool = False) -> tuple[int, list[str], str]:
    out, err = io.StringIO(), io.StringIO()
    runtime = make_runtime(root, FakeAnalyzers(), code_files=[])
    code = doc_check.check(runtime, out, err, as_json=as_json)
    return code, out.getvalue().splitlines(), err.getvalue()


def repo(root: Path, config: str, files: dict[str, str]) -> Path:
    write(root / CONFIG_FILE, config)
    for rel, text in files.items():
        write(root / rel, text)
    return root


def findings(root: Path) -> list[str]:
    return run(root)[1]


# ── Always in scope ──────────────────────────────────────────────────────


def test_without_docs_a_stale_path_in_agents_md_is_a_finding(tmp_path: Path) -> None:
    root = repo(
        tmp_path, NO_DOCS, {"src/app.py": "x = 1\n", "AGENTS.md": "# Agents\n\nEdit `src/app.py`, not `src/gone.py`.\n"}
    )
    code, out, err = run(root)
    assert code == 1
    assert out == [
        "AGENTS.md:3: stale path: src/gone.py (not found under the repository root). "
        "Fix: remove the mention, or restore src/gone.py"
    ]
    assert err.splitlines()[-1].endswith("docs not configured")


def test_without_docs_a_clean_agent_file_passes(tmp_path: Path) -> None:
    root = repo(tmp_path, NO_DOCS, {"src/app.py": "x = 1\n", "AGENTS.md": "Edit `src/app.py`.\n"})
    code, out, err = run(root)
    assert (code, out) == (0, []), err


def test_without_docs_and_without_agent_files_there_is_nothing_to_check(tmp_path: Path) -> None:
    root = repo(tmp_path, NO_DOCS, {"docs/guide.md": "See `src/gone.py`.\n", "src/app.py": "x = 1\n"})
    code, out, err = run(root)
    assert (code, out) == (2, [])
    assert err == "doc-check: .stack-intel/config.toml has no [docs] table and there are no agent files to check\n"


def test_without_docs_other_markdown_is_not_checked(tmp_path: Path) -> None:
    files = {"src/app.py": "x = 1\n", "AGENTS.md": "# Agents\n", "docs/guide.md": "See `src/gone.py`.\n"}
    assert findings(repo(tmp_path, NO_DOCS, files)) == []


def test_with_docs_a_stale_command_in_a_rule_outside_the_scope_is_a_finding(tmp_path: Path) -> None:
    files = {"Makefile": MAKEFILE, ".claude/rules/x.md": "Run `make lnt` before committing.\n", "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, DOCS, files)) == [
        ".claude/rules/x.md:1: command not found: make lnt (Makefile defines no target 'lnt'). "
        "Fix: did you mean make lint?"
    ]


def test_with_docs_a_doc_outside_the_scope_and_not_an_agent_file_is_not_checked(tmp_path: Path) -> None:
    files = {"Makefile": MAKEFILE, "notes/x.md": "Run `make lnt` before committing.\n", "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, DOCS, files)) == []


def test_an_imported_markdown_file_is_checked(tmp_path: Path) -> None:
    files = {"AGENTS.md": "@notes/style.md\n", "notes/style.md": "Edit `src/gone.py`.\n", "src/app.py": "x = 1\n"}
    assert findings(repo(tmp_path, NO_DOCS, files)) == [
        "notes/style.md:1: stale path: src/gone.py (not found under the repository root). "
        "Fix: remove the mention, or restore src/gone.py"
    ]


# ── Rules ────────────────────────────────────────────────────────────────

REMOVED = "# Changelog\n\nRemoved `LegacyWidget`.\n"
SKILLS = '[agents]\nskill_dirs = ["skills"]\n'


def test_the_changelog_rule_does_not_hide_a_stale_symbol_in_a_skill_file(tmp_path: Path) -> None:
    files = {
        "skills/x/SKILL.md": SKILL.replace("deploy", "x"),
        "skills/x/references/CHANGELOG.md": REMOVED,
        "CHANGELOG.md": REMOVED,
        "docs/CHANGELOG.md": REMOVED,
    }
    config = SKILLS + '\n[docs]\nscope = ["CHANGELOG.md", "docs/**"]\n'
    out = findings(repo(tmp_path, config, files))
    assert [line.split(": ", 1)[0] for line in out] == ["skills/x/references/CHANGELOG.md:3"]
    assert "symbol not found: LegacyWidget" in out[0]


def test_a_user_rule_narrows_a_vendored_agent_file(tmp_path: Path) -> None:
    files = {
        "src/app.py": "x = 1\n",
        "AGENTS.md": "Edit `src/gone.py`.\n",
        "vendor/AGENTS.md": "Edit `src/gone.py`.\n",
        "vendor/pkg/CLAUDE.md": "Edit `src/gone.py`.\n",
    }
    rule = '\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = ["links"]\nreason = "vendored"\n'
    out = findings(repo(tmp_path, DOCS + rule, files))
    assert [line.split(": ", 1)[0] for line in out] == ["AGENTS.md:1"]


def test_the_rule_of_an_agent_file_is_in_the_json_rule_docs(tmp_path: Path) -> None:
    files = {"vendor/AGENTS.md": "# Vendored\n", "docs/a.md": "# A\n"}
    rule = '\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = ["links"]\nreason = "vendored"\n'
    code, out, err = run(repo(tmp_path, DOCS + rule, files), as_json=True)
    body = json.loads("\n".join(out))
    assert [row["doc"] for row in body["rule_docs"]] == ["vendor/AGENTS.md"]
    assert body["rule_docs"][0]["default"] is False


def test_a_default_rule_still_applies_to_a_doc_that_is_not_an_agent_file(tmp_path: Path) -> None:
    files = {"docs/CHANGELOG.md": REMOVED, "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, DOCS, files)) == []


# ── Skill-relative paths ─────────────────────────────────────────────────

GUIDE = ".claude/skills/x/references/guide.md"
SKILL_X = SKILL.replace("deploy", "x")


def skill_repo(root: Path, guide: str, extra: dict[str, str] | None = None) -> Path:
    files = {
        ".claude/skills/x/SKILL.md": SKILL_X,
        ".claude/skills/x/scripts/run.py": "x = 1\n",
        "scripts/other.py": "x = 1\n",
        GUIDE: guide,
        **(extra or {}),
    }
    return repo(root, NO_DOCS, files)


def test_a_skill_reference_resolves_a_dot_slash_path_from_its_skill_directory(tmp_path: Path) -> None:
    assert findings(skill_repo(tmp_path, "Run `./scripts/run.py`.\n")) == []


def test_a_skill_reference_resolves_a_plain_path_from_its_skill_directory(tmp_path: Path) -> None:
    assert findings(skill_repo(tmp_path, "Run `scripts/run.py` as `python scripts/run.py`.\n")) == []


def test_a_skill_path_missing_from_every_base_is_still_missing(tmp_path: Path) -> None:
    out = findings(skill_repo(tmp_path, "Run `./scripts/gone.py`, or `scripts/gone.py`.\n"))
    assert out == [
        f"{GUIDE}:1: stale path: ./scripts/gone.py (not found under .claude/skills/x/, "
        ".claude/skills/x/references/ or the repository root). "
        "Fix: remove the mention, or restore .claude/skills/x/scripts/gone.py",
        f"{GUIDE}:1: stale path: scripts/gone.py (not found under .claude/skills/x/ or the repository root). "
        "Fix: remove the mention, or restore .claude/skills/x/scripts/gone.py",
    ]


def test_the_skill_directory_is_not_a_base_for_a_doc_outside_it(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "# Guide\n")
    write(root / ".claude/skills/y/SKILL.md", SKILL.replace("deploy", "y"))
    write(root / ".claude/skills/y/notes.md", "Run `./scripts/run.py`.\n")
    write(root / "docs/guide.md", "Run `./scripts/run.py`.\n")
    write(root / CONFIG_FILE, DOCS)
    out = findings(root)
    assert [line.split(": ", 1)[0] for line in out] == [".claude/skills/y/notes.md:1", "docs/guide.md:1"]
