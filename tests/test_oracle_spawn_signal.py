"""A signal that ends the caller while the oracle is being spawned still kills the oracle's group."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

_BETWEEN_FORK_AND_WAIT = """
import signal, subprocess, sys, time
from pathlib import Path
from stack_intel import runner

fake, pid_file, signum = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
real_popen = subprocess.Popen

def popen_then_signal(*args, **kwargs):
    process = real_popen(*args, **kwargs)
    deadline = time.monotonic() + 15
    while not (pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()):
        if time.monotonic() > deadline:
            sys.exit("the fake oracle wrote no pid file within 15 s")
        time.sleep(0.01)
    signal.raise_signal(signum)
    return process

subprocess.Popen = popen_then_signal
runner.run_oracle(fake, [], {})
"""

_WHILE_INSTALLING = """
import signal, subprocess, sys
from pathlib import Path
from stack_intel import runner

marker = Path(sys.argv[1])
real_signal = signal.signal
raised = False

def signal_then_raise(signum, handler):
    global raised
    previous = real_signal(signum, handler)
    plain = (signal.SIG_DFL, signal.SIG_IGN, signal.default_int_handler)
    if signum == signal.SIGTERM and callable(handler) and handler not in plain and not raised:
        raised = True
        signal.raise_signal(signal.SIGTERM)
    return previous

def popen(*args, **kwargs):
    marker.touch()
    raise AssertionError("spawned after the signal")

signal.signal = signal_then_raise
subprocess.Popen = popen
runner.run_oracle(Path(sys.executable), [], {})
"""


def _run_caller(*args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    caller = subprocess.Popen([sys.executable, "-c", *args], env=env, stderr=subprocess.PIPE, text=True)
    try:
        _, stderr = caller.communicate(timeout=20)
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait()
    return caller.returncode, stderr


@pytest.mark.skipif(os.name == "nt", reason="the fake interpreter is a shell script")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_signal_between_the_fork_and_the_wait_kills_the_oracle_group(tmp_path: Path, signum: int) -> None:
    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pid_file}\nsleep 60\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    temp = tmp_path / "temp"
    temp.mkdir()
    returncode, stderr = _run_caller(
        _BETWEEN_FORK_AND_WAIT, str(fake), str(pid_file), str(signum), env={**os.environ, "TMPDIR": str(temp)}
    )
    child = int(pid_file.read_text(encoding="utf-8")) if pid_file.exists() else None
    gone = False
    try:
        assert returncode == -signum, stderr
        assert child is not None, stderr
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"the oracle's process group outlived the caller\n{stderr}")
    finally:
        # Once the child is gone its pid may belong to an unrelated process, whose group must not be killed.
        if child is not None and not gone:
            with suppress(ProcessLookupError):
                os.killpg(os.getpgid(child), signal.SIGKILL)
    assert list(temp.iterdir()) == [], "the oracle's temporary directory was left behind"


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_a_signal_while_the_handlers_are_installed_spawns_nothing(tmp_path: Path) -> None:
    marker = tmp_path / "spawned"
    returncode, stderr = _run_caller(_WHILE_INSTALLING, str(marker))
    assert returncode == -signal.SIGTERM, stderr
    assert not marker.exists(), stderr
