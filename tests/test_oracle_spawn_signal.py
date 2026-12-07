"""A signal that ends the caller while the oracle is being spawned still kills the oracle's group."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

_CALLER = """
import signal, subprocess, sys, time
from pathlib import Path
from stack_intel import runner

fake, pid_file, signum = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
real_popen = subprocess.Popen

def popen_then_signal(*args, **kwargs):
    process = real_popen(*args, **kwargs)
    while not (pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()):
        time.sleep(0.01)
    signal.raise_signal(signum)
    return process

subprocess.Popen = popen_then_signal
runner.run_oracle(fake, [], {})
"""


@pytest.mark.skipif(os.name == "nt", reason="the fake interpreter is a shell script")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_signal_between_the_fork_and_the_wait_kills_the_oracle_group(tmp_path: Path, signum: int) -> None:
    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pid_file}\nsleep 60\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    temp = tmp_path / "temp"
    temp.mkdir()
    caller = subprocess.Popen(
        [sys.executable, "-c", _CALLER, str(fake), str(pid_file), str(signum)],
        env={**os.environ, "TMPDIR": str(temp)},
        stderr=subprocess.DEVNULL,
    )
    assert caller.wait(timeout=20) == -signum
    child = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("the oracle's process group outlived the caller")
    assert list(temp.iterdir()) == [], "the oracle's temporary directory was left behind"


_BEFORE_SPAWN = """
import signal, subprocess, sys
from pathlib import Path
from stack_intel import runner

marker, signum = Path(sys.argv[1]), int(sys.argv[2])
real_defer = runner._defer_ending_signals

def defer_then_signal(*args):
    previous = real_defer(*args)
    signal.raise_signal(signum)
    return previous

def popen(*args, **kwargs):
    marker.touch()
    raise AssertionError("spawned after the signal")

runner._defer_ending_signals = defer_then_signal
subprocess.Popen = popen
runner.run_oracle(Path(sys.executable), [], {})
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_a_signal_before_the_spawn_spawns_nothing(tmp_path: Path) -> None:
    marker = tmp_path / "spawned"
    caller = subprocess.Popen(
        [sys.executable, "-c", _BEFORE_SPAWN, str(marker), str(int(signal.SIGTERM))], stderr=subprocess.DEVNULL
    )
    assert caller.wait(timeout=20) == -signal.SIGTERM
    assert not marker.exists()
