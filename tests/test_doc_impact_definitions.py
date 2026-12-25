"""Which changed command definition files ``doc-impact`` says it could not parse or read."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import cli

pytestmark = pytest.mark.os_dependent

PACKAGE = '{"scripts": {"dev": "vite", "build": "vite build"}}\n'
BROKEN_PACKAGE = '{"scripts": {"build": "vite build",}}\n'
MISE = '[tasks.dev]\nrun = "vite"\n'
BROKEN_MISE = "[tasks.dev\n"
UNREAD = {
    "Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n',
    "Cargo.lock": 'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n',
    "go.mod": "module example.com/app\n\ngo 1.24\n",
    "justfile": "build:\n\techo b\n",
    "Taskfile.yml": "version: '3'\ntasks:\n  build: echo b\n",
}
# A pattern rule: the reader cannot list what this file defines.
OPAQUE_MAKEFILE = "build:\n\techo b\n\n%.o: %.c\n\tcc -c $<\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel/config.toml", '[docs]\nscope = ["README.md"]\n')
    write(root / "README.md", "# App\n\nRun `npm run dev`.\n")
    return root


def committed(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        write(repo / rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")


def limitations(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    """What ``doc-impact --staged`` says it could not read, with everything staged."""
    capsys.readouterr()
    assert cli.main(["doc-impact", "--repo-root", str(repo), "--staged"]) == 0
    return [line for line in capsys.readouterr().err.splitlines() if "definitions_not_read" in line]


def edit(rel: str, text: str) -> Callable[[Path], None]:
    def change(repo: Path) -> None:
        write(repo / rel, text)
        git(repo, "add", "-A")

    return change


def delete(rel: str) -> Callable[[Path], None]:
    def change(repo: Path) -> None:
        git(repo, "rm", "-q", rel)

    return change


@pytest.mark.parametrize(
    ("base", "change", "file", "at_base"),
    [
        ({"package.json": PACKAGE}, edit("package.json", BROKEN_PACKAGE), "package.json", False),
        ({"package.json": BROKEN_PACKAGE}, edit("package.json", PACKAGE), "package.json", True),
        ({"package.json": BROKEN_PACKAGE}, delete("package.json"), "package.json", True),
        ({}, edit("web/package.json", BROKEN_PACKAGE), "web/package.json", False),
        ({"mise.toml": MISE}, edit("mise.toml", BROKEN_MISE), "mise.toml", False),
        ({"mise.toml": BROKEN_MISE}, edit("mise.toml", MISE), "mise.toml", True),
        ({"package.json": BROKEN_PACKAGE}, edit("package.json", "not json\n"), "package.json", False),
    ],
    ids=[
        "package-after",
        "package-base",
        "package-deleted",
        "package-added",
        "mise-after",
        "mise-base",
        "package-both",
    ],
)
def test_a_definition_file_that_cannot_be_parsed_is_reported_once(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    base: dict[str, str],
    change: Callable[[Path], None],
    file: str,
    at_base: bool,
) -> None:
    committed(repo, base)
    change(repo)
    (line,) = limitations(repo, capsys)
    where = f"{file} at the base" if at_base else file
    assert f"{where} could not be parsed (" in line


@pytest.mark.parametrize("rel", UNREAD)
def test_a_valid_edit_to_a_file_the_reader_does_not_list_says_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    committed(repo, {rel: UNREAD[rel]})
    edit(rel, UNREAD[rel] + "\n# more\n")(repo)
    assert limitations(repo, capsys) == []


@pytest.mark.parametrize("rel", UNREAD)
def test_a_valid_deletion_of_such_a_file_says_nothing(repo: Path, capsys: pytest.CaptureFixture[str], rel: str) -> None:
    committed(repo, {rel: UNREAD[rel]})
    delete(rel)(repo)
    assert limitations(repo, capsys) == []


def test_a_makefile_with_a_rule_the_reader_cannot_expand_says_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    committed(repo, {"Makefile": OPAQUE_MAKEFILE})
    edit("Makefile", OPAQUE_MAKEFILE.replace("echo b", "echo c"))(repo)
    assert limitations(repo, capsys) == []


def test_a_makefile_renamed_to_a_justfile_says_nothing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    committed(repo, {"Makefile": UNREAD["justfile"]})
    git(repo, "mv", "Makefile", "justfile")
    assert limitations(repo, capsys) == []


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("Cargo.toml", UNREAD["Cargo.toml"]),
        (".cargo/config.toml", "[alias]\nb = 'build'\n"),
        ("main.go", "package main\n"),
    ],
    ids=["cargo-manifest", "cargo-config", "go-source"],
)
def test_a_cargo_or_go_file_missing_from_the_work_tree_is_reported(
    repo: Path, capsys: pytest.CaptureFixture[str], rel: str, text: str
) -> None:
    committed(repo, {rel: text})
    edit(rel, text + "\n")(repo)
    (repo / rel).unlink()
    (line,) = limitations(repo, capsys)
    assert f"{rel} could not be read (" in line


def linked(repo: Path, link: str, target: str, text: str) -> None:
    write(repo / target, text)
    (repo / link).symlink_to(target)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")


@pytest.mark.parametrize(
    ("link", "text", "change"),
    [
        ("package.json", PACKAGE, delete("package.json")),
        ("package.json", PACKAGE, lambda repo: regular(repo, "package.json", PACKAGE)),
        ("mise.toml", MISE, lambda repo: retargeted(repo, "mise.toml", "other.toml", MISE)),
    ],
    ids=["deleted", "made-regular", "retargeted"],
)
def test_a_symlinked_definition_file_at_the_base_is_not_one_that_cannot_be_parsed(
    repo: Path, capsys: pytest.CaptureFixture[str], link: str, text: str, change: Callable[[Path], None]
) -> None:
    linked(repo, link, f"shared/{link}", text)
    change(repo)
    assert limitations(repo, capsys) == []


def regular(repo: Path, rel: str, text: str) -> None:
    (repo / rel).unlink()
    edit(rel, text)(repo)


def retargeted(repo: Path, link: str, target: str, text: str) -> None:
    write(repo / target, text)
    (repo / link).unlink()
    (repo / link).symlink_to(target)
    git(repo, "add", "-A")
