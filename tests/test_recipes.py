"""The lefthook, pre-commit and CI recipes in docs/agents.md, the templates ``init`` writes, and this repository's own
copies of them.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import fake_uvx
import psutil
import pytest
import yaml
from conftest import unavailable
from fixture_repo import git_init, hermetic_git
from markdown_it import MarkdownIt

from stack_intel import cli, launcher, wiring_git
from stack_intel.launcher import Launcher

ROOT = Path(__file__).resolve().parent.parent
AGENTS_DOC = ROOT / "docs" / "agents.md"
LEFTHOOK = ROOT / "lefthook.yml"
PUSH_SCRIPT = ROOT / ".standards" / "pre-push.sh"
PUSH_LINK = ROOT / ".lefthook" / "pre-push" / "standards.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

REPO_LAUNCHER = "uv run --locked stack-intel"
REPO_CI_LAUNCHER = "uv run --no-sync stack-intel"


def _sections() -> dict[str, tuple[list[str], str]]:
    """Heading -> (the yaml fences under it, its text), for the headings of docs/agents.md."""
    tokens = MarkdownIt("commonmark").parse(AGENTS_DOC.read_text(encoding="utf-8"))
    sections: dict[str, tuple[list[str], str]] = {}
    heading = ""
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            heading = tokens[index + 1].content
            sections[heading] = ([], "")
        elif heading and token.type in ("fence", "inline"):
            fences, text = sections[heading]
            if token.type == "fence" and token.info.strip() == "yaml":
                fences.append(token.content)
            sections[heading] = (fences, text + token.content + "\n")
    return sections


def _fences(heading: str, count: int) -> list[str]:
    fences = _sections()[heading][0]
    assert len(fences) == count, f"{AGENTS_DOC.name}: expected {count} yaml snippets under '{heading}'"
    return fences


def _shown_launcher(text: str) -> Launcher:
    """The launcher a recipe shows."""
    shown = set(re.findall(r"uvx(?: --offline)? -p (\d+\.\d+) 'stack-intel\[locked\]", text))
    assert shown == {launcher.BASE}, f"one Python in the recipe, found {sorted(shown)}"
    return Launcher()


def _commands(hooks: dict[str, Any]) -> dict[str, str]:
    return {
        name: command["run"]
        for hook in hooks.values()
        if isinstance(hook, dict) and "commands" in hook
        for name, command in hook["commands"].items()
    }


def _own_stack_intel_commands() -> dict[str, str]:
    """This repository's copies of the commands ``init`` owns; its hooks run its own checks beside them."""
    commands = _commands(yaml.safe_load(LEFTHOOK.read_text()))
    return {name: run for name, run in commands.items() if name.startswith("stack-intel-")}


def test_the_documented_recipes_are_the_templates() -> None:
    hooks, main = _fences("Git hooks (lefthook)", 2)
    (workflow,) = _fences("CI", 1)
    shown = _shown_launcher(hooks)
    assert hooks == wiring_git.hooks_text(shown)
    assert f"```sh\n{wiring_git.script_text(shown)}```\n" in AGENTS_DOC.read_text(encoding="utf-8")
    assert main == wiring_git._MAIN_TEXT
    assert workflow == wiring_git.workflow_text(_shown_launcher(workflow), "main")


def test_the_documented_pre_commit_entry_is_the_template() -> None:
    (entry,) = _fences("Git hooks (pre-commit)", 1)
    assert entry == "repos:\n" + wiring_git.pre_commit_text(_shown_launcher(entry), indent="  ")


def test_the_main_config_shows_failures_and_output_only() -> None:
    main = yaml.safe_load(_fences("Git hooks (lefthook)", 2)[1])
    assert main == {"extends": [wiring_git.LEFTHOOK_REL], "output": ["failure", "execution_out"]}


def _argv(run: str, launcher: str) -> list[str]:
    """The stack-intel arguments of a hook's command."""
    return shlex.split(run.rsplit(launcher + " ", 1)[1].split(" 2>&1)", maxsplit=1)[0])


