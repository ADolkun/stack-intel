"""What one Stop's check found, kept in a file until someone is told.

One file per name (a session and its start) in a checkout's folder, JSON lines: a header, a line for each
finished part (the last one of a part counts), and the parts a hook told while the check still ran. The check
holds a lock on the file while it runs, which the kernel frees at any death. A file nobody holds that still
has an owed part unanswered, or a finding or a reason untold, is something nobody was told.

A newer check replaces the file (a rename), and a told one is emptied, never deleted: a delete could take away
the record a newer check has just put at that name. Whoever tells holds the checkout's lock (``telling``), so
that a record another holds meanwhile is a check that runs.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Generator, Iterable, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO, Any, cast

from stack_intel import setup


@dataclass(frozen=True)
class Part:
    """One part of a check, done. ``text``: what was found, None for nothing. ``events``: ``[kind, value]``
    pairs the session records once the part is told. ``unchecked``: why it could not be compared. ``digest``:
    of the changes it was compared at. ``files``: size and time of the files it is about.
    """

    part: str
    text: str | None
    events: list[list[Any]]
    unchecked: str | None
    digest: str | None
    files: dict[str, list[int] | None]


@dataclass(frozen=True)
class Record:
    header: Mapping[str, Any]
    parts: Mapping[str, Part]
    told: frozenset[str]

    @property
    def found(self) -> list[Part]:
        return [part for name, part in self.parts.items() if part.text is not None and name not in self.told]

    @property
    def reasons(self) -> list[Part]:
        return [part for part in self.parts.values() if part.unchecked is not None]

    @property
    def unanswered(self) -> list[str]:
        return [name for name in self.header["commands"] if name not in self.parts]

    @property
    def pending(self) -> bool:
        return bool(self.found or self.reasons or self.unanswered)


def _parse(data: bytes) -> Record | None:
    header: dict[str, Any] | None = None
    parts: dict[str, Part] = {}
    told: set[str] = set()
    for line in data.split(b"\n"):
        try:
            value = json.loads(line)
            if "id" in value:
                header = value
            elif "told" in value:
                told.update(value["told"])
            else:
                parts[value["part"]] = Part(**value)
        except ValueError, TypeError, KeyError:
            continue
    return None if header is None else Record(header, parts, frozenset(told))


def read(path: Path) -> Record | None:
    """The record as it is now, None where there is none or it is empty. Takes no lock."""
    try:
        return _parse(path.read_bytes())
    except OSError:
        return None


def _read_open(handle: IO[bytes]) -> Record | None:
    handle.seek(0)
    return _parse(handle.read())


def _open(path: Path) -> IO[bytes]:
    """An existing record, every write to it appended."""
    return os.fdopen(os.open(path, os.O_RDWR | os.O_APPEND), "a+b", buffering=0)


def _write(handle: IO[bytes], value: Mapping[str, Any]) -> None:
    # One write a line, appended: a reader sees a line whole or skips it.
    os.write(handle.fileno(), (json.dumps(value, ensure_ascii=True) + "\n").encode("ascii"))


class Check:
    """A running check's hold on its record."""

    def __init__(self, path: Path, handle: IO[bytes], ident: str) -> None:
        self.path = path
        self.id = ident
        self._handle = handle

    def answer(self, part: Part) -> None:
        _write(self._handle, asdict(part))

    def superseded(self) -> bool:
        record = read(self.path)
        return record is None or record.header["id"] != self.id

    def record(self) -> Record | None:
        return _read_open(self._handle)

    def close(self) -> bool:
        """Free the record, emptied when it holds nothing to tell; whether it did."""
        record = self.record()
        empty = record is None or not record.pending
        if empty:
            self._handle.truncate(0)
        self._handle.close()
        return empty


def _lock_file(folder: Path) -> Path:
    return folder.parent / ".lock"


def _temporary(folder: Path, name: str, header: Mapping[str, Any]) -> tuple[Path, IO[bytes], str]:
    ident = os.urandom(8).hex()
    path = folder / f".{name}.{ident}.tmp"
    handle = path.open("a+b", buffering=0)
    setup.lock(handle)
    _write(handle, {**header, "id": ident})
    return path, handle, ident


