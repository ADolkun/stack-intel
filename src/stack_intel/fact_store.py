"""A content-addressed store of per-file facts, shared by every process of one user.

Parsing is most of a cold run, and a file's facts depend only on its bytes and
on the code that reads them. So each fact is kept under

    (extractor, code, python, sha256 of the file's bytes)

in one SQLite file in the cache directory (``ts_bridge.cache_dir``,
``$STACK_INTEL_CACHE_DIR``), where the server, the hooks and the command line
all find it.

- **extractor** names the function that ran and everything else its answer
  depends on (its options, a dependency's version), not the dispatcher above
  it: the same bytes read as Python and as TypeScript are two rows.
- **code** is the digest of every module of this package and of its
  installed version (``CodeIdentity``), because extractors call helpers. The store is used only while the modules
  this process loaded are the ones that digest was taken from.
- **python** is the interpreter's full version: ``ast`` differs between
  versions and the cache directory outlives an upgrade.

A value is JSON, kept deflated: a run reads hundreds of rows scattered over
the file, and reading them from disk costs more than parsing the JSON, so the
fewer pages they fill the better. It never holds an absolute path: the same bytes at two paths
share a row, and the reader attaches its own path. Results that carry a problem are
not stored, since a problem names its file. One kind of row is not content-addressed: the words
of a group of files (``doc_refs.WordGroups``) are kept by checkout and group, and their reader
takes them only while the stamps in the row are those of the files.

Nothing here can make an analysis fail or answer wrongly:

- a row is written in one transaction and carries a checksum over its key and
  value, so a reader gets a whole row that belongs to its key or nothing;
- a busy or locked database is a miss (reads) or a write tried again later,
  and never a reset: one try waits at most ``BUSY_TIMEOUT_S``, and the next
  comes no sooner than ``BATCH_SECONDS`` later, twice as long each time;
- a file SQLite calls corrupt is moved aside and started again;
- any other error turns the store off for the process.

Rows not read for ``UNUSED_DAYS`` are deleted at most once a day. When the
file grows a tenth beyond ``MAX_BYTES``, whatever the day, the least recently
read rows go until what they fill is back under it, and the freed pages are
returned to the disk. The size is the file's page count, read from its header,
so no flush scans the rows.
"""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import functools
import hashlib
import importlib.metadata
import json
import math
import os
import sqlite3
import sys
import threading
import time
import types
import typing
import zlib
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from stack_intel import loaded_code, ts_bridge

if TYPE_CHECKING:
    from _typeshed import SupportsRichComparison

FILE_NAME = "facts-v3.sqlite"
# Store files of earlier versions, deleted once unused for ``OLD_FILE_DAYS``
# and no process has them open: an older install may still use one daily.
OLD_FILE_NAMES = ("facts-v1.sqlite", "facts-v2.sqlite")
OLD_FILE_DAYS = 7

BUSY_TIMEOUT_S = 0.05
# After a busy answer the database is left alone for ``BATCH_SECONDS``, twice
# as long each time it is busy again, up to this many doublings (8 s); a
# database busy on this many opens in a row is not used by the process.
MAX_BUSY_DOUBLINGS = 5
MAX_BUSY_OPENS = 5
COLLECT_ROWS = 500
BATCH_ROWS = 200
BATCH_SECONDS = 0.25
# A batch that could not be written (the database was busy) waits for the next
# one; past this many rows the oldest are dropped.
MAX_PENDING_ROWS = 5_000
UNUSED_DAYS = 30
MAX_BYTES = 200 * 1024 * 1024
# The fastest level has most of the gain, and a cold run writes thousands of rows.
COMPRESSION_LEVEL = 1
# The work of one trimming transaction, which holds the write lock: values
# deleted (beyond the last row's) and pages returned to the disk (1 MiB at
# 4 KiB pages). A few milliseconds of work each; a disk that stalls the commit
# can still hold the lock longer, and other processes then miss or wait.
# TRIM_BYTES counts values as stored, and facts deflate to about a quarter:
# this is the rows of 1 MiB of their JSON.
TRIM_BYTES = 256 * 1024
VACUUM_PAGES = 256
# Trimming transactions per flush, so that a large trim does not keep other
# writers out for long; the next flush goes on.
TRIM_STEPS = 8
# A log grown past this (by a long reader or a large trim) is cut back to it
# once it is reset.
JOURNAL_SIZE_LIMIT = 16 * 1024 * 1024
_DAY_S = 86_400

