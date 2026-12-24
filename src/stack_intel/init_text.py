"""The structured notes and steps ``init`` prints, and the link to a page of the docs. A leaf module: it imports
nothing from ``stack_intel``, so ``launcher`` and ``wiring_plan`` can both use it.
"""

from __future__ import annotations

import importlib.metadata
from dataclasses import dataclass

from packaging.version import Version

DOCS_BASE = "https://github.com/ADolkun/stack-intel/blob"


@dataclass(frozen=True)
class Item:
    """One note, step or reason of the summary. ``text``: plain sentences, wrapped to the width. ``block``:
    lines shown verbatim, indented under the text, never wrapped (a command, TOML, paths); they carry no
    indentation of their own. ``after``: one plain sentence under the block.
    """

    text: str
    block: tuple[str, ...] = ()
    after: str = ""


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
