"""Command definition files (``package.json``, ``.npmrc``, makefile, mise
file, Cargo or Go module file): which paths define the commands docs run, and
``Unreadable``, one the docs check could not read, decode or parse; and the TOML
reading they share.

``Unreadable`` is not a run-level diagnostic: only the command mentions that
depend on the file become ``not_checked``, with ``Unreadable.reason`` as the reason.
"""

from __future__ import annotations

import posixpath
import sys
import tomllib
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Target:
    """One command a definition file defines. The ordered readers (``ordered_targets``,
    ``ordered_tasks``, ``ordered_scripts``) list them in the order the file defines them.
    ``description`` is the definition's own text, None when it has none; ``private`` says
    the definition keeps it out of listings.
    """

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


# tomllib reads TOML 1.1 from Python 3.15; older versions reject it with an ordinary syntax error.
_TOML_1_1_HINT = "; if the file uses TOML 1.1 syntax, run stack-intel with Python 3.15"


def toml_from_bytes(rel: str, data: bytes) -> dict[str, Any] | Unreadable:
    try:
        return tomllib.loads(data.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        found = unreadable(rel, exc)
        return found if sys.version_info >= (3, 15) else Unreadable(rel, found.error + _TOML_1_1_HINT)
    except (UnicodeDecodeError, RecursionError) as exc:
        return unreadable(rel, exc)


def is_definition_file(path: str) -> bool:
    """A file that defines commands docs run: a package.json, a makefile, a mise config, a
    Cargo or Go module file, a justfile or a Taskfile.
    """
    from stack_intel.cargo_manifest import is_cargo_file
    from stack_intel.go_modules import is_go_file
    from stack_intel.just_recipes import is_just_file
    from stack_intel.make_targets import MAKEFILE_NAMES
    from stack_intel.task_tasks import is_task_file

    name = posixpath.basename(path)
    if name in ("package.json", *MAKEFILE_NAMES) or is_cargo_file(path) or is_go_file(path):
        return True
    if is_just_file(path) or is_task_file(path):
        return True
    if "mise" not in path:
        return False
    from stack_intel.mise_tasks import config_file

    return config_file(path) is not None