def test_hook_commands_are_stack_intel_commands_with_real_flags() -> None:
    shown = Launcher()
    commands = _commands(yaml.safe_load(wiring_git.hooks_text(shown)))
    assert commands.pop("stack-intel-doc-check") == "exit 0"
    template = {name: _argv(run, '"$@"') for name, run in commands.items()}
    checks = wiring_git.script_source(shown).splitlines()[-3:-1]
    template["stack-intel-doc-check"], template["stack-intel-route-check"] = (_argv(line, '"$@"') for line in checks)
    parsed = {argv[0]: cli.build_parser().parse_args(argv) for argv in template.values()}
    assert set(parsed) == {"doc-impact", "doc-check", "route-check"}
    assert parsed["route-check"].pushed is True
    assert parsed["doc-impact"].staged is True
    assert parsed["doc-impact"].fail_on_broken is True
    # This repository's hooks run the template's pre-commit command; its pre-push checks run doc-check already.
    repo = {name: _argv(run, REPO_LAUNCHER) for name, run in _own_stack_intel_commands().items()}
    assert repo == {"stack-intel-doc-impact": template["stack-intel-doc-impact"]}
    assert _check_jobs()["docs"].endswith(f"{REPO_LAUNCHER} doc-check")


def test_the_template_holds_back_a_clean_doc_check() -> None:
    line = wiring_git.script_source(Launcher()).splitlines()[-3]
    assert '_si_out=$("$@" doc-check --pushed 2>&1); _si_rc=$?; ' in line
    assert f"{launcher.SUCCESS_FILTER}; exit 0; }}; printf '%s\\n' \"$_si_out\"; " in line
    assert yaml.safe_load(wiring_git._MAIN_TEXT)["output"] == ["failure", "execution_out"]


def _step(steps: list[dict[str, Any]], needle: str) -> dict[str, Any]:
    matches = [step for step in steps if needle in step.get("run", "")]
    assert len(matches) == 1, f"expected one step running '{needle}'"
    return matches[0]


def test_ci_lint_job_runs_the_template_steps() -> None:
    shown = Launcher()
    template = yaml.safe_load(wiring_git.workflow_text(shown, "main"))["jobs"]["docs"]["steps"]
    actual = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["lint"]["steps"]
    impact, own_impact = _step(template, "doc-impact"), _step(actual, "doc-impact")
    assert impact.pop("run") == shown.ci(wiring_git.IMPACT_SUMMARY) + "\n"
    assert own_impact.pop("run") == f"{REPO_CI_LAUNCHER} {wiring_git.IMPACT_SUMMARY}"
    assert own_impact == impact
    assert _step(actual, "lefthook run check")["run"] == (
        "unset LEFTHOOK LEFTHOOK_EXCLUDE LEFTHOOK_CONFIG\nuv run --locked lefthook run check\n"
    )
    assert _check_jobs()["docs"].endswith(f" {REPO_LAUNCHER} doc-check")
    # `init` reads a workflow's text for this, and adds its own workflow to a repository where none says it.
    assert "stack-intel doc-check" in WORKFLOW.read_text(encoding="utf-8")
    assert _step(template, "doc-check")["run"] == shown.ci(wiring_git.CHECK_CI_ARGS) + "\n"
    for steps in (actual, template):
        checkout = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
        assert [step["with"]["fetch-depth"] for step in checkout] == [0]


_PUSHED_OVER = "1f0e2d3c4b5a69788796a5b4c3d2e1f001234567"
_NO_TIP_BEFORE = "0" * 40


