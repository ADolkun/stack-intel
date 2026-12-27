"""The ``git-hooks`` and ``ci`` pieces of ``init``: lefthook's commands added to the repository's own config
and turned on where that is safe, or pre-commit's entry, and the GitHub workflow, with what each line does when uv
cannot start the release.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import fake_uvx
import pytest
import yaml
from conftest import unavailable
from fixture_repo import hermetic_git, write
from init_repos import committed_repo, earlier_release, flat, scratch_repo, snapshot

from stack_intel import launcher, repo_init, template_snapshots, ts_bridge, wiring_git
from stack_intel.launcher import Launcher

pytestmark = pytest.mark.os_dependent

L = Launcher()
NEW = Launcher("3.15")
OURS = wiring_git.LEFTHOOK_REL
SCRIPT = ".lefthook/pre-push/stack-intel-doc-check"
WORKFLOW = wiring_git.WORKFLOW_REL
EXTENDS = f"extends:\n  - {OURS}\n"
REAL_PATH = os.environ.get("PATH", "")
YANKED = "  × No solution found when resolving tool dependencies:\n"


class Machine:
    """The release ``init`` runs as, and a ``PATH`` of fakes: a ``uvx`` and (unless removed) a ``lefthook``,
    each logging its calls.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.version = "1.0.0"
        self.python = launcher.BASE
        self.bin = tmp_path / "bin"
        self.uvx_log = tmp_path / "uvx.log"
        self.lefthook_log = tmp_path / "lefthook.log"
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(launcher, "running_version", lambda: self.version)
        monkeypatch.setattr(launcher, "python_for", lambda root, config: self.python)
        monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
        fake(self.bin / "uvx", f'echo "$*" >> {self.uvx_log}\nexit 1\n')
        fake(self.bin / "lefthook", f'[ "$1" != install ] || echo "$PWD $*" >> {self.lefthook_log}\n')
        self.use_path(f"{self.bin}:/usr/bin:/bin")

    def use_path(self, value: str) -> None:
        self.monkeypatch.setenv("PATH", value)

    def without_lefthook(self) -> None:
        (self.bin / "lefthook").unlink()

    def with_real_lefthook(self) -> None:
        self.without_lefthook()
        (self.bin / "lefthook").symlink_to(real_lefthook())

    def installs(self) -> list[str]:
        return self.lefthook_log.read_text().splitlines() if self.lefthook_log.exists() else []


def fake(path: Path, body: str) -> Path:
    write(path, f"#!/bin/sh\n{body}")
    path.chmod(0o755)
    return path


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return Machine(tmp_path, monkeypatch)


def init(repo: Path, *args: str) -> int:
    return repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents", *args])


