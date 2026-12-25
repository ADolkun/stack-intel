"""What a piece of ``init`` plans against: the repository as the run leaves it (``Setup``), the whole new
text of a file (``Change``), and the refusal that ends the run (``Stop``). ``repo_wiring`` lists the pieces.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from stack_intel.config import Config
from stack_intel.file_reads import read_regular_file
from stack_intel.init_text import Item
from stack_intel.launcher import Launcher
from stack_intel.repo_files import RepoFiles

CURRENT_TEMPLATE = "updated to the current template"


class Stop(Exception):
    """A piece refuses this run: ``init`` prints the message, writes nothing more and exits 2. Raised from
    ``applies``, ``plan`` or ``finish``.
    """


@dataclass(frozen=True)
class Change:
    """The whole new text of ``rel``; ``what`` names the change in the summary (``the routing block updated``)."""

    rel: str
    text: str
    what: str = ""
    executable: bool = False


@dataclass
class Setup:
    """The repository as this run leaves it. ``config``: the config the run ends with (the existing one, or the
    proposal; None when there is neither). ``first_run``: ``init`` had not recorded setting the repository up.
    ``writing``: whether this run writes its files (``--yes`` or an interactive run), False for a dry run and the
    plan printed when there is no terminal: a piece adds no step that only holds once the files exist.
    ``pending``: the texts planned so far, by path. ``notes`` and ``next_steps``: items a piece adds while
    planning, printed in the summary. ``runs``: the commands the run would run after the writes, each as a phrase.
    ``launcher``: the proved launcher the lines this run writes use, None when it writes none, with ``no_launcher`` the
    reason. ``init`` sets both before any piece is planned, and only when one may be, so ``present`` must not read them.
    ``pieces``: the names of the pieces this run sets up or brings up to date, set before any is planned. ``added``: the
    pieces ``--add`` names, which a piece adds wherever it is missing even when it is present elsewhere. ``changed``:
    the paths the writes change (a planned text can equal the file's), set once every piece is planned, so only
    ``finish`` may read it.
    """

    root: Path
    files: RepoFiles
    config: Config | None
    first_run: bool
    writing: bool
    pending: dict[str, Change] = field(default_factory=dict)
    notes: list[Item] = field(default_factory=list)
    next_steps: list[Item] = field(default_factory=list)
    runs: list[str] = field(default_factory=list)
    launcher: Launcher | None = None
    no_launcher: Item | None = None
    pieces: frozenset[str] = frozenset()
    added: frozenset[str] = frozenset()
    added_servers: set[str] = field(default_factory=set)
    added_hooks: tuple[str, ...] = ()
    changed: frozenset[str] = frozenset()

    def text(self, rel: str) -> str | None:
        """What ``rel`` holds once the planned changes are written: the planned text, else the file's own
        (None when it does not exist or is not UTF-8). A byte-order mark stays, as ``\ufeff``.
        """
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

    def applies(self, setup: Setup) -> Item | None:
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


def appended(text: str | None, lines: Sequence[str]) -> str:
    """``text`` with ``lines`` added after a blank line, each ended as the text's own lines are; the
    byte-order mark and every byte before the addition are kept.
    """
    bom = "\ufeff" if text is not None and text.startswith("\ufeff") else ""
    body = (text or "").removeprefix("\ufeff")
    end = "\r\n" if body.partition("\n")[0].endswith("\r") and "\n" in body else "\n"
    if body and not body.endswith("\n"):
        body += end
    if body.strip() and not body.endswith(end + end):
        body += end
    return bom + body + "".join(line + end for line in lines)