@pytest.mark.parametrize(
    ("env", "base"),
    [
        ({"BASE": _PUSHED_OVER, "GITHUB_BASE_REF": ""}, _PUSHED_OVER),
        ({"BASE": _NO_TIP_BEFORE, "GITHUB_BASE_REF": ""}, _NO_TIP_BEFORE),
        ({"BASE": "", "GITHUB_BASE_REF": "main"}, "origin/main"),
        ({"GITHUB_BASE_REF": "release/1.x"}, "origin/release/1.x"),
        ({"GITHUB_BASE_REF": ""}, "origin/"),
    ],
    ids=["push", "first push of a branch", "pull request", "edited, pull request", "edited, push"],
)
def test_the_docs_check_step_names_the_base_of_a_push_or_a_pull_request(
    tmp_path: Path, env: dict[str, str], base: str
) -> None:
    bin_dir = fake_uvx.install(tmp_path / "bin")
    steps = yaml.safe_load(wiring_git.workflow_text(Launcher(), "main"))["jobs"]["docs"]["steps"]
    step = _step(steps, "doc-check")
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "UVX_LOG": str(tmp_path / "uvx.log"), **env}

    done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)

    ran = f"ran locked 1.0.1: -p {launcher.BASE} stack-intel[locked]==1.0.1 doc-check --base {base}\n"
    assert (done.returncode, done.stdout) == (0, ran), done.stderr


def test_the_workflow_compares_each_push_with_the_tip_before_it() -> None:
    workflow = yaml.safe_load(wiring_git.workflow_text(Launcher(), "main"))
    step = _step(workflow["jobs"]["docs"]["steps"], "doc-check")
    assert step["env"] == {"BASE": "${{ github.event_name == 'push' && github.event.before || '' }}"}
    # A group for each pushed commit: GitHub drops a waiting run of a group when a third one arrives.
    group = workflow["concurrency"]["group"]
    assert "github.event.pull_request.number || github.sha }}" in group
    assert "github.ref" not in group


def _check_jobs() -> dict[str, str]:
    return {job["name"]: job["run"] for job in yaml.safe_load(LEFTHOOK.read_text())["check"]["jobs"]}


@pytest.mark.os_dependent
def test_one_list_of_checks_runs_before_a_push_and_in_ci() -> None:
    config = yaml.safe_load(LEFTHOOK.read_text())
    assert (config["assert_lefthook_installed"], config["no_auto_install"]) == (True, True)
    assert config["lefthook"] == "uv run --locked lefthook"
    # lefthook looks for a job's script under `.lefthook/pre-push/` and `.lefthook-local/pre-push/`, so a `../../`
    # path is found from both and runs twice.
    # AT_PUSH tells the `macos` job to leave its long tests to landing.
    job = {"name": "check", "env": {"AT_PUSH": "1"}, "script": PUSH_LINK.name, "runner": "sh", "use_stdin": True}
    assert config["pre-push"]["jobs"] == [job]
    assert PUSH_LINK.resolve() == PUSH_SCRIPT
    # A job that narrows itself to some files, or skips, would leave a check out of a push or of CI.
    assert set(config["check"]) == {"parallel", "fail_on_changes", "jobs"}
    assert config["check"]["fail_on_changes"] == "always"
    # `macos` is tagged for the landing script, which runs that tag alone; a tag narrows no run of the whole list.
    tagged = {job["name"]: job.pop("tags") for job in config["check"]["jobs"] if "tags" in job}
    assert tagged == {"macos": ["macos"]}
    assert all(set(job) == {"name", "run", "fail_text"} for job in config["check"]["jobs"])


def test_the_push_script_drops_what_could_narrow_the_checks(tmp_path: Path) -> None:
    variables = ("LEFTHOOK", "LEFTHOOK_EXCLUDE", "LEFTHOOK_CONFIG")
    uv = tmp_path / "uv"
    lines = "".join(f'echo "{name}=${{{name}-unset}}"\n' for name in variables)
    uv.write_text(f'#!/bin/sh\necho "$*"\n{lines}')
    uv.chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"} | dict.fromkeys(variables, "lint")

    command = ["sh", str(PUSH_SCRIPT)]
    done = subprocess.run(command, cwd=ROOT, env=env, input="", capture_output=True, text=True, check=True)

    ran = "run --locked lefthook run check --no-auto-install"
    assert done.stdout.splitlines() == [ran, *(f"{name}=unset" for name in variables)]