State = Literal["unopened", "ok", "off"]

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS facts (
        extractor TEXT NOT NULL,
        code TEXT NOT NULL,
        python TEXT NOT NULL,
        content TEXT NOT NULL,
        value BLOB NOT NULL,
        checksum BLOB NOT NULL,
        used INTEGER NOT NULL,
        PRIMARY KEY (extractor, code, python, content)
    )""",
    "CREATE INDEX IF NOT EXISTS facts_used ON facts (used)",
    "CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value INTEGER NOT NULL)",
)
_CORRUPT_CODES = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
# A value that is not JSON, or is JSON of another shape than its reader expects.
DECODE_ERRORS: tuple[type[Exception], ...] = (ValueError, TypeError, KeyError, IndexError, RecursionError)


def python_identity() -> str:
    version = sys.version_info
    number = f"{version.major}.{version.minor}.{version.micro}"
    return f"{sys.implementation.name}-{number}-{version.releaselevel}{version.serial}"


@dataclasses.dataclass(frozen=True)
class CodeIdentity:
    """Which code computed a fact: ``digest`` over every module file of the
    package as it is on disk, and each file's own digest (``files``).

    The digest describes the running process only while every module it
    loaded was compiled from those bytes (``describes``, against
    ``loaded_code.IMPORTED``). After an edit a long-lived server still runs
    what it loaded, and a module it imports later comes from the new bytes:
    that mix has no digest, so the store is not used.
    """

    digest: str
    files: Mapping[Path, str]

    @classmethod
    def of_package(cls, package_dir: Path = loaded_code.PACKAGE_DIR) -> CodeIdentity:
        files: dict[Path, str] = {}
        whole = hashlib.sha256(usedforsecurity=False)
        # Not in any module file, and messages quote it.
        whole.update(f"{_installed_version()}\n".encode())
        for path in sorted(package_dir.rglob("*.py")):
            try:
                file_digest = loaded_code.digest(path.read_bytes())
            except OSError:
                file_digest = "unreadable"
            files[path.resolve()] = file_digest
            whole.update(f"{path.relative_to(package_dir).as_posix()}\0{file_digest}\n".encode())
        return cls(whole.hexdigest(), files)

    def describes(self, imported: Mapping[Path, str]) -> bool:
        return all(self.files.get(path) == digest for path, digest in list(imported.items()))


def _installed_version() -> str:
    try:
        return importlib.metadata.version("stack-intel")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _checksum(extractor: str, code: str, python: str, content: str, value: bytes) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for data in (*(part.encode("utf-8") for part in (extractor, code, python, content)), value):
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.digest()


class FactStore:
    """One process's view of the store at ``path`` (``None``: no store, every
    read misses and every write is dropped).

    ``identity`` and ``imported`` say which code is running (``CodeIdentity``);
    ``python`` which interpreter. The database is opened on first use.
    Safe to share between threads.
    """

    def __init__(
        self,
        path: Path | None,
        *,
        identity: CodeIdentity | None = None,
        imported: Mapping[Path, str] | None = None,
        python: str | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self.path = path
        self._identity = identity
        self._imported = loaded_code.IMPORTED if imported is None else imported
        self.python = python if python is not None else python_identity()
        self._clock = clock
        self._monotonic = monotonic
        self._max_bytes = max_bytes
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self.state: State = "unopened" if path is not None else "off"
        # Why the store is off, when it is.
        self.reason: str | None = None if path is not None else "no store"
        self._imported_checked = -1
        self._pending: dict[tuple[str, str], bytes] = {}
        self._touched: set[tuple[str, str]] = set()
        self._pending_since: float | None = None
        self._busy_until = 0.0
        self._reads_busy_until = 0.0
        self._busy_run = 0
        self._busy_opens = 0
        self.hits = 0
        self.misses = 0
        self.written = 0
        self.resets = 0
        self.busy = 0

    @property
    def code(self) -> str:
        if self._identity is None:
            self._identity = CodeIdentity.of_package()
        return self._identity.digest

    def running_code(self) -> str | None:
        """``code`` while it describes every module this process loaded, else None."""
        with self._lock:
            if self._identity is None:
                self._identity = CodeIdentity.of_package()
            return self._identity.digest if self._identity.describes(self._imported) else None

    def _today(self) -> int:
        return int(self._clock() // _DAY_S)

    def _turn_off(self, reason: str) -> None:
        self.state, self.reason = "off", reason
        self._pending.clear()
        self._touched.clear()
        db, self._db = self._db, None
        if db is not None:
            with contextlib.suppress(sqlite3.Error):
                db.close()

    def _running_code_is_described(self) -> bool:
        """Checked again whenever a module was imported since the last check."""
        if len(self._imported) == self._imported_checked:
            return True
        if self._identity is None:
            self._identity = CodeIdentity.of_package()
        if not self._identity.describes(self._imported):
            self._turn_off("the package's files changed while this process was running")
            return False
        self._imported_checked = len(self._imported)
        return True

    def _ready(self, use: Literal["read", "queue", "flush"]) -> sqlite3.Connection | None:
        """The open database, or None while it may not be used: the store is
        off, or it was busy moments ago. A busy write leaves reads alone (in
        WAL mode a writer does not block them). A flush is only started when
        the wait is over or when it was asked for, so it opens the database
        whatever the wait; a read or a queued row does not, or a database busy
        on open would cost a wait per row.
        """
        if self.state == "off" or not self._running_code_is_described():
            return None
        now = self._monotonic()
        if self._db is None:
            if use != "flush" and now < self._busy_until:
                return None
            self._open()
        elif use == "read" and now < self._reads_busy_until:
            return None
        return self._db

    def _was_busy(self, *, read: bool = False) -> None:
        """Each busy answer costs up to ``BUSY_TIMEOUT_S``, so the next try waits:
        a lock held for a whole run costs a few such waits, not one per row.
        An open tried during the wait (only a flush that was asked for tries
        one) does not count toward ``MAX_BUSY_OPENS``: a process flushing in a
        loop would otherwise reach it within a fraction of a second.
        """
        self.busy += 1
        now = self._monotonic()
        waiting = now < self._busy_until
        self._busy_until = now + BATCH_SECONDS * 2 ** min(self._busy_run, MAX_BUSY_DOUBLINGS)
        self._busy_run += 1
        if read:
            self._reads_busy_until = self._busy_until
        if self._db is None and not waiting:
            self._busy_opens += 1
            if self._busy_opens >= MAX_BUSY_OPENS:
                self._turn_off("the fact store stayed locked by another process")

    def _connect(self) -> sqlite3.Connection:
        assert self.path is not None
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # SQLite would follow a link to whatever file it names and write there.
        for name in (self.path.name, self.path.name + "-wal", self.path.name + "-shm"):
            if self.path.with_name(name).is_symlink():
                raise _Refused(f"{self.path.with_name(name)} is a symlink")
        # Created here so that it is private from the start; SQLite gives its
        # -wal and -shm files the database's mode.
        with contextlib.suppress(FileExistsError):
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        db = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_S, isolation_level=None, check_same_thread=False)
        try:
            # Takes effect only before the first table is created, and setting
            # it on an existing file waits for the write lock.
            if _pragma(db, "page_count") == 0:
                db.execute("PRAGMA auto_vacuum = INCREMENTAL")
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
            db.execute(f"PRAGMA journal_size_limit = {JOURNAL_SIZE_LIMIT}")
            for statement in _SCHEMA:
                db.execute(statement)
        except BaseException:
            db.close()
            raise
        return db

    def _open(self) -> None:
        for attempt in (1, 2):
            try:
                db = self._connect()
                try:
                    self._daily_check(db)
                except BaseException:
                    db.close()
                    raise
            except sqlite3.Error as exc:
                if _is_corrupt(exc) and attempt == 1:
                    self._move_aside()
                    continue
                self._failed(exc)
                return
            except _Refused as exc:
                self._turn_off(str(exc))
                return
            except OSError as exc:
                self._turn_off(f"{type(exc).__name__}: {exc}")
                return
            self._db, self.state = db, "ok"
            self._busy_opens = 0
            return

    def _daily_check(self, db: sqlite3.Connection) -> None:
        """``PRAGMA quick_check`` at most once a day; a database that fails it is corrupt."""
        today = self._today()
        row = db.execute("SELECT value FROM meta WHERE name = 'checked'").fetchone()
        if row is not None and row[0] == today:
            return
        result = db.execute("PRAGMA quick_check").fetchone()
        if result is None or result[0] != "ok":
            raise _FailedCheck("PRAGMA quick_check did not answer ok")
        with contextlib.suppress(sqlite3.OperationalError):
            db.execute("INSERT OR REPLACE INTO meta (name, value) VALUES ('checked', ?)", (today,))

    def _move_aside(self) -> None:
        """Start again without the corrupt file. Another process may have done
        so already, so a file that is gone is not an error.
        """
        assert self.path is not None
        self.resets += 1
        aside = self.path.with_name(self.path.name + ".corrupt")
        with contextlib.suppress(OSError):
            self.path.replace(aside)
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                self.path.with_name(self.path.name + suffix).unlink()

    def _failed(self, exc: sqlite3.Error, *, read: bool = False) -> None:
        """Busy or locked is the caller's miss and nothing more; a corrupt file is
        moved aside for the next process; anything else ends the store's use here.
        """
        if _is_busy(exc):
            self._was_busy(read=read)
            return
        if _is_corrupt(exc):
            self._turn_off("the fact store was corrupt and has been reset")
            self._move_aside()
            return
        self._turn_off(f"{type(exc).__name__}: {exc}")

    def get(self, extractor: str, content: str) -> object:
        """The stored value for ``content`` (the SHA-256 hex digest of a file's
        bytes) under ``extractor``, or None. A value is never None.
        """
        with self._lock:
            pending = self._pending.get((extractor, content))
            if pending is not None:
                self.hits += 1
                return json.loads(zlib.decompress(pending))
            db = self._ready("read") if _is_text(extractor, content) else None
            if db is None:
                self.misses += 1
                return None
            code = self.code
            try:
                row = db.execute(
                    "SELECT value, checksum, used FROM facts"
                    " WHERE extractor = ? AND code = ? AND python = ? AND content = ?",
                    (extractor, code, self.python, content),
                ).fetchone()
            except sqlite3.Error as exc:
                self._failed(exc, read=True)
                row = None
            if row is None:
                self.misses += 1
                return None
            data, checksum, used = row
            try:
                if not isinstance(data, bytes) or checksum != _checksum(extractor, code, self.python, content, data):
                    raise ValueError("checksum mismatch")
                value = json.loads(zlib.decompress(data))
            except (*DECODE_ERRORS, zlib.error):
                self.misses += 1
                return None
            if value is None:
                self.misses += 1
                return None
            if used != self._today():
                self._touched.add((extractor, content))
                self._note_pending()
            self.hits += 1
            return value

    def put(self, extractor: str, content: str, value: object) -> None:
        """Queue ``value`` (JSON types, not None) for the next batch; a value
        JSON cannot hold is dropped.
        """
        try:
            text = json.dumps(value, separators=(",", ":"), allow_nan=False)
        except DECODE_ERRORS:
            return
        # Here and not in `flush`, which compresses the whole queue again after each busy answer.
        data = zlib.compress(text.encode("utf-8"), COMPRESSION_LEVEL)
        with self._lock:
            if not _is_text(extractor, content):
                return
            # Queued even while the database is busy (the batch is written when
            # it answers), but not for a store that cannot be opened at all.
            if self._ready("queue") is None and self.state == "off":
                return
            self._pending[(extractor, content)] = data
            while len(self._pending) > MAX_PENDING_ROWS:
                del self._pending[next(iter(self._pending))]
            self._note_pending()

    def _note_pending(self) -> None:
        now = self._monotonic()
        if self._pending_since is None:
            self._pending_since = now
        if now < self._busy_until:
            return
        if len(self._pending) >= BATCH_ROWS or now - self._pending_since >= BATCH_SECONDS:
            self.flush()

    def flush(self) -> None:
        """Write the queued rows in one transaction. A busy database keeps them queued."""
        with self._lock:
            self._pending_since = None
            if not self._pending and not self._touched:
                return
            # A flush that was asked for (at exit) tries once more whatever happened before.
            db = self._ready("flush")
            if db is None:
                return
            # A reload replaces a module without adding one, so the count
            # check alone would let its facts be written under the old digest.
            self._imported_checked = -1
            if not self._running_code_is_described():
                return
            code, today = self.code, self._today()
            rows = [
                (extractor, code, self.python, content, data, _checksum(extractor, code, self.python, content, data))
                for (extractor, content), data in self._pending.items()
            ]
            try:
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.executemany(
                        "INSERT OR REPLACE INTO facts (extractor, code, python, content, value, checksum, used)"  # noqa: S608 -- `today` is an int made here
                        f" VALUES (?, ?, ?, ?, ?, ?, {today})",
                        rows,
                    )
                    db.executemany(
                        f"UPDATE facts SET used = {today}"  # noqa: S608 -- `today` is an int made here
                        " WHERE extractor = ? AND code = ? AND python = ? AND content = ?",
                        [(extractor, code, self.python, content) for extractor, content in self._touched],
                    )
                    db.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        db.execute("ROLLBACK")
                    raise
            except sqlite3.Error as exc:
                self._failed(exc)
                return
            self.written += len(rows)
            self._busy_run = 0
            self._pending.clear()
            self._touched.clear()
            try:
                self._collect(db, today)
            except sqlite3.Error as exc:
                self._failed(exc)

    def _collect(self, db: sqlite3.Connection, today: int) -> None:
        """Drop what was not read for ``UNUSED_DAYS``, daily, and the store
        files of earlier versions. Whenever the file is a tenth beyond the cap,
        drop the least recently read rows until the pages they fill are within
        it, which leaves a tenth of the cap to grow before the next trim, and
        give the free pages back to the disk.

        Each step is its own transaction of at most ``TRIM_BYTES`` of values
        or ``VACUUM_PAGES`` pages, deleting and releasing in turn, and a flush
        takes at most ``TRIM_STEPS`` of them, so no other process finds the
        database locked for long; the next flush goes on, and the day's sweep
        is marked done only once it found nothing left. At the end the log is
        folded into the file, which truncates it.
        """
        steps = TRIM_STEPS
        swept = False
        row = db.execute("SELECT value FROM meta WHERE name = 'collected'").fetchone()
        if row is None or row[0] != today:
            self._remove_old_files()
            while steps and _delete_rows(db, _UNUSED, (today - UNUSED_DAYS,), lambda: TRIM_BYTES):
                steps -= 1
                swept = True
            if steps:
                db.execute("INSERT OR REPLACE INTO meta (name, value) VALUES ('collected', ?)", (today,))
        page_size = _pragma(db, "page_size")
        if not swept and _pragma(db, "page_count") * page_size <= self._max_bytes + self._max_bytes // 10:
            return

        def excess() -> int:
            return (_pragma(db, "page_count") - _pragma(db, "freelist_count")) * page_size - self._max_bytes

        while steps:
            deleted = _delete_rows(db, _LEAST_USED, (), excess) > 0
            steps -= deleted
            released = steps > 0 and _release_free_pages(db)
            steps -= released
            if not deleted and not released:
                break
        db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()

    def _remove_old_files(self) -> None:
        """Delete the store files of earlier versions that were not written for
        ``OLD_FILE_DAYS`` (an older install's hooks still use one, without
        holding it open between runs), and only while this connection holds the
        database exclusively: deleting a log another process reads would
        corrupt its database. Leaving WAL mode takes that lock and folds the log
        in, and fails at once while any other connection is open; then it is
        tried again another day. The switch to DELETE mode is what protects a
        process that opened the file but has not read it yet: its first read
        goes through SQLite's check that the file was not moved or deleted
        (``SQLITE_READONLY_DBMOVED``), which a WAL connection would skip.
        """
        assert self.path is not None
        for name in OLD_FILE_NAMES:
            old = self.path.with_name(name)
            with contextlib.suppress(OSError):
                old.with_name(name + ".corrupt").unlink()
            files = [old.with_name(name + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
            if not old.is_file() or any(file.is_symlink() for file in files):
                continue
            try:
                written = max(file.stat().st_mtime for file in files[:2] if file.exists())
            except OSError, ValueError:
                continue
            if self._clock() - written < OLD_FILE_DAYS * _DAY_S:
                continue
            try:
                db = sqlite3.connect(f"{old.absolute().as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None)
            except sqlite3.Error:
                continue
            try:
                db.execute("PRAGMA locking_mode = EXCLUSIVE")
                if db.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                    continue
                db.execute("BEGIN EXCLUSIVE")
                for file in files:
                    file.unlink(missing_ok=True)
            except sqlite3.Error, OSError:
                continue
            finally:
                db.close()

    def close(self) -> None:
        with self._lock:
            self.flush()
            db, self._db = self._db, None
            if db is not None:
                with contextlib.suppress(sqlite3.Error):
                    db.close()
            if self.state == "ok":
                self.state = "unopened"

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "path": str(self.path) if self.path is not None else None,
                "state": self.state,
                "reason": self.reason,
                "hits": self.hits,
                "misses": self.misses,
                "written": self.written,
                "busy": self.busy,
                "resets": self.resets,
            }


def _pragma(db: sqlite3.Connection, name: str) -> int:
    return db.execute(f"PRAGMA {name}").fetchone()[0]


_UNUSED = "SELECT rowid, LENGTH(value) FROM facts WHERE used < ? ORDER BY used, rowid LIMIT ?"
_LEAST_USED = "SELECT rowid, LENGTH(value) FROM facts ORDER BY used, rowid LIMIT ?"


def _delete_rows(db: sqlite3.Connection, query: str, params: tuple[int, ...], needed: Callable[[], int]) -> int:
    """Delete, in one transaction, the first rows ``query`` gives until their
    values cover ``needed()`` bytes, at most ``TRIM_BYTES`` of them beyond the
    last row and at most ``COLLECT_ROWS`` rows. The rows are chosen before the
    transaction, to keep that work outside the write lock; ``needed`` is
    asked again inside it, so that two processes trimming at once do not both
    delete the same excess.

    A page is freed only once every row on it is gone, so where small rows
    of different ages share pages, a trim deletes more rows than the bytes
    alone need. That costs only misses.
    """
    budget = min(needed(), TRIM_BYTES)
    if budget <= 0:
        return 0
    candidates: list[tuple[int, int]] = []
    rows = db.execute(query, (*params, COLLECT_ROWS))
    for rowid, size in rows:
        candidates.append((rowid, size))
        budget -= size
        if budget <= 0:
            break
    rows.close()
    if not candidates:
        return 0
    db.execute("BEGIN IMMEDIATE")
    try:
        left = needed()
        doomed: list[tuple[int]] = []
        for rowid, size in candidates:
            if left <= 0:
                break
            doomed.append((rowid,))
            left -= size
        db.executemany("DELETE FROM facts WHERE rowid = ?", doomed)
        db.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            db.execute("ROLLBACK")
        raise
    return len(doomed)


def _release_free_pages(db: sqlite3.Connection) -> bool:
    """Move up to ``VACUUM_PAGES`` pages from the file's end into free ones, in
    one transaction. Whether any page was freed: a file created without
    incremental auto-vacuum frees none.
    """
    free = _pragma(db, "freelist_count")
    if not free:
        return False
    # Explicit, like the deletes, so that waiting for the lock (in BEGIN) and
    # holding it are two statements.
    db.execute("BEGIN IMMEDIATE")
    try:
        # Each step of the statement frees one page; fetching runs them all.
        db.execute(f"PRAGMA incremental_vacuum({VACUUM_PAGES})").fetchall()
        db.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            db.execute("ROLLBACK")
        raise
    return _pragma(db, "freelist_count") < free


def _is_text(*parts: str) -> bool:
    """Whether SQLite can hold them: a lone surrogate has no UTF-8 form."""
    try:
        for part in parts:
            part.encode("utf-8")
    except UnicodeError:
        return False
    return True


class _Refused(Exception):
    """The store's files are not ones this process may write through."""


