"""Generated regions in Markdown: the text between a begin and an end marker is
written by ``doc-sync`` and compared by ``doc-check``.

```
<!-- stack-intel:begin agents -->
...generated lines...
<!-- stack-intel:end agents -->
```

A marker is an HTML comment alone on its line, at the start of the line and
outside lists and quotes; one inside a code fence is text. Regions do not nest.
``find_regions`` pairs the markers of a document and names every problem with
the fix; ``Generated`` is what stack-intel generates for a repository, which a
region body or a whole file is compared with.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

MARKER_PREFIX = "stack-intel:"

RegionState = Literal["ok", "stale"]


@dataclass(frozen=True)
class Kind:
    """A region kind and the arguments it accepts (``key=value`` words after the kind)."""

    arguments: tuple[str, ...] = ()


KINDS: dict[str, Kind] = {"agents": Kind()}


@dataclass(frozen=True)
class Marker:
    """One marker comment. ``verb`` is the word after ``stack-intel:``, ``name``
    the kind, ``args`` the rest. ``placed`` is False for a marker that is
    indented or inside a list or quote."""

    verb: str
    name: str
    args: tuple[str, ...]
    line: int
    placed: bool = True


@dataclass(frozen=True)
class Region:
    """A valid pair of markers. ``begin`` and ``end`` are the lines of the markers;
    ``body`` is the text between them, lines joined with ``\\n``."""

    kind: str
    args: tuple[str, ...]
    begin: int
    end: int
    body: str


@dataclass(frozen=True)
class RegionProblem:
    line: int
    message: str
    fix: str


@dataclass(frozen=True)
class Generated:
    """What stack-intel generates for a repository: the body of each region
    kind (lines joined with ``\\n``, no final newline) and each whole generated
    file by repository-relative path."""

    regions: tuple[tuple[str, str], ...] = ()
    files: tuple[tuple[str, str], ...] = ()

    def body(self, kind: str) -> str | None:
        return next((body for name, body in self.regions if name == kind), None)

    def file(self, path: str) -> str | None:
        return next((text for name, text in self.files if name == path), None)


def wrap(kind: str, body: str) -> str:
    """``body`` between the markers of ``kind``, with a final newline."""
    return f"<!-- {MARKER_PREFIX}begin {kind} -->\n{body}\n<!-- {MARKER_PREFIX}end {kind} -->\n"


def state(region: Region, generated: Generated) -> RegionState | None:
    """Whether the region holds what is generated for its kind; None when nothing is generated for it."""
    body = generated.body(region.kind)
    if body is None:
        return None
    return "ok" if region.body == body else "stale"


def marker_from_html(content: str, line: int, *, level: int) -> Marker | None:
    """The marker an HTML block is, or None when the block is anything else (a
    marker shares its block with nothing else). ``level`` is the block's nesting."""
    text = content.strip()
    if "\n" in text or not (text.startswith("<!--") and text.endswith("-->")):
        return None
    words = text[4:-3].split()
    if not words or not words[0].startswith(MARKER_PREFIX):
        return None
    verb = words[0].removeprefix(MARKER_PREFIX)
    name = words[1] if len(words) > 1 else ""
    return Marker(verb, name, tuple(words[2:]), line, placed=level == 0 and content.startswith("<"))


def _version() -> str:
    try:
        return importlib.metadata.version("stack-intel")
    except importlib.metadata.PackageNotFoundError:
        return "(version unknown)"


def _begin_problem(marker: Marker) -> tuple[str, str] | None:
    if not marker.name:
        return "the begin marker names no kind", f"write `<!-- {MARKER_PREFIX}begin <kind> -->`"
    kind = KINDS.get(marker.name)
    if kind is None:
        return (
            f"unknown region kind {marker.name!r}",
            f"stack-intel {_version()} knows: {', '.join(KINDS)}; a newer stack-intel may know `{marker.name}`. "
            "Upgrade stack-intel, or change the kind",
        )
    unknown = [word for word in marker.args if word.partition("=")[0] not in kind.arguments]
    if unknown:
        accepted = ", ".join(kind.arguments) or "no arguments"
        return (
            f"unknown argument {unknown[0]!r} for region kind {marker.name!r}",
            f"remove it; {marker.name} takes {accepted}",
        )
    return None


def find_regions(
    markers: Sequence[Marker], lines: Sequence[str]
) -> tuple[tuple[Region, ...], tuple[RegionProblem, ...]]:
    """Pair ``markers`` into regions of the document whose lines are ``lines``.
    A pair with any problem is no region; each problem is reported once."""
    regions: list[Region] = []
    problems: list[RegionProblem] = []
    opened: Marker | None = None
    depth = 0
    broken = False

    def report(line: int, message: str, fix: str) -> None:
        nonlocal broken
        problems.append(RegionProblem(line, message, fix))
        broken = True

    for marker in markers:
        if not marker.placed:
            problems.append(
                RegionProblem(
                    marker.line,
                    f"the {marker.verb} marker is indented or inside a list or quote",
                    "put the marker alone at the start of a line, outside lists and quotes",
                )
            )
        elif marker.verb == "begin":
            if opened is None:
                opened, depth, broken = marker, 1, False
                if problem := _begin_problem(marker):
                    report(marker.line, *problem)
            else:
                depth += 1
                if not broken:
                    report(
                        marker.line,
                        f"a region starts inside the {opened.name!r} region opened at line {opened.line}; regions do not nest",
                        f"close the region at line {opened.line} with `<!-- {MARKER_PREFIX}end {opened.name} -->` first",
                    )
        elif marker.verb == "end":
            if opened is None:
                problems.append(
                    RegionProblem(
                        marker.line,
                        f"the end marker for {marker.name!r} has no begin marker",
                        f"add `<!-- {MARKER_PREFIX}begin {marker.name} -->` before it, or delete the marker",
                    )
                )
                continue
            depth -= 1
            if depth:
                continue
            if marker.args and not broken:
                report(
                    marker.line,
                    "the end marker takes only the kind",
                    f"write `<!-- {MARKER_PREFIX}end {opened.name} -->`",
                )
            if marker.name != opened.name and not broken:
                report(
                    marker.line,
                    f"the end marker names {marker.name!r}, but the region opened at line {opened.line} is {opened.name!r}",
                    f"write `<!-- {MARKER_PREFIX}end {opened.name} -->`",
                )
            if not broken:
                body = "\n".join(lines[opened.line : marker.line - 1])
                regions.append(Region(opened.name, opened.args, opened.line, marker.line, body))
            opened = None
        else:
            problems.append(
                RegionProblem(
                    marker.line,
                    f"unknown marker {marker.verb!r}",
                    f"use `<!-- {MARKER_PREFIX}begin <kind> -->` and `<!-- {MARKER_PREFIX}end <kind> -->`",
                )
            )
    if opened is not None:
        problems.append(
            RegionProblem(
                opened.line,
                f"the {opened.name!r} region is never closed",
                f"add `<!-- {MARKER_PREFIX}end {opened.name} -->` after its text",
            )
        )
    return tuple(regions), tuple(problems)
