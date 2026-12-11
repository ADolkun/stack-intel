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

REQUIREMENTS = Path(".stack-intel") / "requirements.txt"
CONFIG = Path(".stack-intel") / "config.toml"
RECORD = Path(".stack-intel") / "init.toml"


def lock_text(
    version: str = "1.0",
    source: str = 'registry = "https://pypi.org/simple"',
    other: str = "1.0",
    extras: str = "",
) -> str:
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
sdist = {{ url = "https://files.example/s-{version}.tar.gz", hash = "sha256:ff{version}", size = 9, upload-time = 2025-01-01T00:00:00Z }}
wheels = [{{ url = "https://files.example/s-{version}.whl", hash = "sha256:aa{version}", size = 7 }}]
{extras}"""


def tool_project(root: Path) -> Path:
    project = root / "tools" / "stack-intel"
    write(project / "pyproject.toml", "[project]\nname = 'tool'\ndependencies = ['stack-intel==1.0']\n")
    write(project / "uv.lock", lock_text())
    return project


def started(tmp_path: Path, lock: str | None = None) -> tuple[Path, analysis_runtime.AnalysisRuntime]:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    if lock is not None:
        write(project / "uv.lock", lock)
    return project, mcp_server.configure(repo, ConfigFile.locate(repo), prefix=project / ".venv")


def watched(repo: Path, prefix: Path) -> list[Path]:
    return list(analysis_runtime.watched_pins(repo, repo / CONFIG, prefix))


def test_the_requirements_file_and_the_config_are_watched_without_a_project(tmp_path: Path) -> None:
    pins = watched(tmp_path / "repo", tmp_path / "env" / ".venv")
    assert pins == [tmp_path / "repo" / REQUIREMENTS, tmp_path / "repo" / CONFIG, tmp_path / "repo" / RECORD]


def test_the_project_that_owns_the_environment_is_watched_too(tmp_path: Path) -> None:
    project = tool_project(tmp_path / "repo")
    pins = watched(tmp_path / "repo", project / ".venv")
    repo = tmp_path / "repo"
    assert pins == [repo / REQUIREMENTS, repo / CONFIG, repo / RECORD, project / "uv.lock"]


def test_an_interpreter_outside_a_virtual_environment_watches_no_project(tmp_path: Path) -> None:
    project = tool_project(tmp_path / "repo")
    pins = watched(tmp_path / "repo", Path(sys.base_prefix))
    assert pins == [tmp_path / "repo" / REQUIREMENTS, tmp_path / "repo" / CONFIG, tmp_path / "repo" / RECORD]
    assert project.exists()


@pytest.mark.parametrize(
    "changed",
    [
        lock_text(version="1.1"),
        lock_text(source='git = "https://example.invalid/stack-intel?rev=abc"'),
        lock_text().replace("sha256:aa1.0", "sha256:bb"),
        lock_text().replace("sha256:ff1.0", "sha256:ee"),
        "version = 1\n",
    ],
    ids=["version", "source", "wheel-hash", "sdist-hash", "entry-removed"],
)
def test_a_changed_stack_intel_entry_of_the_lock_warns(tmp_path: Path, changed: str) -> None:
    project, runtime = started(tmp_path)
    assert runtime.code_state().stale is False
    write(project / "uv.lock", changed, 3000)
    assert runtime.code_state().changed == (project / "uv.lock",)
    assert runtime.status().code_stale is True
    assert "uv.lock" not in presenters.STALE_CODE_WARNING
    assert ".stack-intel/requirements.txt" not in presenters.STALE_CODE_WARNING


def test_the_entry_appearing_in_the_lock_warns(tmp_path: Path) -> None:
    project, runtime = started(tmp_path, "version = 1\n")
    write(project / "uv.lock", lock_text(), 3000)
    assert runtime.code_state().changed == (project / "uv.lock",)


def test_an_unrelated_package_bump_or_a_pyproject_edit_does_not_warn(tmp_path: Path) -> None:
    project, runtime = started(tmp_path)
    write(project / "uv.lock", lock_text(other="2.0"), 3000)
    write(project / "pyproject.toml", "[project]\nname = 'tool'\n[tool.ruff]\nline-length = 100\n", 3000)
    assert runtime.code_state().stale is False


@pytest.mark.parametrize(
    "rewritten",
    [
        lock_text(extras="size = 1"),
        lock_text().replace("https://files.example", "https://mirror.example"),
        lock_text() + '\n[package.metadata]\nrequires-dist = [{ name = "anyio" }]\n',
        lock_text().replace("2025-01-01T00:00:00Z", "2026-02-02T01:02:03Z").replace("size = 9", "size = 10"),
        lock_text().replace('name = "Stack_Intel"\n', 'name = "stack-intel"\n'),
    ],
    ids=["extra-field", "other-url", "extra-table", "upload-times", "name-spelling"],
)
def test_a_rewrite_that_leaves_the_pin_unchanged_does_not_warn(tmp_path: Path, rewritten: str) -> None:
    project, runtime = started(tmp_path)
    write(project / "uv.lock", rewritten, 3000)
    assert runtime.code_state().stale is False
    write(project / "uv.lock", lock_text(version="1.1"), 4000)
    assert runtime.code_state().changed == (project / "uv.lock",)


def test_a_reordered_wheel_list_does_not_warn(tmp_path: Path) -> None:
    two = lock_text().replace("wheels = [", 'wheels = [{ url = "u", hash = "sha256:zz" }, ')
    reordered = two.replace('{ url = "u", hash = "sha256:zz" }, ', "").replace(
        "}]", '}, { url = "u", hash = "sha256:zz" }]'
    )
    project, runtime = started(tmp_path, two)
    write(project / "uv.lock", reordered, 3000)
    assert runtime.code_state().stale is False


UNREADABLE = {
    "not-toml": "[[package]\nname =",
    "not-utf-8": "\xff\xfe not utf-8",
    "nested": "x = " + "[" * 3000 + "]" * 3000,
    "packages-not-a-list": "package = 3\n",
    "wheels-not-a-list": 'package = [{ name = "stack-intel", wheels = 3 }]\n',
    "datetime-source": 'package = [{ name = "stack-intel", source = { when = 2025-01-01T00:00:00Z } }]\n',
}


@pytest.mark.parametrize("broken", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_a_lock_that_cannot_be_parsed_is_not_a_change(tmp_path: Path, broken: str) -> None:
    project, runtime = started(tmp_path)
    lock = project / "uv.lock"
    lock.write_bytes(broken.encode("latin-1"))
    assert runtime.code_state().stale in (False, True), "no crash"
    lock.unlink()
    assert runtime.code_state().stale is False
    write(lock, lock_text(version="1.1"), 4000)
    assert runtime.code_state().changed == (lock,), "readable again, with another pin"


@pytest.mark.parametrize("broken", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_a_lock_that_is_odd_at_start_does_not_stop_the_server(tmp_path: Path, broken: str) -> None:
    project, runtime = started(tmp_path, "[[package]\n")
    write(project / "uv.lock", lock_text(), 3000)
    assert runtime.code_state().stale is False


def test_the_requirements_file_still_warns_in_a_project_environment(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    project = tool_project(repo)
    pin = write(repo / REQUIREMENTS, "stack-intel==1.0\n")
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo), prefix=project / ".venv")
    write(pin, "stack-intel==1.1\n", 3000)
    assert runtime.code_state().changed == (pin,)


def test_an_environment_with_no_project_adds_nothing_to_watch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write(tmp_path / "env" / "uv.lock", lock_text())
    runtime = mcp_server.configure(repo, ConfigFile.locate(repo), prefix=tmp_path / "env" / ".venv")
    assert runtime.code_watch.pins == (repo / REQUIREMENTS, (repo / CONFIG).resolve(), repo / RECORD)
    write(tmp_path / "env" / "uv.lock", lock_text(version="2.0"), 3000)
    assert runtime.code_state().stale is False


LOCKED = "uvx -p 3.14 'stack-intel[locked]@1.0.0'"


def launcher_repo(tmp_path: Path, launcher: str | None = LOCKED) -> tuple[Path, analysis_runtime.AnalysisRuntime]:
    repo = make_repo(tmp_path / "repo")
    config = repo / CONFIG
    if launcher is not None:
        write(config, config.read_text(encoding="utf-8") + f'\n[agents]\nlauncher = "{launcher}"\n', 2000)
    return config, mcp_server.configure(repo, ConfigFile.locate(repo), prefix=Path(sys.base_prefix))


def test_a_moved_launcher_in_the_config_warns(tmp_path: Path) -> None:
    config, runtime = launcher_repo(tmp_path)
    assert runtime.code_state().stale is False
    write(config, config.read_text(encoding="utf-8").replace("@1.0.0", "@1.1.0"), 4000)
    assert config.resolve() in runtime.code_state().changed
    assert runtime.status().code_stale is True


def test_a_launcher_added_to_the_config_warns(tmp_path: Path) -> None:
    config, runtime = launcher_repo(tmp_path, None)
    write(config, config.read_text(encoding="utf-8") + f'\n[agents]\nlauncher = "{LOCKED}"\n', 4000)
    assert config.resolve() in runtime.code_state().changed


EDITS = {
    "docs-table": lambda text: text + '\n[docs]\nscope = ["README.md"]\n',
    "other-agents-key": lambda text: text.replace("launcher = ", 'tools = "cli"\nlauncher = '),
    "respaced": lambda text: text.replace("launcher = ", "launcher='").replace("launcher='\"", 'launcher="'),
    "unparseable": lambda text: "[[[ not toml\n",
}


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS.keys())
def test_a_config_edit_that_leaves_the_launcher_does_not_warn(tmp_path: Path, edit) -> None:
    config, runtime = launcher_repo(tmp_path)
    write(config, edit(config.read_text(encoding="utf-8")), 4000)
    assert runtime.code_state().stale is False


@pytest.mark.parametrize("launcher", [None, LOCKED], ids=["no-launcher", "inits-launcher"])
def test_a_moved_record_warns_when_the_server_runs_from_it(tmp_path: Path, launcher: str | None) -> None:
    config, runtime = launcher_repo(tmp_path, launcher)
    record = config.parent / "init.toml"
    write(record, 'version = "1.0.0"\n', 3000)
    assert record in runtime.code_state().changed, "the record appearing"
    runtime = mcp_server.configure(config.parent.parent, ConfigFile.locate(config.parent.parent), Path(sys.base_prefix))
    write(record, 'version = "1.1.0"\n', 4000)
    assert set(runtime.code_state().changed) == {config.resolve(), record}


def test_a_moved_record_says_nothing_beside_the_repositorys_own_launcher(tmp_path: Path) -> None:
    config, runtime = launcher_repo(tmp_path, "uv run --project tools/stack-intel stack-intel")
    write(config.parent / "init.toml", 'version = "1.1.0"\n', 3000)
    assert runtime.code_state().stale is False