class _FailedCheck(sqlite3.DatabaseError):
    sqlite_errorcode = sqlite3.SQLITE_CORRUPT


def _is_busy(exc: sqlite3.Error) -> bool:
    return getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (
        isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)
    )


def _is_corrupt(exc: sqlite3.Error) -> bool:
    return getattr(exc, "sqlite_errorcode", None) in _CORRUPT_CODES


NO_STORE = FactStore(None)

_shared: dict[tuple[Path, bool], FactStore] = {}
_shared_lock = threading.Lock()


def default_path() -> Path:
    return ts_bridge.cache_dir() / FILE_NAME


def shared(repo_root: Path | None = None) -> FactStore:
    """The process's store in the cache directory, flushed at exit.

    For an analysis of ``repo_root`` it is off when the cache directory is
    inside that repository: the store's files would be the repository's own
    untracked files (a checkout could plant them, and writing them changes
    what git lists), so nothing there is read or written.
    """
    path = default_path()
    inside = repo_root is not None and ts_bridge.inside_repository(path.parent, repo_root)
    with _shared_lock:
        store = _shared.get((path, inside))
        if store is None:
            if not _shared:
                atexit.register(close_shared)
            store = _shared[(path, inside)] = FactStore(path)
            if inside:
                store._turn_off(  # noqa: SLF001 -- the module that owns FactStore
                    f"the cache directory {path.parent} is inside the repository; "
                    f"set {ts_bridge.CACHE_ENV} to a directory outside it"
                )
        return store