# lefthook skips every pre-push command in both: a push that only deletes files, and one made while the branch stood on
# equals its upstream. The script then refuses the other branch, whose commit the checks cannot read.
@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("pushed", "said"),
    [("a-deletion", "the checks ran"), ("another-branch", "the checks read what is checked out here")],
)
def test_the_checks_run_before_a_push(pushed: str, said: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lefthook = shutil.which("lefthook")
    if lefthook is None:
        unavailable("lefthook is not on PATH")
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = git_init(tmp_path / "repo")

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)

    # The repository here has no uv project to start lefthook from.
    (repo / "lefthook.yml").write_text(LEFTHOOK.read_text().replace("\nlefthook: uv run --locked lefthook\n", "\n"))
    script = repo / PUSH_SCRIPT.relative_to(ROOT)
    script.parent.mkdir(parents=True)
    shutil.copy(PUSH_SCRIPT, script)
    link = repo / PUSH_LINK.relative_to(ROOT)
    link.parent.mkdir(parents=True)
    link.symlink_to(PUSH_LINK.readlink())
    # Stands in for the run of the checks, which the script starts through uv.
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text("#!/bin/sh\necho the checks ran\nexit 1\n")
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{uv.parent}{os.pathsep}{os.environ['PATH']}")
    (repo / "gone.txt").write_text("gone\n")
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "remote.git")], check=True)
    for args in (
        ("add", "."),
        ("commit", "-qm", "base"),
        ("remote", "add", "origin", str(tmp_path / "remote.git")),
        ("push", "-qu", "origin", "HEAD"),
    ):
        git(*args).check_returncode()
    changes = {
        "a-deletion": [("rm", "-q", "gone.txt"), ("commit", "-qm", "delete")],
        "another-branch": [
            ("switch", "-qc", "other"),
            ("commit", "-qm", "more", "--allow-empty"),
            ("switch", "-q", "-"),
        ],
    }
    for args in changes[pushed]:
        git(*args).check_returncode()
    subprocess.run([lefthook, "install"], cwd=repo, check=True, capture_output=True)

    push = git("push", "origin", "other" if pushed == "another-branch" else "HEAD")

    assert push.returncode != 0
    assert said in push.stdout + push.stderr


def test_no_hook_or_check_can_rewrite_a_stale_lock() -> None:
    config = yaml.safe_load(LEFTHOOK.read_text())
    for run in [*_commands(config).values(), *_check_jobs().values()]:
        assert len(re.findall(r"\buv run\b", run)) == len(re.findall(r"\buv run --locked\b", run)), run


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _collected(*args: str) -> list[str]:
    env = {name: value for name, value in os.environ.items() if name != "PYTEST_ADDOPTS"}
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args]
    out = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line.startswith("tests/") and "::" in line]


def test_the_macos_shards_run_every_test_once_between_them() -> None:
    jobs = _jobs()
    sharded = jobs["test-macos"]
    assert "SHARD_TIMES" not in sharded["env"], "macOS keeps its split by checksum"
    assert "RECORDS" not in sharded["env"]
    matrix = dict(sharded["strategy"]["matrix"])
    shards = matrix.pop("shard")
    assert all(len(values) == 1 for values in matrix.values()), "strategy.job-total must count only the shards"
    assert sharded["env"]["SHARD"] == "${{ matrix.shard }}/${{ strategy.job-total }}"
    assert sharded["steps"] == jobs["suite"]["steps"]
    pytest_runs = [step["run"] for step in sharded["steps"] if "run --no-sync pytest" in step.get("run", "")]
    # The last one is the unsplit collection, which the gates of Linux hold the shards against.
    assert ["${SHARD:+--shard $SHARD}" in run for run in pytest_runs] == [True, True, True, False]

    every = _collected()
    parts = [_collected("--shard", f"{shard}/{len(shards)}") for shard in shards]
    assert all(parts)
    assert sorted(node for part in parts for node in part) == sorted(every)
    assert {node.partition("::")[0] for node in every} == {
        f"tests/{path.name}" for path in ROOT.glob("tests/test_*.py")
    }


