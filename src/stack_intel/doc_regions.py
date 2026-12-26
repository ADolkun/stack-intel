"""Generated regions in Markdown: the text between a begin and an end marker is
written by ``doc-sync`` and compared by ``doc-check``.

```
<!-- stack-intel:begin agents -->
...generated lines...
<!-- stack-intel:end agents -->
```

A marker is a ``begin`` or ``end`` HTML comment alone on its line, at the start
of the line and outside lists and quotes; one inside a code fence, an HTML
block, a list or a quote is text, and so is any other ``stack-intel:`` comment.
Regions do not nest. ``find_regions`` pairs the markers of a document and names
every problem with the fix; ``Generated`` is what stack-intel generates for a
repository, which a region body or a whole file is compared with. Blank lines
do not count in that comparison, so a formatter that spaces the block out
(Prettier, markdownlint) never makes it stale.

The ``agents`` kind is the same text for the whole repository. The kinds in
``doc_generate`` (``routes``, ``commands``, ``settings``, ``env``) take
arguments and read the code, so their text is made per region from the
region's own arguments; ``Unavailable`` is what such a generator answers when
its inputs are not complete, and a region it answers for is compared with nothing.
"""

from __future__ import annotations

import importlib.metadata
import posixpath
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

MARKER_PREFIX = "stack-intel:"
DEFAULT_STALE_FIX = "run stack-intel doc-sync"
_MARKER_LINE = re.compile(rf"^\s*<!--\s*{MARKER_PREFIX}(?:begin|end)\b.*-->\s*$")

RegionState = Literal["ok", "stale"]


@dataclass(frozen=True)
class Kind:
    """A region kind and the arguments it accepts (``key=value`` words after the kind).
    ``required`` are the ones it needs; ``check`` says what is wrong with a set of
    them, None when they are fine.
    """

    arguments: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    check: Callable[[Mapping[str, str]], str | None] | None = field(default=None, compare=False)


def options(args: Sequence[str]) -> dict[str, str]:
    """``key=value`` words as a mapping; a word without ``=`` has an empty value."""
    return {key: value for key, _, value in (word.partition("=") for word in args)}


def _directory(value: str) -> bool:
    return bool(value) and not value.startswith("/") and ".." not in value.split("/")


def _check_routes(given: Mapping[str, str]) -> str | None:
    prefix = given.get("prefix")
    if prefix is not None and not (prefix.startswith("/") and "?" not in prefix):
        return "prefix= must be a path that starts with / (`prefix=/api/v1`)"
    if given.get("side", "backend") not in ("backend", "frontend"):
        return "side= is `backend` or `frontend`"
    return None


def _check_commands(given: Mapping[str, str]) -> str | None:
    file = given["file"]
    if not _directory(file) or file.endswith("/"):
        return "file= must be a repository-relative path of a Makefile, package.json or mise config"
    return None


