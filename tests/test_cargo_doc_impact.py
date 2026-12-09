"""doc-impact on a change to what a cargo or go command a doc runs may find: listed, never broken."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli

CRATE = '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
ADMIN = '\n[[bin]]\nname = "admin"\npath = "tools/admin.rs"\n'
LIB = '[package]\nname = "lib"\nversion = "0.1.0"\n'
MAIN = "fn main() {}\n"
README = """\
Run `cargo run --bin admin`, then `cargo run --bin seed`, `cargo run --example demo`,
`cargo run -p app`, `cargo xt`, `cargo run -p other` and `cargo run -p lib`.

Serve with `go run ./cmd/server`, check with `go vet ./...`, and build `go build ./cmd/other`.

Install with `go install ./cmd/server`.
"""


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
    _put(root, "Cargo.toml", CRATE + ADMIN + '\n[workspace]\nmembers = ["crates/lib"]\n')
    _put(root, "crates/lib/Cargo.toml", LIB)
    _put(root, "crates/lib/src/lib.rs", "")
    _put(root, ".cargo/config.toml", '[alias]\nxt = "run --bin admin"\n')
    _put(root, "src/main.rs", MAIN)
    _put(root, "src/bin/seed.rs", MAIN)
    _put(root, "examples/demo.rs", MAIN)
    _put(root, "tools/admin.rs", MAIN)
    _put(root, "go.mod", "module example.com/app\n\ngo 1.22\n")
    _put(root, "cmd/server/main.go", "package main\n\nfunc main() {}\n")
    _put(root, "cmd/other/main.go", "package main\n\nfunc main() {}\n")
    _put(root, "README.md", README)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _impact(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    capsys.readouterr()
    _git(repo, "add", "-A")
    assert cli.main(["doc-impact", "--repo-root", str(repo)]) == 0
    return capsys.readouterr().out.splitlines()


def test_a_bin_removed_from_the_manifest_lists_its_mention_and_the_alias_that_runs_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "Cargo.toml", CRATE + '\n[workspace]\nmembers = ["crates/lib"]\n')
    assert _impact(repo, capsys) == [
        "README.md:1: changed: `cargo run --bin admin` (the change touches `admin` (Cargo.toml))",
        "README.md:2: changed: `cargo xt` (the change touches `xt` (.cargo/config.toml))",
    ]


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("crates/lib/Cargo.toml", LIB.replace("0.1.0", "0.2.0")),
        ("Cargo.toml", CRATE + ADMIN + '\n[dependencies]\nserde = "1"\n\n[workspace]\nmembers = ["crates/lib"]\n'),
        ("Cargo.toml", CRATE + ADMIN + '\n[profile.release]\nlto = true\n\n[workspace]\nmembers = ["crates/lib"]\n'),
    ],
)
def test_an_edit_that_declares_nothing_new_lists_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str], rel: str, text: str
) -> None:
    _put(repo, rel, text)
    assert _impact(repo, capsys) == []


def test_a_member_dropped_from_the_workspace_lists_its_package(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "Cargo.toml", CRATE + ADMIN + "\n[workspace]\nmembers = []\n")
    assert _impact(repo, capsys) == [
        "README.md:2: changed: `cargo run -p lib` (the change touches `lib` (Cargo.toml))",
    ]


def test_a_deleted_bin_file_at_a_declared_path_lists_the_bin(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(repo, "rm", "-q", "tools/admin.rs")
    assert _impact(repo, capsys) == [
        "README.md:1: changed: `cargo run --bin admin` (the change touches `admin` (tools/admin.rs))",
        "README.md:2: changed: `cargo xt` (the change touches `xt` (.cargo/config.toml))",
    ]


def test_a_deleted_bin_or_example_file_lists_the_mention_that_runs_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "rm", "-q", "src/bin/seed.rs", "examples/demo.rs")
    assert _impact(repo, capsys) == [
        "README.md:1: changed: `cargo run --bin seed` (the change touches `seed` (src/bin/seed.rs))",
        "README.md:1: changed: `cargo run --example demo` (the change touches `demo` (examples/demo.rs))",
    ]


def test_a_renamed_package_and_a_removed_alias_are_listed(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "Cargo.toml", CRATE.replace('"app"', '"other"') + ADMIN + '\n[workspace]\nmembers = ["crates/lib"]\n')
    _put(repo, ".cargo/config.toml", "")
    assert _impact(repo, capsys) == [
        "README.md:2: changed: `cargo run -p app` (the change touches `app` (Cargo.toml))",
        "README.md:2: changed: `cargo run -p other` (the change touches `other` (Cargo.toml))",
        "README.md:2: changed: `cargo xt` (the change touches `xt` (.cargo/config.toml))",
    ]


def test_a_deleted_go_package_lists_the_commands_that_name_its_directory(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "rm", "-q", "cmd/server/main.go")
    # The path in `go run ./cmd/server` is a path reference, broken by the deletion as on main.
    assert _impact(repo, capsys) == [
        "README.md:4: broken: `./cmd/server` (cmd/server was deleted). Fix: remove the mention, or restore cmd/server",
        "README.md:6: broken: `./cmd/server` (cmd/server was deleted). Fix: remove the mention, or restore cmd/server",
        "README.md:4: changed: `go run ./cmd/server` (the change touches cmd/server (cmd/server/main.go))",
        "README.md:4: changed: `go vet ./...` (the change touches cmd/server (cmd/server/main.go))",
        "README.md:6: changed: `go install ./cmd/server` (the change touches cmd/server (cmd/server/main.go))",
    ]


def test_a_go_mod_change_lists_every_go_command(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "go.mod", "module example.com/renamed\n\ngo 1.22\n")
    assert len(_impact(repo, capsys)) == 4


def test_a_package_clause_that_leaves_main_lists_the_commands_that_build_the_directory(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "cmd/server/main.go", "package server\n")
    assert _impact(repo, capsys) == [
        "README.md:4: changed: `go run ./cmd/server` (the change touches cmd/server (cmd/server/main.go))",
        "README.md:6: changed: `go install ./cmd/server` (the change touches cmd/server (cmd/server/main.go))",
    ]


def test_an_edit_inside_a_go_or_rust_file_lists_nothing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "cmd/server/main.go", "package main\n\nfunc main() { println() }\n")
    _put(repo, "src/bin/seed.rs", "fn main() { println!() }\n")
    assert _impact(repo, capsys) == []
