"""What a fenced block names: the paths of a folder listing (``├── docs/``, ``backend/   the API``) and of the
labels of a Mermaid diagram, and the modules a Python block imports. The docs check reads none of them as a
reference; ``doc-impact`` asks of them what a change took away.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from stack_intel.markdown_facts import Fence

_PYTHON_INFO = frozenset({"python", "py", "python3", "pycon"})
# Dotted only: one bare name is as likely a library.
_IMPORT = re.compile(r"\s*(?:>>> )?(?:from|import)\s+(?P<module>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)(?![\w.])")
_LISTING_INFO = frozenset({"", "text", "txt", "tree", "plaintext"})
_GLYPHS = re.compile(r"[ \t│├└─|`+-]*")
_NAME = r"[\w.@()\[\]-]+"
# The entry ends its line, or a comment sets itself apart from it.
_ENTRY = re.compile(rf"(?P<path>{_NAME}(?:/{_NAME})*/?)(?:$|\s{{2,}}|\s+(?=#|//|<-|←|—|–|- |\())")
_LABEL_PATH = re.compile(r"(?<![\w./@:<-])(?:[\w.@-]+/)+(?:[\w.@-]+\.[A-Za-z]\w*(?![\w/])|(?![\w.@-]))")


class Entry(NamedTuple):
    """A path a block names, joined to the entries it is drawn under. ``folder``: written with a final slash."""

    line: int
    text: str
    path: str
    folder: bool


def listings(fences: Iterable[Fence]) -> Iterator[tuple[str, list[Entry]]]:
    """``(folder the listing starts at, its entries)`` for each block that draws one: the folder is what a
    first line over the tree names, ``""`` where nothing does.
    """
    for fence in fences:
        if (fence.info.split() or [""])[0].lower() not in _LISTING_INFO:
            continue
        top = ""
        entries: list[Entry] = []
        above: list[tuple[int, str]] = []
        tree = any("├" in line or "└" in line or "|-- " in line for line in fence.lines)
        for offset, line in enumerate(fence.lines):
            indent = _GLYPHS.match(line)
            depth = indent.end() if indent is not None else 0
            if (found := _ENTRY.match(line, depth)) is None:
                continue
            written = found["path"]
            name = written.rstrip("/").removeprefix("./")
            if tree and depth == 0 and not entries:
                top = "" if name == "." else name
                continue
            while above and above[-1][0] >= depth:
                above.pop()
            path = "/".join((*(parent for _, parent in above), name))
            above.append((depth, name))
            entries.append(Entry(fence.content_line + offset, written, path, written.endswith("/")))
        if entries:
            yield top, entries


def diagram_paths(fences: Iterable[Fence]) -> Iterator[Entry]:
    """The paths the labels of Mermaid diagrams write: each has a folder, and a file ending or a final slash."""
    for fence in fences:
        if fence.info.split()[:1] != ["mermaid"]:
            continue
        for offset, line in enumerate(fence.lines):
            for found in _LABEL_PATH.finditer(line):
                written = found[0]
                yield Entry(fence.content_line + offset, written, written.rstrip("/"), written.endswith("/"))


def imports(fences: Iterable[Fence]) -> Iterator[Entry]:
    """The dotted modules Python blocks import, each with its path without an ending."""
    for fence in fences:
        if (fence.info.split() or [""])[0].lower() not in _PYTHON_INFO:
            continue
        for offset, line in enumerate(fence.lines):
            if found := _IMPORT.match(line):
                module = found["module"]
                yield Entry(fence.content_line + offset, module, module.replace(".", "/"), folder=False)
