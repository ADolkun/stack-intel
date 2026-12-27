"""Reads the frontend into the fact store, and the backend where asked, in a process of its own, in a session
of its own, which a hook's time limit does not end (``hooks``). It ends after ``LIMIT_S`` at the latest, with
what it started, runs at a lower priority than the hooks, and gives way to a reading of the same state that
already runs (``kept_scan``). A work tree has one reader reading at a time: whoever asks while it reads leaves
a mark, and it reads once more for the newest state, so a burst of edits costs one reading beyond the one under
way. A reader someone waits for also waits its turn, for what the other one did not read. It notes how long the
frontend took, which is what an edit starts one by (``took``). Where nothing it reads could be kept, it ends at
once.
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


def start(
    root: Path, *, backend: bool, awaited: bool = False, limit_s: int = LIMIT_S
) -> subprocess.Popen[bytes] | None:
    """A reader of the work tree at ``root``, or None where none can run. An ``awaited`` one does not give way
    to the work tree's reader: that one may be at an older state, and end without reading the newest.
    """
    # Without an alarm and a lock nothing would end it, or keep readers apart.
    if os.name == "nt":
        return None
    sides, turn = "both" if backend else "frontend", "wait" if awaited else "leave"
    argv = [sys.executable, "-P", "-m", __name__, str(root), sides, turn, str(limit_s)]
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


def _took_file(store: Path, root: Path) -> Path:
    return _lock(store, root).with_suffix(".took")


def took(root: Path) -> float:
    """How long the last reading of the work tree's frontend took a reader, in seconds; 0 where none is known."""
    # A hook asks this after an edit, and loads no more for it than the store's place.
    from stack_intel import fact_store  # noqa: PLC0415 -- as above

    store = fact_store.shared(root)
    if store.state != "off":
        with suppress(OSError, ValueError):
            return float(_took_file(cast("Path", store.path), root).read_text(encoding="ascii"))
    return 0.0


def _ask(mark: Path, *, backend: bool) -> None:
    # A file of its own: a later ask replaces the mark before anyone may have read it.
    if backend:
        mark.with_suffix(".backend").touch()
    # Replaced whole, so that the reader never takes a half-written mark for another one.
    written = mark.with_name(f"{mark.name}.{os.getpid()}")
    written.write_text(f"{time.time_ns()} {os.getpid()}", encoding="ascii")
    written.replace(mark)


def _read(root: Path, *, backend: bool, awaited: bool = False) -> bool:
    """False where the newest state asked for was not read here: another reader is at it, or the reading failed."""
    # The hooks import this module to start a reader, and load none of this.
    from stack_intel import fact_store, setup  # noqa: PLC0415 -- as above

    store = fact_store.shared(root)
    if store.state == "off":
        return True
    lock = _lock(cast("Path", store.path), root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    mark, served, read = lock.with_suffix(".wanted"), None, True
    _ask(mark, backend=backend)
    # Looked at again after the lock is let go, for what was asked in between.
    while mark.read_text(encoding="ascii") != served:
        try:
            with setup.exclusive(lock, wait=awaited):
                served, read = _serve(root, mark)
        except BlockingIOError:
            return False
    return read


def _serve(root: Path, mark: Path) -> tuple[str, bool]:
    """Read until nothing was asked during the last reading. What that one was asked, and whether it was read."""
    while True:
        asked = mark.read_text(encoding="ascii")
        # A state that cannot be read, such as a half-edited config, must not lose a newer one.
        read = False
        with suppress(Exception):
            read = _read_once(root, mark, asked, backend=mark.with_suffix(".backend").exists())
        if mark.read_text(encoding="ascii") == asked:
            return asked, read


def _read_once(root: Path, mark: Path, asked: str, *, backend: bool) -> bool:
    """False where the frontend could not be read."""
    from stack_intel import fact_store, route_map  # noqa: PLC0415 -- as above
    from stack_intel.analysis_runtime import AnalysisRuntime  # noqa: PLC0415 -- as above
    from stack_intel.config import ConfigFile  # noqa: PLC0415 -- as above

    runtime = AnalysisRuntime(root, ConfigFile.locate(root, None), [])
    frontend = runtime.config("route_map").require_frontend()
    toolchain = runtime.toolchain()
    # What cannot be kept helps no hook, and reading it would only take the processor from one.
    if not toolchain.pinned:
        return True
    # On this thread, so that the limit ends the helper and its compiler with it.
    store = fact_store.shared(root)
    scan = route_map.scan_frontend(root, frontend, toolchain, store=store, wait=False)
    if isinstance(scan, route_map.FrontendUnavailable):
        return False
    # A kept scan has no timings, only how long its reading took; both leave out what was waited for.
    ms = sum(scan.timings_ms.values()) or scan.read_ms
    if ms:
        with suppress(OSError):
            _took_file(cast("Path", store.path), root).write_text(str(ms / 1000), encoding="ascii")
    # Where more was asked meanwhile, the next reading builds the backend of what is there then.
    if backend and mark.read_text(encoding="ascii") == asked:
        mark.with_suffix(".backend").unlink(missing_ok=True)
        runtime.route_matches()
    return True


def main(argv: Sequence[str]) -> None:
    root, sides, turn, limit_s = argv
    signal.signal(signal.SIGALRM, _expire)
    # What the limit interrupts has its grace inside it.
    signal.alarm(max(1, int(limit_s) - _GRACE_S))
    with suppress(OSError):
        os.nice(_NICE)
    # Nothing reads what it says, and a reading it could not make is made by whoever needs it.
    from stack_intel import reading_turns  # noqa: PLC0415 -- the hooks import this module to start a reader

    with suppress(Exception, _Expired), reading_turns.nobody_asked():
        if _read(Path(root), backend=sides == "both", awaited=turn == "wait"):
            return
    # It gave way to another reader of the state or did not finish: the Stop that started it tells by this.
    sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