def close_shared() -> None:
    with _shared_lock:
        stores = list(_shared.values())
        _shared.clear()
    for store in stores:
        store.close()


#
# Facts are frozen dataclasses of strings, numbers, tuples and frozensets.
# ``encoder(tp)`` writes a ``tp`` as nested JSON lists, a dataclass as the list
# of its fields in order, and ``decoder(tp)`` reads it back. Both check every
# value against the declared type, exactly (a bool is not an int, a list is
# not a tuple), which is what makes a row read back equal to what was
# written: a value its type does not describe is not stored. A row is only
# ever read by the code that wrote it (the key holds the package digest), so
# the two cannot drift.


Decoder = Callable[[object], object]
Encoder = Callable[[object], object]


def _expect(kind: type) -> Decoder:
    def decode(data: object) -> object:
        if type(data) is not kind:
            raise TypeError(f"expected {kind.__name__}, got {type(data).__name__}")
        return data

    return decode


def _decode_none(data: object) -> None:
    if data is not None:
        raise TypeError(f"expected null, got {type(data).__name__}")


def _items(data: object) -> Iterator[object]:
    if type(data) is not list:
        raise TypeError(f"expected a list, got {type(data).__name__}")
    return iter(data)


def _strings(data: object) -> list[str]:
    if type(data) is not list or not all(type(item) is str for item in data):
        raise TypeError("expected a list of strings")
    return data


