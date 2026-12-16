"""The note a command prints when the lines ``init`` writes have recorded a newer release."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fixture_repo import write

from stack_intel import newest_release


@pytest.mark.parametrize(
    ("record", "line"),
    [
        (
            "0.3.0rc8 locked\n",
            "stack-intel 0.3.0rc7 is running, but 0.3.0rc8 is the newest; run: uvx -p 3.14 'stack-intel[locked]==0.3.0rc8'",
        ),
        (
            "0.3.0 unlocked\n",
            "stack-intel 0.3.0rc7 is running, but 0.3.0 is the newest; run: uvx -p 3.14 stack-intel==0.3.0",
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


def _command(tmp_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from stack_intel.cli import entry; sys.argv[0] = 'stack-intel'; entry()",
            *argv,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache")},
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )


def test_a_command_says_when_it_is_behind_and_a_hook_does_not(tmp_path: Path) -> None:
    write(tmp_path / "cache" / f"latest-{newest_release.running_python()}", "999.0.0 locked\n")
    behind = _command(tmp_path, "config-check")
    assert "is running, but 999.0.0 is the newest; run: uvx -p " in behind.stderr
    assert "999.0.0" not in _command(tmp_path, "hook", "stop").stderr
