"""Reads the frontend into the fact store, and at a session's start the backend too, in a process of its own,
in a session of its own, which a hook's time limit does not end (``hooks``). It ends after ``LIMIT_S`` at the
latest, with what it started, runs at a lower priority than the hooks, and gives way to a reading of the same
state that already runs (``kept_scan``), and to another reader of the work tree's backend. Where nothing it
reads could be kept, it ends at once.
"""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import cast

LIMIT_S = 60
_NICE = 5
# How long what the limit interrupted has to end what it started.
_GRACE_S = 3


def start(root: Path, *, backend: bool, limit_s: int = LIMIT_S) -> subprocess.Popen[bytes] | None:
    """A reader of the work tree at ``root``, or None where none can run."""
    # Without an alarm and a lock nothing would end it, or keep readers apart.
    if os.name == "nt":
        return None
    argv = [sys.executable, "-P", "-m", __name__, str(root), "both" if backend else "frontend", str(limit_s)]
    with suppress(OSError):
        return subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
    return None


class _Expired(BaseException):
    """The limit is over. Not an ``Exception``, so that no handler on the way takes it for a failure."""


def _expire(_signum: int, _frame: object) -> None:
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(_GRACE_S)
    raise _Expired


def _backend_lock(store: Path, root: Path) -> Path:
    return store.parent / f"reader-{hashlib.sha256(os.fsencode(root)).hexdigest()[:16]}.lock"


def _read(root: Path, *, backend: bool) -> None:
    # The hooks import this module to start a reader, and load none of this.
    from stack_intel import fact_store, route_map, setup  # noqa: PLC0415 -- as above
    from stack_intel.analysis_runtime import AnalysisRuntime  # noqa: PLC0415 -- as above
    from stack_intel.config import ConfigFile  # noqa: PLC0415 -- as above

    runtime = AnalysisRuntime(root, ConfigFile.locate(root, None), [])
    frontend = runtime.config("route_map").require_frontend()
    store = fact_store.shared(root)
    toolchain = runtime.toolchain()
    # What cannot be kept helps no hook, and reading it would only take the processor from one.
    if not toolchain.pinned or store.state == "off":
        return
    # On this thread, so that the limit ends the helper and its compiler with it.
    route_map.scan_frontend(root, frontend, toolchain, store=store, wait=False)
    if backend:
        # Building the backend takes no lock of its own.
        with setup.exclusive(_backend_lock(cast("Path", store.path), root), wait=False):
            runtime.route_matches()


def main(argv: Sequence[str]) -> None:
    root, sides, limit_s = argv
    signal.signal(signal.SIGALRM, _expire)
    # What the limit interrupts has its grace inside it.
    signal.alarm(max(1, int(limit_s) - _GRACE_S))
    with suppress(OSError):
        os.nice(_NICE)
    # Nothing reads what it says, and a reading it could not make is made by whoever needs it.
    from stack_intel import reading_turns  # noqa: PLC0415 -- the hooks import this module to start a reader

    with suppress(Exception, _Expired), reading_turns.nobody_asked():
        _read(Path(root), backend=sides == "both")
        return
    # It gave way to another reader of the state or did not finish: the Stop that started it tells by this.
    sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