def _json_dict(data: object) -> dict[object, object]:
    """An untyped ``dict`` field: JSON values as they are."""
    return dict(_pair(item) for item in _items(data))


def _pair(data: object) -> tuple[object, object]:
    if type(data) is not list or len(data) != 2:
        raise TypeError("expected a [key, value] pair")
    return data[0], data[1]


@functools.cache
def decoder(tp: object) -> Decoder:  # noqa: C901, PLR0911 -- one branch per type the codec has a form for
    """The function that turns ``encoder(tp)``'s output back into a ``tp``. Raises
    ``TypeError`` for a type the store has no form for, when it is built.
    """
    if tp is Any:
        return lambda data: data
    if tp is None or tp is type(None):
        return _decode_none
    if tp in (str, int, bool):
        return _expect(tp)
    if tp is Path:
        return lambda data: Path(_typed(str, data))
    if tp is dict:
        return _json_dict
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is Literal:
        allowed = frozenset(args)

        def decode_literal(data: object) -> object:
            if data not in allowed:
                raise ValueError(f"{data!r} is not one of {sorted(map(repr, allowed))}")
            return data

        return decode_literal
    if origin in (typing.Union, types.UnionType):
        options = [decoder(arg) for arg in args if arg is not type(None)]
        optional = type(None) in args
        if len(options) != 1:
            raise TypeError(f"{tp!r}: only `X | None` unions have a JSON form")
        inner = options[0]
        return (lambda data: None if data is None else inner(data)) if optional else inner
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        if args[0] is str:
            return lambda data: tuple(_strings(data))
        item = decoder(args[0])
        return lambda data: tuple(item(entry) for entry in _items(data))
    if origin is tuple:
        parts = [decoder(arg) for arg in args]

        def decode_fixed(data: object) -> tuple[object, ...]:
            entries = list(_items(data))
            if len(entries) != len(parts):
                raise ValueError(f"expected {len(parts)} items, got {len(entries)}")
            return tuple(part(entry) for part, entry in zip(parts, entries, strict=True))

        return decode_fixed
    if origin in (frozenset, list) and len(args) == 1:
        build = origin
        if args[0] is str:
            return lambda data: build(_strings(data))
        item = decoder(args[0])
        return lambda data: build(item(entry) for entry in _items(data))
    if origin is dict and len(args) == 2:
        key, value = decoder(args[0]), decoder(args[1])
        return lambda data: {key(k): value(v) for k, v in (_pair(entry) for entry in _items(data))}
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        hints = typing.get_type_hints(tp)
        fields = [decoder(hints[field.name]) for field in dataclasses.fields(tp)]

        def decode_dataclass(data: object) -> object:
            entries = list(_items(data))
            if len(entries) != len(fields):
                raise ValueError(f"{tp.__name__}: expected {len(fields)} fields, got {len(entries)}")
            return tp(*[field(entry) for field, entry in zip(fields, entries, strict=True)])

        return decode_dataclass
    raise TypeError(f"{tp!r} has no JSON form")


