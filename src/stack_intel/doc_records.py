"""The findings of docs that record past work or copy another site, and the one rule that limits them to link
checks. A record or a copy names what was never built or lives elsewhere, and a first run is full of them.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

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
_SOURCE_LINE = re.compile(r"(>\s*)?(\*\*)?Source(\*\*)?\s*:(\*\*)?\s*<?https?://")


def _copied(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8", errors="replace") as file:
            return any(_SOURCE_LINE.match(file.readline(500)) for _ in range(_HEAD_LINES))
    except OSError:
        return False


def _pattern(repo_root: Path, doc: str) -> str | None:
    """The `[[docs.rules]]` path that covers ``doc``, where it is a record or a copy."""
    *folders, name = doc.split("/")
    for depth, folder in enumerate(folders, 1):
        if folder.lower() in _RECORD_DIRS:
            return "/".join([*folders[:depth], "**"])
    if _DATED_NAME.match(name):
        return "/".join([*folders, "????-??-??*"])
    return doc if _copied(repo_root / doc) else None


def note_lines(repo_root: Path, findings: Sequence[Finding], rules: Sequence[DocRule]) -> list[str]:
    """What to add to the config, when many findings are in records or copies that no rule of the repository
    covers; nothing otherwise.
    """
    open_findings = Counter(
        f.file for f in findings if f.kind in _KINDS and not any(matches_any(f.file, rule.paths) for rule in rules)
    )
    by_pattern: Counter[str] = Counter()
    for doc, count in open_findings.items():
        if pattern := _pattern(repo_root, doc):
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
        "Where those need not match the code, check their links alone, in .stack-intel/config.toml:",
        "[[docs.rules]]",
        f"paths = [{', '.join(json.dumps(pattern) for pattern, _ in ranked)}]",
        'checks = ["links"]',
        'reason = "records and copies"',
    ]
