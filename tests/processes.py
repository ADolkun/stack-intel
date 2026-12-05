"""Whether a process a test started still runs."""

from __future__ import annotations

import os
from pathlib import Path


def alive(pid: int, proc: Path = Path("/proc")) -> bool:
    """False once ``pid`` has died, reaped or not.

    A dead process stays signalable until its parent reaps it, and an orphan
    in a container whose first process reaps nothing stays so for good. Linux
    shows that state under ``proc`` (Z, then X while it is reaped); elsewhere
    the orphan is reaped soon enough.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not (proc / "self").exists():
        return True
    try:
        state = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace").rpartition(") ")[2][:1]
    except FileNotFoundError, ProcessLookupError:
        # Reaped between the signal and the read. A check made right after a
        # death lands here, while the first process collects the orphan.
        return False
    return state not in ("Z", "X")
