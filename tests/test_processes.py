"""``processes.alive``: a process that has died is never taken for a running one."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from processes import alive

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="needs POSIX signals and process ids"),
    pytest.mark.os_dependent,
]


def _procfs(tmp_path: Path, stat: str | None) -> Path:
    """A ``/proc`` that says ``stat`` of this process, or has no entry for it."""
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    if stat is not None:
        entry = proc / str(os.getpid())
        entry.mkdir()
        (entry / "stat").write_text(f"{os.getpid()} {stat} 1 1 1 0 -1 4194560\n", encoding="utf-8")
    return proc


@pytest.mark.parametrize(
    ("stat", "runs"),
    [
        ("(tsgo) S", True),
        ("(tsgo) R", True),
        # Stopped, as a compiler busy with a request is in these tests.
        ("(tsgo) T", True),
        ("(a) b) S", True),
        ("(tsgo) Z", False),
        ("(tsgo) X", False),
    ],
)
def test_the_state_linux_reports_decides(tmp_path: Path, stat: str, runs: bool) -> None:
    assert alive(os.getpid(), _procfs(tmp_path, stat)) is runs


def test_a_process_reaped_between_the_signal_and_the_read_is_gone(tmp_path: Path) -> None:
    """The signal still found the dead process, and its entry was gone a
    moment later: the first process had collected it in between. Taken for a
    running process, that failed a test whose compilers were all dead.
    """
    assert alive(os.getpid(), _procfs(tmp_path, None)) is False


def test_without_a_process_filesystem_a_process_that_takes_a_signal_runs(tmp_path: Path) -> None:
    assert alive(os.getpid(), tmp_path / "none") is True


def test_a_reaped_process_is_gone() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert alive(child.pid) is False


def test_planted_failure_on_macos_alone() -> None:
    assert sys.platform != "darwin", "planted: fails on macOS alone"
