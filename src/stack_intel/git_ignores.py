"""Whether git ignores a path is judged by the repository's ``.gitignore`` files alone, as in a clone elsewhere:
the user's ``core.excludesFile`` (by default ``~/.config/git/ignore``) and ``.git/info/exclude`` differ
between machines.

Only that judgement. A listing of untracked files, and ``git status``, leave out what the user's rules hide
too, as a clone has none of those files (``--exclude-standard``; ``RepoFiles.hidden``).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from stack_intel.code_paths import GIT_TIMEOUT_S, spawn_git

# The user's excludes file off, its XDG default with it, and rules that match case-sensitively, as on a
# Linux checkout.
CHECK_SETTINGS = ("-c", "core.ignorecase=false", "-c", f"core.excludesFile={os.devnull}")
_COPY_MARK = "stack-intel-copy"


def mark_copy(top: Path) -> None:
    """Have the judgement read ``info/exclude`` in the copy at ``top``: stack-intel lists there the links it
    put in it, which no ``.gitignore`` of the repository matches as it matches what they stand for.
    """
    (top / ".git" / _COPY_MARK).touch()


def _is_copy(directory: Path) -> bool:
    return any((folder / ".git" / _COPY_MARK).is_file() for folder in (directory, *directory.parents))


def _matches(answer: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """``(source, pattern, path)`` of each path a rule matched, a negated one included."""
    fields = answer.split(b"\0")[:-1]
    return list(zip(fields[0::4], fields[2::4], fields[3::4], strict=True))


def ignored(directory: Path, answer: bytes) -> bytes:
    """The paths the repository ignores, NUL-ended as ``git check-ignore -z`` prints them, out of ``answer``,
    what ``git check-ignore -z -v`` printed with ``CHECK_SETTINGS``. Raises ``GIT_ERRORS``.

    git cannot be told to leave ``.git/info/exclude`` out, and under a folder it excludes no ``.gitignore`` is
    read: the paths it matched are asked again of a git directory that holds none.
    """
    found = _matches(answer)
    again = {path for source, _, path in found if source.endswith(b"info/exclude")}
    if again and not _is_copy(directory):
        found = [match for match in found if match[2] not in again]
        found += _without_info_exclude(directory, sorted(again))
    return b"".join(path + b"\0" for _, pattern, path in found if not pattern.startswith(b"!"))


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
            *CHECK_SETTINGS,
            *("check-ignore", "-z", "-v", "--stdin", "--no-index"),
            stdin=b"".join(path + b"\0" for path in paths),
            timeout=GIT_TIMEOUT_S,
            without=("GIT_COMMON_DIR",),
        )
    # Exit 1 means "nothing is ignored".
    if asked.returncode != 1:
        asked.check_returncode()
    return _matches(asked.stdout)
