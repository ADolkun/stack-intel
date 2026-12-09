"""doc-impact on a change that takes away a cargo target or package a doc runs."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli

CRATE = '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
ADMIN = '\n[[bin]]\nname = "admin"\npath = "tools/admin.rs"\n'
MAIN = "fn main() {}\n"


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", '[docs]\nscope = ["README.md"]\n')
    _put(root, "Cargo.toml", CRATE + ADMIN)
    _put(root, "src/main.rs", MAIN)
    _put(root, "src/bin/seed.rs", MAIN)
    _put(root, "tools/admin.rs", MAIN)
    _put(root, "README.md", "Run `cargo run --bin admin`, then `cargo run --bin seed`.\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _impact(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    capsys.readouterr()
    assert cli.main(["doc-impact", "--repo-root", str(repo)]) == 0
    return capsys.readouterr().out.splitlines()


def test_a_bin_removed_from_the_manifest_breaks_the_doc_that_runs_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "Cargo.toml", CRATE)
    assert _impact(repo, capsys) == [
        "README.md:1: broken: `cargo run --bin admin` (cargo bin target `admin` was removed from Cargo.toml). "
        "Fix: define admin, or remove the mention"
    ]


def test_a_deleted_bin_file_breaks_the_doc_that_runs_it(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(repo, "rm", "-q", "src/bin/seed.rs")
    assert _impact(repo, capsys) == [
        "README.md:1: broken: `cargo run --bin seed` (cargo bin target `seed` was deleted with src/bin/seed.rs). "
        "Fix: define seed, or remove the mention"
    ]


def test_a_bin_moved_to_another_file_changes_nothing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(repo, "mv", "src/bin/seed.rs", "src/bin/sow.rs")
    _put(repo, "src/bin/seed/main.rs", MAIN)
    _git(repo, "add", "-A")
    assert _impact(repo, capsys) == []
