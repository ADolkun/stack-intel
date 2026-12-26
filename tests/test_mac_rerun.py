"""rerun-missing-mac.yml starts a job again when GitHub had no Mac for it, and only then: its script runs on canned
answers of `gh`, with the names that ci.yml gives its gates."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import unavailable

WORKFLOWS: dict[str, Any] = {
    path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
    for path in (Path(__file__).resolve().parent.parent / ".github" / "workflows").glob("*.yml")
}
CI = WORKFLOWS["ci.yml"]["jobs"]
RERUN = WORKFLOWS["rerun-missing-mac.yml"]
STEP = RERUN["jobs"]["rerun"]["steps"][0]

NO_MAC = "The job was not acquired by Runner of type hosted even after multiple attempts"
SUPERSEDED = "Canceling since a higher priority waiting request for macos-suite-1-refs/heads/main exists"
STOPPED = "The run was canceled by @owner."
TIMED_OUT = "The job has exceeded the maximum execution time of 50m0s"
SHA = "a" * 40
NEWER = "b" * 40

type Json = dict[str, object]


def job(name: str, label: str, conclusion: str, *bad_steps: str, number: int = 8) -> Json:
    steps = [{"name": "Set up job", "conclusion": "success"}]
    steps += [{"name": step, "conclusion": conclusion} for step in bad_steps]
    return {"id": number, "name": name, "labels": [label], "conclusion": conclusion, "steps": steps}


def gate(key: str, conclusion: str, *bad_steps: str) -> Json:
    """A macOS gate of ci.yml under its job name; `bad_steps` index its steps."""
    steps = [CI[key]["steps"][int(index)]["name"] for index in bad_steps]
    name = re.search(r"&& '([^']+)'", CI[key]["name"])
    assert name
    return job(name[1], "ubuntu-latest", conclusion, *steps)


def mac(conclusion: str = "cancelled", *bad_steps: str, number: int = 7) -> Json:
    return job("macOS wheel", "macos-latest", conclusion, *bad_steps, number=number)


def pull(state: str = "open", author: str = "dependabot[bot]", head: str = SHA) -> Json:
    return {"state": state, "user": {"login": author}, "head": {"sha": head}}


MAC = mac()
CHECK = job("lint", "ubuntu-latest", "success")
LEFT_OUT = job("not run: Python 3.14", "ubuntu-latest", "skipped")
# How a push to main ends: one gate's `never-came` step cancels the run, and the others are cancelled with it.
CANCELLING = gate("macos-tests", "cancelled", "0")
CUT_OFF = gate("test-macos-gate", "cancelled")
UNFILLED = job(CI["wheel-macos-gate"]["name"], "ubuntu-latest", "cancelled")
FAILED_GATES = [gate("test-macos-gate", "failure", "1"), gate("macos-tests", "failure", "1")]


def run_script(
    tmp_path: Path,
    jobs: list[Json],
    *,
    notes: dict[int, str] | None = None,
    head: str = SHA,
    pulls: list[Json] | None = None,
    attempt: int = 1,
    refused_as: str | None = None,
    latest: int | None = None,
    status: str = "completed",
    unanswered: str | None = None,
    **run_env: str,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Run the workflow's script, on a cancelled push unless `conclusion` or `event` says otherwise; also say whether it
    asked for the re-run."""
    jq = shutil.which("jq")
    bash = shutil.which("bash")
    if jq is None or bash is None:
        unavailable("jq or bash is not on PATH")
    answers: dict[str, object] = {
        f"actions/runs/5/attempts/{attempt}/jobs": {"jobs": jobs},
        "actions/runs/5": {"run_attempt": latest or attempt, "status": status},
        "commits/heads/main": {"sha": head},
        f"commits/{SHA}/pulls": pulls or [],
    }
    for number, note in (notes or {7: NO_MAC}).items():
        messages = [{"message": "Due to capacity constraints"}, {"message": note}]
        answers[f"check-runs/{number}/annotations"] = messages
    if unanswered:
        del answers[unanswered]
    for path, answer in answers.items():
        file = tmp_path / "repos/owner/repo" / path / "answer.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(answer), encoding="utf-8")
    calls = tmp_path / "calls"
    gh = tmp_path / "gh"
    run = tmp_path / "repos/owner/repo/actions/runs/5/answer.json"
    # What the run reads as once GitHub has refused the re-run; an empty status stands for no answer.
    refusal = ""
    if refused_as == "":
        refusal = f'rm "{run}"; '
    elif refused_as:
        refusal = f"""echo '{{"status": "{refused_as}"}}' >"{run}"; """
    # The script's own filters, on those answers: `gh api [--paginate] PATH --jq FILTER`.
    gh.write_text(
        f"""#!/bin/sh
if [ "$1" = run ]; then echo "$*" >> "{calls}"; {refusal}exit {0 if refused_as is None else 1}; fi
[ "$2" != --paginate ] || shift
"{jq}" -r "$4" "{tmp_path}/$2/answer.json" || exit 1
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GH_REPO": "owner/repo",
        "RUN": "5",
        "ATTEMPT": str(attempt),
        "EVENT": "push",
        "CONCLUSION": "cancelled",
        "SHA": SHA,
        "MAX_ATTEMPTS": str(STEP["env"]["MAX_ATTEMPTS"]),
        **{name.upper(): value for name, value in run_env.items()},
    }

    done = subprocess.run([bash, "-e", "-c", STEP["run"]], env=env, check=False, capture_output=True, text=True)

    called = calls.read_text(encoding="utf-8") if calls.exists() else ""
    assert called in {"", "run rerun 5 --failed\n"}
    return done, bool(called)


def reruns(tmp_path: Path, jobs: list[Json], **given: Any) -> bool:
    done, rerun = run_script(tmp_path, jobs, **given)
    assert done.returncode == 0, done.stdout + done.stderr
    return rerun


@pytest.mark.parametrize(
    ("jobs", "conclusion"),
    [
        pytest.param([CHECK, LEFT_OUT, MAC, CANCELLING, CUT_OFF], "cancelled", id="cancelled-by-a-gate"),
        pytest.param([CHECK, MAC, CANCELLING, UNFILLED], "cancelled", id="a-gate-listed-by-its-expression"),
        pytest.param([CHECK, MAC, *FAILED_GATES], "failure", id="failed-gates"),
    ],
)
def test_a_missing_mac_alone_is_rerun(tmp_path: Path, jobs: list[Json], conclusion: str) -> None:
    assert reruns(tmp_path, jobs, conclusion=conclusion)


@pytest.mark.parametrize(
    ("jobs", "notes", "conclusion"),
    [
        pytest.param(
            [job("lint", "ubuntu-latest", "failure", "Check"), MAC, CANCELLING], None, "failure", id="a-fault-beside-it"
        ),
        pytest.param([job("suite", "ubuntu-latest", "cancelled"), MAC, CANCELLING], None, "cancelled", id="linux-cut"),
        pytest.param([job("test (ubuntu-latest)", "ubuntu-latest", "failure"), MAC], None, "failure", id="linux-gate"),
        pytest.param(
            [job("macOS tests", "ubuntu-latest", "failure", "Set up job"), MAC], None, "failure", id="a-gate-step-broke"
        ),
        pytest.param(
            [mac("failure", "Run the tests"), *FAILED_GATES], {7: "exit code 1"}, "failure", id="a-mac-job-failed"
        ),
        pytest.param([mac("cancelled", "Run the tests"), *FAILED_GATES], {7: TIMED_OUT}, "failure", id="timed-out"),
        pytest.param(
            [MAC, mac("cancelled", number=9), *FAILED_GATES],
            {7: NO_MAC, 9: SUPERSEDED},
            "failure",
            id="one-mac-job-cancelled",
        ),
        pytest.param([MAC, CUT_OFF], {7: STOPPED}, "cancelled", id="stopped-by-a-person"),
        pytest.param([CHECK, MAC, CUT_OFF], None, "cancelled", id="cancelled-and-not-by-a-gate"),
        pytest.param([job("macOS wheel", "macos-latest", "skipped"), *FAILED_GATES], None, "failure", id="no-mac-job"),
    ],
)
def test_nothing_else_is_rerun(tmp_path: Path, jobs: list[Json], notes: dict[int, str] | None, conclusion: str) -> None:
    assert not reruns(tmp_path, jobs, notes=notes, conclusion=conclusion)


@pytest.mark.parametrize(
    ("pulls", "expected"),
    [
        ([pull()], True),
        ([pull(state="closed")], False),
        ([pull(head=NEWER)], False),
        ([pull(author="somebody")], False),
        ([], False),
    ],
)
def test_a_pull_request_is_rerun_only_while_it_is_dependabots_and_open(
    tmp_path: Path, pulls: list[Json], *, expected: bool
) -> None:
    jobs = [CHECK, MAC, *FAILED_GATES]
    assert reruns(tmp_path, jobs, event="pull_request", conclusion="failure", pulls=pulls) is expected


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_an_older_commit_of_main_is_left_alone(tmp_path: Path, event: str) -> None:
    assert not reruns(tmp_path, [CHECK, MAC, CANCELLING], event=event, head=NEWER)


@pytest.mark.parametrize(("latest", "status"), [(2, "completed"), (2, "in_progress"), (1, "queued")])
def test_a_run_that_somebody_has_started_again_is_left_alone(tmp_path: Path, latest: int, status: str) -> None:
    assert not reruns(tmp_path, [CHECK, MAC, CANCELLING], latest=latest, status=status)


@pytest.mark.parametrize("setup", ["cancelled", None])
def test_a_gate_cut_off_while_it_set_up_is_no_fault(tmp_path: Path, setup: str | None) -> None:
    cut = {**CUT_OFF, "steps": [{"name": "Set up job", "conclusion": setup}]}
    assert reruns(tmp_path, [CHECK, MAC, CANCELLING, cut])


def test_the_tenth_attempt_is_the_last(tmp_path: Path) -> None:
    ninth, ninth_rerun = run_script(tmp_path / "ninth", [CHECK, MAC, CANCELLING], attempt=9)
    tenth, tenth_rerun = run_script(tmp_path / "tenth", [CHECK, MAC, CANCELLING], attempt=10)

    assert (ninth.returncode, ninth_rerun) == (0, True)
    assert (tenth.returncode, tenth_rerun) == (0, False)
    assert "::warning::No Mac came in 10 attempts" in tenth.stdout


@pytest.mark.parametrize(
    ("status", "code"),
    [("queued", 0), ("in_progress", 0), ("completed", 1), pytest.param("", 1, id="the-status-call-fails-too")],
)
def test_a_refused_rerun_fails_unless_somebody_else_started_it(tmp_path: Path, status: str, code: int) -> None:
    done, rerun = run_script(tmp_path, [CHECK, MAC, CANCELLING], refused_as=status)

    assert (done.returncode, rerun) == (code, True), done.stdout + done.stderr


@pytest.mark.parametrize(
    ("unanswered", "event"),
    [
        ("actions/runs/5/attempts/1/jobs", "push"),
        ("actions/runs/5", "push"),
        ("check-runs/7/annotations", "push"),
        ("commits/heads/main", "push"),
        (f"commits/{SHA}/pulls", "pull_request"),
    ],
)
def test_a_lookup_that_fails_is_no_reason_to_end_green(tmp_path: Path, unanswered: str, event: str) -> None:
    jobs = [CHECK, MAC, CANCELLING]
    done, rerun = run_script(tmp_path, jobs, event=event, pulls=[pull()], unanswered=unanswered)

    assert done.returncode != 0, done.stdout
    assert not rerun


# GitHub runs a `workflow_run` file only from main, so a fault around the script would show only after a merge.
def test_it_starts_when_a_ci_run_ends_on_main_or_for_dependabot() -> None:
    # YAML reads the key `on` as true.
    assert RERUN[True] == {
        "workflow_run": {
            "workflows": [WORKFLOWS["ci.yml"]["name"]],
            "types": ["completed"],
            "branches": ["main", "dependabot/**"],
        }
    }
    run = "github.event.workflow_run"
    conclusions = f"{run}.conclusion == 'failure' || {run}.conclusion == 'cancelled'"
    assert RERUN["jobs"]["rerun"]["if"] == conclusions
    assert STEP["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "GH_REPO": "${{ github.repository }}",
        "RUN": f"${{{{ {run}.id }}}}",
        "ATTEMPT": f"${{{{ {run}.run_attempt }}}}",
        "EVENT": f"${{{{ {run}.event }}}}",
        "CONCLUSION": f"${{{{ {run}.conclusion }}}}",
        "SHA": f"${{{{ {run}.head_sha }}}}",
        "MAX_ATTEMPTS": 10,
    }


def test_it_names_every_step_that_a_gate_fails_or_cancels_at() -> None:
    for key in ("test-macos-gate", "wheel-macos-gate", "macos-tests"):
        for step in CI[key]["steps"]:
            assert step["name"] in STEP["run"], step["name"]


def test_it_can_only_rerun_and_checks_nothing_out() -> None:
    assert RERUN["permissions"] == {}
    assert RERUN["jobs"].keys() == {"rerun"}
    assert RERUN["jobs"]["rerun"]["permissions"] == {"actions": "write"}
    assert [step.keys() for step in RERUN["jobs"]["rerun"]["steps"]] == [{"name", "env", "run"}]
