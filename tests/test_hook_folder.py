"""A git hook that changes folder before it runs stack-intel still has the repository git ran it for."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import cli, code_paths, server, setup

pytestmark = pytest.mark.os_dependent

IMPACT = ("doc-impact", "--staged", "--fail-on-broken")
MODES = {"plain": (), "all": ("-a",), "path": ("--", "x")}
Answer = tuple[int, str]


@pytest.fixture(autouse=True)
def git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")


def _git(folder: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)


def _project(root: Path) -> None:
    write(root / ".stack-intel" / "config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    write(root / "app" / "rules.py", "def helper():\n    return 1\n")
    write(root / "docs" / "a.md", "See `app/rules.py`.\n")
    write(root / "tools" / "run.sh", "echo\n")


def _repository(folder: Path) -> Path:
    root = git_init(folder)
    _project(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "c")
    return root


def _command(root: str | None, asked: Sequence[str] = IMPACT) -> list[str]:
    return [sys.executable, "-P", "-m", "stack_intel.cli", *asked, *(["--repo-root", root] if root else [])]


def _outside(folder: Path, env: dict[str, str] | None = None, asked: Sequence[str] = IMPACT) -> Answer:
    done = subprocess.run(
        _command(str(folder), asked),
        cwd=folder,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout


def _in_hook(
    hooks: Path, cwd: Path, commit: Sequence[str], folder: str, root: str | None, asked: Sequence[str] = IMPACT
) -> tuple[Answer, str]:
    """What the pre-commit hook of ``git <commit>`` answers after ``cd <folder>``, and its standard error."""
    out = hooks.parent / "answer"
    out.mkdir(exist_ok=True)
    lines = shlex.join(_command(root, asked))
    write(
        hooks / "pre-commit",
        f"#!/bin/sh\ncd {shlex.quote(folder)} || exit 9\n{lines} >{out}/o 2>{out}/e\necho $? >{out}/c\nexit 1\n",
    )
    (hooks / "pre-commit").chmod(0o755)
    subprocess.run(["git", *commit], cwd=cwd, check=False, capture_output=True)
    (hooks / "pre-commit").unlink()
    return (int((out / "c").read_text()), (out / "o").read_text()), (out / "e").read_text()


def _superproject(tmp_path: Path) -> Path:
    """A repository with the submodule ``vendor`` and the tracked file ``x``."""
    library = _repository(tmp_path / "library")
    project = _repository(tmp_path / "project")
    _git(project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    write(project / "x", "x\n")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "a submodule")
    return project


def _break_the_submodule(project: Path) -> None:
    _git(project / "vendor", "mv", "app/rules.py", "app/limits.py")
    write(project / "x", "y\n")
    _git(project, "add", "x")


@pytest.mark.parametrize("mode", MODES)
def test_a_hook_in_a_submodule_with_its_own_git_folder_reads_the_submodule(tmp_path: Path, mode: str) -> None:
    library = _repository(tmp_path / "library")
    project = _repository(tmp_path / "project")
    # `submodule add` of a clone already there leaves `vendor/.git` a folder.
    _git(project, "clone", "-q", str(library), "vendor")
    _git(project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    write(project / "x", "x\n")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "a submodule")
    _break_the_submodule(project)
    outside = _outside(project / "vendor")

    inside, error = _in_hook(
        project / ".git" / "hooks", project, ("commit", "-q", "-m", "m", *MODES[mode]), "vendor", "."
    )

    assert (project / "vendor" / ".git").is_dir()
    assert outside[0] == 1, outside
    assert inside == outside, error


@pytest.mark.parametrize("linked", [False, True], ids=["main-tree", "linked-worktree"])
@pytest.mark.parametrize("mode", MODES)
def test_a_superproject_s_hook_in_a_submodule_reads_the_submodule(tmp_path: Path, mode: str, linked: bool) -> None:
    project = _superproject(tmp_path)
    hooks = project / ".git" / "hooks"
    if linked:
        _git(project, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "other")
        project = tmp_path / "linked"
        _git(project, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    _break_the_submodule(project)
    outside = _outside(project / "vendor")

    inside, error = _in_hook(hooks, project, ("commit", "-q", "-m", "m", *MODES[mode]), "vendor", ".")

    assert outside[0] == 1, outside
    assert inside == outside, error


@pytest.mark.parametrize("at", [("--git-dir=.git",), ("--git-dir=.git", "--work-tree=.")], ids=["no-tree", "dot"])
def test_a_hook_under_a_relative_git_dir_in_a_submodule_reads_the_submodule(
    tmp_path: Path, at: tuple[str, ...]
) -> None:
    project = _superproject(tmp_path)
    _break_the_submodule(project)
    outside = _outside(project / "vendor")

    inside, error = _in_hook(project / ".git" / "hooks", project, (*at, "commit", "-q", "-m", "m"), "vendor", ".")

    assert outside[0] == 1, outside
    assert inside == outside, error


@pytest.mark.parametrize("mode", MODES)
def test_a_hook_that_left_the_superproject_reads_the_submodule_it_names(tmp_path: Path, mode: str) -> None:
    project = _superproject(tmp_path)
    _break_the_submodule(project)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outside = _outside(project / "vendor")
    commit = ("commit", "-q", "-m", "m", *MODES[mode])

    inside, error = _in_hook(project / ".git" / "hooks", project, commit, str(elsewhere), str(project / "vendor"))

    assert outside[0] == 1, outside
    assert inside == outside, error


def _store(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A work tree whose repository is ``.store`` in it, with a staged rename, and what outside a hook reads it."""
    top = _repository(tmp_path / "top")
    (top / ".git").rename(top / ".store")
    env = {"GIT_DIR": str(top / ".store"), "GIT_WORK_TREE": str(top)}
    _git(top, f"--git-dir={top / '.store'}", f"--work-tree={top}", "mv", "app/rules.py", "app/limits.py")
    return top, env


