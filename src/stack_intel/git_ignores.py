"""What git calls ignored: what the repository's own ``.gitignore`` files say, as in a clone elsewhere.
The user's ``core.excludesFile`` (by default ``~/.config/git/ignore``) and ``.git/info/exclude`` differ
between machines, so nothing here reads them. Every git command that asks about ignored or untracked
files asks through this module, and ``--exclude-standard`` is never used.

The one other file read is the one stack-intel writes in a copy it makes (``copy_excludes``): the links
it puts there are in no ``.gitignore``.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from stack_intel.code_paths import GIT_TIMEOUT_S, spawn_git

# In place of ``--exclude-standard``, for ``git ls-files``.
REPOSITORY_RULES = "--exclude-per-directory=.gitignore"


def copy_excludes(top: Path) -> Path:
    """The ignore file of the copy at ``top`` that stack-intel made."""
    return top / ".git" / "info" / "stack-intel-exclude"


def _own_excludes(directory: Path) -> Path | None:
    top = next((folder for folder in (directory, *directory.parents) if (folder / ".git").exists()), None)
    if top is None or not (own := copy_excludes(top)).is_file():
        return None
    return own


def copy_rules(directory: Path) -> tuple[str, ...]:
    """What ``ls-files`` run in ``directory`` takes besides ``REPOSITORY_RULES``."""
    own = _own_excludes(directory)
    return () if own is None else (f"--exclude-from={own}",)


def listing_rules(directory: Path) -> tuple[str, ...]:
    """What ``ls-files`` run in ``directory`` takes to leave the ignored files out, or to list them."""
    return (REPOSITORY_RULES, *copy_rules(directory))


def check_settings(directory: Path) -> tuple[str, ...]:
    """The settings of a ``git check-ignore`` run from ``directory``: the user's excludes file off, its XDG
    default with it, and rules that match case-sensitively, as on a Linux checkout.
    """
    excludes = _own_excludes(directory) or os.devnull
    return ("-c", "core.ignorecase=false", "-c", f"core.excludesFile={excludes}")


def _matches(answer: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """``(source, pattern, path)`` of each path a rule matched, a negated one included."""
    fields = answer.split(b"\0")[:-1]
    return list(zip(fields[0::4], fields[2::4], fields[3::4], strict=True))


def ignored(directory: Path, answer: bytes) -> list[bytes]:
    """The paths the repository ignores, out of ``answer``, what ``git check-ignore -z -v`` printed with
    ``check_settings``. Raises ``GIT_ERRORS``.

    git cannot be told to leave ``.git/info/exclude`` out, and under a folder it excludes no ``.gitignore`` is
    read: the paths it matched are asked again of a git directory that holds none.
    """
    found = _matches(answer)
    if again := {path for source, _, path in found if source.endswith(b"info/exclude")}:
        found = [match for match in found if match[2] not in again]
        found += _without_info_exclude(directory, sorted(again))
    return [path for _, pattern, path in found if not pattern.startswith(b"!")]


def _without_info_exclude(directory: Path, paths: list[bytes]) -> list[tuple[bytes, bytes, bytes]]:
    top = spawn_git(directory, "rev-parse", "--show-toplevel", timeout=GIT_TIMEOUT_S)
    top.check_returncode()
    with tempfile.TemporaryDirectory(prefix="stack-intel-ignores-") as scratch:
        bare = Path(scratch)
        (bare / "objects").mkdir()
        (bare / "refs").mkdir()
        (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        work_tree = os.fsdecode(top.stdout.removesuffix(b"\n"))
        # `--no-index`: none of these is tracked, or the first answer would not have matched it.
        asked = spawn_git(
            directory,
            f"--git-dir={bare}",
            f"--work-tree={work_tree}",
            *check_settings(directory),
            *("check-ignore", "-z", "-v", "--stdin", "--no-index"),
            stdin=b"".join(path + b"\0" for path in paths),
            timeout=GIT_TIMEOUT_S,
            without=("GIT_COMMON_DIR",),
        )
    # Exit 1 means "nothing is ignored".
    if asked.returncode != 1:
        asked.check_returncode()
    return _matches(asked.stdout)
