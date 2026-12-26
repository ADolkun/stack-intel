"""The findings of docs that record past work or copy another site, and the one rule that limits them to link
checks. A record or a copy names what was never built or lives elsewhere, and a first run is full of them.
"""

from __future__ import annotations

import functools
import os
import re
from collections import Counter
from collections.abc import Collection, Sequence
from pathlib import Path

from stack_intel import config_text
from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES
from stack_intel.config import DocRule
from stack_intel.doc_report import Finding
from stack_intel.doc_rules import matches_any

# Fewer are quicker to fix or ignore one by one.
_NOTE_FROM = 10
_LISTED = 5
_HEAD_LINES = 5
# A link breaks in a record as anywhere else.
_KINDS = frozenset({"command", "path", "route", "symbol"})
_RECORD_DIRS = frozenset({"archive", "archived", "plan", "plans"})
_DATED_NAME = re.compile(r"(19|20)\d\d-(0[1-9]|1[0-2])-[0-3]\d")
# A rule turns every check off them but links, so none is ever offered for one.
_AGENT_NAMES = frozenset(
    {"AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", "GEMINI.md", "SKILL.md", "copilot-instructions.md"}
)
_CODE_SUFFIXES = (
    *PY_SUFFIXES,
    *TS_SUFFIXES,
    *".c .cc .cpp .cs .go .h .hpp .java .kt .php .rb .rs .scala .sh .swift".split(),
)
_SOURCE_LINE = re.compile(r"(>\s*)?(\*\*)?Source(\*\*)?\s*:(\*\*)?\s*<?https?://")


def _copied(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8", errors="replace") as file:
            return any(_SOURCE_LINE.match(file.readline(500)) for _ in range(_HEAD_LINES))
    except OSError:
        return False


def _agent_file(path: str, agents: Collection[str]) -> bool:
    *folders, name = path.split("/")
    return path in agents or name in _AGENT_NAMES or any(folder.startswith(".") for folder in folders)


@functools.cache
def _holds(folder: Path) -> tuple[bool, bool]:
    """Whether ``folder`` holds code, and whether it holds an agent file."""
    code = agent = False
    for _, folders, names in os.walk(folder):
        code = code or any(name.endswith(_CODE_SUFFIXES) for name in names)
        agent = agent or any(name in _AGENT_NAMES for name in names) or any(f.startswith(".") for f in folders)
    return code, agent


def _pattern(repo_root: Path, doc: str, agents: Collection[str]) -> str | None:
    """The `[[docs.rules]]` path that covers ``doc``, where it is a record or a copy and nothing else with it."""
    *folders, name = doc.split("/")

    def alone(pattern: str) -> str:
        return doc if any(matches_any(agent, (pattern,)) for agent in agents) else pattern

    for depth, folder in enumerate(folders, 1):
        if folder.lower() in _RECORD_DIRS:
            here = repo_root.joinpath(*folders[:depth])
            code, agent = _holds(here)
            # A folder of that name with code in it is a part of the product, and one with a SKILL.md is a skill.
            if not code and not (here / "SKILL.md").is_file():
                return doc if agent else alone("/".join([*folders[:depth], "**"]))
    if _DATED_NAME.match(name):
        # The century is spelled out: `????-??-??*` would also take `what-is-app.md`.
        return alone("/".join([*folders, f"{name[:2]}??-??-??*"]))
    return doc if _copied(repo_root / doc) else None


def advice(where: str) -> str:
    """The note's second line. ``where``: how to say where its block goes."""
    return f"Where those need not match the code, check their links alone: {where}:"


def note_lines(
    repo_root: Path, findings: Sequence[Finding], rules: Sequence[DocRule], config: str, agents: Collection[str]
) -> list[str]:
    """What to add to the config, when many findings are in records or copies that no rule of the repository
    covers; nothing otherwise.
    """
    open_findings = Counter(
        f.file
        for f in findings
        if f.kind in _KINDS
        and not _agent_file(f.file, agents)
        and not any(matches_any(f.file, rule.paths) for rule in rules)
    )
    by_pattern: Counter[str] = Counter()
    for doc, count in open_findings.items():
        if pattern := _pattern(repo_root, doc, agents):
            by_pattern[pattern] += count
    total = by_pattern.total()
    if total < _NOTE_FROM:
        return []
    ranked = by_pattern.most_common()
    listed = ", ".join(f"{pattern} {count}" for pattern, count in ranked[:_LISTED])
    if len(ranked) > _LISTED:
        listed += f" and {len(ranked) - _LISTED} more"
    return [
        f"{total} of {len(findings)} findings are in records of past work or in copied pages: {listed}.",
        advice(f"add at the end of {config}"),
        "[[docs.rules]]",
        config_text.line("paths", tuple(pattern for pattern, _ in ranked)),
        config_text.line("checks", ("links",)),
        config_text.line("reason", "records and copies"),
    ]
