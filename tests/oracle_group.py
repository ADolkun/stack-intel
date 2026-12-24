"""Checking that a test oracle's process group ended, without touching a process that reused its pids."""

from __future__ import annotations

import os
import signal
import time
from contextlib import suppress


def outlived(group: int, child: int) -> bool:
    """Whether ``child`` of the oracle's process ``group`` is still running 5 s on; if so, the group is
    killed, but only while ``child`` is still in it: a pid that was freed may be an unrelated process's.
    """
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    with suppress(ProcessLookupError, PermissionError):
        if os.getpgid(child) == group:
            os.killpg(group, signal.SIGKILL)
    return True
