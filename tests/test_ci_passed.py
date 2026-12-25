"""The rule release.yml holds a tag to, on the runs and jobs GitHub listed for two commits of main, with the macOS
jobs under the names ci.yml gives them now."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
RECORDED = ROOT / "tests" / "ci_runs"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_passed", ROOT / "scripts" / "ci_passed.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ci_passed = _load()


def _refusal(recorded: str) -> str | None:
    data = json.loads((RECORDED / f"{recorded}.json").read_text(encoding="utf-8"))
    return ci_passed.refusal(data["commit"], data["runs"], lambda run: data["jobs"][str(run)])


def test_a_commit_with_a_successful_run_is_released() -> None:
    assert _refusal("green") is None


def test_a_red_commit_is_refused_and_its_red_checks_are_named() -> None:
    refusal = _refusal("red")
    assert refusal is not None
    assert "is failure." in refusal
    assert "  test (macos-latest): failure" in refusal
    assert "  macOS suite (1): cancelled" in refusal
    assert "  macOS wheel: cancelled" in refusal
    assert "lint" not in refusal


def _run(number: int, conclusion: str | None, status: str = "completed", event: str = "push") -> dict[str, object]:
    created = f"2026-01-0{number}T00:00:00Z"
    return {"id": number, "event": event, "status": status, "conclusion": conclusion, "created_at": created}


@pytest.mark.parametrize(
    ("runs", "jobs", "said"),
    [
        pytest.param([], [], ["CI is missing: ci.yml has no push or workflow_dispatch run on abc."], id="no-run"),
        pytest.param(
            [_run(1, "success", event="pull_request")],
            [],
            ["CI is missing", "gh workflow run ci.yml --ref <tag>"],
            id="only-a-pull-request-run",
        ),
        pytest.param(
            [_run(1, None, "in_progress")],
            [{"name": "lint", "status": "in_progress", "conclusion": None}],
            ["run 1 is in_progress.", "  lint: in_progress"],
            id="not-finished",
        ),
        pytest.param([_run(1, "cancelled")], [], ["run 1 is cancelled."], id="cancelled-before-a-job"),
        pytest.param([_run(2, "failure"), _run(1, "cancelled")], [], ["run 2 is failure."], id="newest-run"),
    ],
)
def test_a_commit_without_a_successful_run_is_refused(
    runs: list[dict[str, object]], jobs: list[dict[str, object]], said: list[str]
) -> None:
    refusal = ci_passed.refusal("abc", runs, lambda _: jobs)
    assert refusal is not None
    for words in said:
        assert words in refusal


def _macos(**states: str) -> list[dict[str, object]]:
    """The macOS jobs of a run, all passed but those ``states`` names as ``first``, ``second`` or ``wheel``."""
    return [
        {"name": name, "status": "completed", "conclusion": states.get(short, "success")}
        for short, name in zip(("first", "second", "wheel"), ci_passed.MACOS_JOBS, strict=True)
    ]


def test_a_successful_run_counts_beside_a_newer_red_one() -> None:
    assert ci_passed.refusal("abc", [_run(2, "failure"), _run(1, "success")], lambda _: _macos()) is None


def test_a_run_started_by_hand_counts() -> None:
    assert ci_passed.refusal("abc", [_run(1, "success", event="workflow_dispatch")], lambda _: _macos()) is None


@pytest.mark.parametrize(
    ("jobs", "said"),
    [
        pytest.param(_macos(first="cancelled"), "  macOS suite (1): cancelled", id="a-shard-cancelled"),
        pytest.param(_macos(first="skipped", second="skipped"), "  macOS suite (2): skipped", id="shards-skipped"),
        pytest.param(_macos(wheel="skipped"), "  macOS wheel: skipped", id="wheel-skipped"),
        # A pull request's jobs: only the one that runs the system-dependent tests and the wheel steps.
        pytest.param(_macos()[2:], "  macOS suite (1): missing", id="reduced"),
        pytest.param([], "  macOS wheel: missing", id="no-macos-job"),
    ],
)
def test_a_successful_run_without_the_whole_macos_suite_is_refused(jobs: list[dict[str, object]], said: str) -> None:
    refusal = ci_passed.refusal("abc", [_run(1, "success")], lambda _: jobs)
    assert refusal is not None
    assert "run 1 is success." in refusal
    assert said in refusal


def test_an_older_whole_run_counts_beside_a_newer_reduced_one() -> None:
    runs = [_run(2, "success"), _run(1, "success")]
    assert ci_passed.refusal("abc", runs, lambda run: [] if run != 1 else _macos()) is None


def test_the_macos_jobs_asked_for_are_the_ones_ci_yml_runs() -> None:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    suite = [f"{jobs['test-macos']['name']} ({shard})" for shard in jobs["test-macos"]["strategy"]["matrix"]["shard"]]
    assert (*suite, jobs["mac"]["name"]) == ci_passed.MACOS_JOBS


def test_ci_yml_builds_the_wheel_with_the_uv_release_yml_releases_with() -> None:
    workflows = ROOT / ".github" / "workflows"
    release = yaml.safe_load((workflows / "release.yml").read_text(encoding="utf-8"))["jobs"]
    wheel = yaml.safe_load((workflows / "ci.yml").read_text(encoding="utf-8"))["jobs"]["wheel"]
    pins = [
        step.get("with", {}).get("version")
        for job in (*release.values(), wheel)
        for step in job["steps"]
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert len(pins) == 3
    assert len(set(pins)) == 1, pins
    assert pins[0], pins


def test_release_yml_asks_before_it_builds_a_tag() -> None:
    workflows = ROOT / ".github" / "workflows"
    assert (workflows / ci_passed.WORKFLOW).is_file()
    build = yaml.safe_load((workflows / "release.yml").read_text(encoding="utf-8"))["jobs"]["build"]
    assert build["permissions"]["actions"] == "read"
    commands = [step.get("run", "") for step in build["steps"]]
    (check,) = [number for number, command in enumerate(commands) if "scripts/ci_passed.py" in command]
    (builds,) = [number for number, command in enumerate(commands) if "scripts/build_locked.py" in command]
    assert check < builds
    assert build["steps"][check]["if"] == "github.ref_type == 'tag'"
    assert "continue-on-error" not in build["steps"][check]