def repo_with(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    return scratch_repo(tmp_path / "repo", {"README.md": "# Shop\n", **(files or {})})


def read(repo: Path, rel: str) -> str:
    return (repo / rel).read_text(encoding="utf-8")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def real_lefthook() -> str:
    found = shutil.which("lefthook", path=REAL_PATH)
    if found is None:
        unavailable("lefthook is not on PATH")
    return found


def test_without_a_hook_manager_both_files_are_created_and_the_hooks_turned_on(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--verbose") == 0
    assert read(repo, "lefthook.yml") == f"{EXTENDS}output: [failure, execution_out]\n"
    assert read(repo, OURS) == wiring_git.hooks_text(L)
    assert read(repo, SCRIPT) == wiring_git.script_text(L)
    assert os.access(repo / SCRIPT, os.X_OK)
    assert machine.installs() == [f"{repo.resolve()} install"]
    out = capsys.readouterr().out
    assert f".stack-intel/lefthook.yml new {SCRIPT} new lefthook.yml new" in flat(out)
    assert "\nThe git hooks are on in this clone (init ran lefthook install).\n" in out
    after = snapshot(repo)
    assert init(repo) == 0
    assert snapshot(repo) == after
    assert "Nothing to write." in capsys.readouterr().out


def test_without_lefthook_on_path_nothing_runs_and_the_step_is_printed(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.without_lefthook()
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    assert (repo / "lefthook.yml").is_file()
    assert (repo / OURS).is_file()
    assert not machine.uvx_log.exists(), "never uvx lefthook"
    assert not [path for path in (repo / ".git" / "hooks").iterdir() if not path.name.endswith(".sample")]
    out = capsys.readouterr().out
    assert (
        "Install lefthook and turn on the git hooks in this clone: uv tool install lefthook && lefthook install"
        in flat(out)
    )


def test_a_yaml_config_with_its_own_output_gets_only_the_extends_lines(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own = "output:\n  - summary\npre-commit:\n  commands:\n    lint:\n      run: echo lint\n"
    repo = repo_with(tmp_path, {"lefthook.yml": own})
    assert init(repo) == 0
    assert read(repo, "lefthook.yml") == f"{own}\n{EXTENDS}"
    assert "lefthook.yml extends .stack-intel/lefthook.yml" in flat(capsys.readouterr().out)
    dump = subprocess.run([real_lefthook(), "dump"], cwd=repo, capture_output=True, text=True, check=False)
    assert dump.returncode == 0, dump.stderr
    dumped = yaml.safe_load(dump.stdout)
    assert dumped["output"] == ["summary"]
    assert set(dumped["pre-commit"]["commands"]) == {"lint", "stack-intel-doc-impact"}
    assert set(dumped["pre-push"]["scripts"]) == {"stack-intel-doc-check"}


@pytest.mark.parametrize("rel", [".config/lefthook.yml", ".lefthook.yaml"])
def test_another_yaml_name_is_extended_and_no_lefthook_yml_appears(machine: Machine, tmp_path: Path, rel: str) -> None:
    own = "pre-commit:\n  commands:\n    lint:\n      run: echo lint\n"
    repo = repo_with(tmp_path, {rel: own})
    assert init(repo) == 0
    assert read(repo, rel) == f"{own}\n{EXTENDS}"
    assert not (repo / "lefthook.yml").exists()
    assert machine.installs() == [f"{repo.resolve()} install"]


@pytest.mark.parametrize(
    ("rel", "text", "entry"),
    [
        ("lefthook.toml", '[pre-commit.commands.lint]\nrun = "echo lint"\n', f'extends = ["{OURS}"]'),
        ("lefthook.json", '{"pre-commit": {"commands": {"lint": {"run": "echo lint"}}}}\n', f'"extends": ["{OURS}"]'),
        ("lefthook.yml", "extends:\n  - ci/lefthook.yml\n", f"- {OURS} (under extends)"),
    ],
    ids=["toml", "json", "extends-list"],
)
def test_a_config_init_cannot_extend_is_untouched_and_the_entry_printed(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str, text: str, entry: str
) -> None:
    repo = repo_with(tmp_path, {rel: text})
    assert init(repo) == 0
    assert read(repo, rel) == text
    assert [path.name for path in repo.glob("lefthook.*")] == [rel]
    assert read(repo, OURS) == wiring_git.hooks_text(L)
    out = capsys.readouterr().out
    assert f"Add {OURS} to the extends of {rel}:\n       {entry}\n" in out
    assert f"Then turn on the git hooks with lefthook install; init does not edit {rel}." in flat(out)
    assert machine.installs() == [], "nothing runs the commands until the entry is added"


def test_a_config_that_already_extends_the_file_is_kept(machine: Machine, tmp_path: Path) -> None:
    text = f"extends: [./{OURS}]\npre-commit:\n  parallel: true\n"
    repo = repo_with(tmp_path, {"lefthook.yml": text})
    assert init(repo) == 0
    assert read(repo, "lefthook.yml") == text
    assert read(repo, OURS) == wiring_git.hooks_text(L)
    assert machine.installs() == [f"{repo.resolve()} install"]


def test_a_config_that_runs_doc_impact_itself_is_kept(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "pre-commit:\n  commands:\n    docs:\n      run: uv run stack-intel doc-impact --staged --fail-on-broken\n"
    repo = repo_with(tmp_path, {"lefthook.yml": text})
    assert init(repo) == 0
    assert read(repo, "lefthook.yml") == text
    assert not (repo / OURS).exists()
    assert "lefthook.yml already runs stack-intel doc-impact" in capsys.readouterr().out
    assert machine.installs() == []


def local_hooks_path(repo: Path) -> None:
    git(repo, "config", "--local", "core.hooksPath", ".githooks")


@pytest.mark.parametrize(
    ("files", "setup", "manager"),
    [
        ({".husky/pre-commit": "npm test\n"}, None, "husky (.husky/)"),
        ({}, local_hooks_path, "core.hooksPath (.githooks) in the repository's git config"),
    ],
    ids=["husky", "local-hooks-path"],
)
def test_another_hook_manager_skips_the_piece_with_the_commands(
    machine: Machine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, str],
    setup: Callable[[Path], None] | None,
    manager: str,
) -> None:
    repo = repo_with(tmp_path, files)
    if setup is not None:
        setup(repo)
    assert init(repo) == 0
    assert not (repo / "lefthook.yml").exists()
    assert not (repo / OURS).exists()
    assert machine.installs() == []
    out = capsys.readouterr().out
    assert (
        f"git hooks {manager} runs this repository's git hooks. Add these two commands there: "
        f"before a commit: {L.text} doc-impact --staged --fail-on-broken "
        f"before a push: {L.text} doc-check"
    ) in flat(out)


PRE_COMMIT = wiring_git.PRE_COMMIT_REL
COMMENTED = (
    "# Hooks for this repository.\n"
    "default_stages: [pre-commit]\n"
    "repos:\n"
    "  # Formatting first.\n"
    "  - repo: https://github.com/astral-sh/ruff-pre-commit\n"
    "    rev: v0.8.0  # pinned\n"
    "    hooks:\n"
    "      - id: ruff\n"
    "  - repo: local\n"
    "    hooks:\n"
    "      - id: lint\n"
    "        entry: make lint\n"
    "        language: system\n"
    "        # - id: typecheck\n"
    "\n"
    "ci:\n"
    "  autofix_prs: false   # keep\n"
)
INSTALL_STEP = "pre-commit install --hook-type pre-commit --hook-type pre-push"
PLAIN_INSTALL = "pre-commit install"
ALSO = "the other pre-commit hooks whose stages include pre-push or are unset"


def lines(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines()]


def pre_commit_hooks(text: str) -> list[dict[str, Any]]:
    return [hook for repo in yaml.safe_load(text)["repos"] for hook in repo["hooks"]]


def test_a_pre_commit_config_gets_the_entry_and_keeps_every_other_byte(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    assert init(repo) == 0
    split = COMMENTED.index("\nci:")
    assert read(repo, PRE_COMMIT) == COMMENTED[:split] + wiring_git.pre_commit_text(L, indent="  ") + COMMENTED[split:]
    assert not (repo / "lefthook.yml").exists()
    assert not (repo / OURS).exists()
    assert machine.installs() == []
    out = capsys.readouterr().out
    assert ".pre-commit-config.yaml stack-intel's git hooks added" in flat(out)
    assert INSTALL_STEP in lines(out)
    assert ALSO not in flat(out)
    after = snapshot(repo)
    assert init(repo) == 0
    assert snapshot(repo) == after
    assert "Nothing to write." in capsys.readouterr().out


def test_each_pre_commit_hook_runs_its_line_through_sh() -> None:
    hooks = pre_commit_hooks(f"repos:\n{wiring_git.pre_commit_text(L)}")
    lines = [
        L.git_hook(wiring_git.IMPACT_ARGS),
        L.git_hook(wiring_git.CHECK_PUSH_ARGS, quiet=True),
        L.git_hook(wiring_git.ROUTE_PUSH_ARGS, quiet=True, added=True),
    ]
    assert [[*shlex.split(str(hook["entry"])), *hook["args"]] for hook in hooks] == [
        ["sh", "-c", line] for line in lines
    ]
    assert [hook["stages"] for hook in hooks] == [["pre-commit"], ["pre-push"], ["pre-push"]]
    # pre-commit drops a passing hook's output, and doc-check says there when it read the work tree instead.
    assert [hook.get("verbose", False) for hook in hooks] == [False, True, False]
    text = f"repos:\n{wiring_git.pre_commit_text(L)}"
    assert launcher.move(text, NEW) == f"repos:\n{wiring_git.pre_commit_text(NEW)}", "every launcher in it moves"


@pytest.mark.parametrize(
    ("declared", "language"),
    [
        ("", "system"),
        ("minimum_pre_commit_version: '4.3.1'\n", "system"),
        ("minimum_pre_commit_version: '4.4.0'\n", "unsupported"),
    ],
    ids=["none", "4.3.1", "4.4.0"],
)
def test_the_language_follows_the_declared_minimum(
    machine: Machine, tmp_path: Path, declared: str, language: str
) -> None:
    text = f"{declared}repos:\n  - repo: local\n    hooks:\n      - id: lint\n        entry: make lint\n"
    text += "        language: system\n"
    repo = repo_with(tmp_path, {PRE_COMMIT: text})
    assert init(repo) == 0
    assert [hook["language"] for hook in pre_commit_hooks(read(repo, PRE_COMMIT))] == [
        "system",
        language,
        language,
        language,
    ]
    assert read(repo, PRE_COMMIT).startswith(text)


def test_a_minimum_before_the_stage_names_refuses_with_the_entry(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "minimum_pre_commit_version: 3.1.0\nrepos:\n  - repo: local\n    hooks: []\n"
    repo = repo_with(tmp_path, {PRE_COMMIT: text})
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == text
    assert not (repo / "lefthook.yml").exists()
    out = capsys.readouterr().out
    assert (
        "git hooks .pre-commit-config.yaml declares minimum_pre_commit_version 3.1.0, older than 3.2.0, "
        "the first to name the pre-commit and pre-push stages. Once it declares 3.2.0 or later, add this entry "
        "under repos:"
    ) in flat(out)
    assert "- id: stack-intel-doc-impact" in out


@pytest.mark.parametrize(
    "text",
    ["repos: []\n", "repos: &all\n  - repo: local\n    hooks: []\n", "ci: {}\n", "repos:\n  - [not: closed\n"],
    ids=["flow", "anchor", "no-repos", "unreadable"],
)
def test_a_pre_commit_config_init_cannot_edit_is_untouched_and_the_entry_printed(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: text})
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == text
    assert not (repo / "lefthook.yml").exists()
    out = capsys.readouterr().out
    assert "Add stack-intel's entry under repos in .pre-commit-config.yaml:\n" in out
    assert "init leaves the file to you because " in flat(out)
    assert "  - repo: local\n" in out
    assert "- id: stack-intel-doc-check" in out


def test_a_foreign_doc_impact_hook_is_kept_with_a_note(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "repos:\n  - repo: local\n    hooks:\n      - id: docs\n"
        "        entry: uv run stack-intel doc-impact --staged\n        language: system\n"
    )
    repo = repo_with(tmp_path, {PRE_COMMIT: text})
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == text
    assert ".pre-commit-config.yaml already runs stack-intel doc-impact, so init left the git hooks as they are." in (
        flat(capsys.readouterr().out)
    )


@pytest.mark.parametrize(
    ("types", "step", "also"),
    [
        ("", INSTALL_STEP, True),
        ("default_install_hook_types: [pre-commit]\n", INSTALL_STEP, True),
        ("default_install_hook_types: [pre-commit, pre-push]\n", PLAIN_INSTALL, True),
        ("default_install_hook_types: [pre-push]\n", INSTALL_STEP, True),
        ("default_stages: [commit]\n", INSTALL_STEP, False),
        ("default_stages: [pre-commit, push]\n", INSTALL_STEP, True),
    ],
    ids=["none", "pre-commit-only", "both", "pre-push-only", "no-push-stage", "legacy-push-stage"],
)
def test_the_install_step_installs_both_hooks_pre_commit_needs(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], types: str, step: str, also: bool
) -> None:
    """A plain pre-commit install is enough only where default_install_hook_types names both hook types."""
    repo = repo_with(tmp_path, {PRE_COMMIT: f"{types}repos:\n  - repo: local\n    hooks: []\n"})
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert step in lines(out)
    assert (ALSO in flat(out)) is also


def test_lefthook_wins_over_pre_commit(machine: Machine, tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"lefthook.yml": "pre-commit:\n  parallel: true\n", PRE_COMMIT: COMMENTED})
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == COMMENTED
    assert (repo / OURS).is_file()


def test_a_later_run_moves_the_launchers_and_notes_an_edited_entry(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    assert init(repo) == 0
    first = read(repo, PRE_COMMIT)
    machine.python = "3.15"
    capsys.readouterr()
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == launcher.move(first, NEW)
    assert "was edited" not in capsys.readouterr().out
    edited = read(repo, PRE_COMMIT).replace("stages: [pre-push]", "stages: [manual]")
    write(repo / PRE_COMMIT, edited)
    machine.python = launcher.BASE
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == launcher.move(edited, L)
    assert "stack-intel's entry in .pre-commit-config.yaml was edited" in capsys.readouterr().out


@pytest.mark.parametrize("args", [(), ("--add", "git-hooks")], ids=["later-run", "add"])
def test_inits_entry_under_another_id_is_still_inits(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], args: tuple[str, ...]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    assert init(repo) == 0
    renamed = read(repo, PRE_COMMIT).replace("id: stack-intel-doc-impact", "id: docs-before-commit")
    write(repo / PRE_COMMIT, renamed)
    machine.python = "3.15"
    capsys.readouterr()
    assert init(repo, *args) == 0
    assert read(repo, PRE_COMMIT) == launcher.move(renamed, NEW)
    assert "already runs stack-intel doc-impact" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "newline"),
    [
        ("# Hooks.\r\nrepos:\n  - repo: local\n    hooks: []\n", "\n"),
        ("repos:\r\n  - repo: local\r\n    hooks: []\r\n", "\r\n"),
        ("repos:\r\n  - repo: local\r\n    hooks: []", "\r\n"),
    ],
    ids=["lf-with-one-crlf", "crlf", "crlf-no-final-newline"],
)
def test_the_entry_takes_the_line_ending_of_the_list_it_joins(
    machine: Machine, tmp_path: Path, text: str, newline: str
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: text})
    (repo / PRE_COMMIT).write_bytes(text.encode())
    assert init(repo) == 0
    added = (repo / PRE_COMMIT).read_bytes().decode()[len(text) :]
    assert added.removeprefix(newline) == wiring_git.pre_commit_text(L, indent="  ", newline=newline)


PRE_COMMIT_HOOK = (
    "#!/usr/bin/env bash\n# File generated by pre-commit: https://pre-commit.com\n"
    "# ID: 138fd403232d2ddd5efb44317e38bf03\n"
)


@pytest.mark.parametrize("hooks", [(), ("pre-push",), ("pre-commit", "pre-push")], ids=["none", "pre-push", "both"])
def test_the_install_step_says_whether_this_clone_has_both_hooks(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: tuple[str, ...]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    for hook in hooks:
        fake(repo / ".git" / "hooks" / hook, PRE_COMMIT_HOOK)
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert INSTALL_STEP in lines(out)
    both = len(hooks) == 2
    assert ("The git hooks are on in this clone. Each teammate turns them on once in their clone:" in flat(out)) is both
    assert ("Turn on the git hooks in this clone and in each teammate's:" in flat(out)) is not both


def set_up_twice(repo: Path, capsys: pytest.CaptureFixture[str], *hooks: str, args: tuple[str, ...] = ()) -> str:
    """The output of a second run, after the clone got ``hooks`` as pre-commit installs them."""
    assert init(repo) == 0
    for hook in hooks:
        fake(repo / ".git" / "hooks" / hook, PRE_COMMIT_HOOK)
    capsys.readouterr()
    assert init(repo, *args) == 0
    return capsys.readouterr().out


def test_a_run_that_leaves_the_file_alone_adds_no_install_step_where_this_clone_has_the_hooks(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    out = set_up_twice(repo, capsys, "pre-commit", "pre-push")
    assert INSTALL_STEP not in lines(out)
    assert "teammate" not in out
    assert re.search(r"^Already set up: .*git hooks.* Nothing to write\.$", out, re.MULTILINE)


def test_a_run_that_leaves_the_file_alone_still_asks_for_the_hooks_this_clone_lacks(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    out = set_up_twice(repo, capsys, "pre-commit")
    assert "Turn on the git hooks in this clone:\n" in out
    assert "teammate" not in out
    assert INSTALL_STEP in lines(out)
    assert "git hooks" not in re.findall(r"^Already set up: .*$", out, re.MULTILINE)[0]


def test_a_dry_run_that_would_add_the_entry_prints_no_install_step(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {PRE_COMMIT: COMMENTED})
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert ".pre-commit-config.yaml" in out
    assert "install" not in out
    assert "Turn on the git hooks" not in out
    assert "teammate" not in out


@pytest.mark.parametrize("installed", [False, True])
def test_a_dry_run_lists_lefthooks_git_hooks_only_where_this_clone_has_them(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], installed: bool
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    for hook in ("pre-commit", "pre-push") if installed else ():
        fake(hooks_dir(repo) / hook, "# call_lefthook\n")
    capsys.readouterr()
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert ("git hooks. Nothing to write." in out) is installed
    said = "lefthook install again, which refreshes" if installed else "lefthook install, which turns on"
    assert f"Would run {said} the git hooks in this clone.\n" in out
    assert machine.installs() == [f"{repo.resolve()} install"]


WOULD_INSTALL = "Would run lefthook install, which turns on the git hooks in this clone."


def test_a_dry_run_names_the_lefthook_install_it_would_run_and_runs_nothing(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert re.search(r"^Would write \d+ files?\n(?:.*\n)+\n" + re.escape(WOULD_INSTALL) + r"\n", out, re.MULTILINE), out
    assert machine.installs() == []
    assert not (repo / OURS).exists()


def test_the_listing_without_a_terminal_names_the_lefthook_install_it_would_run(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert repo_init.main(["--repo-root", str(repo), "--skip", "agents"]) == 2
    assert WOULD_INSTALL in capsys.readouterr().out
    assert machine.installs() == []


def test_the_listing_before_the_prompt_says_will_run(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr(repo_init, "_confirm", lambda: False)
    repo = repo_with(tmp_path)
    assert repo_init.main(["--repo-root", str(repo), "--skip", "agents"]) == 0
    out = capsys.readouterr().out
    assert WOULD_INSTALL.replace("Would", "Will") in out
    assert "Would run" not in out
    assert machine.installs() == []


def test_a_run_that_writes_prints_no_install_preview(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "Would run" not in out
    assert "Will run" not in out
    assert machine.installs() == [f"{repo.resolve()} install"]


def test_a_dry_run_names_no_install_without_lefthook_on_path(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.without_lefthook()
    repo = repo_with(tmp_path)
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would run" not in out
    assert "Install lefthook and turn on the git hooks in this clone: uv tool install lefthook" in flat(out)


def test_a_dry_run_names_no_install_where_core_hooks_path_is_set(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write(tmp_path / "gitconfig", "[core]\n\thooksPath = /shared/hooks\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    repo = repo_with(tmp_path)
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would run" not in out
    assert "Turn on the git hooks in this clone once core.hooksPath is unset:" in flat(out)
    assert out.count("once core.hooksPath is unset") == 1


def test_a_dry_run_names_a_foreign_hook_lefthook_would_rename_instead_of_the_install(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    fake(hooks_dir(repo) / "pre-commit", "make lint\n")
    assert init(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would run" not in out
    assert "move .git/hooks/pre-commit into lefthook, then run: lefthook install" in flat(out)


def test_an_entry_an_earlier_release_wrote_becomes_todays(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = wiring_git.pre_commit_text(L, indent="  ").replace("name: stack-intel doc-check", "name: docs before a push")
    earlier_release(monkeypatch, tmp_path / "templates", "0.2.0", {wiring_git.PRE_COMMIT_KIND: yaml.safe_load(old)[0]})
    head = "repos:\n  - repo: local\n    hooks:\n      - id: lint\n        entry: make lint\n        language: system\n"
    tail = "# The end.\n"
    repo = repo_with(tmp_path, {PRE_COMMIT: head + old.replace("-p 3.14", "-p 3.15") + tail})
    assert init(repo) == 0
    assert read(repo, PRE_COMMIT) == head + wiring_git.pre_commit_text(L, indent="  ") + tail
    assert ".pre-commit-config.yaml updated to the current template" in flat(capsys.readouterr().out)


def real_pre_commit() -> str:
    binary = Path(sys.executable).parent / "pre-commit"
    if not binary.exists():
        unavailable("pre-commit is not installed in the environment (uv sync)")
    return str(binary)


def test_the_real_pre_commit_reads_the_entry_and_runs_the_line(machine: Machine, uvx: Path, tmp_path: Path) -> None:
    binary = real_pre_commit()
    own = "# Local checks.\nrepos:\n  - repo: local\n    hooks:\n      - id: lint\n        name: lint\n"
    own += "        entry: 'true'\n        language: system\n"
    repo = repo_with(tmp_path, {PRE_COMMIT: own})
    assert init(repo) == 0
    git(repo, "add", "-A")
    env = {
        **os.environ,
        "PATH": f"{uvx}:/usr/bin:/bin",
        "PRE_COMMIT_HOME": str(tmp_path / "pre-commit-home"),
        "UVX_LOG": str(tmp_path / "uvx.log"),
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "user-cache"),
        "CHECK_EXIT": "1",
    }
    valid = subprocess.run(
        [binary, "validate-config", PRE_COMMIT], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    assert valid.returncode == 0, valid.stdout + valid.stderr
    fake_uvx.cache(tmp_path / "uvx.log", "locked-1.0.1")
    write(tmp_path / "user-cache" / "latest-3.14", "1.0.1 locked\n")
    out = subprocess.run(
        [binary, "run", "--hook-stage", "pre-commit"], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    assert out.returncode == 1, out.stdout + out.stderr
    assert "ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 doc-impact --staged --fail-on-broken" in (
        out.stdout
    )
    assert "doc-check" not in out.stdout


def test_a_global_hooks_path_writes_the_piece_but_does_not_install(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write(tmp_path / "gitconfig", "[core]\n\thooksPath = /shared/hooks\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    assert (repo / "lefthook.yml").is_file()
    assert (repo / OURS).is_file()
    assert machine.installs() == []
    out = capsys.readouterr().out
    assert (
        "Turn on the git hooks in this clone once core.hooksPath is unset: "
        "git config --unset-all --global core.hooksPath lefthook install "
        "core.hooksPath is /shared/hooks in the global git config, and lefthook does not install while it is set."
    ) in flat(out)


def hooks_dir(repo: Path) -> Path:
    return repo / ".git" / "hooks"


def hook_names(repo: Path) -> list[str]:
    return sorted(path.name for path in hooks_dir(repo).iterdir() if not path.name.endswith(".sample"))


def test_a_hook_of_someone_elses_is_never_renamed(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    hook = fake(hooks_dir(repo) / "pre-commit", "make lint\n")
    assert init(repo) == 0
    assert (repo / OURS).is_file()
    assert hook_names(repo) == ["pre-commit"]
    assert hook.read_text() == "#!/bin/sh\nmake lint\n"
    assert (
        "Turn on the git hooks in this clone: move .git/hooks/pre-commit into lefthook, then run: lefthook install "
        "lefthook install would rename pre-commit to pre-commit.old, switching it off."
    ) in flat(capsys.readouterr().out)


def test_a_foreign_hook_beside_its_old_file_is_named_as_the_failure_it_is(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    hook = fake(hooks_dir(repo) / "pre-commit", "make lint\n")
    old = fake(hooks_dir(repo) / "pre-commit.old", "make older\n")
    assert init(repo) == 0
    assert hook_names(repo) == ["pre-commit", "pre-commit.old"]
    assert hook.read_text() == "#!/bin/sh\nmake lint\n"
    assert old.read_text() == "#!/bin/sh\nmake older\n"
    assert ("pre-commit and pre-commit.old both exist, so lefthook install would fail renaming pre-commit.") in flat(
        capsys.readouterr().out
    )
    run = subprocess.run([real_lefthook(), "install"], cwd=repo, capture_output=True, text=True, check=False)
    assert run.returncode != 0
    assert "can't rename pre-commit to pre-commit.old - file already exists" in run.stdout + run.stderr


def test_a_foreign_hook_that_mentions_lefthook_is_overwritten_so_the_note_says_so(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    hook = fake(hooks_dir(repo) / "pre-commit", "LEFTHOOK=0 make lint\n")
    assert init(repo) == 0
    assert hook_names(repo) == ["pre-commit"]
    assert "make lint" in hook.read_text()
    assert "pre-commit mentions LEFTHOOK, so lefthook install would take it for its own and overwrite it." in (
        flat(capsys.readouterr().out)
    )
    run = subprocess.run([real_lefthook(), "install"], cwd=repo, capture_output=True, text=True, check=False)
    assert run.returncode == 0
    assert "make lint" not in hook.read_text()
    assert hook_names(repo) == ["pre-commit", "pre-push"]


def test_a_foreign_hook_git_would_not_run_blocks_only_beside_its_old_file(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    hook = fake(hooks_dir(repo) / "pre-commit", "make lint\n")
    hook.chmod(0o644)
    assert init(repo) == 0
    assert "The git hooks are on in this clone" in capsys.readouterr().out
    hook.write_text("make lint\n")
    hook.chmod(0o644)
    fake(hooks_dir(repo) / "pre-push.old", "make older\n")
    fake(hooks_dir(repo) / "pre-push", "make push\n").chmod(0o644)
    assert init(repo) == 0
    assert "pre-push and pre-push.old both exist, so lefthook install would fail renaming pre-push." in flat(
        capsys.readouterr().out
    )


def test_a_hook_git_would_not_run_that_mentions_lefthook_still_blocks(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    hook = fake(hooks_dir(repo) / "pre-commit", "LEFTHOOK=0 keepme\n")
    hook.chmod(0o644)
    assert init(repo) == 0
    assert "keepme" in hook.read_text()
    assert hook_names(repo) == ["pre-commit"]
    assert "pre-commit mentions LEFTHOOK" in capsys.readouterr().out


def test_several_hooks_in_the_way_are_listed_after_one_lead_in(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    fake(hooks_dir(repo) / "pre-commit", "make lint\n")
    fake(hooks_dir(repo) / "pre-push", "make push\n")
    assert init(repo) == 0
    assert (
        "Turn on the git hooks in this clone: move .git/hooks/pre-commit and .git/hooks/pre-push into lefthook, "
        "then run: lefthook install "
        "lefthook install would rename pre-commit to pre-commit.old, switching it off. "
        "lefthook install would rename pre-push to pre-push.old, switching it off."
    ) in flat(capsys.readouterr().out)


def test_a_hook_the_config_does_not_name_is_left_alone_by_lefthook_and_by_init(
    machine: Machine, tmp_path: Path
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    fake(hooks_dir(repo) / "post-merge", "make sync\n")
    assert init(repo) == 0
    assert hook_names(repo) == ["post-merge", "pre-commit", "pre-push"]
    assert "make sync" in (hooks_dir(repo) / "post-merge").read_text()


def test_a_hook_named_only_in_the_local_config_blocks(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path, {"lefthook-local.yml": "post-merge:\n  commands:\n    sync:\n      run: make sync\n"})
    fake(hooks_dir(repo) / "post-merge", "make sync\n")
    assert init(repo) == 0
    assert hook_names(repo) == ["post-merge"]
    assert "lefthook install would rename post-merge to post-merge.old" in flat(capsys.readouterr().out)


def test_every_hook_counts_when_the_config_has_remotes_dump_does_not_fetch(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    remote = committed_repo(
        tmp_path / "remote", {"lefthook.yml": "post-merge:\n  commands:\n    sync:\n      run: make sync\n"}
    )
    config = f"remotes:\n  - git_url: {remote}\n    configs:\n      - lefthook.yml\n"
    repo = repo_with(tmp_path, {"lefthook.yml": config})
    hook = fake(hooks_dir(repo) / "post-merge", "make sync\n")
    assert init(repo) == 0
    assert hook_names(repo) == ["post-merge"]
    assert "make sync" in hook.read_text()
    assert "lefthook install would rename post-merge to post-merge.old" in flat(capsys.readouterr().out)


def test_a_dump_that_fails_leaves_every_hook_name_in_play(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake(
        machine.bin / "lefthook",
        '[ "$1" != dump ] || { echo debug; exit 1; }\necho "$PWD $*" >> ' + str(machine.lefthook_log),
    )
    repo = repo_with(tmp_path)
    fake(hooks_dir(repo) / "post-merge", "make sync\n")
    assert init(repo) == 0
    assert machine.installs() == []
    assert "lefthook install would rename post-merge to post-merge.old" in flat(capsys.readouterr().out)


def test_a_verbose_lefthook_still_dumps_the_config(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    monkeypatch.setenv("LEFTHOOK_VERBOSE", "1")
    repo = repo_with(tmp_path)
    hook = fake(hooks_dir(repo) / "pre-commit", "make lint\n")
    assert init(repo) == 0
    assert hook_names(repo) == ["pre-commit"]
    assert "make lint" in hook.read_text()
    assert "lefthook install would rename pre-commit to pre-commit.old" in flat(capsys.readouterr().out)


@pytest.mark.parametrize(
    "name", ["post-merge.old", "post-merge.legacy.handmade-20261105", "pre-commit.bak", "pre-commit.old"]
)
def test_a_backup_in_the_hooks_directory_blocks_nothing(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    backup = fake(hooks_dir(repo) / name, "make lint\n")
    assert init(repo) == 0
    assert backup.read_text() == "#!/bin/sh\nmake lint\n"
    assert {"pre-commit", "pre-push"} <= set(hook_names(repo))
    assert "\nThe git hooks are on in this clone (init ran lefthook install).\n" in capsys.readouterr().out


def test_hooks_lefthook_wrote_do_not_block_the_install(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.with_real_lefthook()
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    first = (hooks_dir(repo) / "pre-commit").read_text()
    capsys.readouterr()
    assert init(repo) == 0
    assert "\nThe git hooks are on in this clone.\n" in capsys.readouterr().out
    assert (hooks_dir(repo) / "pre-commit").read_text() == first
    assert hook_names(repo) == ["pre-commit", "pre-push"]


def crlf(path: Path) -> None:
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))


def drop_staged(path: Path) -> None:
    path.write_text(path.read_text().replace("doc-impact --staged", "doc-impact"))


def unextended(path: Path) -> None:
    path.write_text(path.read_text().replace(EXTENDS, ""))


BOTH_HOOKS = ("pre-commit", "pre-push")


def as_released(version: str) -> str:
    """``.stack-intel/lefthook.yml`` as ``version`` wrote it."""
    return (template_snapshots.DIRECTORY / version / template_snapshots.LEFTHOOK).read_text(encoding="utf-8")


def as_rc10_wrote_it(path: Path) -> None:
    path.write_text(as_released("0.3.0rc10"))


@pytest.mark.parametrize(
    ("hooks", "change", "ran"),
    [
        (BOTH_HOOKS, None, False),
        (BOTH_HOOKS, (OURS, crlf), False),
        (BOTH_HOOKS, ("AGENTS.md", Path.unlink), False),
        (BOTH_HOOKS, (OURS, as_rc10_wrote_it), True),
        (BOTH_HOOKS, (OURS, Path.unlink), True),
        (BOTH_HOOKS, ("lefthook.yml", unextended), True),
        ((), None, True),
        (("pre-commit",), None, True),
    ],
    ids=[
        "nothing-changed",
        "line-ends-only",
        "another-file-rewritten",
        "our-hook-file-rewritten",
        "our-hook-file-created",
        "main-config-rewritten",
        "hooks-gone",
        "one-hook-only",
    ],
)
def test_a_rerun_says_init_ran_lefthook_only_when_that_turned_the_hooks_on_or_refreshed_them(
    machine: Machine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    hooks: tuple[str, ...],
    change: tuple[str, Callable[[Path], None]] | None,
    ran: bool,
) -> None:
    repo = repo_with(tmp_path)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    for hook in hooks:
        fake(hooks_dir(repo) / hook, "# call_lefthook\n")
    if change is not None:
        rel, edit = change
        edit(repo / rel)
    capsys.readouterr()
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    said = " (init ran lefthook install)" if ran else ""
    assert f"\nThe git hooks are on in this clone{said}.\n" in capsys.readouterr().out
    assert machine.installs() == [f"{repo.resolve()} install"] * 2


def test_a_second_work_tree_does_not_install(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = committed_repo(tmp_path / "repo", {"README.md": "# Shop\n"})
    git(repo, "worktree", "add", "-q", str(tmp_path / "other"))
    assert init(repo) == 0
    assert (repo / OURS).is_file()
    assert machine.installs() == []
    assert (
        "Turn on the git hooks in this clone: lefthook install Its 2 work trees share the hooks, and on a branch "
        "without the lefthook config every commit prints lefthook's notice."
    ) in flat(capsys.readouterr().out)


def test_the_real_lefthook_runs_the_hook_and_passes_with_the_note(machine: Machine, tmp_path: Path) -> None:
    binary = real_lefthook()
    machine.without_lefthook()
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    git(repo, "add", "README.md")
    env = {**os.environ, "PATH": f"{machine.bin}:/usr/bin:/bin"}
    out = subprocess.run(
        [binary, "run", "pre-commit", "--no-auto-install"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"{NO_RECORD}; skipped\n" in out.stdout + out.stderr, "no record, and no uv to fetch one with"


def hook_lines() -> dict[str, str]:
    data = yaml.safe_load(wiring_git.hooks_text(L))
    before_push = L.git_hook(wiring_git.CHECK_ARGS, quiet=True)
    return {"pre-commit": next(iter(data["pre-commit"]["commands"].values()))["run"], "pre-push": before_push}


def run_line(line: str, bin_dir: Path, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    full = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "UVX_LOG": str(tmp_path / "uvx.log"),
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "user-cache"),
        **env,
    }
    return subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, env=full, check=False)


@pytest.fixture
def uvx(tmp_path: Path) -> Path:
    return fake_uvx.install(tmp_path / "uvx-bin")


@pytest.mark.parametrize("code", ["0", "1"])
def test_the_pre_push_script_runs_both_checks_and_fails_with_either(uvx: Path, tmp_path: Path, code: str) -> None:
    out = run_line(wiring_git.script_text(L), uvx, tmp_path, CHECK_EXIT=code)
    assert out.returncode == int(code), out.stdout + out.stderr
    ran = (tmp_path / "uvx.log").read_text(encoding="utf-8")
    assert " doc-check" in ran
    assert " route-check --pushed" in ran


def test_the_pre_push_check_runs_plain_on_a_release_without_pushed(uvx: Path, tmp_path: Path) -> None:
    out = run_line(
        L.git_hook(wiring_git.CHECK_PUSH_ARGS, quiet=True),
        uvx,
        tmp_path,
        REFUSES="1.0.1",
        REFUSES_ARG="--pushed",
        REFUSAL="stack-intel: error: unrecognized arguments: --pushed",
    )
    assert out.returncode == 0, out.stdout + out.stderr
    ran = (tmp_path / "uvx.log").read_text(encoding="utf-8")
    assert " doc-check --pushed\n" in ran
    assert " doc-check\n" in ran


def test_a_push_checked_on_the_work_tree_alone_says_so_though_it_passes(uvx: Path, tmp_path: Path) -> None:
    note = "doc-check: checked the work tree, uncommitted changes included: git checkout failed"
    out = run_line(
        L.git_hook(wiring_git.CHECK_PUSH_ARGS, quiet=True),
        uvx,
        tmp_path,
        REFUSES="1.0.1",
        REFUSE_EXIT="0",
        REFUSAL=note,
    )
    assert (out.returncode, out.stdout) == (0, note + "\n"), out.stdout + out.stderr


_OLDER_ONE = "doc-check: 1 finding was already at 1a2b3c4d5e6f; run doc-check without --pushed to list it"
_OLDER_MANY = "doc-check: 12 findings were already at 1a2b3c4d5e6f; run doc-check without --pushed to list them"
_UNSEEN_ONE = (
    "doc-check: 1 other new finding, with no rename, removal or similar name, does not fail; run doc-check without "
    "--pushed to list it"
)
_UNSEEN_MANY = (
    "doc-check: 12 other new findings, with no rename, removal or similar name, do not fail; run doc-check without "
    "--pushed to list them"
)
_PASSING = (
    "docs/a.md:3: stale path: app/x.py (renamed to app/y.py). Fix: name app/y.py. Does not fail",
    "my docs/b c.md:12: unknown symbol: `f()`. Fix: remove the mention. Does not fail",
)
_WORK_TREE = "doc-check: checked the work tree, uncommitted changes included: git checkout failed"
# What else a passing run prints, a line that only quotes the words among it.
_HELD_BACK = (
    "ⓘ 1 analysis limitation(s) — informational, results stay usable:",
    "  • [not_configured] a table that was already at its default. Does not fail the check",
    "doc-check: 14 findings in 2 docs (14 references, 14 checked); 0 agent files (0 references, 0 findings)",
)


@pytest.mark.parametrize(
    "said",
    [
        (),
        (_OLDER_ONE,),
        (_OLDER_MANY,),
        (_WORK_TREE, _OLDER_MANY),
        (_UNSEEN_ONE,),
        (_UNSEEN_MANY,),
        _PASSING,
        (*_PASSING, _UNSEEN_MANY, _OLDER_ONE),
    ],
    ids=[
        "nothing to say",
        "one older",
        "several older",
        "older, from the work tree",
        "one other new",
        "several other new",
        "new with a sign",
        "all of them",
    ],
)
@pytest.mark.parametrize("hook", ["lefthook script", "pre-commit entry"])
def test_a_push_that_passes_says_what_it_leaves(uvx: Path, tmp_path: Path, hook: str, said: tuple[str, ...]) -> None:
    line = wiring_git.script_text(L)
    if hook == "pre-commit entry":
        line = yaml.safe_load(wiring_git.pre_commit_text(L))[0]["hooks"][1]["args"][0]
    out = run_line(
        line,
        uvx,
        tmp_path,
        REFUSES="1.0.1",
        REFUSES_ARG="doc-check --pushed",
        REFUSE_EXIT="0",
        REFUSAL="\n".join((*_HELD_BACK, *said)),
    )
    assert (out.returncode, out.stdout.splitlines()) == (0, list(said)), out.stdout + out.stderr


def test_the_pre_push_script_skips_a_recorded_release_without_route_check(uvx: Path, tmp_path: Path) -> None:
    refusal = "stack-intel: error: argument command: invalid choice: 'route-check' (choose from 'doc-check')"
    out = run_line(
        L.git_hook(wiring_git.ROUTE_PUSH_ARGS, quiet=True, added=True),
        uvx,
        tmp_path,
        REFUSES="1.0.1",
        REFUSAL=refusal,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "1.0.1 has no route-check; skipped" in out.stdout


def uvx_calls(tmp_path: Path, count: int) -> list[str]:
    return fake_uvx.calls(tmp_path / "uvx.log", count)


LEARN = fake_uvx.learn_call()
PROBE = "-p 3.14 stack-intel[locked]==1.0.1 --version"
OFFLINE = "--offline -p 3.14 stack-intel[locked]==1.0.1"


NO_RECORD = "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it"
NOT_CACHED = (
    "stack-intel: 1.0.1, the recorded release, does not start from uv's cache and could not be fetched; "
    "one online run fetches it"
)


@pytest.mark.parametrize("hook", ["pre-commit", "pre-push"])
def test_a_hook_line_passes_with_a_note_that_names_the_cause(uvx: Path, tmp_path: Path, hook: str) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    line = hook_lines()[hook]
    no_uv = run_line(line, empty, tmp_path)
    assert (no_uv.returncode, no_uv.stdout) == (
        0,
        "stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped\n",
    )
    no_record = run_line(line, uvx, tmp_path, FAILS="1")
    assert (no_record.returncode, no_record.stdout) == (0, f"{NO_RECORD}; skipped\n")
    write(tmp_path / "user-cache" / "latest-3.14", "1.0.1 locked\n")
    not_cached = run_line(line, uvx, tmp_path, FAILS="1")
    assert (not_cached.returncode, not_cached.stdout) == (0, f"{NOT_CACHED}; skipped\n")


def test_a_finding_fails_the_hook(uvx: Path, tmp_path: Path) -> None:
    """The record is there before both lines: each line's detached refresh rewrites it, so a line run after
    another reads it whether or not that refresh has finished.
    """
    fake_uvx.cache(tmp_path / "uvx.log", "locked-1.0.1")
    write(tmp_path / "user-cache" / "latest-3.14", "1.0.1 locked\n")
    named = "--offline -p 3.14 stack-intel[locked]==1.0.1"
    lines = hook_lines()
    commit = run_line(lines["pre-commit"], uvx, tmp_path, CHECK_EXIT="1")
    assert commit.returncode == 1
    assert commit.stdout == f"ran locked 1.0.1: {named} doc-impact --staged --fail-on-broken\n"
    push = run_line(lines["pre-push"], uvx, tmp_path, CHECK_EXIT="3")
    assert (push.returncode, push.stdout) == (3, f"ran locked 1.0.1: {named} doc-check\n"), "the check's own code"


@pytest.mark.parametrize(("hook", "args"), [("pre-commit", wiring_git.IMPACT_ARGS), ("pre-push", "doc-check")])
def test_a_hook_line_refreshes_after_warm_and_checks_offline(uvx: Path, tmp_path: Path, hook: str, args: str) -> None:
    fake_uvx.cache(tmp_path / "uvx.log", "locked-1.0.1")
    write(tmp_path / "user-cache" / "latest-3.14", "1.0.1 locked\n")
    assert run_line(hook_lines()[hook], uvx, tmp_path).returncode == 0
    found = uvx_calls(tmp_path, 4)
    assert found[0] == f"{OFFLINE} --version"
    assert sorted(found[1:]) == sorted([LEARN, PROBE, f"{OFFLINE} {args}"])


@pytest.mark.parametrize("cached", [(), ("locked-1.0.0",)], ids=["empty", "older-cached-without-record"])
def test_without_a_record_a_hook_line_fetches_the_newest_release_first(
    uvx: Path, tmp_path: Path, cached: tuple[str, ...]
) -> None:
    fake_uvx.cache(tmp_path / "uvx.log", *cached)
    out = run_line(hook_lines()["pre-commit"], uvx, tmp_path, LOCKED_FAILS="1")
    assert out.returncode == 0
    assert out.stderr == "stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked\n"
    assert uvx_calls(tmp_path, 7)[:4] == [
        LEARN,
        PROBE,
        "-p 3.14 stack-intel==1.0.1 --version",
        "--offline -p 3.14 stack-intel==1.0.1 --version",
    ]


def test_a_hook_line_that_cannot_start_does_not_refresh(uvx: Path, tmp_path: Path) -> None:
    out = run_line(hook_lines()["pre-commit"], uvx, tmp_path, OFFLINE_FAILS="1", FAILS="")
    assert (out.returncode, out.stdout) == (
        0,
        "stack-intel: 1.0.1 was fetched but does not start from uv's cache; skipped\n",
    )
    subprocess.run(["sleep", "0.2"], check=True)
    assert uvx_calls(tmp_path, 3) == [LEARN, PROBE, f"{OFFLINE} --version"]


def test_the_real_lefthook_returns_while_the_refresh_still_runs(machine: Machine, tmp_path: Path) -> None:
    binary = real_lefthook()
    machine.without_lefthook()
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    git(repo, "add", "README.md")
    write(tmp_path / "cache" / f"latest-{launcher.BASE}", "1.0.1 locked\n")
    done = tmp_path / "refresh-may-end"
    fake(
        machine.bin / "uvx",
        f'echo "$*" >> {machine.uvx_log}\n'
        'case "$*" in *--offline*) exit 0;; esac\n'
        f"i=0; while [ ! -e {done} ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i + 1)); done\n",
    )
    fake(
        machine.bin / "uv",
        f'echo "uv $*" >> {machine.uvx_log}\n'
        f"i=0; while [ ! -e {done} ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i + 1)); done\n",
    )
    env = {**os.environ, "PATH": f"{machine.bin}:/usr/bin:/bin"}
    start = time.monotonic()
    out = subprocess.run(
        [binary, "run", "pre-commit", "--no-auto-install"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed = time.monotonic() - start
    done.touch()
    assert out.returncode == 0, out.stdout + out.stderr
    assert elapsed < 30, "the commit waited for the download"
    assert LEARN in uvx_calls(tmp_path, 3)


def test_a_clean_push_is_silent(uvx: Path, tmp_path: Path) -> None:
    out = run_line(hook_lines()["pre-push"], uvx, tmp_path)
    assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


def github_remote(repo: Path) -> None:
    git(repo, "remote", "add", "origin", "https://github.com/acme/shop.git")


def origin_head(repo: Path, branch: str) -> None:
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}")


def test_a_github_remote_gets_the_workflow_on_its_default_branch(machine: Machine, tmp_path: Path) -> None:
    repo = repo_with(tmp_path)
    github_remote(repo)
    origin_head(repo, "trunk")
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == wiring_git.workflow_text(L, "trunk")
    assert yaml.safe_load(read(repo, WORKFLOW))[True] == {"push": {"branches": ["trunk"]}, "pull_request": None}


def test_a_workflows_directory_without_a_remote_gets_it_on_pull_requests_only(machine: Machine, tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {".github/workflows/build.yml": "on: push\njobs: {}\n"})
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == wiring_git.workflow_text(L, None)
    assert yaml.safe_load(read(repo, WORKFLOW))[True] == {"pull_request": None}


_ANOTHER_CI = (
    "It needs the full history: without it every finding counts. A job on the target branch itself would compare the "
    "pushed commit with itself and pass every break: there, give --base the tip before the push (GitLab: "
    "$CI_COMMIT_BEFORE_SHA) or run plain doc-check."
)


def test_without_github_the_piece_is_skipped_with_the_command(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    git(repo, "remote", "add", "origin", "https://gitlab.com/acme/shop.git")
    assert init(repo) == 0
    assert not (repo / ".github").exists()
    assert (
        "CI workflow not a GitHub repository (no .github/workflows/ and no github.com remote). In another CI, run "
        "this in a merge or pull request job: "
        f"{L.text} doc-check --base origin/<target branch> {_ANOTHER_CI}"
    ) in flat(capsys.readouterr().out)


def test_another_workflow_that_runs_doc_check_counts_as_set_up(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own = "on: pull_request\njobs:\n  d:\n    steps:\n      - run: uv run stack-intel doc-check\n"
    repo = repo_with(tmp_path, {".github/workflows/docs.yml": own})
    assert init(repo) == 0
    assert not (repo / WORKFLOW).exists()
    assert ".github/workflows/docs.yml already runs stack-intel doc-check" in capsys.readouterr().out


@pytest.mark.parametrize("branch", ["main", None, "release/1.x", "weird: #branch", "1.0", "true", "null", "0x1f"])
def test_the_workflow_is_safe(branch: str | None) -> None:
    text = wiring_git.workflow_text(L, branch)
    data = yaml.safe_load(text)
    assert data["permissions"] == {"contents": "read"}
    assert data[True].get("push", {}).get("branches") == ([branch] if branch else None)
    steps = data["jobs"]["docs"]["steps"]
    assert steps[0]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    runs = [step["run"] for step in steps if "run" in step]
    assert runs[0] == L.ci(wiring_git.CHECK_CI_ARGS) + "\n"
    assert not any("${{" in run for run in runs)
    assert launcher.move(text, NEW) == wiring_git.workflow_text(NEW, branch), "every launcher in it moves"


def test_the_workflow_passes_zizmor(tmp_path: Path) -> None:
    zizmor = Path(sys.executable).parent / "zizmor"
    if not zizmor.exists():
        unavailable("zizmor is not installed in the environment (uv sync)")
    path = write(tmp_path / ".github" / "workflows" / "stack-intel.yml", wiring_git.workflow_text(L, "main"))
    out = subprocess.run([str(zizmor), "--offline", "--quiet", str(path)], capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stdout + out.stderr


def test_the_check_step_runs_the_newest_release_and_gives_the_checks_exit_code(uvx: Path, tmp_path: Path) -> None:
    fake_uvx.cache(tmp_path / "uvx.log", "locked-1.0.0")
    step = yaml.safe_load(wiring_git.workflow_text(L, "main"))["jobs"]["docs"]["steps"][2]
    assert step["name"] == "Docs check"
    env = {"GITHUB_BASE_REF": "main"}
    out = run_line(step["run"], uvx, tmp_path, LOCKED_FAILS="1", CHECK_EXIT="1", **env)
    assert out.returncode == 1
    assert out.stdout.splitlines() == [
        "::warning::stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked",
        "ran unlocked 1.0.1: -p 3.14 stack-intel==1.0.1 doc-check --base origin/main",
    ]
    assert run_line(step["run"], uvx, tmp_path, LOCKED_FAILS="1").returncode == 0
    locked = run_line(step["run"], uvx, tmp_path, CHECK_EXIT="1", **env)
    ran = "ran locked 1.0.1: -p 3.14 stack-intel[locked]==1.0.1 doc-check --base origin/main\n"
    assert (locked.returncode, locked.stdout) == (1, ran)
    assert run_line(step["run"], uvx, tmp_path, FAILS="1").returncode == 1, "no version learned fails the step"


def test_an_upgrade_replaces_a_pristine_workflow_keeping_its_branch(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    github_remote(repo)
    origin_head(repo, "main")
    assert init(repo) == 0
    origin_head(repo, "trunk")
    machine.python = "3.15"
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == wiring_git.workflow_text(NEW, "main")
    assert read(repo, OURS) == wiring_git.hooks_text(NEW)
    out = capsys.readouterr().out
    assert ".github/workflows/stack-intel.yml updated to the current template" in flat(out)
    assert "was edited" not in out


def test_an_upgrade_brings_a_changed_template(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/build.yml": "on: push\njobs: {}\n"})
    assert init(repo) == 0

    shipped = wiring_git.workflow_text

    def changed(value: Launcher, branch: str | None) -> str:
        return shipped(value, branch).replace("timeout-minutes: 15", "timeout-minutes: 20")

    monkeypatch.setattr(wiring_git, "workflow_text", changed)
    machine.python = "3.15"
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == changed(NEW, None)


def test_an_edited_workflow_keeps_its_shape_and_its_launchers_move(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/build.yml": "on: push\njobs: {}\n"})
    assert init(repo) == 0
    edited = read(repo, WORKFLOW).replace("runs-on: ubuntu-latest", "runs-on: self-hosted")
    write(repo / WORKFLOW, edited)
    machine.python = "3.15"
    capsys.readouterr()
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == launcher.move(edited, NEW)
    assert "runs-on: self-hosted" in read(repo, WORKFLOW)
    assert L.text not in read(repo, WORKFLOW)
    out = capsys.readouterr().out
    assert f"{WORKFLOW} was edited, so init keeps it as it is" in flat(out)
    assert ".github/workflows/stack-intel.yml stack-intel command updated" in flat(out)


def test_a_workflow_an_earlier_release_wrote_unchanged_is_replaced_and_gains_the_concurrency_group(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = (template_snapshots.DIRECTORY / "0.3.0rc7" / template_snapshots.WORKFLOW).read_text(encoding="utf-8")
    assert "concurrency:" not in old
    repo = repo_with(tmp_path, {WORKFLOW: old})
    assert init(repo) == 0
    now = read(repo, WORKFLOW)
    assert now == wiring_git.workflow_text(L, "main")
    assert "\nconcurrency:\n  group: ${{ github.workflow }}-" in now
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in now
    assert ".github/workflows/stack-intel.yml updated to the current template" in flat(capsys.readouterr().out)


def test_an_edited_earlier_workflow_keeps_its_shape_and_gets_no_concurrency_group(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = (template_snapshots.DIRECTORY / "0.3.0rc7" / template_snapshots.WORKFLOW).read_text(encoding="utf-8")
    edited = old.replace("runs-on: ubuntu-latest", "runs-on: self-hosted")
    repo = repo_with(tmp_path, {WORKFLOW: edited})
    assert init(repo) == 0
    now = read(repo, WORKFLOW)
    assert "runs-on: self-hosted" in now
    assert "concurrency:" not in now
    assert yaml.safe_load(now)["jobs"]["docs"]["steps"][2]["run"] == todays_runs()[0]
    assert "updated to the current template" not in flat(capsys.readouterr().out)


def test_the_headers_say_what_init_does_with_an_edited_file() -> None:
    header = (
        "# Written by stack-intel init: run uvx stack-intel@latest init to update it. "
        "Once edited, init keeps your edits and updates only its stack-intel commands."
    )
    assert wiring_git.hooks_text(L).splitlines()[0] == header
    assert wiring_git.script_text(L).splitlines()[:2] == ["#!/bin/sh", header]
    assert wiring_git.workflow_text(L, "main").splitlines()[0] == header


def test_init_keeps_a_lefthook_file_someone_added_a_comment_to(machine: Machine, tmp_path: Path) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    write(repo / OURS, read(repo, OURS) + "# mine\n")
    assert init(repo) == 0
    assert read(repo, OURS) == wiring_git.hooks_text(L) + "# mine\n"


@pytest.mark.parametrize("branch", ["c++", "!x"])
def test_a_default_branch_github_reads_as_a_pattern_runs_on_pull_requests_only(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], branch: str
) -> None:
    repo = repo_with(tmp_path)
    github_remote(repo)
    origin_head(repo, branch)
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == wiring_git.workflow_text(L, None)
    assert f"The default branch {branch!r} has characters GitHub's branch filters read" in capsys.readouterr().out


def test_an_unchanged_edited_workflow_is_not_noted(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/build.yml": "on: push\njobs: {}\n"})
    assert init(repo) == 0
    write(repo / WORKFLOW, read(repo, WORKFLOW).replace("ubuntu-latest", "self-hosted"))
    capsys.readouterr()
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "was edited" not in out
    assert "Nothing to write." in out


def test_a_reformatted_workflow_still_upgrades_with_every_piece(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    github_remote(repo)
    origin_head(repo, "main")
    assert init(repo) == 0
    original = read(repo, WORKFLOW)
    learned = L.learned(locked=False, own="")
    unlocked = re.search(rf'unlocked"\n *{re.escape(learned)} doc-check', original)
    assert unlocked is not None
    reformatted = original.replace(unlocked[0], f'unlocked"; {learned} doc-check')
    write(repo / WORKFLOW, reformatted)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "set up")
    machine.python = "3.15"
    capsys.readouterr()
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "already runs stack-intel its own way" not in out
    assert "git-hooks:" not in out
    assert "  ci:" not in out
    assert read(repo, WORKFLOW) == reformatted.replace("-p 3.14", "-p 3.15").replace(
        "--python-version 3.14", "--python-version 3.15"
    )
    assert read(repo, OURS) == wiring_git.hooks_text(NEW)


def test_an_edited_rc6_workflow_takes_todays_run_scripts_and_keeps_the_rest(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """rc6's scripts ran `'stack-intel[locked]@latest'` once moved, which uv can resolve to an older release;
    an edit elsewhere in the file must not keep them.
    """
    repo = repo_with(tmp_path)
    github_remote(repo)
    origin_head(repo, "main")
    rc6 = (template_snapshots.DIRECTORY / "0.3.0rc6" / template_snapshots.WORKFLOW).read_text(encoding="utf-8")
    lint = "      - name: Lint\n        run: make lint\n"
    edited = rc6.replace("name: stack-intel\n", "name: Docs gate\n").replace("name: Docs check", "name: Check docs")
    write(repo / WORKFLOW, edited + lint)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "set up by rc6, then edited")
    capsys.readouterr()
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "replaces only the run scripts an earlier release wrote" in flat(out)
    text = read(repo, WORKFLOW)
    assert "@0.3.0rc6" not in text
    assert text.endswith(lint)
    assert "name: Docs gate\n" in text
    steps = yaml.safe_load(text)["jobs"]["docs"]["steps"]
    assert [step.get("name") for step in steps] == [None, None, "Check docs", "Doc impact", "Lint"]
    assert [step["run"] for step in steps[2:4]] == todays_runs()
    assert steps[4]["run"] == "make lint"
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == text, "a second run writes nothing"


def rc6_runs() -> tuple[str, str]:
    """rc6's Docs check and Doc impact scripts, their launchers moved as ``init`` moves them."""
    rc6 = yaml.safe_load((template_snapshots.DIRECTORY / "0.3.0rc6" / template_snapshots.WORKFLOW).read_text())
    check, impact = rc6["jobs"]["docs"]["steps"][2:4]
    return launcher.move(check["run"], L), launcher.move(impact["run"], L)


def todays_runs() -> list[str]:
    """Today's Docs check and Doc impact scripts, the two rc6 had too."""
    steps = yaml.safe_load(wiring_git.workflow_text(L, "main"))["jobs"]["docs"]["steps"]
    return [step["run"] for step in steps if step.get("name") in ("Docs check", "Doc impact")]


def test_an_earlier_script_in_a_flow_style_step_is_replaced_as_a_quoted_scalar() -> None:
    check, impact = rc6_runs()
    text = (
        "jobs:\n  docs:\n    steps:\n"
        f"      - {{name: Docs check, run: {json.dumps(check)}}}\n"
        f"      - {{name: Doc impact, run: {json.dumps(impact)}, continue-on-error: true}}\n"
        "      - {name: Lint, run: make lint}\n"
    )
    steps = yaml.safe_load(wiring_git._stale_runs(text, L))["jobs"]["docs"]["steps"]
    assert [step["run"] for step in steps] == [*todays_runs(), "make lint"]
    assert steps[1]["continue-on-error"] is True


def test_an_earlier_script_keeps_a_crlf_files_newlines() -> None:
    check, _ = rc6_runs()
    script = "".join(f"          {line}\n" for line in check.removesuffix("\n").split("\n"))
    text = f"jobs:\n  docs:\n    steps:\n      - name: Docs check\n        run: |\n{script}      - run: make lint\n"
    out = wiring_git._stale_runs(text.replace("\n", "\r\n"), L)
    assert "\n" not in out.replace("\r\n", "")
    steps = yaml.safe_load(out)["jobs"]["docs"]["steps"]
    assert [step["run"] for step in steps] == [todays_runs()[0], "make lint"]


def test_a_script_an_anchor_names_is_replaced_once() -> None:
    check, _ = rc6_runs()
    text = (
        "jobs:\n  docs:\n    steps:\n"
        f"      - name: Docs check\n        run: &check {json.dumps(check)}\n"
        "      - name: Docs check again\n        run: *check\n"
    )
    steps = yaml.safe_load(wiring_git._stale_runs(text, L))["jobs"]["docs"]["steps"]
    assert [step["run"] for step in steps] == [todays_runs()[0]] * 2


@pytest.mark.parametrize("rel", [WORKFLOW, OURS])
def test_a_file_an_older_template_wrote_without_p_is_inits_and_gains_it(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    repo = repo_with(tmp_path)
    github_remote(repo)
    origin_head(repo, "main")
    assert init(repo) == 0
    rc6 = (template_snapshots.DIRECTORY / "0.3.0rc6" / template_snapshots.WORKFLOW).read_text(encoding="utf-8")
    write(repo / WORKFLOW, rc6.replace("-p 3.14 ", ""))
    write(repo / OURS, wiring_git.hooks_text(L).replace("-p 3.14 ", ""))
    assert f"-p {launcher.BASE}" not in read(repo, rel)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "set up by an older release")
    machine.version = "1.1.0"
    capsys.readouterr()
    assert init(repo) == 0
    out = capsys.readouterr().out
    assert "already runs stack-intel its own way" not in out
    assert "was edited" not in out
    assert read(repo, WORKFLOW) == wiring_git.workflow_text(L, "main")
    assert read(repo, OURS) == wiring_git.hooks_text(L)
    assert f"-p {launcher.BASE} " in read(repo, rel)


@pytest.mark.parametrize("version", ["0.3.0rc6", "0.3.0rc7", "0.3.0rc9", "0.3.0rc10"])
def test_a_hook_file_an_earlier_release_wrote_moves_to_the_script(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str
) -> None:
    repo = repo_with(tmp_path, {OURS: as_released(version), "lefthook.yml": EXTENDS})
    assert init(repo) == 0
    assert read(repo, OURS) == wiring_git.hooks_text(L)
    assert read(repo, SCRIPT) == wiring_git.script_text(L)
    out = flat(capsys.readouterr().out)
    assert "lefthook.yml (updated to the current template)" in out
    assert "was edited" not in out


@pytest.mark.parametrize(
    "released",
    # A release that changed nothing here wrote the same text.
    list(dict.fromkeys(template_snapshots.released(template_snapshots.SCRIPT))),
    ids=lambda text: f"{len(text)}-characters",
)
@pytest.mark.parametrize("python", ["3.14", "3.15"])
def test_a_script_an_earlier_release_wrote_is_written_as_it_is_now(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], released: str, python: str
) -> None:
    repo = repo_with(tmp_path, {SCRIPT: released.replace("3.14", python)})
    assert init(repo) == 0
    assert read(repo, SCRIPT) == wiring_git.script_text(L)
    assert "was edited" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "edited",
    [("#!/bin/sh\n", "#!/bin/sh\n# Copyright\n"), (f"{wiring_git._LEFTHOOK_HEADER}\n", "")],
    ids=["a-line-above-the-header", "no-header"],
)
def test_an_edited_script_moves_the_record_it_reads_to_the_new_python(edited: tuple[str, str]) -> None:
    script = wiring_git.script_text(L).replace(*edited)
    assert "latest-3.14" not in launcher.move(script, NEW)


def test_an_edited_hook_file_keeps_its_run_command_and_the_note_says_what_to_change(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edited = as_released("0.3.0rc10").replace("pre-push:\n", "pre-push:\n  parallel: true\n")
    repo = repo_with(tmp_path, {OURS: edited, "lefthook.yml": EXTENDS})
    machine.python = "3.15"
    assert init(repo) == 0
    assert read(repo, OURS) == launcher.move(edited, NEW)
    assert read(repo, SCRIPT) == wiring_git.script_text(NEW)
    out = flat(capsys.readouterr().out)
    assert f"{OURS} was edited, so init keeps it as it is" in out
    assert "lefthook skips its pre-push run: when another branch or a tag is pushed" in out
    assert "scripts: stack-intel-doc-check: runner: sh" in out
    assert "run: exit 0" in out


def test_an_edited_hook_file_with_the_script_gets_no_advice_about_run(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    edited = read(repo, OURS).replace("pre-push:\n", "pre-push:\n  parallel: true\n")
    write(repo / OURS, edited)
    capsys.readouterr()
    assert init(repo) == 0
    assert read(repo, OURS) == edited
    out = flat(capsys.readouterr().out)
    assert f"{OURS} was edited, so init keeps it as it is" in out
    assert "lefthook skips" not in out


def test_an_edited_script_is_kept_and_its_launchers_move(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo) == 0
    edited = read(repo, SCRIPT).replace("command -v uvx", "export X=1; command -v uvx")
    write(repo / SCRIPT, edited)
    machine.python = "3.15"
    capsys.readouterr()
    assert init(repo) == 0
    assert read(repo, SCRIPT) == launcher.move(edited, NEW)
    assert L.text not in read(repo, SCRIPT)
    assert f"{SCRIPT} was edited, so init keeps it as it is" in flat(capsys.readouterr().out)


@pytest.mark.parametrize(
    "command",
    [
        "commands:\n    docs:\n      run: uv run stack-intel doc-check\n",
        "jobs:\n    - group:\n        jobs:\n          - run: uv run stack-intel doc-check\n",
    ],
    ids=["command", "nested-job"],
)
def test_a_config_that_runs_doc_check_itself_hears_that_a_run_is_skipped(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    text = (
        "pre-commit:\n  commands:\n    docs:\n      run: uv run stack-intel doc-impact --staged\n"
        f"pre-push:\n  {command}"
    )
    repo = repo_with(tmp_path, {"lefthook.yml": text})
    assert init(repo) == 0
    assert read(repo, "lefthook.yml") == text
    out = flat(capsys.readouterr().out)
    assert "lefthook skips its pre-push run: when another branch or a tag is pushed" in out


def test_the_script_goes_where_the_configs_source_dir_says(machine: Machine, tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"lefthook.yml": "source_dir: tools/hooks/\n"})
    assert init(repo) == 0
    assert read(repo, "tools/hooks/pre-push/stack-intel-doc-check") == wiring_git.script_text(L)
    assert not (repo / SCRIPT).exists()


def test_an_ignored_script_is_said(machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = repo_with(tmp_path, {".gitignore": ".lefthook/\n"})
    assert init(repo) == 0
    assert f"git ignores {SCRIPT}" in flat(capsys.readouterr().out)


FAILING_CHECK = """case "$*" in *doc-check*) echo "DOC CHECK RAN"; exit 1;; esac
exit 0
"""


@pytest.mark.parametrize(
    "extra",
    [
        "",
        'pre-push:\n  exclude:\n    - "*.yml"\n    - ".*/**"\n',
        'pre-push:\n  exclude:\n    - "**/.*"\n    - "**/.*/**"\n    - "doc*"\n',
        'pre-push:\n  exclude:\n    - "**"\n',
        "source_dir: tools/hooks\n",
    ],
    ids=["plain", "exclude-yml-and-dot-dirs", "exclude-dot-files", "exclude-everything", "own-source-dir"],
)
def test_the_docs_check_runs_for_a_push_of_something_else(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    machine.with_real_lefthook()
    fake(machine.bin / "uvx", FAILING_CHECK)
    monkeypatch.setenv("STACK_INTEL_CACHE_DIR", str(tmp_path / "record"))
    write(tmp_path / "record" / f"latest-{launcher.BASE}", "1.0.0 locked\n")
    repo = committed_repo(tmp_path / "repo", {"README.md": "# Shop\n", "lefthook.yml": extra})
    assert init(repo) == 0
    git(tmp_path, "init", "-q", "--bare", "origin.git")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "set up", "--no-verify")
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-qu", "origin", "HEAD", "--no-verify")
    git(repo, "branch", "other")
    git(repo, "switch", "-q", "other")
    git(repo, "commit", "-qm", "more", "--allow-empty", "--no-verify")
    git(repo, "tag", "v1")
    git(repo, "switch", "-q", "-")

    for ref in ("other", "v1", "HEAD:refs/heads/new"):
        push = subprocess.run(["git", "push", "origin", ref], cwd=repo, capture_output=True, text=True, check=False)
        said = push.stdout + push.stderr
        assert push.returncode != 0, f"{ref}: {said}"
        assert said.count("DOC CHECK RAN") == 1, f"{ref}: {said}"


# A setting of someone's own under the name of the command that releases before the script wrote.
BY_NAME = {
    "skip": "      skip: true\n",
    "own-run": "      run: echo ran >> {own}\n",
    "fail-text-and-env": "      fail_text: mine\n      env:\n        MINE: '1'\n",
}


def by_name(setting: str, own: Path) -> str:
    return f"pre-push:\n  commands:\n    stack-intel-doc-check:\n{BY_NAME[setting].format(own=own)}"


def placed(place: str, setting: str) -> dict[str, str]:
    """The files of a repository with ``setting`` in the main config, a file it extends or a local config."""
    if place == "main":
        return {"lefthook.yml": EXTENDS + setting}
    if place == "extended":
        return {"lefthook.yml": f"{EXTENDS}  - base.yml\n", "base.yml": setting}
    return {"lefthook.yml": EXTENDS, "lefthook-local.yml": setting}


@pytest.mark.parametrize("place", ["main", "extended", "local"])
@pytest.mark.parametrize("setting", BY_NAME)
def test_a_setting_by_the_old_commands_name_leaves_the_push_and_the_check_working(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, place: str
) -> None:
    checked, own = tmp_path / "checked", tmp_path / "own"
    machine.with_real_lefthook()
    fake(machine.bin / "uvx", f'case "$*" in *doc-check*) echo ran >> {checked};; esac\n')
    monkeypatch.setenv("STACK_INTEL_CACHE_DIR", str(tmp_path / "record"))
    write(tmp_path / "record" / f"latest-{launcher.BASE}", "1.0.0 locked\n")
    repo = committed_repo(tmp_path / "repo", placed(place, by_name(setting, own)))
    assert init(repo) == 0
    git(tmp_path, "init", "-q", "--bare", "origin.git")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "set up", "--no-verify")
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-qu", "origin", "HEAD:refs/heads/topic", "--no-verify")
    git(repo, "branch", "-q", "--set-upstream-to", "origin/topic")
    write(repo / "new.txt", "x\n")
    git(repo, "add", "new.txt")
    git(repo, "commit", "-qm", "more", "--no-verify")

    argv = ["git", "push", "origin", "HEAD:refs/heads/topic"]
    done = subprocess.run(argv, cwd=repo, capture_output=True, text=True, check=False)

    assert done.returncode == 0, done.stdout + done.stderr
    assert checked.read_text() == "ran\n"
    # lefthook merges an extended file over the main config, so init's command replaces a run: there, as the one
    # earlier releases wrote did.
    assert own.exists() == (setting == "own-run" and place != "main")


def test_a_setting_by_the_old_commands_name_in_the_main_config_gets_one_hint(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own = EXTENDS + by_name("skip", tmp_path / "own")
    repo = repo_with(tmp_path, {OURS: as_released("0.3.0rc10"), "lefthook.yml": own})
    assert init(repo) == 0
    assert read(repo, OURS) == wiring_git.hooks_text(L)
    assert read(repo, SCRIPT) == wiring_git.script_text(L)
    out = flat(capsys.readouterr().out)
    assert out.count("the doc check is a script now") == 1
    assert "lefthook.yml has settings under pre-push: commands: stack-intel-doc-check" in out
    assert "they belong under pre-push: scripts: stack-intel-doc-check" in out


@pytest.mark.parametrize(
    ("files", "script"),
    [
        (
            {"lefthook.yml": "extends:\n  - base.yml\n", "base.yml": "source_dir: tools/hooks\n"},
            "tools/hooks/pre-push/stack-intel-doc-check",
        ),
        ({"lefthook.yml": 'source_dir: ""\n'}, "pre-push/stack-intel-doc-check"),
    ],
    ids=["extended", "empty"],
)
def test_the_script_goes_where_lefthook_reads_source_dir_from(
    machine: Machine, tmp_path: Path, files: dict[str, str], script: str
) -> None:
    repo = repo_with(tmp_path, files)
    assert init(repo) == 0
    assert read(repo, script) == wiring_git.script_text(L)
    assert not (repo / SCRIPT).exists()


IMPACT_SETTINGS = "pre-commit:\n  commands:\n    stack-intel-doc-impact:\n      skip: [merge]\n"


def test_settings_without_a_run_are_named_with_the_line_that_passes_validate(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {"lefthook.yml": IMPACT_SETTINGS})
    assert init(repo) == 0
    assert "lefthook validate fails on lefthook.yml" in flat(capsys.readouterr().out)

    def validate() -> int:
        return subprocess.run([real_lefthook(), "validate"], cwd=repo, capture_output=True, check=False).returncode

    assert validate() != 0
    write(repo / "lefthook.yml", read(repo, "lefthook.yml").replace("      skip:", "      run: exit 0\n      skip:"))
    assert validate() == 0
    dump = subprocess.run([real_lefthook(), "dump"], cwd=repo, capture_output=True, text=True, check=True)
    assert (
        "doc-impact --staged" in yaml.safe_load(dump.stdout)["pre-commit"]["commands"]["stack-intel-doc-impact"]["run"]
    )
    assert init(repo) == 0
    assert "lefthook validate" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("files", "command"),
    [
        (
            {"pyproject.toml": '[dependency-groups]\ndev = ["lefthook>=2"]\n', "uv.lock": ""},
            "uv run lefthook install",
        ),
        (
            {"pyproject.toml": '[project]\nname = "a"\ndependencies = ["lefthook"]\n', "uv.lock": ""},
            "uv run lefthook install",
        ),
        (
            {
                "pyproject.toml": '[dependency-groups]\nlint = ["lefthook"]\n[tool.uv]\ndefault-groups = "all"\n',
                "uv.lock": "",
            },
            "uv run lefthook install",
        ),
        (
            {"pyproject.toml": '[dependency-groups]\nlint = ["lefthook"]\n', "uv.lock": ""},
            "uv tool install lefthook && lefthook install",
        ),
        (
            {
                "pyproject.toml": '[dependency-groups]\ndev = ["lefthook"]\n[tool.uv]\ndefault-groups = []\n',
                "uv.lock": "",
            },
            "uv tool install lefthook && lefthook install",
        ),
        (
            {"package.json": '{"devDependencies": {"lefthook": "2"}}', "pnpm-lock.yaml": ""},
            "pnpm install && pnpm exec lefthook install",
        ),
        (
            {"package.json": '{"devDependencies": {"@evilmartians/lefthook": "1"}}'},
            "npm install && npx --no-install lefthook install",
        ),
        (
            {"pyproject.toml": '[dependency-groups]\ndev = ["lefthook"]\n'},
            "uv tool install lefthook && lefthook install",
        ),
        ({"package.json": '{"devDependencies": {"husky": "9"}}'}, "uv tool install lefthook && lefthook install"),
    ],
)
def test_a_missing_lefthook_is_installed_the_way_the_repository_depends_on_it(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], command: str
) -> None:
    machine.without_lefthook()
    repo = repo_with(tmp_path, files)
    assert init(repo) == 0
    assert f"turn on the git hooks in this clone: {command}" in flat(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("config", "line"),
    [
        ("lefthook.toml", 'run = "exit 0"'),
        ("lefthook.json", '"run": "exit 0"'),
        ("lefthook.yml", "run: exit 0"),
    ],
)
def test_the_line_for_settings_without_a_run_is_in_the_configs_format(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], config: str, line: str
) -> None:
    texts = {
        "lefthook.toml": "[pre-commit.commands.stack-intel-doc-impact]\nskip = true\n",
        "lefthook.json": '{"pre-commit": {"commands": {"stack-intel-doc-impact": {"skip": true}}}}\n',
        "lefthook.yml": "pre-commit:\n  commands:\n    stack-intel-doc-impact:\n",
    }
    repo = repo_with(tmp_path, {config: texts[config]})
    assert init(repo) == 0
    assert f"replaces it: {line}" in flat(capsys.readouterr().out)


def test_a_later_runs_command_to_add_a_piece_keeps_what_was_skipped(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path)
    assert init(repo, "--skip", "hooks") == 0
    capsys.readouterr()
    assert init(repo, "--skip", "ci") == 0
    assert "uvx stack-intel@latest init --skip ci --add hooks" in flat(capsys.readouterr().out)


def test_a_reason_that_says_to_run_init_again_keeps_what_was_skipped(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own = '{"mcpServers": {"stack-intel": {"command": "stack-intel", "args": ["mcp"]}}}\n'
    repo = repo_with(tmp_path, {".mcp.json": own})
    assert init(repo, "--skip", "git-hooks,ci") == 0
    assert "remove those and run init again with --skip git-hooks,ci." in flat(capsys.readouterr().out)


def test_the_error_of_an_older_release_keeps_what_was_skipped(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".stack-intel/init.toml": 'version = "99.0.0"\n'})
    assert init(repo, "--skip", "git-hooks") == 2
    assert "Run uvx stack-intel@latest init --skip git-hooks instead." in capsys.readouterr().err


_STALE = {"README.md": "# Shop\n\nSee [gone](docs/gone.md).\n"}
_HOOK_SENTENCE = "The pre-push hook runs the whole docs check"


@pytest.mark.parametrize(
    ("files", "said"),
    [
        ({}, True),
        (
            {"lefthook.yml": "pre-commit:\n  commands:\n    docs:\n      run: stack-intel doc-impact --staged\n"},
            False,
        ),
        (
            {
                PRE_COMMIT: "repos:\n  - repo: local\n    hooks:\n      - id: docs\n"
                "        entry: stack-intel doc-impact --staged\n        language: system\n"
            },
            False,
        ),
    ],
    ids=["inits-own-hooks", "lefthook-runs-doc-impact", "pre-commit-runs-doc-impact"],
)
def test_a_push_is_said_to_be_refused_only_where_a_hook_checks_it(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], said: bool
) -> None:
    repo = repo_with(tmp_path, {**files, **_STALE})
    for _ in range(2):
        assert init(repo, "--skip", "ci") == 0
        out = " ".join(capsys.readouterr().out.split())
        assert "Fix each problem in its doc" in out
        assert (_HOOK_SENTENCE in out) is said


_EVERY = "it refuses every push until these are fixed, whatever the change."
_EVERY_CI = "it refuses every push and the CI job fails every pull request until these are fixed, whatever the change."
_BROUGHT = (
    "it refuses a push only for problems the push brings, not for ones a remote branch already has; with no remote "
    "branch yet, the first push fails on every finding."
)
_BROUGHT_CI = f"{_BROUGHT} The CI job fails a pull request only for problems it brings."
_BROUGHT_PLAIN_CI = f"{_BROUGHT} The CI job fails every pull request until they are fixed, whatever the change."
_EVERY_BROUGHT_CI = f"{_EVERY} The CI job fails a pull request only for problems it brings."
_ON_GITHUB = {".github/workflows/lint.yml": "on: push\n"}


def _own_workflow(*checks: str, depth: str | None = "0") -> str:
    """A workflow with a job for each of ``checks``, the arguments of its ``stack-intel``."""
    checkout = "      - uses: actions/checkout@v4\n" + (
        "" if depth is None else f"        with: {{fetch-depth: {depth}}}\n"
    )
    jobs = "".join(
        f"  job{number}:\n    runs-on: ubuntu-latest\n    steps:\n{checkout}      - run: uv run stack-intel {check}\n"
        for number, check in enumerate(checks)
    )
    return f"on: pull_request\njobs:\n{jobs}"


_CI_EVERY = (
    "The CI job runs the whole docs check, so it fails every pull request until these are fixed, whatever the change."
)
_CI_BROUGHT = (
    "The CI job runs the whole docs check and fails a pull request only for problems it brings, not for ones its "
    "target branch already has."
)


@pytest.mark.parametrize(
    ("workflow", "said"),
    [
        (_own_workflow('doc-check --base "origin/$GITHUB_BASE_REF"'), _CI_BROUGHT),
        (_own_workflow("doc-check --base=origin/main --json"), _CI_BROUGHT),
        (_own_workflow("doc-check --base origin/main", "doc-check --pushed"), _CI_BROUGHT),
        (_own_workflow("doc-check --pushed", "doc-check"), _CI_EVERY),
        (_own_workflow("doc-check --base origin/main", depth='"0"'), _CI_BROUGHT),
        (_own_workflow("doc-check"), _CI_EVERY),
        (_own_workflow("doc-check --base origin/main", "doc-check"), _CI_EVERY),
        (_own_workflow("doc-check --base origin/main", depth=None), _CI_EVERY),
        (_own_workflow("doc-check --base origin/main", depth="1"), _CI_EVERY),
        ("on: push\n# run: stack-intel doc-check --base x\njobs: {}\n", _CI_EVERY),
        ("jobs: [ # stack-intel doc-check --base x\n", _CI_EVERY),
    ],
    ids=[
        "base",
        "base-with-equals",
        "a-pushed-job-beside-a-base-job",
        "a-pushed-job-beside-a-plain-job",
        "depth-as-text",
        "plain",
        "one-plain-job-of-two",
        "shallow-checkout",
        "depth-one",
        "no-step-to-read",
        "unreadable",
    ],
)
def test_a_pull_request_is_said_to_fail_for_what_the_workflows_check_fails_on(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], workflow: str, said: str
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/docs.yml": workflow, **_STALE})
    assert init(repo, "--skip", "git-hooks") == 0
    assert said in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    ("edit", "said"),
    [
        (("runs-on: ubuntu-latest", "runs-on: self-hosted"), _CI_BROUGHT),
        (("          fetch-depth: 0\n", ""), _CI_EVERY),
    ],
    ids=["edited", "edited-to-a-shallow-checkout"],
)
def test_what_is_said_of_inits_workflow_follows_the_edit(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], edit: tuple[str, str], said: str
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/build.yml": "on: push\njobs: {}\n", **_STALE})
    for change in (None, edit):
        if change is not None:
            write(repo / WORKFLOW, read(repo, WORKFLOW).replace(*change))
        capsys.readouterr()
        assert init(repo, "--skip", "git-hooks") == 0
        assert (_CI_BROUGHT if change is None else said) in " ".join(capsys.readouterr().out.split())


_OWN_LEFTHOOK = "pre-push:\n  commands:\n    docs:\n      run: stack-intel doc-check{flag}\n"
_OWN_PRE_COMMIT = (
    "repos:\n  - repo: local\n    hooks:\n      - id: docs\n        name: docs\n"
    "        entry: stack-intel doc-check{flag}\n        language: system\n        stages: [pre-push]\n"
)


@pytest.mark.parametrize(
    ("own", "said"),
    [
        ({}, _BROUGHT),
        (_ON_GITHUB, _BROUGHT_CI),
        ({"lefthook.yml": _OWN_LEFTHOOK.format(flag="")}, _EVERY),
        ({**_ON_GITHUB, "lefthook.yml": _OWN_LEFTHOOK.format(flag="")}, _EVERY_BROUGHT_CI),
        ({".github/workflows/own.yml": _own_workflow("doc-check")}, _BROUGHT_PLAIN_CI),
        (
            {".github/workflows/own.yml": _own_workflow("doc-check"), "lefthook.yml": _OWN_LEFTHOOK.format(flag="")},
            _EVERY_CI,
        ),
        ({"lefthook.yml": _OWN_LEFTHOOK.format(flag=" --pushed")}, _BROUGHT),
        ({PRE_COMMIT: _OWN_PRE_COMMIT.format(flag="")}, _EVERY),
        ({PRE_COMMIT: _OWN_PRE_COMMIT.format(flag=" --pushed")}, _BROUGHT),
    ],
    ids=[
        "inits-own-hooks",
        "inits-own-hooks-and-ci",
        "own-lefthook-run",
        "own-lefthook-run-and-ci",
        "inits-own-hooks-and-own-plain-ci",
        "own-lefthook-run-and-own-plain-ci",
        "own-lefthook-run-pushed",
        "own-pre-commit-hook",
        "own-pre-commit-hook-pushed",
    ],
)
def test_a_push_is_said_to_be_refused_for_what_its_command_fails_on(
    machine: Machine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    own: dict[str, str],
    said: str,
) -> None:
    repo = repo_with(tmp_path, {**own, **_STALE})
    assert init(repo) == 0
    assert f"{_HOOK_SENTENCE}: once the hooks are on, {said}" in " ".join(capsys.readouterr().out.split())


# A repository's own pre-push script, and whether the ``doc-check`` it runs fails on every finding.
_OWN_COMMANDS = {
    "another check's --pushed": ("stack-intel route-check --pushed && stack-intel doc-check", _EVERY),
    "a comment line": ("# not --pushed\nstack-intel doc-check", _EVERY),
    "a comment after it": ("stack-intel doc-check  # --pushed", _EVERY),
    "one plain of two": ("stack-intel doc-check --pushed; stack-intel doc-check", _EVERY),
    "in a shell of its own": ("sh -c 'stack-intel doc-check'", _EVERY),
    "in a login shell": ("bash -lc 'stack-intel doc-check'", _EVERY),
    "in a quoted substitution": ('out="$(stack-intel doc-check 2>&1)" || exit 1', _EVERY),
    "in backticks": ("out=`stack-intel doc-check` || exit 1", _EVERY),
    "after eval": ("eval 'stack-intel doc-check'", _EVERY),
    "beside an echo after then": ("if true; then echo run doc-check; fi; stack-intel doc-check --pushed", _BROUGHT),
    "--base": ("stack-intel doc-check --base origin/main", _BROUGHT),
    "--base=": ("stack-intel doc-check --base=origin/main", _BROUGHT),
    "after another flag": ("stack-intel doc-check --timings --pushed", _BROUGHT),
    "on a continued line": ("stack-intel doc-check \\\n  --pushed", _BROUGHT),
    "beside an echo of its name": ("stack-intel doc-check --pushed || echo doc-check failed", _BROUGHT),
}
_PLACES = {
    "lefthook": ("lefthook.yml", "pre-push:\n  commands:\n    docs:\n      run: {script}\n"),
    "pre-commit": (
        PRE_COMMIT,
        _OWN_PRE_COMMIT.format(flag="").replace("stack-intel doc-check", "sh -c\n        args: [{script}]"),
    ),
}


@pytest.mark.parametrize("place", _PLACES)
@pytest.mark.parametrize("command", _OWN_COMMANDS)
def test_the_arguments_of_the_docs_check_itself_say_what_a_hook_refuses(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, place: str
) -> None:
    script, said = _OWN_COMMANDS[command]
    rel, config = _PLACES[place]
    repo = repo_with(tmp_path, {rel: config.format(script=json.dumps(script)), **_STALE})
    assert init(repo, "--skip", "ci") == 0
    assert f"{_HOOK_SENTENCE}: once the hooks are on, {said}" in " ".join(capsys.readouterr().out.split())


def _local_release(bin_dir: Path) -> Path:
    """``uvx`` and ``uv`` whose one release is the stack-intel under test."""
    here = shlex.quote(sys.executable)
    fake(
        bin_dir / "uvx",
        "for a; do shift; case $a in stack-intel*) break;; esac; done\n"
        '[ "$1" != --version ] || { echo "stack-intel 1.0.1"; exit 0; }\n'
        f'exec {here} -m stack_intel.cli "$@"\n',
    )
    fake(bin_dir / "uv", 'cat >/dev/null\necho "stack-intel==1.0.1"\n')
    return bin_dir


def test_a_wired_repository_with_an_old_finding_is_red_only_for_a_break(machine: Machine, tmp_path: Path) -> None:
    files = {**_STALE, "docs/money.md": "# Money\n\nSee `app/money.py`.\n", "app/money.py": "UNIT = 1\n"}
    repo = repo_with(tmp_path, {**files, ".github/workflows/build.yml": "on: push\njobs: {}\n"})
    assert init(repo) == 0
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "set up")
    git(tmp_path, "init", "-q", "--bare", "origin.git")
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-q", "origin", "HEAD:main")
    before = git(repo, "rev-parse", "HEAD").strip()
    bin_dir = _local_release(tmp_path / "release")
    step = yaml.safe_load(read(repo, WORKFLOW))["jobs"]["docs"]["steps"][2]
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": os.environ["HOME"],
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "user-cache"),
    }

    def run(command: list[str], **event: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, cwd=repo, env={**env, **event}, capture_output=True, text=True, check=False)

    def checks() -> list[subprocess.CompletedProcess[str]]:
        """The pre-push script, then the Docs check step of a push and of a pull request."""
        docs = ["bash", "-e", "-c", step["run"]]
        return [run(["sh", SCRIPT]), run(docs, BASE=before), run(docs, BASE="", GITHUB_BASE_REF="main")]

    write(repo / "app" / "other.py", "Y = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "unrelated")
    hook, push, pull = checks()
    assert [done.returncode for done in (hook, push, pull)] == [0, 0, 0], hook.stdout + push.stdout + pull.stdout
    assert hook.stdout == (
        f"doc-check: 1 finding was already at {before[:12]}; run doc-check without --pushed to list it\n"
    )
    assert f"1 finding was already at {before[:12]}" in push.stderr

    # Names on lines the change wrote fail nothing: one git saw move, and one with no sign of what it was.
    git(repo, "mv", "app/other.py", "app/moved.py")
    write(repo / "docs" / "money.md", read(repo, "docs/money.md") + "\nThen `app/other.py` and `app/never.py`.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "new names")
    hook, push, pull = checks()
    assert [done.returncode for done in (hook, push, pull)] == [0, 0, 0], hook.stdout + push.stdout + pull.stdout
    said = hook.stdout.splitlines()
    assert [line for line in said if line.endswith(". Does not fail") and "app/other.py" in line], said
    assert any("1 other new finding, with no rename" in line for line in said), said
    assert any("1 finding was already at" in line for line in said), said
    assert len(said) == 3, said

    git(repo, "rm", "-q", "app/money.py")
    git(repo, "commit", "-q", "-m", "break")
    broke = checks()
    assert [done.returncode for done in broke] == [1, 1, 1], [done.stdout + done.stderr for done in broke]
    for done in broke:
        assert "stale path: app/money.py" in done.stdout
        assert "docs/gone.md does not exist" not in done.stdout


def _rc12(name: str) -> str:
    return (template_snapshots.DIRECTORY / "0.3.0rc12" / name).read_text(encoding="utf-8")


def test_a_repository_rc12_set_up_takes_todays_commands(machine: Machine, tmp_path: Path) -> None:
    installed = {
        "lefthook.yml": EXTENDS,
        OURS: _rc12(template_snapshots.LEFTHOOK),
        SCRIPT: _rc12(template_snapshots.SCRIPT),
        WORKFLOW: _rc12(template_snapshots.WORKFLOW),
    }
    repo = repo_with(tmp_path, installed)
    assert init(repo) == 0
    assert read(repo, SCRIPT) == wiring_git.script_text(L)
    assert read(repo, WORKFLOW) == wiring_git.workflow_text(L, "main")
    assert "already at /p" in read(repo, SCRIPT)
    assert 'doc-check --base "${BASE:-origin/$GITHUB_BASE_REF}"' in read(repo, WORKFLOW)


def test_the_pre_commit_entry_rc12_wrote_takes_todays_commands(machine: Machine, tmp_path: Path) -> None:
    entry = json.loads(_rc12(template_snapshots.ENTRIES))[wiring_git.PRE_COMMIT_KIND]
    repo = repo_with(tmp_path, {PRE_COMMIT: yaml.safe_dump({"repos": [entry]}, sort_keys=False, width=100_000)})
    assert init(repo) == 0
    assert "already at /p" in read(repo, PRE_COMMIT)


def test_an_edited_rc12_workflow_takes_todays_check_without_its_env(machine: Machine, tmp_path: Path) -> None:
    edited = _rc12(template_snapshots.WORKFLOW).replace("runs-on: ubuntu-latest", "runs-on: self-hosted")
    repo = repo_with(tmp_path, {WORKFLOW: edited})
    assert init(repo) == 0
    now = read(repo, WORKFLOW)
    step = yaml.safe_load(now)["jobs"]["docs"]["steps"][2]
    assert step["run"] == todays_runs()[0]
    assert "env" not in step
    assert "runs-on: self-hosted" in now
    assert "|| github.ref }}" in now
    assert init(repo) == 0
    assert read(repo, WORKFLOW) == now, "a second run writes nothing"


def _pushed_warning(rel: str) -> str:
    return (
        f"{rel} runs doc-check --pushed, which passes in CI whatever the commit holds, since that commit is already "
        "pushed. In a pull request job, run doc-check --base origin/<target branch> with the full history."
    )


@pytest.mark.parametrize("depth", ["0", None], ids=["full-history", "shallow"])
def test_a_workflow_that_runs_pushed_is_warned_about_and_gates_nothing(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], depth: str | None
) -> None:
    repo = repo_with(
        tmp_path, {".github/workflows/docs.yml": _own_workflow("doc-check --pushed", depth=depth), **_STALE}
    )
    for _ in range(2):
        assert init(repo, "--skip", "git-hooks") == 0
        out = " ".join(capsys.readouterr().out.split())
        assert _pushed_warning(".github/workflows/docs.yml") in out
        assert "Fix each problem in its doc" in out
        assert "The CI job" not in out


def test_inits_workflow_edited_to_run_pushed_is_warned_about(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, {".github/workflows/build.yml": "on: push\njobs: {}\n", **_STALE})
    assert init(repo) == 0
    assert "runs doc-check --pushed" not in " ".join(capsys.readouterr().out.split())
    write(repo / WORKFLOW, read(repo, WORKFLOW).replace('--base "${BASE:-origin/$GITHUB_BASE_REF}"', "--pushed"))
    assert init(repo) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert _pushed_warning(WORKFLOW) in out
    assert f"{_HOOK_SENTENCE}: once the hooks are on, {_BROUGHT}" in out
    assert "The CI job" not in out


# 3. an edited workflow whose pushes still count every finding
_ENV_LINE = "BASE: ${{ github.event_name == 'push' && github.event.before || '' }}"
_GROUP_LINE = (
    "group: ${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.event.pull_request.number "
    "|| github.sha }}"
)
_EVERY_PUSH = f"{WORKFLOW}: a push still counts every finding."
_DROPPED = f"{WORKFLOW}: GitHub can drop the waiting run of a push that broke something"
_STEP_ENV = f"        env:\n          {_ENV_LINE}\n"


def _todays(*edits: tuple[str, str]) -> str:
    text = wiring_git.workflow_text(L, "main").replace("runs-on: ubuntu-latest", "runs-on: self-hosted")
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new)
    return text


def _refs_group() -> tuple[str, str]:
    return "|| github.sha }}", "|| github.ref }}"


def _group(value: str) -> tuple[str, str]:
    return _GROUP_LINE, f"group: {value}"


@pytest.mark.parametrize("group", ["docs", "docs-${{ github.workflow }}"], ids=["constant", "per-workflow"])
def test_a_group_shared_by_every_push_is_told_to_hold_the_commit(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], group: str
) -> None:
    repo = repo_with(tmp_path, {WORKFLOW: _todays(_group(group))})
    assert init(repo) == 0
    assert _DROPPED in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("own", ["github.run_id", "github.run_number", "github.event.after"])
def test_a_group_of_its_own_per_push_is_not_told_to_change(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], own: str
) -> None:
    repo = repo_with(tmp_path, {WORKFLOW: _todays(_group(f"docs-${{{{ github.head_ref || {own} }}}}"))})
    assert init(repo) == 0
    assert _DROPPED not in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("events", ["5", "true"])
def test_a_workflow_with_no_readable_events_does_not_stop_init(machine: Machine, tmp_path: Path, events: str) -> None:
    edited = _todays(("on:\n  push:\n    branches: [main]\n  pull_request:\n", f"on: {events}\n"))
    repo = repo_with(tmp_path, {WORKFLOW: edited})
    assert init(repo) == 0


@pytest.mark.parametrize(
    ("workflow", "env", "group"),
    [
        (_rc12(template_snapshots.WORKFLOW).replace("ubuntu-latest", "self-hosted"), True, True),
        (_todays((_STEP_ENV, "")), True, False),
        (_todays((_STEP_ENV, ""), _refs_group()), True, True),
        (_todays(_refs_group()), False, True),
        (_todays((_STEP_ENV, ""), ("  push:\n    branches: [main]\n", "  push:\n")), True, False),
        (
            _todays((_STEP_ENV, ""), ("on:\n  push:\n    branches: [main]\n  pull_request:\n", "on: push\n")),
            True,
            False,
        ),
        (
            _todays(
                (_STEP_ENV, ""), ("on:\n  push:\n    branches: [main]\n  pull_request:\n", "on: [push, pull_request]\n")
            ),
            True,
            False,
        ),
        (_todays((_STEP_ENV, ""), ("  push:\n    branches: [main]\n", "")), False, False),
        (_todays((_STEP_ENV, ""), ("    timeout-minutes: 15\n", f"    env:\n      {_ENV_LINE}\n")), False, False),
        (_todays((_STEP_ENV, ""), ("permissions:\n", f"env:\n  {_ENV_LINE}\npermissions:\n")), False, False),
        (_todays(), False, False),
    ],
    ids=[
        "rc12-edited",
        "env-taken-out",
        "env-out-and-ref-group",
        "ref-group",
        "every-branch",
        "on-as-text",
        "on-as-list",
        "pull-requests-only",
        "env-on-the-job",
        "env-on-the-workflow",
        "only-the-runner-edited",
    ],
)
def test_an_edited_workflow_is_told_what_its_pushes_still_lack(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], workflow: str, env: bool, group: bool
) -> None:
    repo = repo_with(tmp_path, {WORKFLOW: workflow})
    for _ in range(2):
        assert init(repo) == 0
        out = flat(capsys.readouterr().out)
        assert (_EVERY_PUSH in out) is env, out
        assert (_ENV_LINE in out) is env, out
        assert (_GROUP_LINE in out) is group, out
        assert (_DROPPED in out) is (group and not env), out


# 4 and 5. edited hooks
_PLAIN = "It runs doc-check without --pushed, so it refuses a push for findings that were there before"
_UNSAID = "Its line for a passing push is not the one init writes"
_RC12_FILTER = "sed -n '/^doc-check: checked the work tree/p'"


def _release(version: str, name: str) -> str:
    return (template_snapshots.DIRECTORY / version / name).read_text(encoding="utf-8")


def _pre_commit_of(version: str, style: str = "|") -> str:
    """The entry a release wrote, its long lines in block scalars as it wrote them, or in ``style``."""
    entry = json.loads(_release(version, template_snapshots.ENTRIES))[wiring_git.PRE_COMMIT_KIND]

    class Dumper(yaml.SafeDumper):
        pass

    Dumper.add_representer(
        str,
        lambda dumper, text: dumper.represent_scalar(
            "tag:yaml.org,2002:str", text, style=style if len(text) > 200 else None
        ),
    )
    text = yaml.dump({"repos": [entry]}, Dumper=Dumper, sort_keys=False, width=100_000)
    return text.replace("stack-intel doc-impact", "impact before a commit")


@pytest.mark.parametrize(
    "files",
    [
        {
            "lefthook.yml": EXTENDS,
            OURS: _release("0.3.0rc10", template_snapshots.LEFTHOOK).replace(
                "pre-push:\n", "pre-push:\n  parallel: true\n"
            ),
        },
        {
            "lefthook.yml": EXTENDS,
            OURS: _release("0.3.0rc11", template_snapshots.LEFTHOOK),
            SCRIPT: _release("0.3.0rc11", template_snapshots.SCRIPT) + "# mine\n",
        },
        {PRE_COMMIT: _pre_commit_of("0.3.0rc10")},
        {PRE_COMMIT: _pre_commit_of("0.3.0rc11")},
    ],
    ids=["rc10-lefthook", "rc11-script", "rc10-pre-commit", "rc11-pre-commit"],
)
def test_an_edited_hook_that_runs_plain_doc_check_is_said_to_refuse_every_push(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
) -> None:
    repo = repo_with(tmp_path, {**files, **_STALE})
    for _ in range(2):
        assert init(repo, "--skip", "ci") == 0
        out = " ".join(capsys.readouterr().out.split())
        assert f"{_HOOK_SENTENCE}: once the hooks are on, {_EVERY}" in out, out
        assert _PLAIN in out, out


@pytest.mark.parametrize(
    ("hook", "filter_"),
    [
        ("script", "as-rc12-wrote-it"),
        ("script", "edited"),
        ("pre-commit", "as-rc12-wrote-it"),
        ("pre-commit", "edited"),
        ("pre-commit", "quoted-with-apostrophes"),
        ("pre-commit", "in-double-quotes"),
    ],
)
def test_an_edited_rc12_hook_takes_todays_passing_line_or_is_told(
    machine: Machine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    uvx: Path,
    hook: str,
    filter_: str,
) -> None:
    if hook == "script":
        rel = SCRIPT
        text = _release("0.3.0rc12", template_snapshots.SCRIPT) + "# mine\n"
        files = {"lefthook.yml": EXTENDS, OURS: _release("0.3.0rc12", template_snapshots.LEFTHOOK)}
    else:
        style = {"quoted-with-apostrophes": "'", "in-double-quotes": '"'}.get(filter_, "|")
        rel, text = PRE_COMMIT, _pre_commit_of("0.3.0rc12", style)
        files = dict[str, str]()
    kept_filter = filter_ == "as-rc12-wrote-it"
    if filter_ == "edited":
        assert _RC12_FILTER in text
        text = text.replace(_RC12_FILTER, "sed -n '/^doc-check: checked/p'")
    repo = repo_with(tmp_path, {**files, rel: text, **_STALE})
    for _ in range(2):
        assert init(repo, "--skip", "ci") == 0
        out = " ".join(capsys.readouterr().out.split())
        assert f"{_HOOK_SENTENCE}: once the hooks are on, {_BROUGHT}" in out, out
        assert "was edited, so init keeps it as it is" in out, out
        assert (_UNSAID in out) is not kept_filter, out
        assert "without --pushed, so" not in out, out
    now = read(repo, rel)
    if not kept_filter:
        assert now == text
        return
    if hook == "script":
        line = now
        assert line.endswith("# mine\n")
    else:
        assert "name: impact before a commit" in now
        line = yaml.safe_load(now)["repos"][0]["hooks"][1]["args"][0]
    fake_uvx.cache(tmp_path / "uvx.log", "locked-1.0.1")
    done = run_line(
        line,
        uvx,
        tmp_path,
        REFUSES="1.0.1",
        REFUSES_ARG="doc-check --pushed",
        REFUSE_EXIT="0",
        REFUSAL=_UNSEEN_MANY,
    )
    assert (done.returncode, done.stdout) == (0, _UNSEEN_MANY + "\n"), done.stdout + done.stderr