def _json_value(value: object) -> object:
    """``value`` when JSON gives it back as it is (an ``Any`` field)."""
    kind = type(value)
    if value is None or kind in (str, int, bool):
        return value
    if kind is float and math.isfinite(cast("float", value)):
        return value
    if kind is list:
        return [_json_value(item) for item in cast("list[object]", value)]
    if kind is dict and all(type(key) is str for key in cast("dict[object, object]", value)):
        return {key: _json_value(item) for key, item in cast("dict[str, object]", value).items()}
    raise TypeError(f"{kind.__name__} has no JSON form")


def _relative_path(value: object) -> str:
    """Only relative: a row is read by other checkouts."""
    if not isinstance(value, Path) or value.is_absolute():
        raise TypeError(f"expected a relative path, got {value!r}")
    return str(value)


def _typed[T](kind: type[T], value: object) -> T:
    if type(value) is not kind:
        raise TypeError(f"expected {kind.__name__}, got {type(value).__name__}")
    return value


@functools.cache
def encoder(tp: object) -> Encoder:  # noqa: C901, PLR0911 -- one branch per type the codec has a form for
    """The function that writes a ``tp`` in the form ``decoder(tp)`` reads,
    or raises one of ``DECODE_ERRORS`` for a value that is not exactly a ``tp``.
    """
    if tp is Any:
        return _json_value
    if tp is None or tp is type(None):
        return _decode_none
    if tp in (str, int, bool):
        return _expect(tp)
    if tp is Path:
        return _relative_path
    if tp is dict:
        return lambda value: [[_typed(str, key), _json_value(item)] for key, item in _typed(dict, value).items()]
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is Literal:
        return decoder(tp)
    if origin in (typing.Union, types.UnionType):
        options = [encoder(arg) for arg in args if arg is not type(None)]
        if len(options) != 1:
            raise TypeError(f"{tp!r}: only `X | None` unions have a JSON form")
        inner = options[0]
        return (lambda value: None if value is None else inner(value)) if type(None) in args else inner
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        if args[0] is str:
            return lambda value: _strings(list(_typed(tuple, value)))
        item = encoder(args[0])
        return lambda value: [item(entry) for entry in _typed(tuple, value)]
    if origin is tuple:
        parts = [encoder(arg) for arg in args]
        return lambda value: [part(entry) for part, entry in zip(parts, _typed(tuple, value), strict=True)]
    if origin is list and len(args) == 1:
        item = encoder(args[0])
        return lambda value: [item(entry) for entry in _typed(list, value)]
    if origin is frozenset and len(args) == 1:
        # Sorted, so that equal sets are equal rows.
        if args[0] is str:
            return lambda value: sorted(_strings(list(_typed(frozenset, value))))
        item = encoder(args[0])
        return lambda value: sorted(cast("SupportsRichComparison", item(entry)) for entry in _typed(frozenset, value))
    if origin is dict and len(args) == 2:
        key, item = encoder(args[0]), encoder(args[1])
        return lambda value: [[key(k), item(v)] for k, v in _typed(dict, value).items()]
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        if hasattr(tp, "__post_init__") or not all(field.init for field in dataclasses.fields(tp)):
            raise TypeError(f"{tp.__name__} is not rebuilt from its fields alone")
        hints = typing.get_type_hints(tp)
        fields = [(field.name, encoder(hints[field.name])) for field in dataclasses.fields(tp)]
        return lambda value: [encode(getattr(_typed(tp, value), name)) for name, encode in fields]
    raise TypeError(f"{tp!r} has no JSON form")


class Fact[T]:
    """One kind of stored fact: its ``extractor`` name and the type its values decode to."""

    def __init__(self, extractor: str, tp: type[T]) -> None:
        self.extractor = extractor
        self._tp = tp

    def load(self, store: FactStore, content: str) -> T | None:
        """The stored fact, or None for a miss or a row that does not decode."""
        data = store.get(self.extractor, content)
        if data is None:
            return None
        try:
            return cast("T", decoder(self._tp)(data))
        except DECODE_ERRORS:
            return None

    def save(self, store: FactStore, content: str, value: T) -> None:
        """Stores ``value`` when it is exactly of this fact's type, so that a
        stored row always reads back as what was computed (``encoder``).
        """
        if store is NO_STORE:
            return
        try:
            data = encoder(self._tp)(value)
        except DECODE_ERRORS:
            return
        store.put(self.extractor, content, data)
