"""A git hook that changes folder before it runs stack-intel still has the repository git ran it for."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import code_paths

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


def _command(root: str) -> list[str]:
    return [sys.executable, "-P", "-m", "stack_intel.cli", *IMPACT, "--repo-root", root]


def _outside(folder: Path, env: dict[str, str] | None = None) -> Answer:
    done = subprocess.run(
        _command(str(folder)),
        cwd=folder,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout


def _in_hook(hooks: Path, cwd: Path, commit: Sequence[str], folder: str, root: str) -> tuple[Answer, str]:
    """What the pre-commit hook of ``git <commit>`` answers after ``cd <folder>``, and its standard error."""
    out = hooks.parent / "answer"
    out.mkdir(exist_ok=True)
    lines = shlex.join(_command(root))
    write(
        hooks / "pre-commit",
        f"#!/bin/sh\ncd {shlex.quote(folder)} || exit 9\n{lines} >{out}/o 2>{out}/e\necho $? >{out}/c\nexit 1\n",
    )
    (hooks / "pre-commit").chmod(0o755)
    subprocess.run(["git", *commit], cwd=cwd, check=False, capture_output=True)
    (hooks / "pre-commit").unlink()
    return (int((out / "c").read_text()), (out / "o").read_text()), (out / "e").read_text()


@pytest.mark.parametrize("linked", [False, True], ids=["main-tree", "linked-worktree"])
@pytest.mark.parametrize("mode", MODES)
def test_a_superproject_s_hook_in_a_submodule_reads_the_submodule(tmp_path: Path, mode: str, linked: bool) -> None:
    library = _repository(tmp_path / "library")
    project = _repository(tmp_path / "project")
    _git(project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    write(project / "x", "x\n")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "a submodule")
    hooks = project / ".git" / "hooks"
    if linked:
        _git(project, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "other")
        project = tmp_path / "linked"
        _git(project, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    _git(project / "vendor", "mv", "app/rules.py", "app/limits.py")
    write(project / "x", "y\n")
    _git(project, "add", "x")
    outside = _outside(project / "vendor")

    inside, error = _in_hook(hooks, project, ("commit", "-q", "-m", "m", *MODES[mode]), "vendor", ".")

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
    [("{top}/.store", "."), (".store", "."), ("{top}/.store", "{top}"), (".store", None)],
    ids=["absolute-dot", "relative-dot", "absolute-absolute", "relative-none"],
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


@pytest.mark.parametrize("git_dir", ["{top}/.store", ".store"], ids=["absolute", "relative"])
def test_a_hook_under_git_dir_that_left_the_work_tree_says_it_cannot_tell(tmp_path: Path, git_dir: str) -> None:
    top, _ = _store(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    at = (f"--git-dir={git_dir.format(top=top)}", "--work-tree=.")

    inside, error = _in_hook(top / ".store" / "hooks", top, (*at, "commit", "-q", "-m", "m"), str(elsewhere), str(top))

    assert inside == (2, ""), error
    assert "could not tell which repository this git hook is for" in error, error


def test_a_hook_under_git_dir_with_every_file_edited_keeps_answering(tmp_path: Path) -> None:
    top, env = _store(tmp_path)
    for path in ("app/limits.py", "docs/a.md", "tools/run.sh", ".stack-intel/config.toml"):
        with (top / path).open("a", encoding="utf-8") as file:
            file.write("\n")
    at = (f"--git-dir={top / '.store'}", "--work-tree=.")
    outside = _outside(top, env)

    inside, error = _in_hook(top / ".store" / "hooks", top, (*at, "commit", "-q", "-m", "m"), ".", ".")

    assert inside == outside, error


@pytest.mark.parametrize("stat", ["recorded", "unrecorded"])
def test_the_work_tree_of_a_hook_that_stayed_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stat: str
) -> None:
    top, env = _store(tmp_path)
    if stat == "unrecorded":
        # As after a copy of the folder, or `read-tree`: no file's inode is the one the index holds.
        subprocess.run(["git", "read-tree", "HEAD"], cwd=top, env={**os.environ, **env}, check=True)
    monkeypatch.setenv("GIT_DIR", env["GIT_DIR"])
    monkeypatch.setenv("GIT_WORK_TREE", ".")
    monkeypatch.chdir(top)

    with code_paths.hook_git_variables(top):
        assert os.environ["GIT_WORK_TREE"] == str(top)
