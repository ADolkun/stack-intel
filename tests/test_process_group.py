"""``process_group``: a group that is ended leaves none of its members running."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from contextlib import suppress

import pytest

from stack_intel.process_group import end_group

pytestmark = pytest.mark.os_dependent

# Ignores SIGTERM, as its children then do, says it has begun, and goes on forking for a while.
FORKER = "trap '' TERM; echo; i=0; while [ $i -lt 100 ]; do sleep 300 & i=$((i+1)); done; wait"
# A killed process stays listed until it is reaped, which load can delay; an unkilled one sleeps far longer.
GONE_S = 30.0


def _running(group: int) -> list[int]:
    listed = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, check=True).stdout
    rows = (line.split() for line in listed.splitlines())
    return [int(pid) for pid, pgid, state in rows if int(pgid) == group and not state.startswith("Z")]


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_process_forked_while_its_group_is_killed_is_killed_too() -> None:
    # One SIGKILL on macOS misses a fork in progress; about one of these kills in four lands in one.
    for attempt in range(30):
        forker = subprocess.Popen(["sh", "-c", FORKER], stdout=subprocess.PIPE, start_new_session=True)
        try:
            assert forker.stdout is not None
            forker.stdout.readline()
            time.sleep(attempt * 0.002)
            end_group(forker.pid, 0.0)
            forker.wait(timeout=GONE_S)
            deadline = time.monotonic() + GONE_S
            while (left := _running(forker.pid)) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert left == [], f"kill {attempt + 1} left these running"
        finally:
            with suppress(OSError):
                os.killpg(forker.pid, signal.SIGKILL)
            assert forker.stdout is not None
            forker.stdout.close()
