"""The structured notes and steps ``init`` prints. A leaf module: it imports nothing from ``stack_intel``, so
``launcher`` and ``wiring_plan`` can both use it."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    """One note, step or reason of the summary. ``text``: plain sentences, wrapped to the width. ``block``:
    lines shown verbatim, indented under the text, never wrapped (a command, TOML, paths); they carry no
    indentation of their own. ``after``: one plain sentence under the block."""

    text: str
    block: tuple[str, ...] = ()
    after: str = ""