# No gate holds the canary's shards against an unsplit run, so what could narrow them or hide a red one is named here.
@pytest.mark.parametrize(
    ("name", "tags", "env", "step_env"),
    [
        pytest.param(
            "canary",
            {"tag": ["beta", "rc", "next"]},
            {"TS_TAG": "${{ matrix.tag }}"},
            {"STACK_INTEL_REQUIRE_TOOLCHAIN": "1"},
            id="canary",
        ),
        pytest.param(
            "bun",
            {},
            {"STACK_INTEL_REQUIRE_TOOLCHAIN": "1"},
            {"STACK_INTEL_TEST_BUN": "${{ steps.bun.outputs.bun }}"},
            id="bun",
        ),
    ],
)
def test_the_typescript_canarys_shards_are_the_whole_suite(
    name: str, tags: dict[str, list[str]], env: dict[str, str], step_env: dict[str, str]
) -> None:
    path = ROOT / ".github" / "workflows" / "typescript-canary.yml"
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"][name]
    shards = job["strategy"]["matrix"]["shard"]
    assert shards == [f"{part}/{len(shards)}" for part in range(1, len(shards) + 1)]
    assert job["strategy"] == {"fail-fast": False, "matrix": {**tags, "shard": shards}}
    assert job["env"] == {"UV_LINK_MODE": "copy", "SHARD": "${{ matrix.shard }}", **env}
    assert not {"if", "continue-on-error"} & job.keys()

    (step,) = [step for step in job["steps"] if "run --no-sync pytest" in step.get("run", "")]
    split = '--shard "$SHARD" --shard-times tests/shard_times.json'
    assert step["run"].splitlines()[-1] == f"uv run --no-sync pytest -n auto --dist worksteal {split}"
    assert step["env"] == step_env
    assert step.get("if") == ("steps.resolve.outputs.version" if tags else None)
    assert "continue-on-error" not in step
    assert step["timeout-minutes"] < job["timeout-minutes"], "a step that runs out must leave its log"


@pytest.mark.parametrize(("asked", "workers"), [(None, 8), ("3", 3)])
def test_a_parallel_run_starts_a_worker_for_each_logical_core_or_as_many_as_asked(
    asked: str | None, workers: int, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    if asked:
        monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", asked)
    monkeypatch.setattr(psutil, "cpu_count", lambda *, logical: 8 if logical else 4)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8)

    assert pytestconfig.hook.pytest_xdist_auto_num_workers(config=pytestconfig) == workers


def test_a_pull_request_runs_one_macos_job() -> None:
    jobs = _jobs()
    assert "macos" not in str([jobs[name]["strategy"] for name in (*SUITES, "wheel")])
    assert jobs["test-macos"]["if"] == "github.event_name != 'pull_request'"
    assert jobs["mac"]["steps"] == jobs["wheel"]["steps"]
    (selected,) = [step for step in jobs["mac"]["steps"] if '-m "os_dependent' in step.get("run", "")]
    assert selected["if"] == "runner.os == 'macOS' && github.event_name == 'pull_request'"


def test_a_newer_push_to_main_cancels_only_the_older_runs_macos_jobs() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert "github.run_id" in workflow["concurrency"]["group"]
    cancelling = {
        name for name, job in workflow["jobs"].items() if job.get("concurrency", {}).get("cancel-in-progress")
    }
    assert cancelling == {"test-macos", "mac"}


