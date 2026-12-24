"""Which bytes each module of this package was compiled from.

A running server keeps the code it imported, so after an edit (an editable
install, a ``git pull``) it serves the old code. ``analysis_runtime.CodeWatch``
compares the files on disk with ``IMPORTED``: for every package module the
SHA-256 of the exact bytes it was compiled from, by resolved path.

``install`` runs from the package's ``__init__``, before any other submodule
is imported. From then on every ``stack_intel.*`` module is compiled by
``_RecordingLoader`` from bytes it hashes itself. The default loader may run a
``.pyc`` validated only by the source's mtime and size, and reads the source
again to compile it, so neither says which bytes run. The recorder takes its
code from a checked hash-based ``.pyc`` (PEP 552) only when the hash in it is
that of the bytes it just read, and otherwise compiles those bytes and writes
that ``.pyc``. The two modules that run before the recorder exists (``__init__``
and this one) are recorded by comparing their running code with the code
compiled from the file on disk.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import marshal
import os
import sys
import time
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import CodeType, ModuleType
from typing import override

PACKAGE = __name__.rpartition(".")[0]
PACKAGE_DIR = Path(__file__).resolve().parent

# Taken before any module this package watches is compiled through the
# recorder, so the code watch can tell which files may have changed between
# their load and its digest.
LOADED_AT_NS = time.time_ns()
_OWN_CODE = sys._getframe(0).f_code  # noqa: SLF001 -- the stdlib's only way to the running code

IMPORTED: dict[Path, str] = {}
# Recorded for a module whose running code differs from its file on disk.
CHANGED_BEFORE_THE_WATCH = "changed between its load and the code watch"
# Recorded for a module whose reload raised while running.
PARTIALLY_RELOADED = "partially reloaded"
# Reading a file again (OSError) or compiling it (SyntaxError, or ValueError
# for a NUL byte).
_OWN_SOURCE_ERRORS: tuple[type[Exception], ...] = (OSError, SyntaxError, ValueError)
# PEP 552 flags: hash-based, and the source's hash is checked at import.
_HASH_CHECKED_FLAGS = (0b11).to_bytes(4, "little")
_PYC_HEADER_SIZE = 16
# A truncated or corrupt body.
_PYC_BODY_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError, EOFError, TypeError)


def digest(data: bytes) -> str:
    return hashlib.sha256(data, usedforsecurity=False).hexdigest()


def _pyc_header(source: bytes) -> bytes:
    return importlib.util.MAGIC_NUMBER + _HASH_CHECKED_FLAGS + importlib.util.source_hash(source)


def _with_filename(code: CodeType, filename: str) -> CodeType:
    """A pyc keeps the path it was compiled from, which is stale once the
    package moved; the code of a nested function or class has its own.
    """
    if code.co_filename == filename:
        return code
    consts = tuple(_with_filename(c, filename) if isinstance(c, CodeType) else c for c in code.co_consts)
    return code.replace(co_filename=filename, co_consts=consts)


def load_cached_code(pyc: str, source: bytes, filename: str) -> CodeType | None:
    """The code in the checked hash-based ``pyc`` when its header says it was
    compiled from exactly ``source`` by this interpreter, else None.
    """
    try:
        with open(pyc, "rb") as f:
            raw = f.read()
        if raw[:_PYC_HEADER_SIZE] != _pyc_header(source):
            return None
        code = marshal.loads(memoryview(raw)[_PYC_HEADER_SIZE:])  # noqa: S302 -- this package's own pyc, read as Python's loader reads it
    except _PYC_BODY_ERRORS:
        return None
    return _with_filename(code, filename) if isinstance(code, CodeType) else None


def store_cached_code(pyc: str, source_path: str, source: bytes, code: CodeType) -> None:
    """Writes ``pyc`` atomically, so a process importing at the same time reads
    the old file or the whole new one, with the source's permissions as the
    default loader gives them. Failing to write only costs the next import a
    compile.
    """
    if sys.dont_write_bytecode:
        return
    temp = f"{pyc}.{os.getpid()}.{time.time_ns()}"
    try:
        os.makedirs(os.path.dirname(pyc), exist_ok=True)
        mode = (os.stat(source_path).st_mode | 0o200) & 0o666
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode)
        with os.fdopen(fd, "wb") as f:
            f.write(_pyc_header(source))
            f.write(marshal.dumps(code))
        os.replace(temp, pyc)
    except BaseException as error:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        if not isinstance(error, OSError):
            raise


class _RecordingLoader(importlib.machinery.SourceFileLoader):
    """Compiles a package module from the bytes whose digest it records."""

    _compiled_digest: str | None = None

    @override
    def get_code(self, fullname: str) -> CodeType:
        path = self.get_filename(fullname)
        data = self.get_data(path)
        try:
            pyc = importlib.util.cache_from_source(path)
        except NotImplementedError:  # an interpreter without a cache tag
            pyc = None
        code = None if pyc is None else load_cached_code(pyc, data, path)
        if code is None:
            code = self.source_to_code(data, path)
            if pyc is not None:
                store_cached_code(pyc, path, data, code)
        self._compiled_digest = digest(data)
        return code

    @override
    def exec_module(self, module: ModuleType) -> None:
        """Records the digest only once the module ran: a failed first import
        leaves nothing loaded (the import system drops the module), so it
        leaves no record. A reload that fails while running leaves the module
        half old, half new, which no digest describes, so it is recorded as
        changed; one that fails to compile leaves the old code and its record.
        """
        path = Path(self.get_filename(module.__name__)).resolve()
        reloading = path in IMPORTED
        self._compiled_digest = None
        try:
            super().exec_module(module)
        except BaseException:
            if not reloading:
                IMPORTED.pop(path, None)
            elif self._compiled_digest is not None:
                IMPORTED[path] = PARTIALLY_RELOADED
            raise
        if self._compiled_digest is not None:
            IMPORTED[path] = self._compiled_digest


class _RecordingFinder:
    """Gives this package's submodules the recording loader; every other
    import is left to the finders after it.
    """

    @classmethod
    def find_spec(
        cls, name: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if path is None or not name.startswith(PACKAGE + "."):
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if (
            spec is None
            or spec.origin is None
            or type(spec.loader) is not importlib.machinery.SourceFileLoader
            or not Path(spec.origin).resolve().is_relative_to(PACKAGE_DIR)
        ):
            return None
        spec.loader = _RecordingLoader(name, spec.origin)
        return spec


def record_running_source(file: str, code: CodeType) -> None:
    """Record ``file`` (a module that ran before the recorder existed) by its
    digest when ``code``, its running module code, equals the code compiled
    from the file on disk now: equal code objects run the same, so the disk
    bytes stand for the ones loaded. Unequal code, or a file that no longer
    reads or compiles, means it changed after it was read.
    """
    path = Path(file).resolve()
    try:
        data = path.read_bytes()
        same = compile(data, str(path), "exec", dont_inherit=True) == code
    except _OWN_SOURCE_ERRORS:
        same, data = False, b""
    IMPORTED[path] = digest(data) if same else CHANGED_BEFORE_THE_WATCH


def install(init_file: str, init_code: CodeType) -> None:
    """Placed just before the path finder, so earlier hooks (a test runner's
    import rewriting) keep their modules, and only once per process.
    """
    record_running_source(__file__, _OWN_CODE)
    record_running_source(init_file, init_code)
    if any(finder is _RecordingFinder for finder in sys.meta_path):
        return
    position = next(
        (i for i, finder in enumerate(sys.meta_path) if finder is importlib.machinery.PathFinder), len(sys.meta_path)
    )
    sys.meta_path.insert(position, _RecordingFinder)
