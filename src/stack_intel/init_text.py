"""The structured notes and steps ``init`` prints, and the link to a page of the docs."""

from __future__ import annotations

import importlib.metadata
import re
from contextvars import ContextVar
from dataclasses import dataclass

from packaging.version import Version

DOCS_BASE = "https://github.com/ADolkun/stack-intel/blob"


# The command that runs ``init`` and the pieces ``--skip`` names, comma-separated: every ``init`` command a run
# prints keeps them.
RERUN: ContextVar[tuple[str, str]] = ContextVar("RERUN", default=("", ""))


def keeping(text: str) -> str:
    """``text`` with ``--skip`` on each way it says to run ``init`` again: a plain run sets every piece up that
    the repository already has, and on a first run that stopped, every piece.
    """
    command, skipped = RERUN.get()
    if not skipped:
        return text
    again = rf"(?:{re.escape(command)}|\brun init again\b)(?! --skip| with --skip)"
    return re.sub(again, lambda found: f"{found[0]}{'' if found[0] == command else ' with'} --skip {skipped}", text)


@dataclass(frozen=True)
class Item:
    """One note, step or reason of the summary. ``text``: plain sentences, wrapped to the width. ``block``:
    lines shown verbatim, indented under the text, never wrapped (a command, TOML, paths); they carry no
    indentation of their own. ``after``: one plain sentence under the block.
    """

    text: str
    block: tuple[str, ...] = ()
    after: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "text", keeping(self.text))
        object.__setattr__(self, "block", tuple(map(keeping, self.block)))
        object.__setattr__(self, "after", keeping(self.after))


def docs_url(page: str) -> str:
    """``page`` (``configuration.md#frontendpages``) in the docs of the running release: its tag, or ``main`` when
    the distribution is not installed or the version is a development or local build, which has no tag.
    """
    try:
        version = importlib.metadata.version("stack-intel")
    except importlib.metadata.PackageNotFoundError:
        return f"{DOCS_BASE}/main/docs/{page}"
    parsed = Version(version)
    ref = "main" if parsed.is_devrelease or parsed.local is not None else f"v{version}"
    return f"{DOCS_BASE}/{ref}/docs/{page}"
