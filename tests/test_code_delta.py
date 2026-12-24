"""``code_delta`` reads each changed path's base content once, and only for the paths it uses."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import doc_impact_facts, git_history
from stack_intel.config import Config, parse_config
from stack_intel.ts_bridge import HelperError
from stack_intel.ts_facts import FactsCache

CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"
"""

MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/api/old")
def old():
    return []
"""

MODELS = """\
def render_page():
    return "page"


def render_list():
    return "list"
"""

PACKAGE = {"scripts": {"dev": "vite", "build": "vite build"}}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, "backend/svc/__init__.py", "")
    _put(root, "backend/svc/main.py", MAIN)
    _put(root, "backend/svc/models.py", MODELS)
    _put(root, "frontend/src/a.ts", "export const a = 1;\n")
    _put(root, "Makefile", "build:\n\techo b\n\nlint:\n\techo l\n")
    _put(root, "package.json", json.dumps(PACKAGE))
    _put(root, "docs/api.md", "# API\n")
    _put(root, "notes.txt", "x\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def config() -> Config:
    return parse_config(CONFIG)


@pytest.fixture
def shows(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counts: Counter[str] = Counter()
    real = git_history.show

    def counting(repo_root: Path, rev: str, path: str, *, budget: git_history.Budget | None = None) -> bytes | None:
        counts[path] += 1
        return real(repo_root, rev, path, budget=budget)

    monkeypatch.setattr(git_history, "show", counting)
    return counts


def _unavailable() -> FactsCache:
    raise HelperError("facts", "start", "none in this test")


def _delta(repo: Path, config: Config) -> doc_impact_facts.CodeDelta:
    base = _git(repo, "rev-parse", "HEAD")
    changes = git_history.changed_files(repo, git_history.Scope("base", base))
    assert changes is not None
    return doc_impact_facts.code_delta(repo, config, changes, base, _unavailable)


def _edit_everything(repo: Path) -> None:
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/old", "/api/new"))
    _put(repo, "backend/svc/models.py", MODELS.split("\n\n\n")[1] + "\n")
    _put(repo, "frontend/src/a.ts", "export const a = 2;\n")
    _put(repo, "Makefile", "build:\n\techo b\n")
    _put(repo, "package.json", json.dumps({"scripts": {"build": "vite build"}}))
    _put(repo, "docs/api.md", "# API\n\nMore.\n")
    _put(repo, "notes.txt", "y\n")


def test_each_path_that_is_used_is_read_once_and_the_others_not_at_all(
    repo: Path, config: Config, shows: Counter[str]
) -> None:
    _edit_everything(repo)
    delta = _delta(repo, config)
    assert shows == Counter(
        {"backend/svc/main.py": 1, "backend/svc/models.py": 1, "frontend/src/a.ts": 1, "Makefile": 1, "package.json": 1}
    )
    assert [d.name for d in delta.removed] == ["render_page"]
    assert delta.fragments == {"/api/old": "backend/svc/main.py"}
    assert sorted((c.runner, c.name, c.file) for c in delta.commands) == [
        ("make", "lint", "Makefile"),
        ("script", "dev", "package.json"),
    ]
    assert [lim["kind"] for lim in delta.limitations] == ["frontend_unavailable"]


def test_an_unreadable_work_tree_python_file_keeps_its_limitation_and_its_removed_fragments(
    repo: Path, config: Config, shows: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _edit_everything(repo)
    real = doc_impact_facts.read_file_bytes

    def read(path: Path) -> bytes:
        if path.name == "main.py":
            raise OSError("denied")
        return real(path)

    monkeypatch.setattr(doc_impact_facts, "read_file_bytes", read)
    delta = _delta(repo, config)
    assert shows["backend/svc/main.py"] == 1
    assert delta.limitations[0] == {
        "kind": "definitions_not_read",
        "file": "backend/svc/main.py",
        "message": "backend/svc/main.py could not be read (denied)",
    }
    assert delta.fragments == {"/api/old": "backend/svc/main.py"}


def test_a_command_file_missing_from_the_work_tree_is_reported_not_passed_over(repo: Path, config: Config) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _put(repo, "Makefile", "build:\n\techo b\n")
    _git(repo, "add", "Makefile")
    (repo / "Makefile").unlink()
    changes = git_history.changed_files(repo, git_history.Scope("staged", base))
    assert changes is not None
    delta = doc_impact_facts.code_delta(repo, config, changes, base, _unavailable)
    (limitation,) = delta.limitations
    assert (limitation["kind"], limitation["file"]) == ("definitions_not_read", "Makefile")
    assert limitation["message"].startswith("Makefile could not be read (")


def _staged_delta(repo: Path, config: Config) -> doc_impact_facts.CodeDelta:
    base = _git(repo, "rev-parse", "HEAD")
    changes = git_history.changed_files(repo, git_history.Scope("staged", base))
    assert changes is not None
    return doc_impact_facts.code_delta(repo, config, changes, base, _unavailable)


@pytest.mark.parametrize(
    ("file", "before", "after"),
    [
        ("package.json", json.dumps(PACKAGE), '{"scripts": {"build": "vite build",}}'),
        ("package.json", "{", json.dumps(PACKAGE)),
        ("mise.toml", '[tasks.build]\nrun = "echo b"\n', "[tasks.build\n"),
    ],
    ids=["package-json-after", "package-json-base", "mise-after"],
)
def test_a_command_file_that_cannot_be_parsed_is_reported_not_passed_over(
    repo: Path, config: Config, file: str, before: str, after: str
) -> None:
    _put(repo, file, before)
    _git(repo, "add", file)
    _git(repo, "commit", "-qm", "base", "--allow-empty")
    _put(repo, file, after)
    _git(repo, "add", file)
    (limitation,) = _staged_delta(repo, config).limitations
    assert (limitation["kind"], limitation["file"], limitation["message"]) == (
        "definitions_not_read",
        file,
        f"{file} could not be parsed",
    )


@pytest.mark.parametrize(
    ("file", "text", "runner"),
    [("justfile", "build:\n\techo b\n", "just"), ("Taskfile.yml", "version: '3'\ntasks:\n  build: echo b\n", "task")],
)
def test_a_runner_file_missing_from_the_work_tree_is_unread_not_emptied(
    repo: Path, config: Config, file: str, text: str, runner: str
) -> None:
    _put(repo, file, text)
    _git(repo, "add", file)
    _git(repo, "commit", "-qm", "base")
    _put(repo, file, text.replace("echo b", "echo c"))
    _git(repo, "add", file)
    (repo / file).unlink()
    commands = _staged_delta(repo, config).commands
    assert [(c.runner, c.name) for c in commands] == [(f"{runner} unread", "build")]
