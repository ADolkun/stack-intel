"""Which pull requests ci.yml gives the whole matrix, and that no run without it can merge: a gate that did not run must
not report the name the main ruleset requires, since GitHub counts a skipped required check as passed. A replaced or
closed run holds no machine."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW: dict[Any, Any] = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
JOBS: dict[str, Any] = WORKFLOW["jobs"]
# The suite each gate of a variant stands for, and the check the main ruleset requires of it.
VARIANTS = {
    "test-python315": ("suite-python315", "test (ubuntu-latest, Python 3.15)"),
    "test-fastapi-copy": ("suite-fastapi-copy", "test (ubuntu-latest, FastAPI copy model)"),
    "test-node24": ("suite-node24", "test (ubuntu-latest, Node 24)"),
    "test-bun": ("suite-bun", "test (ubuntu-latest, Bun 1.4.5 without Node)"),
}
# Every check the main ruleset requires.
REQUIRED = {
    "lint",
    "test (ubuntu-latest)",
    "test (macos-latest)",
    "wheel (ubuntu-latest)",
    "wheel (macos-latest)",
    *(required for _, required in VARIANTS.values()),
}
OWN = {"author": "Owner", "head_repo": "Owner/repo", "head_ref": "fix/one", "labels": list[str]()}


def full(event: str, pull: dict[str, object], *, proven: str = "") -> bool:
    """A variant suite's `if`, evaluated over the context values it uses."""
    given: dict[str, Any] = {**OWN, **pull}
    values = {
        "!cancelled()": True,
        "needs.linux-proof.outputs.proven": proven,
        "github.event_name": event,
        "github.head_ref": given["head_ref"] if event == "pull_request" else "",
        "github.event.pull_request.labels.*.name": given["labels"],
        "github.event.pull_request.user.login": given["author"],
        "github.event.pull_request.head.repo.full_name": given["head_repo"],
        "github.repository_owner": "Owner",
        "github.repository": "Owner/repo",
    }
    expression = JOBS["suite-python315"]["if"].removeprefix("${{").removesuffix("}}")
    names = "|".join(re.escape(name) for name in sorted(values, key=len, reverse=True))
    expression = re.sub(names, lambda found: repr(values[found[0]]), expression)
    functions = {
        "startsWith": lambda text, start: text.startswith(start),
        "contains": lambda held, item: item in held,
    }
    return bool(eval(expression.replace("||", " or ").replace("&&", " and ").strip(), {"__builtins__": {}}, functions))  # noqa: S307 -- our own


@pytest.mark.parametrize(
    ("event", "pull"),
    [
        ("push", {}),
        ("workflow_dispatch", {}),
        ("pull_request", {"head_ref": "land/reviewed-9"}),
        ("pull_request", {"head_ref": "chore/release-1.2.3"}),
        ("pull_request", {"labels": ["bug", "full-ci"]}),
        ("pull_request", {"author": "dependabot[bot]"}),
        ("pull_request", {"author": "stranger", "head_repo": "stranger/repo"}),
        ("pull_request", {"head_repo": "stranger/repo"}),
    ],
)
def test_the_whole_matrix_runs_where_a_change_can_be_merged_or_has_been(event: str, pull: dict[str, object]) -> None:
    assert full(event, pull)


@pytest.mark.parametrize(
    "pull", [{}, {"head_ref": "docs/land/notes"}, {"head_ref": "fix/release-notes", "labels": ["full"]}]
)
def test_the_owners_other_pull_requests_run_the_short_set(pull: dict[str, object]) -> None:
    assert not full("pull_request", pull)


def test_every_variant_is_left_out_by_the_same_condition_and_the_short_set_by_none() -> None:
    conditions = {JOBS[suite]["if"] for suite, _ in VARIANTS.values()}

    assert len(conditions) == 1
    for name in ("lint", "wheel"):
        assert "if" not in JOBS[name]
    assert JOBS["suite"]["if"] == "${{ !cancelled() && needs.linux-proof.outputs.proven != 'true' }}"