@pytest.mark.parametrize(
    "git_dir_and_tree",
    [(".store", "."), (".store", None)],
    ids=["relative-dot", "relative-none"],
)
def test_a_hook_under_git_dir_that_changed_folder_reads_the_work_tree(
    tmp_path: Path, git_dir_and_tree: tuple[str, str | None]
) -> None:
    top, env = _store(tmp_path)
    git_dir, work_tree = git_dir_and_tree
    at = [f"--git-dir={git_dir.format(top=top)}", *([f"--work-tree={work_tree.format(top=top)}"] if work_tree else [])]
    outside = _outside(top, env)

    inside, error = _in_hook(top / ".store" / "hooks", top, (*at, "commit", "-q", "-m", "m"), "tools", str(top))

    assert outside[0] == 1, outside
    assert inside == outside, error


@pytest.mark.parametrize(
    ("git_dir", "folder"),
    [("{top}/.store", "tools"), ("{top}/.store", "../elsewhere"), (".store", "../elsewhere")],
    ids=["absolute-subfolder", "absolute-elsewhere", "relative-elsewhere"],
)
def test_a_hook_that_left_a_relative_work_tree_without_a_trace_says_it_cannot_tell(
    tmp_path: Path, git_dir: str, folder: str
) -> None:
    top, _ = _store(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    commit = (f"--git-dir={git_dir.format(top=top)}", "--work-tree=.", "commit", "-q", "-m", "m")

    for root in (str(top), None):
        inside, error = _in_hook(top / ".store" / "hooks", top, commit, folder, root)

        assert inside == (2, ""), error
        assert "could not tell which repository this git hook is for" in error, error


@pytest.mark.parametrize(
    ("asked", "config"),
    [(IMPACT, False), (("route-check",), True)],
    ids=["impact-without-a-config", "route-check-off"],
)
def test_a_command_that_reads_no_repository_answers_where_none_can_be_told(
    tmp_path: Path, asked: tuple[str, ...], config: bool
) -> None:
    top, env = _store(tmp_path)
    if not config:
        (top / ".stack-intel" / "config.toml").unlink()
    at = (f"--git-dir={top / '.store'}", "--work-tree=.")
    outside = _outside(top, env, asked)

    inside, error = _in_hook(top / ".store" / "hooks", top, (*at, "commit", "-q", "-m", "m"), "tools", str(top), asked)

    assert outside[0] == 0, outside
    assert inside == outside, error


@pytest.mark.parametrize(
    "asked",
    [("route-check", "--pushed"), ("doc-check", "--pushed"), ("init", "--dry-run")],
    ids=["route", "docs", "init"],
)
def test_a_command_that_reads_a_repository_says_it_cannot_tell(tmp_path: Path, asked: tuple[str, ...]) -> None:
    top, _ = _store(tmp_path)
    write(
        top / ".stack-intel" / "config.toml",
        '[docs]\nscope = ["docs/**/*.md"]\n[backend]\nroot = "."\npackage = "app"\napp = "app.rules:app"\n'
        '[frontend]\nroot = "tools"\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\n',
    )
    at = (f"--git-dir={top / '.store'}", "--work-tree=.", "commit", "-q", "-m", "m")

    inside, error = _in_hook(top / ".store" / "hooks", top, at, "tools", str(top), asked)

    assert inside == (2, ""), error
    assert "could not tell which repository this git hook is for" in error, error


@pytest.mark.parametrize("command", [["setup"], ["mcp"], ["config-check"]], ids=["setup", "mcp", "config-check"])
def test_a_command_no_git_hook_reads_with_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    write(tmp_path / ".stack-intel" / "config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    for module in (setup, server):
        monkeypatch.setattr(module, "run", lambda _args, _context: 0)
    monkeypatch.setenv("GIT_DIR", ".store")
    monkeypatch.chdir(tmp_path)

    assert cli.main([*command, "--repo-root", str(tmp_path)] if command != ["setup"] else command) == 0


@pytest.mark.parametrize("mode", ["plain", "all"])
def test_a_hook_under_git_dir_in_a_subfolder_of_an_ordinary_repository_reads_it(tmp_path: Path, mode: str) -> None:
    top = _repository(tmp_path / "top")
    write(top / "x", "x\n")
    _git(top, "add", "x")
    _git(top, "mv", "app/rules.py", "app/limits.py")
    outside = _outside(top)
    commit = (f"--git-dir={top / '.git'}", "--work-tree=.", "commit", "-q", "-m", "m", *MODES[mode])

    inside, error = _in_hook(top / ".git" / "hooks", top, commit, "tools", str(top))

    assert outside[0] == 1, outside
    assert inside == outside, error


@pytest.mark.parametrize("checkout", ["clone", "linked"])
def test_a_hook_under_git_dir_that_asks_about_another_checkout_reads_that_one(tmp_path: Path, checkout: str) -> None:
    top = _repository(tmp_path / "top")
    write(top / "x", "x\n")
    _git(top, "add", "x")
    other = tmp_path / "other"
    if checkout == "clone":
        _git(tmp_path, "clone", "-q", str(top), str(other))
    else:
        _git(top, "worktree", "add", "-q", str(other), "-b", "other")
    _git(other, "mv", "app/rules.py", "app/limits.py")
    (tmp_path / "elsewhere").mkdir()
    outside = _outside(other)
    commit = (f"--git-dir={top / '.git'}", "--work-tree=.", "commit", "-q", "-m", "m")

    inside, error = _in_hook(top / ".git" / "hooks", top, commit, "../elsewhere", str(other))

    assert outside[0] == 1, outside
    assert inside == outside, error


@pytest.mark.parametrize("edit", [False, True], ids=["clean", "broken"])
def test_a_hook_under_a_relative_git_dir_that_left_the_work_tree_answers_for_the_root_it_names(
    tmp_path: Path, edit: bool
) -> None:
    top = _repository(tmp_path / "top")
    write(top / "x", "x\n")
    _git(top, "add", "x")
    if edit:
        _git(top, "mv", "app/rules.py", "app/limits.py")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outside = _outside(top)
    commit = ("--git-dir=.git", "--work-tree=.", "commit", "-q", "-m", "m")

    inside, error = _in_hook(top / ".git" / "hooks", top, commit, str(elsewhere), str(top))

    assert outside[0] == int(edit), outside
    assert inside == outside, error


def test_a_hook_that_stayed_keeps_answering_with_most_files_gone(tmp_path: Path) -> None:
    top, env = _store(tmp_path)
    for path in ("app/limits.py", "tools/run.sh"):
        (top / path).unlink()
    at = (f"--git-dir={top / '.store'}", "--work-tree=.")
    outside = _outside(top, env)

    inside, error = _in_hook(top / ".store" / "hooks", top, (*at, "commit", "-q", "-m", "m"), ".", ".")

    assert inside == outside, error


def test_a_hook_under_git_dir_with_every_file_edited_keeps_answering(tmp_path: Path) -> None:
    top, env = _store(tmp_path)
    for path in ("app/limits.py", "docs/a.md", "tools/run.sh", ".stack-intel/config.toml"):
        with (top / path).open("a", encoding="utf-8") as file:
            file.write("\n")
    at = (f"--git-dir={top / '.store'}", "--work-tree=.")
    outside = _outside(top, env)

    inside, error = _in_hook(top / ".store" / "hooks", top, (*at, "commit", "-q", "-m", "m"), ".", ".")

    assert inside == outside, error


def _placed_in(folder: Path, directory: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> dict[str, str]:
    """The repository variables a git command in ``directory`` gets from a hook in ``folder`` with ``env``."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(folder)
    with code_paths.hook_git_variables(directory):
        return {name: value for name, value in os.environ.items() if name in (*env, "GIT_DIR", "GIT_WORK_TREE")}


def test_a_work_tree_named_from_a_folder_git_left_is_the_one_it_moved_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `git --git-dir=../.git --work-tree=.. push` from a subfolder runs pre-push at the top, `..` unchanged.
    top = _repository(tmp_path / "top")

    env = {"GIT_DIR": str(top / ".git"), "GIT_WORK_TREE": ".."}

    assert _placed_in(top, top, monkeypatch, env)["GIT_WORK_TREE"] == str(top)


def test_a_copy_of_the_staged_files_inside_the_tree_stays_the_work_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = _repository(tmp_path / "top")
    copy = top / ".tmp" / "staged"
    _git(top, "checkout-index", "-a", f"--prefix={copy}{os.sep}")

    env = {"GIT_DIR": str(top / ".git"), "GIT_WORK_TREE": "."}

    assert _placed_in(copy, copy, monkeypatch, env)["GIT_WORK_TREE"] == str(copy)


def test_an_overlay_is_not_handed_to_the_repository_around_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    top, env = _store(tmp_path)
    git_init(top)

    placed = _placed_in(top / "tools", top, monkeypatch, {"GIT_DIR": env["GIT_DIR"], "GIT_WORK_TREE": "."})

    assert placed == {"GIT_DIR": str(top / ".store"), "GIT_WORK_TREE": str(top / "tools")}


def test_a_linked_work_tree_inside_the_tree_stays_the_work_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = _repository(tmp_path / "top")
    linked = top / ".worktrees" / "l"
    _git(top, "worktree", "add", "-q", str(linked), "-b", "other")
    shutil.rmtree(linked / "app")
    shutil.rmtree(linked / "docs")

    env = {"GIT_DIR": str(top / ".git" / "worktrees" / "l"), "GIT_WORK_TREE": "."}

    assert _placed_in(linked, linked, monkeypatch, env)["GIT_WORK_TREE"] == str(linked)


def test_a_repository_holding_the_staged_files_keeps_the_index_handed_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = _repository(tmp_path / "top")
    copy = tmp_path / "copy"
    _git(tmp_path, "clone", "-q", "--shared", str(top), str(copy))

    env = {"GIT_INDEX_FILE": str(top / ".git" / "index")}

    assert _placed_in(copy, copy, monkeypatch, env) == env


def test_a_linked_work_tree_s_git_file_is_not_taken_for_the_tree_around_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = _repository(tmp_path / "top")
    linked = top / "linked"
    _git(top, "worktree", "add", "-q", str(linked), "-b", "other")

    placed = _placed_in(linked, linked, monkeypatch, {"GIT_DIR": ".git"})

    assert placed.get("GIT_DIR", str(linked / ".git")) == str(linked / ".git")
