"""Ending a process group this process started."""

from __future__ import annotations

import os
import signal
import time

# A killed process is reaped at once; the bound is for a kernel that does not deliver the signal.
REAP_S = 5.0


def end_group(group: int, grace_s: float) -> None:
    """SIGTERM to every process of ``group``, then SIGKILL ``grace_s`` later to whatever ignored it.
    SIGKILL is sent even when the wait is interrupted.

    The caller reaps its children afterwards. Until it has reaped the group's leader the group id
    cannot be reused, so neither signal can reach an unrelated process."""
    try:
        _signal(group, signal.SIGTERM)
        time.sleep(grace_s)
    finally:
        _signal(group, signal.SIGKILL)


def _signal(group: int, sig: signal.Signals) -> None:
    try:
        os.killpg(group, sig)
    except OSError:
        # Nothing is left to signal. macOS answers EPERM, not ESRCH, for a group of exited processes.
        pass