@pytest.mark.parametrize(("gate", "variant"), VARIANTS.items())
def test_a_gate_of_a_variant_left_out_does_not_report_the_required_check(gate: str, variant: tuple[str, str]) -> None:
    suite, required = variant
    job = JOBS[gate]
    ran = f"needs.{suite}.result != 'skipped'"

    # Skipped, it must not bear the required name: GitHub would count it as passed.
    assert job["if"] == f"${{{{ !cancelled() && {ran} }}}}"
    name = re.fullmatch(r"\$\{\{ (.+) && '([^']+)' \|\| '([^']+)' \}\}", job["name"])
    assert name, job["name"]
    assert (name[1], name[2]) == (ran, required)
    assert name[3] not in REQUIRED


def test_adding_the_label_starts_a_run_that_cancels_none() -> None:
    # `on` is YAML 1.1's true.
    assert set(WORKFLOW[True]["pull_request"]["types"]) == {"opened", "synchronize", "reopened", "labeled"}
    assert WORKFLOW["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' && github.event.action != 'labeled' }}"
    )
    updates = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))["updates"]
    assert [update["labels"] for update in updates] == [[]] * len(updates)


# The required checks that a job with an `if` could report, skipped.
GATES = {
    "test": "test (ubuntu-latest)",
    "test-macos-gate": "test (macos-latest)",
    "wheel-macos-gate": "wheel (macos-latest)",
    **{gate: required for gate, (_, required) in VARIANTS.items()},
}


@pytest.mark.parametrize(("gate", "required"), GATES.items())
def test_a_gate_of_a_cancelled_run_takes_no_machine_and_reports_no_required_check(gate: str, required: str) -> None:
    job = JOBS[gate]

    assert job["if"].startswith("${{ !cancelled()")
    # GitHub leaves a skipped job's name unfilled when the expression reads `needs`.
    assert re.fullmatch(rf"\$\{{\{{ needs\..+ && '{re.escape(required)}' \|\| '[^']+' \}}\}}", job["name"])


def test_no_job_outlives_a_cancelled_run() -> None:
    assert [name for name, job in JOBS.items() if "always()" in job.get("if", "")] == []


def test_a_closed_pull_request_cancels_its_run_with_no_job_of_its_own() -> None:
    closed = yaml.safe_load((ROOT / ".github/workflows/closed.yml").read_text(encoding="utf-8"))

    assert closed[True] == {"pull_request": {"types": ["closed"]}}
    number = "${{ github.event.pull_request.number }}"
    assert closed["concurrency"] == {"group": f"{WORKFLOW['name']}-{number}", "cancel-in-progress": True}
    assert WORKFLOW["concurrency"]["group"].startswith("${{ github.workflow }}-")
    assert [job["if"] for job in closed["jobs"].values()] == ["github.event.action != 'closed'"]
    assert not {job["name"] for job in closed["jobs"].values()} & REQUIRED


def test_a_push_leaves_out_only_a_proven_tree() -> None:
    assert not full("push", {}, proven="true")
    assert full("push", {}, proven="false")
    assert JOBS["linux-proof"]["if"] == "github.event_name == 'push'"
    assert JOBS["linux-proof"]["permissions"] == {"contents": "read", "actions": "read"}


def test_the_proof_asks_for_every_linux_check_the_ruleset_requires() -> None:
    script = (ROOT / "scripts/linux_proven.py").read_text(encoding="utf-8")

    for required in REQUIRED:
        assert (f'"{required}",' in script) is required.startswith("test (ubuntu")


def test_a_pull_request_records_the_tree_it_tests() -> None:
    steps = JOBS["lint"]["steps"]
    record = next(step for step in steps if step.get("id") == "tree")
    upload = steps[steps.index(record) + 1]

    assert record["if"] == upload["if"] == "github.event_name == 'pull_request'"
    assert "HEAD^{tree}" in record["run"]
    assert upload["with"]["name"] == "tree-${{ steps.tree.outputs.sha }}"


def test_nothing_about_the_proof_turns_a_run_red() -> None:
    steps = JOBS["linux-proof"]["steps"]
    assert all(step["continue-on-error"] for step in steps)
    assert steps[-1]["timeout-minutes"] < JOBS["linux-proof"]["timeout-minutes"]

    (upload,) = [step for step in JOBS["lint"]["steps"] if str(step.get("with", {}).get("name")).startswith("tree-")]
    assert upload["continue-on-error"]
