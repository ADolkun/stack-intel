"""Ending a process group this process started."""

from __future__ import annotations

import os
import signal
import time


def end_group(group: int, grace_s: float) -> None:
    """SIGTERM to every process of ``group``, then SIGKILL ``grace_s`` later to whatever ignored it.

    The caller reaps its children afterwards. Until it has reaped the group's leader the group id
    cannot be reused, so neither signal can reach an unrelated process."""
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 0.0)):
        try:
            os.killpg(group, sig)
        except OSError:
            # Nothing is left to signal. macOS answers EPERM, not ESRCH, for a group of exited processes.
            pass
        time.sleep(wait)
