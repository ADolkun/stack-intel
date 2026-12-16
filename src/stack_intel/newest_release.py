"""The note a stack-intel command prints when a newer release is known than the one running.

The lines ``init`` writes record, per Python, the newest release a background fetch found and how it runs
(``latest-3.14`` in stack-intel's user cache, holding ``0.3.0 locked`` or ``0.3.0 unlocked``). A command run
another way (an agent's shell, a pinned launcher, an old ``uvx`` cache) reads that record when it starts, at the
cost of one small file read, and says when it is behind.
"""

from __future__ import annotations

import sys
from pathlib import Path

from packaging.version import Version

RECORD_PREFIX = "latest-"
PACKAGE = "stack-intel"


def running_python() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def note(running: str, python: str, cache: Path) -> str | None:
    """The line to print when the record for ``python`` names a release newer than ``running``; None when
    there is no such record, it cannot be read, it is not newer, or ``running`` is a local or dev build."""
    try:
        newest, how = (cache / f"{RECORD_PREFIX}{python}").read_text(encoding="utf-8").split()
        if Version(newest) <= (current := Version(running)):
            return None
    except OSError, UnicodeDecodeError, ValueError:
        return None
    if current.local is not None or current.is_devrelease or how not in ("locked", "unlocked"):
        return None
    spelled = f"'{PACKAGE}[locked]=={newest}'" if how == "locked" else f"{PACKAGE}=={newest}"
    return f"{PACKAGE} {running} is running, but {newest} is the newest; run: uvx -p {python} {spelled}"