def _check_settings(given: Mapping[str, str]) -> str | None:
    if re.fullmatch(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*:[A-Za-z_]\w*", given["class"]) is None:
        return "class= must be `module.path:ClassName`"
    return None


def _check_env(given: Mapping[str, str]) -> str | None:
    under = given.get("under")
    if under is not None and (not _directory(under) or posixpath.normpath(under) == "."):
        return "under= must be a repository-relative directory (leave it out for the whole repository)"
    return None


KINDS: dict[str, Kind] = {
    "agents": Kind(),
    "routes": Kind(("prefix", "side"), check=_check_routes),
    "commands": Kind(("file",), ("file",), _check_commands),
    "settings": Kind(("class",), ("class",), _check_settings),
    "env": Kind(("under",), check=_check_env),
}


@dataclass(frozen=True)
class Unavailable:
    """What a generator answers when what it reads is incomplete: ``reason`` completes
    "not generated: ..." and says what to do about it. ``failed`` is for an analysis that raised,
    which ``doc-sync`` reports as a failure, unlike an input that is incomplete by nature.
    ``unread``: what of the routes was not read, when that is why.
    """

    reason: str
    failed: bool = False
    unread: tuple[str, ...] = ()


@dataclass(frozen=True)
class Marker:
    """One marker comment. ``verb`` is the word after ``stack-intel:``, ``name``
    the kind, ``args`` the rest.
    """

    verb: str
    name: str
    args: tuple[str, ...]
    line: int


@dataclass(frozen=True)
class Region:
    r"""A valid pair of markers. ``begin`` and ``end`` are the lines of the markers;
    ``body`` is the text between them, lines joined with ``\n``.
    """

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
    r"""What stack-intel generates for a repository: the body of each region
    kind (lines joined with ``\n``, no final newline), each whole generated
    file by repository-relative path, ``fix``, what to run when one is stale, ``record_fix``, what writes
    the record when it is missing or git ignores it, and ``inputs``, what of the config the texts depend on
    (``generated_record``), which ``doc-sync`` records with them.
    """

    regions: tuple[tuple[str, str], ...] = ()
    files: tuple[tuple[str, str], ...] = ()
    fix: str = DEFAULT_STALE_FIX
    record_fix: str = DEFAULT_STALE_FIX
    inputs: str = ""

    def body(self, kind: str) -> str | None:
        return next((body for name, body in self.regions if name == kind), None)

    def file(self, path: str) -> str | None:
        return next((text for name, text in self.files if name == path), None)

    def present_files(self, visible: Collection[str]) -> tuple[tuple[str, str], ...]:
        """The generated files git sees (``visible``: ``RepoFiles.files``). A generated file is optional, so one
        that is not there is checked by neither ``doc-check`` nor ``doc-sync --check``; once there, it must be current.
        """
        return tuple((rel, text) for rel, text in self.files if rel in visible)


def wrap(kind: str, body: str) -> str:
    """``body`` between the markers of ``kind``, with a final newline."""
    return f"<!-- {MARKER_PREFIX}begin {kind} -->\n{body}\n<!-- {MARKER_PREFIX}end {kind} -->\n"


def state(region: Region, generated: Generated) -> RegionState | None:
    """Whether the region holds what is generated for its kind; None when nothing is generated for it."""
    body = generated.body(region.kind)
    return None if body is None else compare(region, body)


def compare(region: Region, body: str) -> RegionState:
    return "ok" if same_lines(region.body, body) else "stale"


def same_lines(first: str, second: str) -> bool:
    """Whether two bodies hold the same lines, blank lines aside."""
    return region_text(first) == region_text(second)


def region_text(body: str) -> str:
    """A body as ``same_lines`` compares it: its lines without blank lines or trailing spaces."""
    return "\n".join(line.rstrip() for line in body.split("\n") if line.strip())


def file_text(data: bytes) -> str | None:
    """A generated file as ``same_file`` compares it: its text with LF line ends; None when it is not UTF-8."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def same_file(data: bytes, expected: str) -> bool:
    """Whether a generated file holds ``expected``, line ends aside; one rule for ``doc-check`` and ``doc-sync``."""
    return file_text(data) == expected


def marker_from_html(content: str, line: int, *, level: int) -> Marker | None:
    """The marker an HTML block is, or None when the block is anything else: a
    marker is ``begin`` or ``end``, shares its block with nothing else, starts
    its line and sits outside lists and quotes (``level`` is the block's
    nesting); anything else that looks like one is ordinary HTML.
    """
    text = content.strip()
    if level or not content.startswith("<") or "\n" in text or not (text.startswith("<!--") and text.endswith("-->")):
        return None
    words = text[4:-3].split()
    if not words or not words[0].startswith(MARKER_PREFIX):
        return None
    verb = words[0].removeprefix(MARKER_PREFIX)
    if verb not in ("begin", "end"):
        return None
    name = words[1] if len(words) > 1 else ""
    return Marker(verb, name, tuple(words[2:]), line)


def misplaced_marker_lines(content: str, line: int) -> tuple[int, ...]:
    """The lines of an HTML block that is no marker but holds a ``begin`` or
    ``end`` comment of its own line, which is not read as one.
    """
    return tuple(line + offset for offset, text in enumerate(content.split("\n")) if _MARKER_LINE.match(text))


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
            (
                f"stack-intel {_version()} knows: {', '.join(KINDS)}; a newer stack-intel may know `{marker.name}`. "
                "Upgrade stack-intel, or change the kind"
            ),
        )
    unknown = [word for word in marker.args if word.partition("=")[0] not in kind.arguments]
    if unknown:
        accepted = ", ".join(kind.arguments) or "no arguments"
        return (
            f"unknown argument {unknown[0]!r} for region kind {marker.name!r}",
            f"remove it; {marker.name} takes {accepted}",
        )
    return _argument_problem(marker, kind)


def _argument_problem(marker: Marker, kind: Kind) -> tuple[str, str] | None:
    keys = [word.partition("=")[0] for word in marker.args]
    for word in marker.args:
        if not word.partition("=")[2]:
            return (
                f"argument {word!r} for region kind {marker.name!r} has no value",
                f"write `{word.rstrip('=')}=<value>`",
            )
    if repeated := next((key for key in keys if keys.count(key) > 1), None):
        return f"argument {repeated!r} is given twice for region kind {marker.name!r}", f"keep one {repeated}="
    if missing := next((key for key in kind.required if key not in keys), None):
        return (
            f"region kind {marker.name!r} needs {missing}=",
            f"write `<!-- {MARKER_PREFIX}begin {marker.name} {missing}=<value> -->`",
        )
    if kind.check is not None and (problem := kind.check(options(marker.args))):
        return f"invalid argument for region kind {marker.name!r}: {problem}", problem
    return None


def _misplaced_hint(misplaced: Sequence[int]) -> str:
    if not misplaced:
        return ""
    return (
        f"; the marker at line {misplaced[0]} is inside an HTML block, list or quote and is not read: "
        "put the marker on its own line with a blank line before it"
    )


def find_regions(
    markers: Sequence[Marker], lines: Sequence[str], misplaced: Sequence[int] = ()
) -> tuple[tuple[Region, ...], tuple[RegionProblem, ...]]:
    """Pair ``markers`` into regions of the document whose lines are ``lines``.
    A pair with any problem is no region; each problem is reported once.
    ``misplaced`` are the lines of marker comments that sit inside an HTML block, a list or a
    quote and so are not markers; an unpaired marker's fix points at them.
    """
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
        if marker.verb == "begin":
            if opened is None:
                opened, depth, broken = marker, 1, False
                if problem := _begin_problem(marker):
                    report(marker.line, *problem)
            else:
                depth += 1
                if not broken:
                    report(
                        marker.line,
                        (
                            f"a {marker.name!r} region starts inside the {opened.name!r} region opened at line "
                            f"{opened.line}; "
                            "regions do not nest"
                        ),
                        (
                            f"close the region at line {opened.line} with `<!-- {MARKER_PREFIX}end {opened.name} "
                            "-->` first"
                        ),
                    )
        else:
            if opened is None:
                problems.append(
                    RegionProblem(
                        marker.line,
                        f"the end marker for {marker.name!r} has no begin marker",
                        f"add `<!-- {MARKER_PREFIX}begin {marker.name} -->` before it, or delete the marker"
                        + _misplaced_hint(misplaced),
                    )
                )
                continue
            depth -= 1
            if depth:
                continue
            if marker.args and not broken:
                report(
                    marker.line,
                    f"the end marker for {marker.name!r} takes only the kind",
                    f"write `<!-- {MARKER_PREFIX}end {opened.name} -->`",
                )
            if marker.name != opened.name and not broken:
                report(
                    marker.line,
                    (
                        f"the end marker names {marker.name!r}, but the region opened at line {opened.line} is "
                        f"{opened.name!r}"
                    ),
                    f"write `<!-- {MARKER_PREFIX}end {opened.name} -->`",
                )
            if not broken:
                body = "\n".join(lines[opened.line : marker.line - 1])
                regions.append(Region(opened.name, opened.args, opened.line, marker.line, body))
            opened = None
    if opened is not None:
        problems.append(
            RegionProblem(
                opened.line,
                f"the {opened.name!r} region is never closed",
                f"add `<!-- {MARKER_PREFIX}end {opened.name} -->` after its text" + _misplaced_hint(misplaced),
            )
        )
    return tuple(regions), tuple(problems)
