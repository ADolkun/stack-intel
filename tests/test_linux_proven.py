"""When a push to main leaves the Linux suites out: only for a tree a pull request's run passed them on."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/linux_proven.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("linux_proven", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PROVEN = _script()
TREE = "a" * 40


def _api(run: dict[str, Any] | None = None, jobs: dict[str, str] | None = None) -> dict[str, Any]:
    """What GitHub answers where run 7 recorded ``TREE``, with ``run`` and ``jobs`` written over a passing one."""
    passing = {
        "path": ".github/workflows/ci.yml",
        "event": "pull_request",
        "conclusion": "success",
        "head_repository": {"full_name": "ADolkun/stack-intel"},
    }
    ran = dict.fromkeys(PROVEN.GATES, "success") | (jobs or {})
    return {
        f"artifacts?name=tree-{TREE}&per_page=100": {"artifacts": [{"workflow_run": {"id": 7}}]},
        "runs/7": passing | (run or {}),
        "runs/7/jobs?filter=latest&per_page=100": {"jobs": [{"name": n, "conclusion": c} for n, c in ran.items()]},
    }


def _proof(api: dict[str, Any], changed: tuple[str, ...] = ("src/x.py",)) -> int | None:
    return PROVEN.proof(TREE, changed, api.__getitem__)


def test_a_run_that_passed_every_linux_gate_on_the_tree_is_the_proof() -> None:
    assert _proof(_api()) == 7


@pytest.mark.parametrize(
    "run",
    [
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"conclusion": None},
        {"event": "push"},
        {"path": ".github/workflows/other.yml"},
        {"head_repository": {"full_name": "stranger/stack-intel"}},
        {"head_repository": None},
    ],
)
def test_no_other_run_is_a_proof(run: dict[str, Any]) -> None:
    assert _proof(_api(run)) is None


@pytest.mark.parametrize("gate", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("conclusion", ["failure", "skipped", "cancelled"])
def test_every_linux_gate_has_to_have_passed(gate: int, conclusion: str) -> None:
    assert _proof(_api(jobs={PROVEN.GATES[gate]: conclusion})) is None


def test_a_short_run_is_no_proof() -> None:
    api = _api()
    jobs = api["runs/7/jobs?filter=latest&per_page=100"]["jobs"]
    api["runs/7/jobs?filter=latest&per_page=100"] = {"jobs": [j for j in jobs if j["name"] == PROVEN.GATES[0]]}

    assert _proof(api) is None


def test_a_tree_no_run_recorded_is_not_proven() -> None:
    assert _proof({f"artifacts?name=tree-{TREE}&per_page=100": {"artifacts": []}}) is None


@pytest.mark.parametrize("path", ["uv.lock", "pyproject.toml"])
def test_a_push_that_changes_what_the_caches_are_keyed_on_runs_the_suites(path: str) -> None:
    assert _proof(_api(), ("src/x.py", path)) is None


def _raising(*_: str) -> str:
    raise subprocess.CalledProcessError(1, "gh")


@pytest.mark.parametrize(
    ("get", "git", "written"),
    [
        (_api().__getitem__, {"rev-parse": f"{TREE}\n", "diff": "src/x.py\n"}, "proven=true\n"),
        (_api().__getitem__, {"rev-parse": f"{TREE}\n", "diff": "uv.lock\n"}, "proven=false\n"),
        ({}.__getitem__, {"rev-parse": f"{TREE}\n", "diff": ""}, "proven=false\n"),
        (_raising, {"rev-parse": f"{TREE}\n", "diff": ""}, "proven=false\n"),
        (_api().__getitem__, {}, "proven=false\n"),
    ],
    ids=["proven", "caches", "unreadable-answer", "gh-fails", "git-fails"],
)
def test_main_writes_proven_only_for_what_it_read(
    get: Callable[[str], Any], git: dict[str, str], written: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PROVEN, "_actions", get)
    monkeypatch.setattr(PROVEN, "_git", lambda command, *_: git[command] if command in git else _raising())
    monkeypatch.setattr(sys, "argv", ["linux_proven.py", "before"])
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))

    assert PROVEN.main() == 0
    assert (tmp_path / "out").read_text(encoding="utf-8") == written
