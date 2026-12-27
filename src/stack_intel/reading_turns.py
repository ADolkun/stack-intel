"""Who may read the frontend now. One reader of a state at a time, in this process or another, so that the others
take its scan. A reading nobody asked for, a hook's or its reader's, holds up to 2 GB and many sessions start them
at once, so ``AT_ONCE`` of them run at a time for one user, over every checkout. A command run by hand takes no
place and so never waits for one. A holder that dies frees what it held.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Generator
from pathlib import Path

AT_ONCE = 2
_POLL_S = 0.1
_unasked = False


@contextlib.contextmanager
def nobody_asked() -> Generator[None]:
    """The readings made inside were asked for by nobody, and wait for a place."""
    global _unasked  # noqa: PLW0603 -- one process is a hook, a reader or a command for its whole life
    before, _unasked = _unasked, True
    try:
        yield
    finally:
        _unasked = before


@contextlib.contextmanager
def turn[T](
    state: Path | None, places: Path | None, made: Callable[[], T | None], *, wait: bool = True
) -> Generator[T | None]:
    """Hold the lock at ``state``, and where nobody asked, one of the places in ``places``, and yield None: the
    caller reads. A reading nobody asked for that has to wait yields what ``made`` gives once another made it.
    Without ``wait``, ``BlockingIOError`` where another holds the state: a place is still waited for.
    """
    with contextlib.ExitStack() as held:
        if not _unasked:
            if not _take(held, state, wait=wait):
                raise BlockingIOError
            yield None
            return
        while True:
            # Both or neither, so that nothing is held while waiting.
            with contextlib.ExitStack() as taken:
                if _take_place(taken, places):
                    if _take(taken, state, wait=False):
                        held.push(taken.pop_all())
                        yield None
                        return
                    if not wait:
                        raise BlockingIOError
            if (found := made()) is not None:
                yield found
                return
            time.sleep(_POLL_S)


def _take_place(held: contextlib.ExitStack, places: Path | None) -> bool:
    return places is None or any(
        _take(held, places / f"reading-place-{number}.lock", wait=False) for number in range(AT_ONCE)
    )


def _take(held: contextlib.ExitStack, lock: Path | None, *, wait: bool) -> bool:
    """False where another holds ``lock`` and ``wait`` is off."""
    if lock is None:
        return True
    from stack_intel import setup  # noqa: PLC0415 -- the hooks import this module and load none of it

    try:
        held.enter_context(setup.exclusive(lock, wait=wait))
    except BlockingIOError:
        return False
    except OSError:
        # A sandbox may not write the cache another process writes: then it reads without the lock.
        return True
    return True
