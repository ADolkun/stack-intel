"""The note a command prints when the lines ``init`` writes have recorded a newer release."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fixture_repo import write

from stack_intel import newest_release, ts_bridge


@pytest.mark.parametrize(
    ("record", "line"),
    [
        (
            "0.3.0rc8 locked\n",
            (
                "stack-intel 0.3.0rc7 is running; the newest release is 0.3.0rc8: uvx -p 3.14 "
                "'stack-intel[locked]==0.3.0rc8'"
            ),
        ),
        (
            "0.3.0 unlocked\n",
            "stack-intel 0.3.0rc7 is running; the newest release is 0.3.0: uvx -p 3.14 stack-intel==0.3.0",
        ),
    ],
    ids=["locked", "unlocked-final-after-rc"],
)
def test_a_newer_recorded_release_gives_one_line(tmp_path: Path, record: str, line: str) -> None:
    write(tmp_path / "latest-3.14", record)
    assert newest_release.note("0.3.0rc7", "3.14", tmp_path) == line


@pytest.mark.parametrize(
    "record",
    [
        "0.3.0rc7 locked\n",
        "0.3.0rc6 locked\n",
        "0.3.0b9 locked\n",
        "",
        "garbage\n",
        "0.3.0rc8 sideways\n",
        "x.y locked\n",
    ],
    ids=["equal", "older", "beta-older-than-rc", "empty", "garbage", "unknown-form", "not-a-version"],
)
def test_no_newer_release_gives_nothing(tmp_path: Path, record: str) -> None:
    write(tmp_path / "latest-3.14", record)
    assert newest_release.note("0.3.0rc7", "3.14", tmp_path) is None


def test_a_missing_or_unreadable_record_gives_nothing(tmp_path: Path) -> None:
    assert newest_release.note("0.3.0rc7", "3.14", tmp_path) is None
    (tmp_path / "latest-3.15").mkdir()
    assert newest_release.note("0.3.0rc7", "3.15", tmp_path) is None
    (tmp_path / "latest-3.16").write_bytes(b"\xff\xfe locked\n")
    assert newest_release.note("0.3.0rc7", "3.16", tmp_path) is None


@pytest.mark.parametrize("running", ["0.3.0rc7+local", "0.3.0rc7.dev3", "not a version"])
def test_a_local_or_dev_build_gives_nothing(tmp_path: Path, running: str) -> None:
    write(tmp_path / "latest-3.14", "0.3.0 locked\n")
    assert newest_release.note(running, "3.14", tmp_path) is None


def test_the_record_for_another_python_is_not_read(tmp_path: Path) -> None:
    write(tmp_path / "latest-3.15", "9.0.0 locked\n")
    assert newest_release.note("0.3.0rc7", "3.14", tmp_path) is None


def _command(tmp_path: Path, *argv: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from stack_intel.cli import entry; sys.argv[0] = 'stack-intel'; entry()",
            *argv,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache"), **env},
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )


def test_a_release_uvx_started_says_a_newer_one_is_known_and_a_hook_does_not(tmp_path: Path) -> None:
    write(tmp_path / "cache" / f"latest-{newest_release.running_python()}", "999.0.0 locked\n")
    as_uvx = {"UV_CACHE_DIR": str(Path(sys.prefix).parent)}
    assert "is running; the newest release is 999.0.0: uvx -p " in _command(tmp_path, "config-check", **as_uvx).stderr
    assert "999.0.0" not in _command(tmp_path, "hook", "stop", **as_uvx).stderr


def test_a_project_environment_says_nothing(tmp_path: Path) -> None:
    write(tmp_path / "cache" / f"latest-{newest_release.running_python()}", "999.0.0 locked\n")
    out = _command(tmp_path, "config-check", UV_CACHE_DIR=str(tmp_path / "uv-cache"))
    assert "999.0.0" not in out.stderr


def test_the_cache_dir_is_ts_bridges(tmp_path: Path) -> None:
    for env in (dict[str, str](), {"STACK_INTEL_CACHE_DIR": str(tmp_path)}, {"STACK_INTEL_CACHE_DIR": "~/elsewhere"}):
        assert newest_release.cache_dir(env) == ts_bridge.cache_dir(env)


def test_no_home_directory_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    assert newest_release.for_this_run(Path(sys.prefix), {}) is None


@pytest.mark.parametrize(
    ("env", "inside"),
    [
        ({"UV_CACHE_DIR": "/c/uv"}, True),
        ({"XDG_CACHE_HOME": "/c"}, True),
        ({"LOCALAPPDATA": "/c"}, False),
        ({}, False),
    ],
    ids=["uv-cache-dir", "xdg", "localappdata-elsewhere", "default-elsewhere"],
)
def test_the_uv_cache_is_where_uv_keeps_it(env: dict[str, str], inside: bool) -> None:
    prefix = Path("/c/uv/archive-v0/abc")
    assert any(prefix.is_relative_to(uv) for uv in newest_release.uv_cache_dirs(env)) is inside
