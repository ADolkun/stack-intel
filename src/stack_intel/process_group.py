"""Ending a process group this process started."""

from __future__ import annotations

import os
import signal
import sys
import time

# A killed process is reaped at once; the bound is for a kernel that does not deliver the signal.
REAP_S = 5.0
# How long `kill_group` repeats its signal on macOS while the group still has a live member; a process the
# kernel cannot end (stuck in I/O) must not hold up the caller.
KILL_S = 0.5


def end_group(group: int, grace_s: float) -> None:
    """SIGTERM to every process of ``group``, then SIGKILL ``grace_s`` later to whatever ignored it.
    SIGKILL is sent even when the wait is interrupted.

    The caller reaps its children afterwards. Until it has reaped the group's leader the group id
    cannot be reused, so neither signal can reach an unrelated process.
    """
    try:
        _signal(group, signal.SIGTERM)
        time.sleep(grace_s)
    finally:
        kill_group(group)


def kill_group(group: int) -> None:
    """SIGKILL to every process of ``group``.

    macOS signals the members the group has when the signal is sent, so a process one of them is
    forking then survives it. The signal is repeated until the kernel finds no live member (ESRCH,
    or EPERM when no member can be signalled). On Linux a fork cannot slip past a group signal, and
    exited members still answer success, so one signal is all there is to send.

    The group's leader should still be unreaped, as for `end_group`: the group id is then the
    group's own until the last signal.
    """
    deadline = time.monotonic() + KILL_S
    while _signal(group, signal.SIGKILL) and sys.platform == "darwin" and time.monotonic() < deadline:
        time.sleep(0.001)


def _signal(group: int, sig: signal.Signals) -> bool:
    """Whether the signal reached a member of ``group``."""
    try:
        os.killpg(group, sig)
    except OSError:
        return False
    return True
