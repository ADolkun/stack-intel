"""The entries and the workflow ``init`` wrote in each release, as shipped data under ``templates/<version>/``.

``init`` replaces an entry or a workflow equal to one of them, launchers aside, with the current template, and
keeps the shape of one that matches none, as someone's edit. The current templates are code
(``wiring_json.TEMPLATES``, ``wiring_git.pre_commit_entry``, ``wiring_git.workflow_text``); a release that
changes one adds a directory here, and ``tests/test_templates.py`` holds that the newest is what ``init`` writes
now. The workflow is stored with a
``push`` on ``main``; ``wiring_git`` drops that block from both sides before comparing.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path

from packaging.version import Version

DIRECTORY = Path(__file__).resolve().parent / "templates"
ENTRIES = "entries.json"
WORKFLOW = "workflow.yml"
WORKFLOW_BRANCH = "main"


def versions(directory: Path) -> list[str]:
    return sorted((path.name for path in directory.iterdir() if path.is_dir()), key=Version)


@functools.cache
def _load(directory: Path) -> tuple[tuple[dict[str, object], ...], tuple[str, ...]]:
    found = [directory / version for version in versions(directory)]
    entries = tuple(json.loads((path / ENTRIES).read_text(encoding="utf-8")) for path in found)
    workflows = tuple((path / WORKFLOW).read_text(encoding="utf-8") for path in found)
    return entries, workflows


def entries(kind: str) -> list[object]:
    """Every form of the ``kind`` entry a release wrote, oldest first."""
    return [snapshot[kind] for snapshot in _load(DIRECTORY)[0] if kind in snapshot]


def workflows() -> tuple[str, ...]:
    return _load(DIRECTORY)[1]
