"""The entries, workflow and lefthook files ``init`` wrote in each release, shipped under ``templates/<version>/``.

``init`` replaces an entry or a workflow that equals one of them, and keeps the shape of one that matches none,
as someone's edit. So the newest snapshot must be what ``init`` writes now: when a template changes, write the
snapshot of the release that will ship it with ``uv run python tests/test_templates.py <version>``. Two changes
before one release share its directory: the form between them was never shipped.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from init_repos import earlier_release, write_template_snapshot
from packaging.version import Version

from stack_intel import launcher, template_snapshots, wiring_git, wiring_json
from stack_intel.launcher import Launcher

RC6 = "0.3.0rc6"
NOW = Launcher("3.15")


def versions() -> list[str]:
    return template_snapshots.versions(template_snapshots.DIRECTORY)


def snapshot_entries(version: str) -> dict[str, object]:
    path = template_snapshots.DIRECTORY / version / template_snapshots.ENTRIES
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot_workflow(version: str) -> str:
    return (template_snapshots.DIRECTORY / version / template_snapshots.WORKFLOW).read_text(encoding="utf-8")


def test_the_newest_snapshot_is_what_init_writes_now(tmp_path: Path) -> None:
    newest = versions()[-1]
    written = write_template_snapshot(tmp_path, newest)
    fix = (
        f"a template differs from templates/{newest}: write the snapshot of the release that ships the change: "
        "uv run python tests/test_templates.py <version>"
    )
    for name in (
        template_snapshots.ENTRIES,
        template_snapshots.WORKFLOW,
        template_snapshots.LEFTHOOK,
        template_snapshots.SCRIPT,
        template_snapshots.MCP_SCRIPT,
    ):
        assert (template_snapshots.DIRECTORY / newest / name).read_text(encoding="utf-8") == (written / name).read_text(
            encoding="utf-8"
        ), fix


def test_every_snapshot_directory_is_a_release_with_its_files() -> None:
    for path in template_snapshots.DIRECTORY.iterdir():
        assert path.is_dir(), f"{path.name}: not a release directory"
        Version(path.name)
        for name in (template_snapshots.ENTRIES, template_snapshots.WORKFLOW, template_snapshots.LEFTHOOK):
            assert (path / name).is_file(), f"{path.name}/{name} is missing"


@pytest.mark.parametrize("version", versions())
def test_every_entry_a_release_wrote_is_known(version: str) -> None:
    for kind, value in snapshot_entries(version).items():
        if kind == wiring_git.PRE_COMMIT_KIND:
            assert wiring_git.pre_commit_state(value, NOW) is not None, f"{version}: its {kind} entry reads as edited"
            continue
        assert kind in wiring_json.TEMPLATES, f"{version}: init no longer knows the {kind} entry"
        assert wiring_json.template_state(kind, value) is not None, f"{version}: its {kind} entry reads as edited"


def workflow_variants(version: str) -> dict[str, str]:
    """The workflow ``version`` wrote, on ``main``, on another branch and with no ``push``."""
    text = snapshot_workflow(version)
    block = f"  push:\n    branches: [{template_snapshots.WORKFLOW_BRANCH}]\n"
    assert block in text
    return {
        "main": text,
        "trunk": text.replace(block, "  push:\n    branches: [trunk]\n"),
        "quoted": text.replace(block, '  push:\n    branches: ["yes"]\n'),
        "no push": text.replace(block, ""),
    }


@pytest.mark.parametrize("version", versions())
def test_every_workflow_a_release_wrote_is_known(version: str) -> None:
    for name, text in workflow_variants(version).items():
        assert wiring_git._earlier(launcher.move(text, NOW), NOW), f"{version}, {name}: reads as edited"


def test_earlier_workflows_stay_known_when_the_push_block_is_written_another_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        wiring_git, "_branches", lambda branch: "" if branch is None else f"  push:\n    branches:\n      - {branch}\n"
    )
    for name, text in workflow_variants(RC6).items():
        assert wiring_git._earlier(launcher.move(text, NOW), NOW), f"{name}: reads as edited"


@pytest.mark.parametrize("branch", ["main", "trunk", None])
def test_rc6s_workflow_is_an_earlier_form(branch: str | None) -> None:
    text = workflow_variants(RC6)["no push" if branch is None else branch]
    assert launcher.move(text, NOW) != wiring_git.workflow_text(NOW, branch)
    assert wiring_git._earlier(launcher.move(text, NOW), NOW)


# Every rc6 line that starts stack-intel has another shape now; the subagent hook, which prints the card, is today's.
RC6_STATES = {"SubagentStart": "current"}


@pytest.mark.parametrize("kind", wiring_json.TEMPLATES)
def test_rc6s_entries_read_as_earlier_where_their_shape_changed(kind: str) -> None:
    assert wiring_json.template_state(kind, snapshot_entries(RC6)[kind]) == RC6_STATES.get(kind, "earlier")


def test_an_entry_a_release_wrote_before_reads_as_earlier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def old_stop(at: Launcher) -> dict[str, object]:
        return {"hooks": [{"type": "command", "command": at.hook("hook stop"), "timeout": 30}]}

    earlier_release(monkeypatch, tmp_path, "0.2.0", {"Stop": old_stop(Launcher())})
    assert wiring_json.template_state("Stop", old_stop(Launcher("3.15"))) == "earlier"
    assert wiring_json.template_state("Stop", wiring_json.TEMPLATES["Stop"](NOW)) == "current"


def test_an_entry_no_release_wrote_reads_as_edited() -> None:
    stop = wiring_json.TEMPLATES["Stop"](NOW)
    assert isinstance(stop, dict)
    assert wiring_json.template_state("Stop", {**stop, "matcher": "*"}) is None


def test_a_workflow_no_release_wrote_is_not_earlier() -> None:
    edited = wiring_git.workflow_text(NOW, "main").replace("ubuntu-latest", "self-hosted")
    assert not wiring_git._earlier(edited, NOW)


def test_a_push_on_several_branches_is_not_read_as_a_template() -> None:
    several = wiring_git.workflow_text(NOW, "main").replace("branches: [main]", "branches: [main, dev]")
    assert not wiring_git._earlier(several, NOW)


@pytest.mark.parametrize(
    ("shown", "earlier"),
    [
        ("main", True),
        ('"main"', False),
        ('"yes"', True),
        ("fé", True),
        ('"fé"', False),
        ('"f\\u00e9 x"', True),
        ('"fé x"', False),
    ],
    ids=["bare", "quoted-plain", "yaml-bool", "bare-unicode", "quoted-unicode", "escaped", "raw-unicode"],
)
def test_a_push_branch_reads_as_written_only_in_the_form_releases_wrote(shown: str, earlier: bool) -> None:
    text = wiring_git.workflow_text(NOW, "main").replace("branches: [main]", f"branches: [{shown}]")
    assert wiring_git._earlier(text, NOW) is earlier


if __name__ == "__main__":
    print(write_template_snapshot(template_snapshots.DIRECTORY, sys.argv[1]))
