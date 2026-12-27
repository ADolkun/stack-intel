"""Which docs record past work or copy another site. Such a doc is right to name what was never built or lives
elsewhere, so its symbols, paths, routes and commands are history; its links are checked like any other.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection
from pathlib import Path, PurePosixPath

from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES

RECORD = "a record of past work"
COPY = "a copy of another site"
_HEAD_LINES = 5
_RECORD_DIRS = frozenset({"archive", "archived", "plan", "plans"})
_DATED_NAME = re.compile(r"(19|20)\d\d-(0[1-9]|1[0-2])-[0-3]\d")
_AGENT_NAMES = frozenset(
    {"AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", "GEMINI.md", "SKILL.md", "copilot-instructions.md"}
)
_CODE_SUFFIXES = (
    *PY_SUFFIXES,
    *TS_SUFFIXES,
    *".c .cc .cpp .cs .go .h .hpp .java .kt .php .rb .rs .scala .sh .swift".split(),
)
_SOURCE_LINE = re.compile(r"(>\s*)?(\*\*)?Source(\*\*)?\s*:(\*\*)?\s*<?https?://")


class Records:
    """``files`` are the paths git shows; ``agents`` the files read as agent instructions."""

    def __init__(self, repo_root: Path, files: Collection[str], agents: Collection[str]) -> None:
        self.repo_root = repo_root
        self.files = files
        self.agents = agents
        self._copies: dict[str, bool] = {}

    @functools.cached_property
    def _product_folders(self) -> frozenset[PurePosixPath]:
        """Folders of the record names that are no record: code below makes one a part of the product, and a
        ``SKILL.md`` in it makes it a skill.
        """
        found: set[PurePosixPath] = set()
        for rel in self.files:
            path = PurePosixPath(rel)
            if rel.endswith(_CODE_SUFFIXES):
                found.update(path.parents)
            elif path.name == "SKILL.md":
                found.add(path.parent)
        return frozenset(found)

    def reason(self, doc: str) -> str | None:
        """Why ``doc`` is a record or a copy; None for a current doc and every agent file."""
        path = PurePosixPath(doc)
        if doc in self.agents or path.name in _AGENT_NAMES or any(part.startswith(".") for part in path.parts[:-1]):
            return None
        if any(
            folder.name.lower() in _RECORD_DIRS and folder not in self._product_folders for folder in path.parents
        ) or _DATED_NAME.match(path.name):
            return RECORD
        if doc not in self._copies:
            self._copies[doc] = self._copied(doc)
        return COPY if self._copies[doc] else None

    def _copied(self, doc: str) -> bool:
        try:
            with (self.repo_root / doc).open(encoding="utf-8", errors="replace") as file:
                return any(_SOURCE_LINE.match(file.readline(500)) for _ in range(_HEAD_LINES))
        except OSError:
            return False
