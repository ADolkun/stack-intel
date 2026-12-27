"""Which docs record past work. Such a doc is right to name what was never built or is gone, so its symbols,
paths, routes, commands and file claims are history; its links are checked like any other.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection
from pathlib import PurePosixPath

from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES
from stack_intel.doc_rules import is_instruction_file

RECORD = "a record of past work"
_RECORD_DIRS = frozenset({"archive", "archived", "completed", "daily-logs", "plan", "plans"})
_DATED_NAME = re.compile(r"(19|20)\d\d-(0[1-9]|1[0-2])-[0-3]\d")
# Read by one tool each, so no instruction file of the built-in rules.
_OTHER_AGENT_NAMES = frozenset({"gemini.md", "claude.local.md"})
_CODE_SUFFIXES = (
    *PY_SUFFIXES,
    *TS_SUFFIXES,
    *".c .cc .cpp .cs .go .h .hpp .java .kt .php .rb .rs .scala .sh .swift".split(),
    *".astro .dart .ex .exs .lua .proto .ps1 .sql .svelte .tf .vue".split(),
)


class Records:
    """``files`` are the paths git shows; ``agents`` the files read as agent instructions."""

    def __init__(self, files: Collection[str], agents: Collection[str]) -> None:
        self.files = files
        self.agents = agents

    @functools.cached_property
    def _product_folders(self) -> frozenset[PurePosixPath]:
        """Folders of the record names that are no record: code below one makes it a part of the product."""
        marks = tuple(f"/{name}/" for name in _RECORD_DIRS)
        found: set[PurePosixPath] = set()
        for rel in self.files:
            lowered = f"/{rel.lower()}"
            if any(mark in lowered for mark in marks) and (
                rel.endswith(_CODE_SUFFIXES)
                or (PurePosixPath(rel).name.startswith("Dockerfile") and not rel.endswith(".md"))
            ):
                found.update(PurePosixPath(rel).parents)
        return frozenset(found)

    @functools.cached_property
    def _skill_folders(self) -> frozenset[PurePosixPath]:
        return frozenset(PurePosixPath(rel).parent for rel in self.files if rel.endswith("/SKILL.md"))

    def reason(self, doc: str) -> str | None:
        """Why ``doc`` is a record; None for a current doc, every agent file and every file of a skill."""
        path = PurePosixPath(doc)
        if (
            doc in self.agents
            or is_instruction_file(doc)
            or path.name.lower() in _OTHER_AGENT_NAMES
            or any(part.startswith(".") for part in path.parts[:-1])
        ):
            return None
        record = _DATED_NAME.match(path.name) is not None or any(
            folder.name.lower() in _RECORD_DIRS and folder not in self._product_folders for folder in path.parents
        )
        if not record or any(folder in self._skill_folders for folder in path.parents):
            return None
        return RECORD
