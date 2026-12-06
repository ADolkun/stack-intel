"""Command definition files (``package.json``, ``.npmrc``, makefile or mise
file): which paths define the commands docs run, and ``Unreadable``, one the
docs check could not read, decode or parse.

``Unreadable`` is not a run-level diagnostic: only the command mentions that
depend on the file become ``not_checked``, with ``Unreadable.reason`` as the reason.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    """One command a definition file defines. The ordered readers (``ordered_targets``,
    ``ordered_tasks``, ``ordered_scripts``) list them in the order the file defines them.
    ``description`` is the definition's own text, None when it has none; ``private`` says
    the definition keeps it out of listings."""

    name: str
    description: str | None = None
    private: bool = False


@dataclass(frozen=True)
class Unreadable:
    file: str
    error: str

    @property
    def reason(self) -> str:
        return f"{self.file} could not be read: {self.error}"


def unreadable(rel: str, exc: BaseException) -> Unreadable:
    if isinstance(exc, RecursionError):
        return Unreadable(rel, "nested too deeply to parse")
    if isinstance(exc, UnicodeDecodeError):
        return Unreadable(rel, f"not UTF-8 (byte {exc.object[exc.start]:#04x} at offset {exc.start})")
    if isinstance(exc, OSError):
        return Unreadable(rel, exc.strerror or type(exc).__name__)
    return Unreadable(rel, str(exc) or type(exc).__name__)


def is_definition_file(path: str) -> bool:
    """A file that defines commands docs run: a package.json, a makefile or a mise config."""
    from stack_intel.make_targets import MAKEFILE_NAMES

    if posixpath.basename(path) in ("package.json", *MAKEFILE_NAMES):
        return True
    if "mise" not in path:
        return False
    from stack_intel.mise_tasks import config_file

    return config_file(path) is not None
