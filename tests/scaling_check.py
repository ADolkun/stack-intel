"""Timing assertions for the analyzers' complexity tests.

Absolute time limits flake on slow or busy CI runners. These assertions
compare two timings taken in the same run on the same machine, so the
runner's speed cancels out: doubling linear work about doubles the time,
while doubling quadratic work quadruples it.

The two sides of a ratio are timed in alternation inside one collector-paused
block: a loop count is calibrated per side, then each round times the
numerator and the denominator back to back, and each side keeps its best
per-call time. Load that shifts over seconds, as when sibling test workers
start and stop, lands on both sides alike instead of on one whole block.

A ratio over the bound is measured once more, with three times the rounds,
before failing. On a shared machine the CPU time of the same work varies by up
to about twice with what else is using the caches and the memory, so the best
of a few samples can be a quiet one on one side only, while a real complexity
regression is over the bound every time.

Samples are timed in the calling thread's CPU time (`time.thread_time`), not
wall-clock time, so a sibling worker's burst of load, which stretches wall time
by whatever factor it likes, barely moves them. That is only valid when the
measured work runs single-threaded in this process: work done in another
thread or process, or time spent waiting, is not counted. The analyzers'
pure-Python passes over in-memory sources and files in a temporary directory
qualify, and a side whose samples used almost no CPU time while the wall clock
ran fails loudly instead of passing on a ratio of near zeros.

Work done in child processes, such as the Node helper's, goes through
`assert_child_costs_like`, which compares the CPU time those processes used.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TypeVar

T = TypeVar("T")

# Whether the running test carries the `scaling` marker; `tests/conftest.py` sets it before each test.
running_a_scaling_test = False

# Calls shorter than this in CPU time are repeated until one measurement
# reaches it, so timer resolution and scheduler jitter don't decide the ratio.
_MIN_MEASUREMENT_SECONDS = 0.02
# Hang guard only; the ratio carries the actual check.
HANG_GUARD_SECONDS = 60.0
# Rounds of each measurement of one ratio, made until one is under the bound.
ROUNDS = (3, 9)
# Least share of a side's wall-clock time its samples must spend on the calling
# thread's CPU. Single-threaded work that load only descheduled keeps most of
# it (a sample is at least `_MIN_MEASUREMENT_SECONDS` long, and a side takes
# several), while work in another thread or process, or sleeping or waiting,
# leaves a few percent at most. The bound sits between the two with a wide
# margin on both sides.
_MIN_CPU_SHARE = 0.05
# The first call is the coldest (imports, caches), so it replaces a sample only
# when at least this many others stay warm.
_REPEATS_TO_COUNT_CALIBRATION = 3


@contextmanager
def gc_paused() -> Generator[None]:
    """Collect, then keep the cyclic collector off while timing.

    A collection triggered inside one measurement but not the other adds its
    whole cost to one side of the ratio. The previous state is restored, so a
    caller that had the collector off keeps it off.
    """
    was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


class _Side[T]:
    """One side of a measurement: its calibrated loop count and best per-call CPU time."""

    def __init__(self, run: Callable[[T], object], arg: T) -> None:
        self._run = run
        self._arg = arg
        self.best = float("inf")
        self._wall = 0.0
        self._cpu = 0.0
        # The calibration call also warms caches. It is a sample only if `keep_calibration` says so.
        self._first = self._time(1)
        self.loops = self._calibrate()

    def _calibrate(self) -> int:
        """Loops per sample, grown from the first call until a timed batch spends `_MIN_MEASUREMENT_SECONDS`
        of CPU time. CPU time, not wall time: a call descheduled for longer than that would otherwise leave
        every sample one call long, too short for either clock to measure. A batch that took that long on the
        wall clock but not on the CPU is timed once more at the same count; if it is short on the CPU again,
        the work waits or leaves the thread, growing it would only stretch the run, and the CPU-share check
        reports it.
        """
        loops, (wall, cpu) = 1, self._first
        retried = False
        while cpu < _MIN_MEASUREMENT_SECONDS:
            if wall >= _MIN_MEASUREMENT_SECONDS:
                if retried:
                    break
                retried = True
            else:
                # At most tenfold per batch, so work that waits between short calls cannot grow into a hang.
                loops = int(loops * min(10.0, max(2.0, _MIN_MEASUREMENT_SECONDS / max(cpu, 1e-9))))
            wall, cpu = self._time(loops)
        return loops

    @property
    def calibration_is_a_sample(self) -> bool:
        """A first call already as long as a sample measures what a sample would."""
        return self.loops == 1 and self._first[1] >= _MIN_MEASUREMENT_SECONDS

    def keep_calibration(self) -> None:
        self._record(*self._first, 1)

    def sample(self) -> None:
        self._record(*self._time(self.loops), self.loops)

    def check_ran_on_this_thread(self) -> None:
        """Judged on the samples that lasted `_MIN_MEASUREMENT_SECONDS` of wall time: at microseconds,
        timer resolution and one context switch decide the share.
        """
        assert self._cpu >= _MIN_CPU_SHARE * self._wall, (
            f"the samples took {self._wall:.3f} s but only {self._cpu:.3f} s of this thread's CPU time: "
            "the work ran in another thread or process, or waited, so thread time cannot measure it"
        )

    def _time(self, loops: int) -> tuple[float, float]:
        wall_started, cpu_started = time.perf_counter(), time.thread_time()
        for _ in range(loops):
            self._run(self._arg)
        cpu, wall = time.thread_time() - cpu_started, time.perf_counter() - wall_started
        assert wall < HANG_GUARD_SECONDS
        return wall, cpu

    def _record(self, wall: float, cpu: float, loops: int) -> None:
        if wall >= _MIN_MEASUREMENT_SECONDS:
            self._wall += wall
            self._cpu += cpu
        self.best = min(self.best, cpu / loops)


def best_time[T](run: Callable[[T], object], arg: T, repeats: int = 3) -> float:
    """Best per-call CPU time over `repeats` measurements, with the collector paused."""
    with gc_paused():
        side = _Side(run, arg)
        if repeats >= _REPEATS_TO_COUNT_CALIBRATION and side.calibration_is_a_sample:
            side.keep_calibration()
            repeats -= 1
        for _ in range(repeats):
            side.sample()
        side.check_ran_on_this_thread()
        return side.best


def best_ratio[T](run: Callable[[T], object], numerator: T, denominator: T, repeats: int = 3) -> float:
    """Best per-call CPU time of `run(numerator)` over that of `run(denominator)`.

    The sides are timed alternately for `repeats` rounds, so a change in
    machine load between rounds affects both. When both calibration calls are
    already as long as a sample and `repeats` is at least 3, they are the first
    round (they ran back to back), and one fewer round follows.
    """
    with gc_paused():
        num, den = _Side(run, numerator), _Side(run, denominator)
        if repeats >= _REPEATS_TO_COUNT_CALIBRATION and num.calibration_is_a_sample and den.calibration_is_a_sample:
            num.keep_calibration()
            den.keep_calibration()
            repeats -= 1
        for _ in range(repeats):
            num.sample()
            den.sample()
        num.check_ran_on_this_thread()
        den.check_ran_on_this_thread()
        return num.best / den.best


def assert_scales_linearly[T](
    make: Callable[[int], T],
    run: Callable[[T], object],
    n: int,
    max_ratio: float = 3.0,
) -> None:
    """Time at size 2n over time at size n stays near 2, well below the 4 of
    quadratic work. Inputs are built outside the timed part.
    """
    _require_scaling_marker()
    small, large = make(n), make(2 * n)
    ratios = _ratios(lambda rounds: best_ratio(run, large, small, rounds), max_ratio)
    assert ratios[-1] < max_ratio, f"doubling the input took {', then '.join(f'{r:.2f}x' for r in ratios)} as long"


def assert_costs_like[T](hard: T, easy: T, run: Callable[[T], object], max_ratio: float) -> None:
    """Adversarial input costs at most `max_ratio` times a benign input of the
    same size. For regressions where a capped rescan made the work linear but
    with a large constant.
    """
    _require_scaling_marker()
    ratios = _ratios(lambda rounds: best_ratio(run, hard, easy, rounds), max_ratio)
    assert ratios[-1] < max_ratio, f"the adversarial input took {', then '.join(f'{r:.2f}x' for r in ratios)} as long"


def assert_child_costs_like[T](hard: T, easy: T, run: Callable[[T], object], max_ratio: float) -> None:
    """`assert_costs_like` for work done in child processes, such as the Node helper: timed in the CPU time the
    ones that ran and were waited for used, which includes their startup.
    """
    _require_scaling_marker()

    def ratio(rounds: int) -> float:
        pairs = [(_child_time(run, hard), _child_time(run, easy)) for _ in range(rounds)]
        return min(h for h, _ in pairs) / min(e for _, e in pairs)

    ratios = _ratios(ratio, max_ratio)
    assert ratios[-1] < max_ratio, f"the adversarial input took {', then '.join(f'{r:.2f}x' for r in ratios)} as long"


def _child_time[T](run: Callable[[T], object], arg: T) -> float:
    # Unix only, so not imported where the module loads.
    import resource

    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    run(arg)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    return after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime


def _require_scaling_marker() -> None:
    assert running_a_scaling_test, (
        "mark the test `@pytest.mark.scaling`, so CI runs it alone: next to parallel workers its timings flake"
    )


def _ratios(measure: Callable[[int], float], max_ratio: float) -> list[float]:
    """Each ratio measured with the next of `ROUNDS`, stopping at the first under ``max_ratio``."""
    ratios: list[float] = []
    for rounds in ROUNDS:
        ratios.append(measure(rounds))
        if ratios[-1] < max_ratio:
            break
    return ratios
