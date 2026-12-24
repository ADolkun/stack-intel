"""The subagents, skills and commands a repository defines, by the names agents
call them: ``.claude/agents`` and ``.github/agents`` files, skills under every
skill root, ``.claude/commands`` and ``.github/prompts``. What the repository
does not define (a user-level or built-in agent, a plugin's command) is absent,
so a name that is not here proves nothing.
"""

from __future__ import annotations

import posixpath
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from stack_intel import agent_skills
from stack_intel.agent_files import AGENTS_DIR, COMMANDS_DIR, COPILOT_AGENTS_DIR, PROMPTS_DIR, PROMPTS_SUFFIX
from stack_intel.agent_frontmatter import parse_frontmatter, read_text
from stack_intel.symbol_row import SymbolRow


@dataclass(frozen=True)
class AgentNames:
    """Each name maps to the file that defines it."""

    subagents: Mapping[str, str] = field(default_factory=dict)
    skills: Mapping[str, str] = field(default_factory=dict)
    commands: Mapping[str, str] = field(default_factory=dict)

    def find(self, name: str, kinds: Iterable[str]) -> tuple[str, str] | None:
        """``(kind, defining file)`` of the first of ``kinds`` (``subagent``,
        ``skill``, ``command``) that has ``name``.
        """
        tables = {"subagent": self.subagents, "skill": self.skills, "command": self.commands}
        return next(((kind, tables[kind][name]) for kind in kinds if name in tables[kind]), None)

    def symbol_rows(self) -> tuple[SymbolRow, ...]:
        """Each name as a definition on line 1 of its file, where the docs
        check places a mention that resolves to it.
        """
        tables = (("subagent", self.subagents), ("skill", self.skills), ("command", self.commands))
        return tuple(
            SymbolRow(name, kind, None, rel, 1, "markdown") for kind, table in tables for name, rel in table.items()
        )


NO_NAMES = AgentNames()


def _declared(repo_root: Path, rel: str) -> str | None:
    """The frontmatter ``name`` of a file, as Claude Code reads it."""
    text = read_text(repo_root, rel, [])
    meta = parse_frontmatter(text, claude=True).meta if text is not None else None
    name = meta.data.get("name") if meta is not None else None
    return name.strip() if isinstance(name, str) and name.strip() else None


def _under(directory: str, visible: Collection[str], suffix: str) -> list[str]:
    prefix = directory + "/"
    return sorted(rel for rel in visible if rel.startswith(prefix) and rel.endswith(suffix))


def read_names(repo_root: Path, visible: Collection[str], skill_roots: Iterable[str]) -> AgentNames:
    subagents: dict[str, str] = {}
    for rel in _under(AGENTS_DIR, visible, ".md"):
        if (name := _declared(repo_root, rel)) is not None:
            subagents.setdefault(name, rel)
    for rel in _under(COPILOT_AGENTS_DIR, visible, ".md"):
        subagents.setdefault(posixpath.basename(rel).removesuffix(".md").removesuffix(".agent"), rel)
        if (name := _declared(repo_root, rel)) is not None:
            subagents.setdefault(name, rel)
    skills: dict[str, str] = {}
    for root in skill_roots:
        for rel in agent_skills.skill_files(root, visible):
            skills.setdefault(posixpath.basename(posixpath.dirname(rel)), rel)
            if (name := _declared(repo_root, rel)) is not None:
                skills.setdefault(name, rel)
    commands: dict[str, str] = {}
    for rel in _under(COMMANDS_DIR, visible, ".md"):
        # https://code.claude.com/docs/en/skills: a file in a subdirectory of commands/ is
        # /dir:name, never /name.
        commands.setdefault(rel[len(COMMANDS_DIR) + 1 : -len(".md")].replace("/", ":"), rel)
    for rel in _under(PROMPTS_DIR, visible, PROMPTS_SUFFIX):
        commands.setdefault(posixpath.basename(rel).removesuffix(PROMPTS_SUFFIX), rel)
    return AgentNames(subagents, skills, commands)
