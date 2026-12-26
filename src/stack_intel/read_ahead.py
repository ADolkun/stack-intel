"""Reads the frontend into the fact store, and the backend where asked, in a process of its own, in a session
of its own, which a hook's time limit does not end (``hooks``). It ends after ``LIMIT_S`` at the latest, with
what it started, and runs at a lower priority than the hooks. A work tree has one reader at a time: whoever
asks while it reads leaves a mark, and it reads once more for the newest state, so a burst of edits costs one
reading beyond the one under way. Where nothing it reads could be kept, it ends at once.
"""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
import time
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


def _lock(store: Path, root: Path) -> Path:
    return store.parent / f"reader-{hashlib.sha256(os.fsencode(root)).hexdigest()[:16]}.lock"


def _ask(mark: Path, *, backend: bool) -> None:
    # Replaced whole, so that the reader never takes a half-written mark for another one.
    written = mark.with_name(f"{mark.name}.{os.getpid()}")
    written.write_text(f"{'both' if backend else 'frontend'} {time.time_ns()} {os.getpid()}", encoding="ascii")
    written.replace(mark)


def _read(root: Path, *, backend: bool) -> None:
    # The hooks import this module to start a reader, and load none of this.
    from stack_intel import fact_store, setup  # noqa: PLC0415 -- as above

    store = fact_store.shared(root)
    if store.state == "off":
        return
    lock = _lock(cast("Path", store.path), root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    mark, served = lock.with_suffix(".wanted"), None
    _ask(mark, backend=backend)
    # Looked at again after the lock is let go, for what was asked in between.
    while mark.read_text(encoding="ascii") != served:
        try:
            with setup.exclusive(lock, wait=False):
                served = _serve(root, mark, backend=backend)
        except BlockingIOError:
            return


def _serve(root: Path, mark: Path, *, backend: bool) -> str:
    """Read until nothing was asked during the last reading, and return what that one was asked."""
    while True:
        asked = mark.read_text(encoding="ascii")
        # A state that cannot be read, such as a half-edited config, must not lose a newer one.
        with suppress(Exception):
            _read_once(root, mark, asked, backend=backend or asked.startswith("both"))
        if mark.read_text(encoding="ascii") == asked:
            return asked


def _read_once(root: Path, mark: Path, asked: str, *, backend: bool) -> None:
    from stack_intel import fact_store, route_map  # noqa: PLC0415 -- as above
    from stack_intel.analysis_runtime import AnalysisRuntime  # noqa: PLC0415 -- as above
    from stack_intel.config import ConfigFile  # noqa: PLC0415 -- as above

    runtime = AnalysisRuntime(root, ConfigFile.locate(root, None), [])
    frontend = runtime.config("route_map").require_frontend()
    toolchain = runtime.toolchain()
    # What cannot be kept helps no hook, and reading it would only take the processor from one.
    if not toolchain.pinned:
        return
    # On this thread, so that the limit ends the helper and its compiler with it.
    route_map.scan_frontend(root, frontend, toolchain, store=fact_store.shared(root))
    # Where more was asked meanwhile, the next reading builds the backend of what is there then.
    if backend and mark.read_text(encoding="ascii") == asked:
        runtime.route_matches()


def main(argv: Sequence[str]) -> None:
    root, sides, limit_s = argv
    signal.signal(signal.SIGALRM, _expire)
    # What the limit interrupts has its grace inside it.
    signal.alarm(max(1, int(limit_s) - _GRACE_S))
    with suppress(OSError):
        os.nice(_NICE)
    # Nothing reads what it says, and a reading it could not make is made by whoever needs it.
    with suppress(Exception, _Expired):
        _read(Path(root), backend=sides == "both")


if __name__ == "__main__":
    main(sys.argv[1:])
