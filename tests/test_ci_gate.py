"""The macOS gates of ci.yml, the two the main ruleset requires and `macOS tests`, and the groups that decide which run may
cancel which: they run the workflow's own scripts, with the values GitHub would give them for each kind of run."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import unavailable
from fixture_repo import git_init, hermetic_git

ROOT = Path(__file__).resolve().parent.parent
JOBS: dict[str, Any] = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
GATES = ("test-macos-gate", "wheel-macos-gate")
# A gate runs whatever happened to the jobs it stands for, and not once its run is cancelled: a replaced or closed run
# must hold no machine. A gate skipped so reports no required check (test_ci_scope.py).
UNLESS_CANCELLED = "!cancelled()"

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
    script = JOBS[gate]["steps"][-1]["run"]
    env = {"RESULT": result, "WANTED": str(wanted(run)).lower()}

    done = subprocess.run(["/bin/sh", "-ec", script], env=env, capture_output=True, text=True, check=False)

    passes = result == "success" or (result == "skipped" and not RUNS[run][3])
    assert (done.returncode == 0) is passes
    # ci_wait.py, outside this repository, matches this sentence to re-run a job that got no runner.
    lost = "::error::A macOS job was cancelled or got no runner; the gate failed only because of that."
    assert (lost in done.stdout) is (result in {"cancelled", "abandoned"})


def test_the_gates_run_unless_cancelled_and_read_the_condition_of_the_job() -> None:
    for gate in GATES:
        assert JOBS[gate]["if"] == f"${{{{ {UNLESS_CANCELLED} }}}}"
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
    script = JOBS["macos-tests"]["steps"][-1]["run"]

    done = subprocess.run(
        ["/bin/sh", "-ec", script], env={"SUITE": suite, "MAC": mac}, capture_output=True, check=False
    )

    assert (done.returncode == 0) is (mac == "success" and suite in {"success", "not-run"})


def test_macos_tests_reads_every_job_on_a_github_mac_and_runs_only_where_one_is_wanted() -> None:
    job = JOBS["macos-tests"]
    condition = JOBS["mac"]["if"].removeprefix("${{").removesuffix("}}").strip()

    # pr_land.py looks for this name.
    assert job["name"] == "${{ needs.mac.result && 'macOS tests' || 'cancelled' }}"
    assert job["if"] == f"${{{{ {UNLESS_CANCELLED} && ({condition}) }}}}"
    assert job["env"] == {
        "SUITE": "${{ github.event_name == 'pull_request' && 'not-run' || needs.test-macos.result }}",
        "MAC": "${{ needs.mac.result }}",
    }


def test_every_gate_waits_for_every_other_job_before_it_may_cancel_the_run() -> None:
    reporting = [*GATES, "macos-tests"]
    for name in reporting:
        job = JOBS[name]
        assert set(job["needs"]) == set(JOBS) - set(reporting)
        assert job["permissions"] == {"actions": "write"}
        assert job["steps"][0] == JOBS["test-macos-gate"]["steps"][0]
    assert JOBS["test-macos-gate"]["steps"][0]["if"] == (
        "github.event_name == 'push' && contains(needs.*.result, 'abandoned')"
    )


# A job as GitHub lists it: how it ended, and the runner that ran it.
PASSED = ("success", "GitHub Actions 1")
NEVER_CAME = ("cancelled", "")
RUNNING = (None, "GitHub Actions 2")
LEFT_OUT = ("skipped", "")


@pytest.mark.parametrize(
    ("results", "jobs", "cancels"),
    [
        ("success success abandoned success success", [PASSED, NEVER_CAME, RUNNING, LEFT_OUT], True),
        ("success success success success abandoned", [PASSED, NEVER_CAME, ("cancelled", None)], True),
        # A real fault beside the missing Mac stays red.
        ("success failure abandoned success success", [("failure", "GitHub Actions 3"), NEVER_CAME], False),
        # A matrix can read `abandoned` while another of its shards failed, or hung to its job's limit.
        ("success success abandoned success success", [("failure", "GitHub Actions 3"), NEVER_CAME], False),
        ("success success abandoned success success", [("cancelled", "GitHub Actions 3"), NEVER_CAME], False),
        ("success success abandoned success success", [("timed_out", "GitHub Actions 3"), NEVER_CAME], False),
        ("success cancelled abandoned success success", [PASSED, NEVER_CAME], False),
    ],
)
def test_a_run_is_cancelled_only_when_a_missing_mac_is_all_that_went_wrong(
    results: str, jobs: list[tuple[str | None, str | None]], *, cancels: bool, tmp_path: Path
) -> None:
    jq = shutil.which("jq")
    if jq is None:
        unavailable("jq is not on PATH")
    calls = tmp_path / "calls"
    listed = tmp_path / "jobs.json"
    listed.write_text(json.dumps({"jobs": [{"conclusion": ended, "runner_name": runner} for ended, runner in jobs]}))
    # `gh api <path> --jq <filter>`: the script's own filter, over the jobs of the case.
    stub(tmp_path / "gh", f'case $1 in api) "{jq}" -r "$4" "{listed}" ;; *) echo "$@" >>"{calls}" ;; esac')
    stub(tmp_path / "sleep", ":")
    env = {"PATH": str(tmp_path), "RESULTS": results, "GITHUB_RUN_ID": "7", "GITHUB_REPOSITORY": "owner/repo"}
    script = JOBS["test-macos-gate"]["steps"][0]["run"]

    subprocess.run(["/bin/sh", "-ec", script], env=env, capture_output=True, check=True)

    cancelled = calls.read_text() if calls.exists() else ""
    assert cancelled == ("run cancel 7 --repo owner/repo\n" if cancels else "")


def stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def selection(words: list[str]) -> list[str]:
    """What a `pytest` command selects: its arguments, less those that only say how to run."""
    rest = iter(words[words.index("pytest") + 1 :])
    kept: list[str] = []
    for word in rest:
        if word in {"-n", "--dist"}:
            next(rest)
        elif word == "||":
            break
        elif word != "-q" and not word.startswith("--durations"):
            kept.append(word)
    return kept


def local_check(tmp_path: Path, *, fails: str = "", **extra: str) -> tuple[int, list[list[str]]]:
    """Run scripts/macos_check.sh with stand-ins for its tools, and return its exit code and the commands it started, as
    words. A command that holds ``fails`` fails."""
    calls = tmp_path / "calls"
    record = f'printf "%s\\t" "$@" >>"{calls}"; echo >>"{calls}"; case "$*" in *"${{FAILS:-none}}"*) exit 1 ;; esac'
    stub(tmp_path / "uv", f'set -- "${{STACK_INTEL_TEST_WHEEL_DIR:+wheel}}" uv "$@"; {record}')
    stub(tmp_path / "sh", f'set -- "" sh "$@"; {record}')
    stub(tmp_path / "git", ":")
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "TMPDIR": str(tmp_path), "FAILS": fails, **extra}
    command = ["/bin/sh", str(ROOT / "scripts/macos_check.sh")]
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, check=False)
    return done.returncode, [line.rstrip("\t").split("\t") for line in calls.read_text().splitlines()]


@pytest.mark.parametrize(
    "fails",
    [
        "uv sync",
        "stack-intel setup",
        "os_dependent and not scaling",
        "os_dependent and scaling",
        "build_locked.py",
        "wheel-smoke/smoke.sh",
        "-q tests/test_launch_lines.py",
    ],
)
def test_a_step_that_fails_fails_the_local_macos_job(fails: str, tmp_path: Path) -> None:
    code, ran = local_check(tmp_path, fails=fails)
    started = [" ".join(words) for words in ran]

    assert any(fails in command for command in started), "the script no longer runs this step"
    assert code != 0
    # The scaling tests run after a failed parallel step too, so one failure does not hide the other.
    if fails == "os_dependent and not scaling":
        assert any("os_dependent and scaling" in command for command in started)


@pytest.mark.parametrize("at_push", [False, True])
def test_the_local_macos_job_runs_what_the_github_one_does(*, at_push: bool, tmp_path: Path) -> None:
    steps = JOBS["mac"]["steps"]
    github = "\n".join(step.get("run", "") for step in steps if step.get("if") != "runner.os == 'Linux'")
    code, local = local_check(tmp_path, **({"AT_PUSH": "1"} if at_push else {}))
    assert code == 0

    lines = github.replace("\\\n", " ").splitlines()
    wanted_runs = [selection(words) for line in lines if "pytest" in (words := shlex.split(line, comments=True))]
    # The long one, which a push leaves to landing.
    long = ["-m", "os_dependent and not scaling", "--ignore=tests/test_launch_lines.py"]
    assert long in wanted_runs
    if at_push:
        wanted_runs.remove(long)
    ran = [words for words in local if "pytest" in words]
    assert [selection(words) for words in ran] == wanted_runs
    assert ran[-1][0] == "wheel", "the launch lines need the wheel"
    assert any(step.get("env", {}).get("STACK_INTEL_TEST_WHEEL_DIR") == "dist" for step in steps)
    assert any(word.endswith("/scripts/build_locked.py") for words in local for word in words)
    assert "scripts/build_locked.py" in github
    assert any(words[1:3] == ["sh", ".github/actions/wheel-smoke/smoke.sh"] for words in local)
    assert any(step.get("uses", "").endswith("/actions/wheel-smoke") for step in steps)
    action = (ROOT / ".github/actions/wheel-smoke/action.yml").read_text("utf-8")
    assert 'sh "$GITHUB_ACTION_PATH/smoke.sh"' in action


def test_the_local_macos_job_builds_with_the_uv_that_ci_and_a_release_use() -> None:
    local = re.findall(r"--with uv==([\d.]+) sh scripts/macos_check\.sh", (ROOT / "lefthook.yml").read_text("utf-8"))
    release = (ROOT / ".github/workflows/release.yml").read_text("utf-8")
    pinned = {step["with"]["version"] for step in JOBS["mac"]["steps"] if "version" in step.get("with", {})}

    assert set(local) == pinned == set(re.findall(r'^\s+version: "([\d.]+)"', release, re.MULTILINE))


def commit(repo: Path, version: str, note: str) -> str:
    (repo / "pyproject.toml").write_text(f'[project]\nname = "p"\nversion = "{version}"\n', encoding="utf-8")
    (repo / "note").write_text(note, encoding="utf-8")
    author = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for command in (["add", "-A"], [*author, "commit", "-qm", note]):
        subprocess.run(["git", *command], cwd=repo, check=True)
    head = ["git", "rev-parse", "HEAD"]
    return subprocess.run(head, cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def macos_group_key(repo: Path, sha: str, before: str, event: str) -> str:
    """The macos-group job's script, run as GitHub would on a checkout of ``sha``."""
    subprocess.run(["git", "checkout", "-q", sha], cwd=repo, check=True)
    output = repo.parent / "output"
    output.unlink(missing_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "BEFORE": before,
        "GITHUB_EVENT_NAME": event,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(output),
    }
    script = JOBS["macos-group"]["steps"][-1]["run"]
    subprocess.run(["/bin/sh", "-ec", script], cwd=repo, env=env, capture_output=True, check=True)
    return output.read_text().removeprefix("key=").strip()