@pytest.mark.parametrize("value", ["0/2", "3/2", "1", "a/b", "1/0"])
def test_a_shard_that_is_no_part_of_a_split_is_a_usage_error(value: str) -> None:
    command = [sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider", "--shard", value]
    run = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
    assert run.returncode == pytest.ExitCode.USAGE_ERROR
    assert f"argument --shard: expected <i>/<n> with 1 <= i <= n, got {value!r}" in run.stderr


def test_the_templates_action_refs_are_the_repositorys() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for ref in (wiring_git.CHECKOUT, wiring_git.SETUP_UV):
        action = ref.split("@")[0]
        used = set(re.findall(rf"uses: ({re.escape(action)}@\S+ # \S+)", text))
        assert used == {ref}, f"{action}: ci.yml uses {sorted(used)}, the template {ref}"


def test_every_workflow_and_doc_names_the_templates_action_versions() -> None:
    workflows = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / ".github" / "workflows").glob("*.yml")}
    docs = {path.name: path.read_text(encoding="utf-8") for path in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]}
    # Where each pin must show: the workflows that run the docs check and the suite, and the docs that name it.
    expected = {
        wiring_git.CHECKOUT: ({"ci.yml", "release.yml"}, {"agents.md"}),
        wiring_git.SETUP_UV: ({"ci.yml", "release.yml"}, {"agents.md", "install.md"}),
    }
    for ref, (in_workflows, in_docs) in expected.items():
        action, version = ref.split("@")[0], ref.rsplit("# ", 1)[1]
        # Any `uses:` of the action, with or without a version comment, must be the template's line.
        uses = re.compile(rf"uses: ({re.escape(action)}@[^\n]*?)[ \t]*$", re.MULTILINE)
        found = {name for name, text in workflows.items() if uses.search(text)}
        assert in_workflows <= found, f"{action}: no pin in {sorted(in_workflows - found)}"
        for name in found:
            used = set(uses.findall(workflows[name]))
            assert used == {ref}, f"{name} uses {sorted(used)}, the template {ref}"
        # `astral-sh/setup-uv@<sha> # v10.4.2` in a snippet, or `setup-uv` (v10.4.2) in prose.
        named = re.compile(rf"{re.escape(action.split('/')[1])}(?:@[0-9a-f]+ #|`? \()[ ]?(v\d[\w.]*)")
        stated = {name: set(named.findall(text)) for name, text in docs.items()}
        assert in_docs <= {name for name, versions in stated.items() if versions}, f"{action}: {sorted(in_docs)}"
        for name, versions in stated.items():
            assert versions <= {version}, f"{name} names {action} {sorted(versions)}, the template {version}"


def test_ci_impact_step_is_advisory_and_keeps_the_base_name_out_of_the_shell() -> None:
    step = _step(yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["lint"]["steps"], "doc-impact")
    assert step["if"] == "${{ !cancelled() && github.event_name == 'pull_request' }}"
    assert step["continue-on-error"] is True
    assert step["timeout-minutes"] == 2
    assert "--fail-on-broken" not in step["run"]
    assert "${{" not in step["run"]
    assert step["env"] == {"BASE_REF": "${{ github.base_ref }}"}
    assert step["run"].endswith('--format markdown >> "$GITHUB_STEP_SUMMARY"')
    argv = shlex.split(step["run"].split(" >> ")[0].removeprefix(REPO_CI_LAUNCHER + " "))
    args = cli.build_parser().parse_args(argv)
    assert (args.base, args.format) == ("origin/$BASE_REF", "markdown")


# The suite job of each variant, and the name of the gate the main ruleset requires for it.
SUITES = {
    "suite": ("test", "test (ubuntu-latest)"),
    "suite-python315": ("test-python315", "test (ubuntu-latest, Python 3.15)"),
    "suite-fastapi-copy": ("test-fastapi-copy", "test (ubuntu-latest, FastAPI copy model)"),
    "suite-node24": ("test-node24", "test (ubuntu-latest, Node 24)"),
    "suite-bun": ("test-bun", "test (ubuntu-latest, Bun 1.4.5 without Node)"),
}


def _reported(name: str) -> str:
    """The check a gate reports when it runs: its name is an expression, so that a skipped one reports none."""
    found = re.fullmatch(r"\$\{\{ .+ && '([^']+)' \|\| '[^']+' \}\}", name)
    assert found, name
    return found[1]


def test_ci_job_names_are_the_required_checks() -> None:
    jobs = _jobs()
    assert set(jobs) == {
        "lint",
        "linux-proof",
        *SUITES,
        *(gate for gate, _ in SUITES.values()),
        "macos-group",
        "test-macos",
        "test-macos-gate",
        "wheel",
        "mac",
        "wheel-macos-gate",
        "macos-tests",
    }
    # A variant's gate takes another name when the short set leaves it out (test_ci_scope.py).
    assert {gate: _reported(jobs[gate]["name"]) for gate, _ in SUITES.values()} == dict(SUITES.values())
    assert _reported(jobs["test-macos-gate"]["name"]) == "test (macos-latest)"
    assert _reported(jobs["wheel-macos-gate"]["name"]) == "wheel (macos-latest)"
    assert jobs["wheel"]["strategy"]["matrix"]["os"] == ["ubuntu-latest"]


