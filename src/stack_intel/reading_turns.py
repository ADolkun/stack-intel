"""Who may read the frontend now. One reader of a state at a time, in this process or another, so that the others
take its scan. A reading nobody asked for, a hook's or its reader's, holds gigabytes and many sessions start them
at once, so one of them runs at a time over the work trees of a repository, and ``AT_ONCE`` for one user. A command
run by hand takes no place and so never waits for one. A holder that dies frees what it held.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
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
    state: Path | None, places: Path | None, checkout: Path, made: Callable[[], T | None], *, wait: bool = True
) -> Generator[T | None]:
    """Hold the lock at ``state``, and where nobody asked, one of the places in ``places`` and the turn of the
    repository ``checkout`` is in, and yield None: the caller reads. A reading nobody asked for that has to wait
    yields what ``made`` gives once another made it. Without ``wait``, ``BlockingIOError`` where another holds the
    state: the rest is still waited for.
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
                if _take_place(taken, places, checkout):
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


def _take_place(held: contextlib.ExitStack, places: Path | None, checkout: Path) -> bool:
    if places is None:
        return True
    return _take(held, places / f"reading-repository-{_repository(checkout)}.lock", wait=False) and any(
        _take(held, places / f"reading-place-{number}.lock", wait=False) for number in range(AT_ONCE)
    )


def _repository(checkout: Path) -> str:
    """One name for every work tree of the repository ``checkout`` is in, each of which may hold a state of its own."""
    top = next((folder for folder in (checkout, *checkout.parents) if (folder / ".git").exists()), checkout)
    git = top / ".git"
    with contextlib.suppress(OSError):
        if git.is_file():
            # A linked work tree names `<repository>/worktrees/<name>`, absolute or relative to itself.
            git = Path(os.path.realpath(top / os.fsdecode(git.read_bytes().removeprefix(b"gitdir:").strip())))
            if git.parent.name == "worktrees":
                git = git.parent.parent
    return hashlib.sha256(os.fsencode(os.path.realpath(git))).hexdigest()[:16]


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
