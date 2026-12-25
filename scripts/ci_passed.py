# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Refuse to release a commit that CI has not passed on. release.yml runs it on a tag, before it builds.

    uv run --no-project scripts/ci_passed.py COMMIT

COMMIT is the full SHA. Exit status 0 when a run of ci.yml on it succeeded with the whole macOS suite and the macOS
wheel; otherwise 1, naming what is missing or red in the newest run. A pull request's run does not count: GitHub lists
it under the branch head but it tests that head merged into the base. It reads GitHub with `gh`, and fails when it
cannot.
"""

import json
import subprocess
import sys
from collections.abc import Callable
from typing import Any, TypedDict

REPOSITORY = "ADolkun/stack-intel"
WORKFLOW = "ci.yml"
# The events whose runs check out the commit they are listed under.
OWN_TREE = ("push", "workflow_dispatch")
# A run can succeed with these skipped, and a pull request gets only part of the suite on macOS.
MACOS_JOBS = ("macOS suite (1)", "macOS suite (2)", "macOS wheel")


class Run(TypedDict):
    id: int
    event: str
    status: str
    conclusion: str | None
    created_at: str


class Job(TypedDict):
    name: str
    status: str
    conclusion: str | None


def _macos_lacking(jobs: list[Job]) -> list[str]:
    state = {job["name"]: job["conclusion"] or job["status"] for job in jobs}
    return [f"  {name}: {state.get(name, 'missing')}" for name in MACOS_JOBS if state.get(name) != "success"]


def refusal(commit: str, runs: list[Run], jobs_of: Callable[[int], list[Job]]) -> str | None:
    runs = [run for run in runs if run["event"] in OWN_TREE]
    if any(run["conclusion"] == "success" and not _macos_lacking(jobs_of(run["id"])) for run in runs):
        return None
    again = (
        f"Once CI passes on this commit, re-run this job. To start CI on it: `gh workflow run {WORKFLOW} --ref <tag>`."
    )
    if not runs:
        return f"CI is missing: {WORKFLOW} has no push or workflow_dispatch run on {commit}.\n{again}"
    newest = max(runs, key=lambda run: run["created_at"])
    listed = jobs_of(newest["id"])
    jobs = [
        f"  {job['name']}: {job['conclusion'] or job['status']}"
        for job in listed
        if job["name"] not in MACOS_JOBS and job["conclusion"] not in ("success", "skipped")
    ]
    jobs += _macos_lacking(listed)
    state = newest["conclusion"] or newest["status"]
    return "\n".join([f"CI has not passed on {commit}: {WORKFLOW} run {newest['id']} is {state}.", *jobs, again])


def _actions(path: str) -> dict[str, Any]:
    command = ["gh", "api", f"repos/{REPOSITORY}/actions/{path}"]
    return json.loads(subprocess.run(command, stdout=subprocess.PIPE, text=True, check=True).stdout)


def main() -> int:
    commit = sys.argv[1]
    runs = _actions(f"workflows/{WORKFLOW}/runs?head_sha={commit}&per_page=100")["workflow_runs"]
    message = refusal(commit, runs, lambda run: _actions(f"runs/{run}/jobs?per_page=100")["jobs"])
    print(message or f"CI passed on {commit}.")
    return 1 if message else 0


if __name__ == "__main__":
    sys.exit(main())
