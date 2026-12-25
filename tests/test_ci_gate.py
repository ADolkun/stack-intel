"""The macOS gates of ci.yml, the two the main ruleset requires and `macOS tests`: they run the workflow's own script, with the values
GitHub would give it for each kind of run."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
JOBS: dict[str, Any] = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
GATES = ("test-macos-gate", "wheel-macos-gate")

# Event, pull request author, head repository, and whether GitHub gives it a Mac.
RUNS = {
    "owner": ("pull_request", "Owner", "Owner/repo", False),
    "dependabot": ("pull_request", "dependabot[bot]", "Owner/repo", True),
    "fork": ("pull_request", "stranger", "stranger/repo", True),
    "owner-from-a-fork": ("pull_request", "Owner", "stranger/repo", True),
    "push": ("push", "", "", True),
    "dispatch": ("workflow_dispatch", "", "", True),
}


def wanted(run: str) -> bool:
    """`mac`'s `if`, evaluated: it uses only `||`, `!=` and these context values."""
    event, author, head, _ = RUNS[run]
    values = {
        "github.event_name": event,
        "github.event.pull_request.user.login": author,
        "github.event.pull_request.head.repo.full_name": head,
        "github.repository_owner": "Owner",
        "github.repository": "Owner/repo",
    }
    expression = JOBS["mac"]["if"].removeprefix("${{").removesuffix("}}").strip()
    for name in sorted(values, key=len, reverse=True):
        expression = expression.replace(name, repr(values[name]))
    terms = [re.fullmatch(r"\s*'([^']*)' != '([^']*)'\s*", term) for term in expression.split("||")]
    assert all(terms), expression
    return any(term[1] != term[2] for term in terms if term)


@pytest.mark.parametrize("run", RUNS)
def test_a_github_mac_is_wanted_for_all_but_the_owners_own_pull_request(run: str) -> None:
    assert wanted(run) is RUNS[run][3]


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "abandoned", "skipped"])
@pytest.mark.parametrize("run", RUNS)
@pytest.mark.parametrize("gate", GATES)
def test_a_gate_passes_only_on_success_or_a_mac_left_out_on_purpose(gate: str, run: str, result: str) -> None:
    script = JOBS[gate]["steps"][0]["run"]
    env = {"RESULT": result, "WANTED": str(wanted(run)).lower()}

    done = subprocess.run(["/bin/sh", "-ec", script], env=env, capture_output=True, text=True, check=False)

    passes = result == "success" or (result == "skipped" and not RUNS[run][3])
    assert (done.returncode == 0) is passes
    # ci_wait.py, outside this repository, matches this sentence to re-run a job that got no runner.
    lost = "::error::A macOS job was cancelled or got no runner; the gate failed only because of that."
    assert (lost in done.stdout) is (result in {"cancelled", "abandoned"})


def test_the_gates_run_always_and_read_the_condition_of_the_job() -> None:
    assert JOBS["test-macos-gate"]["needs"] == ["test-macos", "mac"]
    assert JOBS["wheel-macos-gate"]["needs"] == "mac"
    for gate in GATES:
        assert JOBS[gate]["if"] == "${{ always() }}"
        assert JOBS[gate]["env"]["WANTED"] == JOBS["mac"]["if"]
    assert JOBS["wheel-macos-gate"]["env"]["RESULT"] == "${{ needs.mac.result }}"
    assert JOBS["test-macos-gate"]["env"]["RESULT"] == (
        "${{ github.event_name == 'pull_request' && needs.mac.result || needs.test-macos.result }}"
    )
    assert JOBS["test-macos"]["if"] == "github.event_name != 'pull_request'"


RESULTS = ("success", "failure", "cancelled", "abandoned", "skipped", "")


@pytest.mark.parametrize("mac", RESULTS)
@pytest.mark.parametrize("suite", [*RESULTS, "not-run"])
def test_macos_tests_passes_only_when_every_job_on_a_github_mac_did(suite: str, mac: str) -> None:
    script = JOBS["macos-tests"]["steps"][0]["run"]

    done = subprocess.run(
        ["/bin/sh", "-ec", script], env={"SUITE": suite, "MAC": mac}, capture_output=True, check=False
    )

    assert (done.returncode == 0) is (mac == "success" and suite in {"success", "not-run"})


def test_macos_tests_reads_every_job_on_a_github_mac_and_runs_only_where_one_is_wanted() -> None:
    job = JOBS["macos-tests"]
    condition = JOBS["mac"]["if"].removeprefix("${{").removesuffix("}}").strip()

    # pr_land.py looks for this name.
    assert job["name"] == "macOS tests"
    assert job["if"] == f"${{{{ always() && ({condition}) }}}}"
    assert set(job["needs"]) == {name for name, each in JOBS.items() if each["runs-on"] == "macos-latest"}
    assert job["env"] == {
        "SUITE": "${{ github.event_name == 'pull_request' && 'not-run' || needs.test-macos.result }}",
        "MAC": "${{ needs.mac.result }}",
    }


def test_the_local_macos_job_builds_with_the_uv_that_ci_and_a_release_use() -> None:
    local = re.findall(r"--with uv==([\d.]+) sh scripts/macos_check\.sh", (ROOT / "lefthook.yml").read_text("utf-8"))
    release = (ROOT / ".github/workflows/release.yml").read_text("utf-8")
    pinned = {step["with"]["version"] for step in JOBS["mac"]["steps"] if "version" in step.get("with", {})}

    assert set(local) == pinned == set(re.findall(r'^\s+version: "([\d.]+)"', release, re.MULTILINE))
