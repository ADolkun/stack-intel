"""The files the MCP server watches for a bump of the version pinned for it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fixture_repo import write
from mcp_fixtures import make_repo

from stack_intel import analysis_runtime, presenters
from stack_intel import server as mcp_server
from stack_intel.config import ConfigFile

LEGACY = Path(".stack-intel") / "requirements.txt"


def in_environment(monkeypatch: pytest.MonkeyPatch, prefix: Path, *, base: Path | None = None) -> None:
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", str(base or prefix.parent / "base"))


def tool_project(root: Path) -> Path:
    project = root / "tools" / "stack-intel"
    write(project / "pyproject.toml", "[project]\nname = 'tool'\ndependencies = ['stack-intel==1.0']\n")
    write(project / "uv.lock", "version = 1\n# stack-intel 1.0\n")
    return project


def test_the_legacy_file_is_watched_without_a_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    in_environment(monkeypatch, tmp_path / "env" / ".venv")
    assert analysis_runtime.watched_pins(tmp_path / "repo") == [tmp_path / "repo" / LEGACY]


def test_the_project_that_owns_the_environment_is_watched_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tool_project(tmp_path / "repo")
    in_environment(monkeypatch, project / ".venv")
    assert analysis_runtime.watched_pins(tmp_path / "repo") == [
        tmp_path / "repo" / LEGACY,
        project / "pyproject.toml",
        project / "uv.lock",
    ]


def test_an_interpreter_outside_a_virtual_environment_watches_no_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tool_project(tmp_path / "repo")
    in_environment(monkeypatch, project / "python", base=project / "python")
    assert analysis_runtime.watched_pins(tmp_path / "repo") == [tmp_path / "repo" / LEGACY]


def test_a_changed_lock_of_the_project_owning_the_environment_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    in_environment(monkeypatch, project / ".venv")
    monkeypatch.setattr(mcp_server, "runtime", None)
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo))
    assert runtime.code_state().stale is False
    lock = project / "uv.lock"
    write(lock, "version = 1\n# stack-intel 1.1\n", 3000)
    assert runtime.code_state().changed == (lock,)
    assert runtime.status().code_stale is True
    assert "tools/stack-intel" not in presenters.STALE_CODE_WARNING
    assert ".stack-intel/requirements.txt" not in presenters.STALE_CODE_WARNING


def test_the_legacy_file_still_warns_in_a_project_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    pin = write(repo / LEGACY, "stack-intel==1.0\n")
    in_environment(monkeypatch, project / ".venv")
    monkeypatch.setattr(mcp_server, "runtime", None)
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo))
    write(pin, "stack-intel==1.1\n", 3000)
    assert runtime.code_state().changed == (pin,)


def test_an_environment_with_no_project_adds_nothing_to_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path / "repo")
    in_environment(monkeypatch, tmp_path / "env" / ".venv")
    write(tmp_path / "env" / "uv.lock", "version = 1\n")
    monkeypatch.setattr(mcp_server, "runtime", None)
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo))
    assert runtime.code_watch.pins == (repo / LEGACY,)
    write(tmp_path / "env" / "uv.lock", "version = 2\n", 3000)
    assert runtime.code_state().stale is False