def _held(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            setup.lock(handle, wait=False)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def begin(folder: Path, name: str, header: Mapping[str, Any]) -> Check | None:
    """A new check in the place of the name's earlier one. None where a check of the same changes
    (``header["digest"]``) runs, or has ended and left a finding untold: there is nothing to compare again.
    The header holds ``commands``, part to command: its keys are the parts the check owes.
    """
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.jsonl"
    with setup.exclusive(_lock_file(folder)):
        digest = header["digest"]
        if digest is not None:
            held = _held(path)
            record = read(path)
            if record is not None and record.header["digest"] == digest and (held or record.found):
                return None
        temporary, handle, ident = _temporary(folder, name, header)
        temporary.replace(path)
    return Check(path, handle, ident)


def forget(folder: Path, name: str, digest: str) -> None:
    """Put an empty record in the place of the name's one of other changes than ``digest``."""
    path = folder / f"{name}.jsonl"
    if not path.exists():
        return
    with setup.exclusive(_lock_file(folder)):
        record = read(path)
        if record is None or record.header["digest"] == digest:
            return
        # A rename, as for a newer check: the one that may still run there ends at once.
        temporary = folder / f".{name}.{os.urandom(8).hex()}.tmp"
        temporary.touch()
        temporary.replace(path)


def telling(folder: Path) -> AbstractContextManager[None]:
    """One teller at a time in the checkout folder ``folder``, until the block ends."""
    return setup.exclusive(_lock_file(folder))


def note(folder: Path, name: str, header: Mapping[str, Any]) -> None:
    """A record nobody checks, so that it is told: written once, never over one that was."""
    folder.mkdir(parents=True, exist_ok=True)
    with setup.exclusive(_lock_file(folder)):
        temporary, handle, _ = _temporary(folder, name, header)
        with handle:
            # A hard link either creates the file whole or finds one there.
            with suppress(FileExistsError):
                os.link(temporary, folder / f"{name}.jsonl")
            temporary.unlink()


def say(path: Path, ident: str, parts: Iterable[str]) -> None:
    """Note that ``parts``' findings were told, while the check ``ident`` may still run."""
    with suppress(OSError), _open(path) as handle:
        record = _read_open(handle)
        if record is not None and record.header["id"] == ident:
            _write(handle, {"told": list(parts)})


class Left:
    """A record nobody else holds, with something to tell."""

    def __init__(self, path: Path, handle: IO[bytes], record: Record) -> None:
        self.path = path
        self.record = record
        self._handle = handle

    def said(self, parts: Iterable[str]) -> bool:
        """Note that ``parts``' findings were told; whether the record now holds nothing, and is emptied."""
        _write(self._handle, {"told": list(parts)})
        record = cast("Record", _read_open(self._handle))
        self.record = record
        if not record.pending:
            self.told()
        return not record.pending

    def told(self) -> None:
        """Note that all of it was told."""
        self._handle.truncate(0)


@contextmanager
def taken(path: Path, *, wait: bool = False) -> Generator[Left | None]:
    """The record at ``path``, held until the block ends; None where another holds it (without ``wait``), or
    it holds nothing to tell.
    """
    while True:
        try:
            handle = _open(path)
        except OSError:
            yield None
            return
        with handle:
            try:
                setup.lock(handle, wait=wait)
            except BlockingIOError:
                yield None
                return
            try:
                current = path.stat().st_ino
            except OSError:
                current = None
            if current != os.fstat(handle.fileno()).st_ino:
                # A newer check took the name while this one was opened.
                continue
            record = _read_open(handle)
            yield Left(path, handle, record) if record is not None and record.pending else None
            return


def wait(folder: Path, name: str) -> None:
    """Return when nobody holds the name's record."""
    with taken(folder / f"{name}.jsonl", wait=True):
        pass


@contextmanager
def left(folder: Path) -> Generator[list[Left]]:
    """The records of ``folder`` with something to tell that nobody holds, each held until the block ends."""
    with ExitStack() as held:
        found = (held.enter_context(taken(path)) for path in sorted(folder.glob("*.jsonl")))
        yield [one for one in found if one is not None]


def expire(folder: Path, days: int) -> None:
    """Delete the records older than ``days`` in the checkout folders under ``folder``."""
    if not folder.is_dir():
        return
    cutoff = time.time() - days * 86_400
    with setup.exclusive(folder / ".lock"):
        for checkout in (entry for entry in folder.iterdir() if entry.is_dir()):
            for path in checkout.iterdir():
                with suppress(OSError):
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
            with suppress(OSError):
                checkout.rmdir()
