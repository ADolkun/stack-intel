"""The lefthook and CI recipes in docs/agents.md, and this repository's own copies of them."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from markdown_it import MarkdownIt

from stack_intel import cli

ROOT = Path(__file__).resolve().parent.parent
AGENTS_DOC = ROOT / "docs" / "agents.md"
LEFTHOOK = ROOT / "lefthook.yml"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

DOC_LAUNCHER = "uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel"
REPO_LAUNCHER = "uv run stack-intel"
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


def _only_fence(heading: str) -> str:
    fences = _sections()[heading][0]
    assert len(fences) == 1, f"{AGENTS_DOC.name}: expected one yaml snippet under '{heading}', found {len(fences)}"
    return fences[0]


def _commands(hooks: dict[str, Any]) -> list[str]:
    return [
        command["run"] for hook in hooks.values() if isinstance(hook, dict) for command in hook["commands"].values()
    ]


def test_documented_snippets_parse() -> None:
    recipe = yaml.safe_load(_only_fence("Git hooks (lefthook)"))
    assert recipe["output"] == ["failure", "execution_out"]
    assert set(recipe) == {"output", "pre-commit", "pre-push"}
    workflow = yaml.safe_load(_only_fence("CI"))
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["docs"]["steps"]
    assert steps[0]["with"]["fetch-depth"] == 0


@pytest.mark.parametrize("source", ["doc", "repo"])
def test_hook_commands_are_stack_intel_commands_with_real_flags(source: str) -> None:
    text = _only_fence("Git hooks (lefthook)") if source == "doc" else LEFTHOOK.read_text(encoding="utf-8")
    launcher = DOC_LAUNCHER if source == "doc" else REPO_LAUNCHER
    runs = _commands(yaml.safe_load(text))
    assert len(runs) == 2
    parsed = {}
    for run in runs:
        argv = shlex.split(run.split(launcher + " ", 1)[1].split(" 2>&1)")[0])
        assert argv[0] in cli.COMMANDS
        parsed[argv[0]] = cli.build_parser().parse_args(argv)
    assert parsed["doc-impact"].staged is True
    assert parsed["doc-impact"].fail_on_broken is True
    assert parsed["doc-check"].command == "doc-check"


def test_repository_lefthook_equals_the_documented_recipe_apart_from_the_launcher() -> None:
    documented = _only_fence("Git hooks (lefthook)").replace(DOC_LAUNCHER, REPO_LAUNCHER)
    assert yaml.safe_load(LEFTHOOK.read_text(encoding="utf-8")) == yaml.safe_load(documented)


def _step(steps: list[dict[str, Any]], needle: str) -> dict[str, Any]:
    matches = [step for step in steps if needle in step.get("run", "")]
    assert len(matches) == 1, f"expected one step running '{needle}'"
    return matches[0]


def test_ci_lint_job_matches_the_documented_ci_recipe() -> None:
    documented = yaml.safe_load(_only_fence("CI").replace(DOC_LAUNCHER, REPO_CI_LAUNCHER))["jobs"]["docs"]["steps"]
    actual = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["lint"]["steps"]
    assert _step(actual, "doc-impact") == _step(documented, "doc-impact")
    assert _step(actual, "stack-intel doc-check") == _step(documented, "stack-intel doc-check")
    checkout = [step for step in actual if step.get("uses", "").startswith("actions/checkout@")]
    assert [step["with"]["fetch-depth"] for step in checkout] == [0]
    assert all(step["with"]["fetch-depth"] == 0 for step in documented if "checkout" in step.get("uses", ""))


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


def test_ci_job_names_are_the_required_checks() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert set(jobs) == {"lint", "test", "wheel"}
    assert jobs["test"]["name"] == "test (${{ matrix.os }}${{ matrix.variant }})"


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


def test_the_recipe_shows_what_doc_impact_found_and_hides_a_clean_doc_check() -> None:
    recipe = yaml.safe_load(_only_fence("Git hooks (lefthook)"))
    assert recipe["output"] == ["failure", "execution_out"]
    run = recipe["pre-push"]["commands"]["stack-intel-doc-check"]["run"]

    def shell(stub: str) -> subprocess.CompletedProcess[str]:
        script = run.replace(f"{DOC_LAUNCHER} doc-check", stub)
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)

    clean = shell("echo summary")
    assert (clean.returncode, clean.stdout, clean.stderr) == (0, "", "")
    failed = shell("echo finding; exit 3")
    assert (failed.returncode, failed.stdout) == (1, "finding\n")