def groups(repo: Path, sha: str, before: str, event: str = "push") -> set[str]:
    """The concurrency groups that the jobs of a run on main join."""
    found: set[str] = set()
    for job in JOBS.values():
        # A queue keeps every job waiting, and without cancel-in-progress stops none that runs.
        if "concurrency" not in job or job["concurrency"].get("queue") == "max":
            continue
        group = job["concurrency"]["group"]
        if "needs.macos-group.outputs.key" in group:
            group = group.replace("${{ needs.macos-group.outputs.key }}", macos_group_key(repo, sha, before, event))
        group = group.replace("${{ github.ref }}", "refs/heads/main")
        for shard in job.get("strategy", {}).get("matrix", {}).get("shard", [0]):
            filled = group.replace("${{ matrix.shard }}", str(shard))
            assert "${{" not in filled, filled
            found.add(filled)
    return found


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    return git_init(tmp_path / "repo")


def test_a_later_push_to_main_cancels_no_job_a_release_needs(repo: Path) -> None:
    before = commit(repo, "1.0", "work")
    release = commit(repo, "1.1", "release")
    later = commit(repo, "1.1", "more work")
    last = commit(repo, "1.1", "still more")

    kept = groups(repo, release, before)

    # GitHub cancels a run's job only from a newer one of the same group, and a pending one even without
    # cancel-in-progress.
    assert kept
    assert not kept & groups(repo, later, release)
    assert not kept & groups(repo, last, later)
    # Other commits still make way for the newer one.
    assert groups(repo, later, release) == groups(repo, last, later)


