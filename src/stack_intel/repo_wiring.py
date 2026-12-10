"""The pieces ``init`` wires besides the config: each one a set of files it creates or merges into.

A piece is on only where the repository proves it applies (``applies`` gives the
reason it does not). On a first run every applicable piece is planned, minus
``--skip``; on a later run only those already ``present``, plus ``--add``, so a
piece someone deleted stays deleted.

A piece plans whole file texts against ``Setup.text``, which holds what the
pieces before it planned, so two pieces may change one file. ``init`` turns
the texts into ``doc_sync`` writes, which refuse a target outside the
repository and a file that changed while it was written.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from stack_intel import launcher
from stack_intel.config import Config
from stack_intel.file_reads import read_regular_file
from stack_intel.launcher import Launcher
from stack_intel.repo_files import RepoFiles


class Stop(Exception):
    """A piece refuses this run: ``init`` prints the message, writes nothing more and exits 2. Raised from
    ``applies``, ``plan`` or ``finish``."""


@dataclass(frozen=True)
class Change:
    """The whole new text of ``rel``; ``what`` names the change in the summary (``routing block``)."""

    rel: str
    text: str
    what: str = ""


@dataclass
class Setup:
    """The repository as this run leaves it. ``config``: the config the run ends with (the existing one, or the
    proposal; None when there is neither). ``first_run``: ``init`` had not recorded setting the repository up.
    ``pending``: the texts planned so far, by path. ``notes`` and ``next_steps``: lines a piece adds while
    planning, printed in the summary (a step may span lines). ``launcher``: the proved launcher the lines this
    run writes use, None when it writes none, with ``no_launcher`` the reason. ``init`` sets both before
    any piece is planned, and only when one may be, so ``present`` must not read them."""

    root: Path
    files: RepoFiles
    config: Config | None
    first_run: bool
    pending: dict[str, Change] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)
    launcher: Launcher | None = None
    no_launcher: str = ""

    def text(self, rel: str) -> str | None:
        """What ``rel`` holds once the planned changes are written: the planned text, else the file's own
        (None when it does not exist or is not UTF-8). A byte-order mark stays, as ``\ufeff``."""
        if rel in self.pending:
            return self.pending[rel].text
        try:
            return read_regular_file(self.root / rel, self.root).decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None


class Piece(Protocol):
    name: str
    # Whether the files the piece writes start stack-intel (``mcp``, ``hooks``, ``git-hooks``, ``ci``): such a
    # piece is planned only with a ``Setup.launcher``, and skipped with ``Setup.no_launcher`` otherwise.
    launched: bool

    def applies(self, setup: Setup) -> str | None:
        """None when the piece applies to this repository; otherwise the reason it does not, printed."""
        ...

    def present(self, setup: Setup) -> bool:
        """Whether the repository already has this piece, in any form."""
        ...

    def plan(self, setup: Setup) -> Sequence[Change]:
        """The changes that set the piece up or bring it up to date; none when it is current."""
        ...

    def finish(self, setup: Setup) -> Sequence[str]:
        """Run after the writes (not on a dry run); the summary lines of what it did."""
        ...


PIECES: tuple[Piece, ...] = ()


def recorded_version(root: Path) -> str | None:
    """The release ``init`` recorded (``launcher.RECORD_REL``), which makes a run a later one; None when
    ``init`` has not set the repository up. ``Stop`` when the record cannot be read."""
    try:
        return launcher.read_record(root)
    except launcher.RecordError as exc:
        raise Stop(f"{exc}; init writes it, so delete it and run init again") from exc
