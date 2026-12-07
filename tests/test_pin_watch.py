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


def lock_text(version: str = "1.0", source: str = 'registry = "https://pypi.org/simple"', other: str = "1.0") -> str:
    return f"""\
version = 1

[[package]]
name = "anyio"
version = "{other}"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "Stack_Intel"
version = "{version}"
source = {{ {source} }}
wheels = [{{ url = "https://files.example/s-{version}.whl", hash = "sha256:aa{version}" }}]
"""


def tool_project(root: Path) -> Path:
    project = root / "tools" / "stack-intel"
    write(project / "pyproject.toml", "[project]\nname = 'tool'\ndependencies = ['stack-intel==1.0']\n")
    write(project / "uv.lock", lock_text())
    return project


def test_the_legacy_file_is_watched_without_a_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    in_environment(monkeypatch, tmp_path / "env" / ".venv")
    assert analysis_runtime.watched_pins(tmp_path / "repo") == [tmp_path / "repo" / LEGACY]


def test_the_project_that_owns_the_environment_is_watched_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tool_project(tmp_path / "repo")
    in_environment(monkeypatch, project / ".venv")
    assert analysis_runtime.watched_pins(tmp_path / "repo") == [tmp_path / "repo" / LEGACY, project / "uv.lock"]


def test_an_interpreter_outside_a_virtual_environment_watches_no_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tool_project(tmp_path / "repo")
    in_environment(monkeypatch, project / "python", base=project / "python")
    assert analysis_runtime.watched_pins(tmp_path / "repo") == [tmp_path / "repo" / LEGACY]


def started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, analysis_runtime.AnalysisRuntime]:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    in_environment(monkeypatch, project / ".venv")
    monkeypatch.setattr(mcp_server, "runtime", None)
    return project, mcp_server.configure(repo, ConfigFile.locate(repo))


@pytest.mark.parametrize(
    "changed",
    [
        lock_text(version="1.1"),
        lock_text(source='git = "https://example.invalid/stack-intel?rev=abc"'),
        lock_text().replace("sha256:aa1.0", "sha256:bb"),
        "version = 1\n",
    ],
    ids=["version", "source", "hash", "entry-removed"],
)
def test_a_changed_stack_intel_entry_of_the_lock_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    project, runtime = started(tmp_path, monkeypatch)
    assert runtime.code_state().stale is False
    write(project / "uv.lock", changed, 3000)
    assert runtime.code_state().changed == (project / "uv.lock",)
    assert runtime.status().code_stale is True
    assert "uv.lock" not in presenters.STALE_CODE_WARNING
    assert ".stack-intel/requirements.txt" not in presenters.STALE_CODE_WARNING


def test_the_entry_appearing_in_the_lock_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    write(project / "uv.lock", "version = 1\n")
    in_environment(monkeypatch, project / ".venv")
    monkeypatch.setattr(mcp_server, "runtime", None)
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo))
    write(project / "uv.lock", lock_text(), 3000)
    assert runtime.code_state().changed == (project / "uv.lock",)


def test_an_unrelated_package_bump_or_a_pyproject_edit_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, runtime = started(tmp_path, monkeypatch)
    write(project / "uv.lock", lock_text(other="2.0"), 3000)
    write(project / "pyproject.toml", "[project]\nname = 'tool'\n[tool.ruff]\nline-length = 100\n", 3000)
    assert runtime.code_state().stale is False


@pytest.mark.parametrize("broken", ["[[package]\nname =", "\xff\xfe not utf-8"], ids=["not-toml", "not-utf-8"])
def test_a_lock_that_cannot_be_parsed_is_not_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    project, runtime = started(tmp_path, monkeypatch)
    lock = project / "uv.lock"
    lock.write_bytes(broken.encode("latin-1"))
    assert runtime.code_state().stale is False
    lock.unlink()
    assert runtime.code_state().stale is False
    write(lock, lock_text(version="1.1"), 4000)
    assert runtime.code_state().changed == (lock,), "readable again, with another pin"


def test_a_lock_broken_at_start_is_not_a_change_when_it_is_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    write(project / "uv.lock", "[[package]\n")
    in_environment(monkeypatch, project / ".venv")
    monkeypatch.setattr(mcp_server, "runtime", None)
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo))
    write(project / "uv.lock", lock_text(), 3000)
    assert runtime.code_state().stale is False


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
    write(tmp_path / "env" / "uv.lock", lock_text())
    monkeypatch.setattr(mcp_server, "runtime", None)
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo))
    assert runtime.code_watch.pins == (repo / LEGACY,)
    write(tmp_path / "env" / "uv.lock", lock_text(version="2.0"), 3000)
    assert runtime.code_state().stale is False