def test_a_push_that_ends_above_the_version_change_keeps_its_own_group(repo: Path) -> None:
    before = commit(repo, "1.0", "work")
    commit(repo, "1.1", "release")
    head = commit(repo, "1.1", "rebased on top")
    later = commit(repo, "1.1", "more work")

    assert not groups(repo, head, before) & groups(repo, later, head)


@pytest.mark.parametrize("before", ["", "0" * 40, "1" * 40], ids=["a-run-by-hand", "a-new-branch", "not-fetched"])
def test_without_a_commit_before_the_push_a_release_is_still_told_apart(before: str, repo: Path) -> None:
    previous = commit(repo, "1.0", "work")
    release = commit(repo, "1.1", "release")
    later = commit(repo, "1.1", "more work")

    assert not groups(repo, release, before, "workflow_dispatch") & groups(repo, later, previous)


def test_a_commit_whose_version_cannot_be_read_gets_a_group_of_its_own(repo: Path) -> None:
    before = commit(repo, "1.0", "work")
    (repo / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    subprocess.run(["git", "rm", "-q", "--cached", "pyproject.toml"], cwd=repo, check=True)
    author = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *author, "commit", "-qm", "gone"], cwd=repo, check=True)
    head = ["git", "rev-parse", "HEAD"]
    gone = subprocess.run(head, cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

    assert macos_group_key(repo, gone, before, "push") == f"refs/heads/main-{gone}"


def test_the_group_jobs_run_in_the_order_of_the_pushes_and_cancel_none() -> None:
    assert JOBS["macos-group"]["concurrency"] == {"group": "macos-group-${{ github.ref }}", "queue": "max"}


def test_a_pull_request_keeps_the_group_of_its_ref(repo: Path) -> None:
    before = commit(repo, "1.0", "work")
    release = commit(repo, "1.1", "release")

    assert macos_group_key(repo, release, before, "pull_request") == "refs/heads/main"


def test_the_group_job_runs_wherever_a_macos_job_does_and_they_wait_for_it() -> None:
    assert JOBS["macos-group"]["if"] == JOBS["mac"]["if"]
    for name in ("test-macos", "mac"):
        assert JOBS[name]["needs"] == ["macos-group"]
        assert "needs.macos-group.outputs.key" in JOBS[name]["concurrency"]["group"]
