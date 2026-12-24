"""Reading a file of the analyzed repository, which stack-intel does not control.

A committed symlink can name a FIFO (the read blocks forever), a device
(``/dev/zero`` never ends, ``/dev/stdin`` is the MCP protocol stream) or a
file outside the checkout. Every read of a repository file in this process
goes through ``read_regular_file``: it reads only a regular file, follows a
symlink only to a regular file (inside ``root`` when one is given, through a
symlinked directory too), opens without blocking and reads at most
``MAX_FILE_BYTES``. A refusal is an ``OSError``, so callers keep their existing
"cannot read it" outcome.

The TypeScript helper (``ts/*.cjs``) reads frontend sources and tsconfig files
itself, with Node's ``fs.readFileSync``; those reads are bounded only by the
helper's timeout.
"""

from __future__ import annotations

import contextvars
import errno
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import override

# Far above any source, doc, lock or capture file stack-intel reads; a file
# past it is generated data, not something to analyze.
MAX_FILE_BYTES = 64 * 1024 * 1024

_OPEN_FLAGS = os.O_RDONLY
for _flag in ("O_NONBLOCK", "O_NOFOLLOW", "O_NOCTTY", "O_BINARY"):
    _OPEN_FLAGS |= getattr(os, _flag, 0)
_DANGLING = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
_CHUNK = 64 * 1024
_real_roots: contextvars.ContextVar[dict[Path, str] | None] = contextvars.ContextVar("real_roots", default=None)


@contextmanager
def one_root_resolution() -> Generator[None]:
    """Inside the block, a ``root`` is resolved to its real path on its first read and that path is
    used for every later read under it, instead of resolving it on each read. It holds for the
    block's own call chain only (a context variable), like ``repo_files.one_listing``, which enters
    it: one check reads the checkout through one resolution of its root, and the next check, in
    the same server process, resolves it again. Blocks nest; the resolutions end with the outermost
    one.
    """
    if _real_roots.get() is not None:
        yield
        return
    token = _real_roots.set({})
    try:
        yield
    finally:
        _real_roots.reset(token)


def _real_root(root: Path) -> str:
    resolved = _real_roots.get()
    if resolved is None:
        return os.path.realpath(root)
    real = resolved.get(root)
    if real is None:
        real = resolved[root] = os.path.realpath(root)
    return real


class RefusedFile(OSError):
    """The file was not read; ``str()`` is the reason alone."""

    @override
    def __str__(self) -> str:
        return self.strerror or ""


class NotRegularFile(RefusedFile):
    """The path is a FIFO, device, socket or directory, or a symlink that is
    dangling, points outside ``root`` or ends at one of those. A git-visible
    path like this holds no file content in this checkout.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(errno.EINVAL, reason)


class FileTooLarge(RefusedFile):
    def __init__(self, size: int) -> None:
        limit = MAX_FILE_BYTES // (1024 * 1024)
        super().__init__(errno.EFBIG, f"{size} bytes is over the {limit} MiB read limit")


def _kind(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "a directory"
    if stat.S_ISFIFO(mode):
        return "a FIFO"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "a device"
    if stat.S_ISSOCK(mode):
        return "a socket"
    return "not a regular file"


def _regular(path: Path, root: Path | None) -> tuple[str, os.stat_result]:
    """The path to open (resolved, with ``root`` or for a symlink) and its stat."""
    st = os.lstat(path)
    link = stat.S_ISLNK(st.st_mode)
    target = os.path.realpath(path) if link or root is not None else os.fspath(path)
    if root is not None and not Path(target).is_relative_to(_real_root(root)):
        raise NotRegularFile(
            "symlink points outside the repository" if link else "a symlinked directory leads outside the repository"
        )
    if link:
        try:
            st = os.stat(target)
        except OSError as exc:
            if exc.errno in _DANGLING:
                raise NotRegularFile("symlink target does not exist") from exc
            raise
        if not stat.S_ISREG(st.st_mode):
            raise NotRegularFile(f"symlink target is {_kind(st.st_mode)}")
    elif not stat.S_ISREG(st.st_mode):
        raise NotRegularFile(f"is {_kind(st.st_mode)}")
    return target, st


def regular_file_stat(path: Path, root: Path | None = None) -> os.stat_result:
    """The stat of the regular file at ``path`` (of its target, for a symlink),
    without opening it. Raises ``NotRegularFile``, or ``OSError`` as ``os.lstat``
    does (a missing path is ``FileNotFoundError``).

    With ``root``, the resolved path must lie inside it, whichever component
    is the symlink: config paths and directories named in docs are joined to
    the root, so a symlinked parent could otherwise lead out of it.
    """
    return _regular(path, root)[1]


def read_regular_file(path: Path, root: Path | None = None) -> bytes:
    """The bytes of the regular file at ``path``, under the rules of
    ``regular_file_stat``. Raises ``NotRegularFile``, ``FileTooLarge`` or ``OSError``.
    """
    target, st = _regular(path, root)
    if st.st_size > MAX_FILE_BYTES:
        raise FileTooLarge(st.st_size)
    # O_NONBLOCK and the fstat close the gap between the stat above and the
    # open: a path swapped for a FIFO or another file in between neither
    # blocks nor is read.
    fd = os.open(target, _OPEN_FLAGS)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise NotRegularFile(f"is {_kind(opened.st_mode)}")
        if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
            raise RefusedFile(errno.EAGAIN, "the file was replaced while it was opened")
        st = opened
        chunks: list[bytes] = []
        total = 0
        # The first read asks for one byte more than the stat's size, so a file
        # that did not grow is read whole and hits EOF next; one that grows past
        # the limit while being read is still refused.
        while chunk := os.read(fd, st.st_size + 1 - total if total <= st.st_size else _CHUNK):
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise FileTooLarge(total)
    finally:
        os.close(fd)
    return b"".join(chunks)


def read_regular_text(path: Path, root: Path | None = None, *, encoding: str = "utf-8", errors: str = "strict") -> str:
    """``read_regular_file`` decoded, with newlines translated as ``Path.read_text`` does."""
    text = read_regular_file(path, root).decode(encoding, errors)
    return text.replace("\r\n", "\n").replace("\r", "\n")
