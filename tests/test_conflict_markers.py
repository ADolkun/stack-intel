"""The ``conflict-markers`` job of lefthook's ``check`` group, run as lefthook runs it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from fixture_repo import git_init, hermetic_git

ROOT = Path(__file__).resolve().parents[1]
CHECK = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))["check"]
(SCRIPT,) = [job["run"] for job in CHECK["jobs"] if job["name"] == "conflict-markers"]
OURS, BASE, THEIRS = "<" * 7, "|" * 7, ">" * 7


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path)
    return git_init(tmp_path / "repo")


def _check(repo: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", SCRIPT], cwd=repo, env=os.environ | env, capture_output=True, text=True, check=False
    )


def _track(repo: Path, name: str, data: bytes) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_bytes(data)
    subprocess.run(["git", "add", "--", name], cwd=repo, check=True)


@pytest.mark.parametrize(
    ("name", "text", "fails"),
    [
        pytest.param("a.md", f"{OURS} HEAD\n", True, id="ours"),
        pytest.param("a.md", f"{THEIRS} origin/main\n", True, id="theirs"),
        pytest.param("a.md", f"{BASE} 1a2b3c\n", True, id="base"),
        pytest.param("a.md", f"one\n{OURS}\ntwo\n", True, id="no-label"),
        pytest.param("a.md", f"{THEIRS}\r\n", True, id="no-label-crlf"),
        pytest.param("src/deep/a.py", f"{OURS} HEAD\n", True, id="nested"),
        pytest.param("a.md", "Title\n=======\n", False, id="setext-heading"),
        pytest.param("a.md", f"  {OURS} HEAD\n", False, id="indented"),
        pytest.param("a.md", f"{OURS}<\n{THEIRS}>\n", False, id="eight"),
        pytest.param("a.md", f"{OURS}HEAD\n", False, id="no-space"),
        pytest.param("a.bin", f"\0\n{OURS} HEAD\n", False, id="binary"),
    ],
)
def test_a_tracked_file_with_a_conflict_marker_fails_the_job(repo: Path, name: str, text: str, *, fails: bool) -> None:
    _track(repo, name, text.encode())
    done = _check(repo)
    assert done.returncode == int(fails), done.stdout + done.stderr
    assert done.stdout.startswith(f"{name}:") is fails


def test_an_untracked_file_is_not_read(repo: Path) -> None:
    (repo / "a.md").write_text(f"{OURS} HEAD\n", encoding="utf-8")
    assert _check(repo).returncode == 0


def test_a_hook_s_git_variables_do_not_move_the_search(repo: Path, tmp_path: Path) -> None:
    _track(repo, "a.md", f"{OURS} HEAD\n".encode())
    assert _check(repo, GIT_DIR=str(tmp_path / "elsewhere"), GIT_INDEX_FILE=str(tmp_path / "index")).returncode == 1


def test_a_git_error_does_not_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert _check(tmp_path).returncode == 2