@pytest.mark.parametrize("suite", SUITES)
def test_a_gate_stands_for_every_shard_of_its_variant(suite: str) -> None:
    jobs = _jobs()
    sharded, gate = jobs[suite], jobs[SUITES[suite][0]]

    assert set(sharded["strategy"]["matrix"]) == {"shard"}, "strategy.job-total must count only the shards"
    # A suite that is left out has its gate left out too.
    assert sharded["needs"] == ["linux-proof"]
    unproven = "${{ !cancelled() && needs.linux-proof.outputs.proven != 'true'"
    assert sharded["if"].startswith(unproven)
    assert sharded["if"] == (f"{unproven} }}}}" if suite == "suite" else jobs["suite-python315"]["if"])
    assert sharded["env"]["SHARD"] == "${{ matrix.shard }}/${{ strategy.job-total }}"
    assert sharded["env"]["SHARD_TIMES"] == "tests/shard_times.json"
    assert sharded["steps"] == jobs["suite"]["steps"]
    assert gate["needs"] == [suite]
    assert gate["if"] == f"${{{{ !cancelled() && needs.{suite}.result != 'skipped' }}}}"
    assert gate["env"] == {
        "RESULT": f"${{{{ needs.{suite}.result }}}}",
        "RECORDS": sharded["env"]["RECORDS"],
        "WITHOUT": "" if sharded["env"].get("SLOW") == "1" else "--without slow",
    }
    assert gate["steps"] == jobs["test"]["steps"]
    assert not any("if" in step or "continue-on-error" in step for step in gate["steps"])


def test_the_variants_are_the_ones_the_docs_name_and_each_records_under_its_own_name() -> None:
    jobs = _jobs()
    env = {suite: jobs[suite]["env"] for suite in SUITES}
    fields = ("UV_PYTHON", "FASTAPI_GROUP", "NODE_VERSION", "TYPESCRIPT", "JS", "SLOW")

    assert {suite: tuple(values.get(field) for field in fields) for suite, values in env.items()} == {
        "suite": ("3.14", "fastapi-live", 26, None, None, "1"),
        "suite-python315": ("3.15", "fastapi-live", 26, None, None, "1"),
        "suite-fastapi-copy": ("3.14", "fastapi-copy", 26, None, None, None),
        "suite-node24": ("3.14", "fastapi-live", 24, "env", None, None),
        "suite-bun": ("3.14", "fastapi-live", "none", None, "bun", None),
    }
    names = [values["RECORDS"] for values in env.values()]
    # A gate downloads `tests-<name>-*`, so no name may start another's.
    assert not [(one, other) for one in names for other in names if one != other and other.startswith(f"{one}-")]
    assert len(set(names)) == len(names)


def test_each_pytest_step_of_a_shard_is_split_and_recorded_and_the_unsplit_list_is_not() -> None:
    steps = _jobs()["suite"]["steps"]
    *split, unsplit = [" ".join(step["run"].split()) for step in steps if "run --no-sync pytest" in step.get("run", "")]

    for run in split:
        assert "${SHARD:+--shard $SHARD} ${SHARD_TIMES:+--shard-times $SHARD_TIMES}" in run
        assert '${RECORDS:+--record-tests "$RUNNER_TEMP/records/' in run
    assert unsplit == (
        'uv run --no-sync pytest --collect-only -q --record-tests "$RUNNER_TEMP/records/unsplit.json" >/dev/null'
    )


def test_docs_state_the_install_steps_and_the_silent_failure() -> None:
    section = " ".join(_sections()["Git hooks (lefthook)"][1].split())
    assert "uv tool install lefthook" in section
    assert "not `uvx`" in section
    assert "lefthook install" in section
    assert "Can't find lefthook in PATH" in section
    assert "no lefthook is found" in section
    assert "exits 0" in section
    assert "lefthook run pre-commit --no-auto-install" in section
    assert "Reinstall lefthook and run `lefthook install` again" in section
