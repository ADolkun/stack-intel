"""``agent_files.instruction_files``: the one list of the Markdown files agents load."""

from __future__ import annotations

from pathlib import Path

from fake_repo_files import repo_files_on_disk
from fixture_repo import write

from stack_intel import agent_files
from stack_intel.config import AgentsConfig

SKILL = "---\nname: deploy\ndescription: Ship.\n---\n"

LOCATIONS = [
    "AGENTS.md",
    "CLAUDE.md",
    "web/AGENTS.md",
    "web/api/CLAUDE.md",
    ".claude/CLAUDE.md",
    ".github/copilot-instructions.md",
    ".claude/rules/a.md",
    ".claude/rules/web/b.md",
    ".claude/agents/review.md",
    ".claude/agents/team/lead.md",
    ".github/agents/helper.agent.md",
    ".github/agents/plain.md",
    ".github/instructions/py.instructions.md",
    ".claude/commands/deploy.md",
    ".claude/commands/git/commit.md",
    ".github/prompts/plan.prompt.md",
    ".claude/skills/deploy/SKILL.md",
    ".claude/skills/deploy/references/guide.md",
    ".agents/skills/lint/SKILL.md",
    ".github/skills/test/SKILL.md",
]

NOT_INSTRUCTIONS = [
    "README.md",
    "docs/guide.md",
    "notes/agents.md",
    ".github/instructions/notes.md",
    ".github/prompts/plan.md",
    ".claude/rules/notes.txt",
    "sub/.claude/rules/nested.md",
    "sub/.github/agents/nested.md",
    ".claude/skills/loose/references/guide.md",
    ".claude/skills/README.md",
    "skills/other/guide.md",
]


DEFAULT = AgentsConfig()


def listed(root: Path, agents: AgentsConfig = DEFAULT) -> tuple[str, ...]:
    return agent_files.instruction_scope(root, repo_files_on_disk(root), agents)


def test_every_location_is_an_instruction_file_and_other_markdown_is_not(tmp_path: Path) -> None:
    for rel in [*LOCATIONS, *NOT_INSTRUCTIONS]:
        write(tmp_path / rel, SKILL if rel.endswith("SKILL.md") else "# Text\n")
    assert listed(tmp_path) == tuple(sorted(LOCATIONS))


def test_a_configured_skill_root_counts_its_references(tmp_path: Path) -> None:
    write(tmp_path / "skills" / "deploy" / "SKILL.md", SKILL)
    write(tmp_path / "skills" / "deploy" / "references" / "guide.md", "# Guide\n")
    write(tmp_path / "skills" / "deploy" / "scripts" / "run.py", "x = 1\n")
    write(tmp_path / "skills" / "README.md", "# Skills\n")
    assert listed(tmp_path) == ()
    expected = ("skills/deploy/SKILL.md", "skills/deploy/references/guide.md")
    assert listed(tmp_path, AgentsConfig(skill_dirs=("skills",))) == expected


def test_a_markdown_target_of_an_import_is_an_instruction_file(tmp_path: Path) -> None:
    write(tmp_path / "AGENTS.md", "See @docs/setup.md and @./docs/more.md\n\nNot @docs/gone.md or @tool.sh\n")
    write(tmp_path / "docs" / "setup.md", "# Setup\n")
    write(tmp_path / "docs" / "more.md", "# More\n")
    write(tmp_path / "docs" / "other.md", "# Other\n")
    assert listed(tmp_path) == ("AGENTS.md", "docs/more.md", "docs/setup.md")


def test_an_import_in_a_non_instruction_file_imports_nothing(tmp_path: Path) -> None:
    write(tmp_path / "README.md", "See @docs/setup.md\n")
    write(tmp_path / "docs" / "setup.md", "# Setup\n")
    assert listed(tmp_path) == ()


def test_a_file_git_does_not_see_is_not_an_instruction_file(tmp_path: Path) -> None:
    write(tmp_path / "AGENTS.md", "@docs/setup.md\n")
    write(tmp_path / "docs" / "setup.md", "# Setup\n")
    files = repo_files_on_disk(tmp_path)
    visible = files.files - {"docs/setup.md"}
    assert agent_files.instruction_files(visible, AgentsConfig()) == ("AGENTS.md",)


def test_the_agent_report_names_the_instruction_files_it_reads(tmp_path: Path) -> None:
    write(tmp_path / ".claude" / "commands" / "deploy.md", "# Deploy\n")
    write(tmp_path / ".claude" / "skills" / "deploy" / "references" / "guide.md", "# Guide\n")
    write(tmp_path / ".claude" / "skills" / "deploy" / "SKILL.md", SKILL)
    report = agent_files.check(tmp_path, AgentsConfig(), repo_files_on_disk(tmp_path))
    assert report.findings == []
    assert report.files == (
        ".claude/commands/deploy.md",
        ".claude/skills/deploy/SKILL.md",
        ".claude/skills/deploy/references/guide.md",
    )
