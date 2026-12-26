"""When a push to main leaves the Linux suites out: only for a tree a pull request's run passed them on."""

from __future__ import annotations

import importlib.util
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
