"""Wall time per phase of one command, printed to standard error (``doc-check --timings``).

A command calls `enable` when its flag is given and `report` at its end; the code it runs
marks its phases with ``with span(name):`` and ``count(name, n)``. While recording is off a
span costs one attribute test, so the phases stay marked in every run.

A phase is one line however often it runs: a span entered again, per doc or in a worker
thread, adds its seconds and counts to the line its first entry made, and the lines keep
that first-entry order. A span inside another is listed on its own line, and its time is
also part of the outer one's; the total is the wall time from `enable` to `report`, not
the sum of the lines.
"""

from __future__ import annotations

import threading
import time
from types import TracebackType
from typing import TextIO


class _Phase:
    __slots__ = ("count", "counted", "seconds")

    def __init__(self) -> None:
        self.seconds = 0.0
        self.count = 0
        self.counted = False


class _Recorder:
    def __init__(self) -> None:
        self.on = False
        self.started = 0.0
        self.phases: dict[str, _Phase] = {}
        self.lock = threading.Lock()

    def phase(self, name: str) -> _Phase:
        with self.lock:
            return self.phases.setdefault(name, _Phase())


class _Span:
    __slots__ = ("_phase", "_started")

    def __init__(self, phase: _Phase) -> None:
        self._phase = phase
        self._started = 0.0

    def __enter__(self) -> None:
        self._started = time.perf_counter()

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        elapsed = time.perf_counter() - self._started
        with _RECORDER.lock:
            self._phase.seconds += elapsed


class _Off:
    def __enter__(self) -> None:
        return None

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        return None


_RECORDER = _Recorder()
_OFF = _Off()


def span(name: str) -> _Span | _Off:
    return _Span(_RECORDER.phase(name)) if _RECORDER.on else _OFF


def count(name: str, n: int) -> None:
    if _RECORDER.on:
        phase = _RECORDER.phase(name)
        with _RECORDER.lock:
            phase.count += n
            phase.counted = True


def enable() -> None:
    """Start recording, from no phases."""
    with _RECORDER.lock:
        _RECORDER.phases = {}
        _RECORDER.started = time.perf_counter()
        _RECORDER.on = True


def report(err: TextIO) -> None:
    """Print one line per phase and the total to ``err``, and stop recording."""
    total = time.perf_counter() - _RECORDER.started
    with _RECORDER.lock:
        _RECORDER.on = False
        phases = list(_RECORDER.phases.items())
    width = max((len(name) for name, _ in phases), default=0)
    width = max(width, len("total"))
    print("timings:", file=err)
    for name, phase in phases:
        counted = f"  {phase.count}" if phase.counted else ""
        print(f"  {name:<{width}}  {phase.seconds:8.3f} s{counted}", file=err)
    print(f"  {'total':<{width}}  {total:8.3f} s", file=err)
