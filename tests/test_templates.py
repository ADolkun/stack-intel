"""The entries and the workflow ``init`` writes, as each release shipped them, under ``templates/<version>/``.

``init`` replaces an entry or a workflow that equals a form an earlier release wrote, and keeps the shape of
one that matches none, as someone's edit. So when a template changes, its old form must stay in
``wiring_json.TEMPLATES`` or ``wiring_git.WORKFLOWS``; otherwise every repository set up with it would read as
edited and never get the new one. These tests fail when a template changes without that.

When a template changes: add its old form to the registry, then write the snapshot of the release that will
ship the new one with ``uv run python tests/test_templates.py <version>``. Two changes before one release share
its directory: the form between them was never shipped.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from packaging.version import Version

from stack_intel import launcher, wiring_git, wiring_json
from stack_intel.launcher import Launcher

TEMPLATES_DIR = Path(__file__).with_name("templates")
ENTRIES = "entries.json"
# Each workflow file, and the branch its `push` runs on (None: pull requests only).
WORKFLOWS = {"workflow.yml": "main", "workflow-pull-requests-only.yml": None}


def versions() -> list[str]:
    return sorted((path.name for path in TEMPLATES_DIR.iterdir() if path.is_dir()), key=Version)


def entries(at: Launcher) -> dict[str, object]:
    return {kind: forms[0](at) for kind, forms in wiring_json.TEMPLATES.items()}


def workflow(at: Launcher, branch: str | None) -> str:
    return wiring_git.WORKFLOWS[0](at, branch)


def write_snapshot(version: str) -> Path:
    at = Launcher(version)
    directory = TEMPLATES_DIR / version
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ENTRIES).write_text(json.dumps(entries(at), indent=2) + "\n", encoding="utf-8")
    for name, branch in WORKFLOWS.items():
        (directory / name).write_text(workflow(at, branch), encoding="utf-8")
    return directory


def snapshot_entries(version: str) -> dict[str, object]:
    return json.loads((TEMPLATES_DIR / version / ENTRIES).read_text(encoding="utf-8"))


def snapshot_workflow(version: str, name: str) -> str:
    return (TEMPLATES_DIR / version / name).read_text(encoding="utf-8")


def test_there_is_a_snapshot() -> None:
    assert versions(), f"no snapshot in {TEMPLATES_DIR}"


def test_the_newest_snapshot_is_what_init_writes_now() -> None:
    newest = versions()[-1]
    at = Launcher(newest)
    fix = (
        f"a template differs from {TEMPLATES_DIR.name}/{newest}: keep its old form in wiring_json.TEMPLATES or "
        "wiring_git.WORKFLOWS, then run: uv run python tests/test_templates.py <the release that ships it>"
    )
    assert snapshot_entries(newest) == entries(at), fix
    for name, branch in WORKFLOWS.items():
        assert snapshot_workflow(newest, name) == workflow(at, branch), fix


@pytest.mark.parametrize("version", versions())
def test_every_entry_a_release_wrote_is_one_init_still_knows(version: str) -> None:
    for kind, value in snapshot_entries(version).items():
        assert kind in wiring_json.TEMPLATES, f"{version}: init no longer knows the {kind} entry"
        assert wiring_json.template_state(kind, value) is not None, (
            f"{version}: its {kind} entry is no form in wiring_json.TEMPLATES[{kind!r}], so init would keep it "
            "as someone's edit"
        )


@pytest.mark.parametrize("version", versions())
def test_every_workflow_a_release_wrote_is_one_init_still_knows(version: str) -> None:
    at = Launcher(version)
    for name, branch in WORKFLOWS.items():
        text = launcher.move(snapshot_workflow(version, name), at)
        assert any(text == form(at, branch) for form in wiring_git.WORKFLOWS), (
            f"{version}/{name} is no form in wiring_git.WORKFLOWS, so init would keep it as someone's edit"
        )


if __name__ == "__main__":
    print(write_snapshot(sys.argv[1]))
