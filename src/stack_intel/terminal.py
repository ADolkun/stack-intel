"""What the command line prints, made inert for terminals and CI log readers.

Output quotes repository text (doc links, file names, route paths, messages),
which a pull request controls. A line break in it would start an output line
of its own, which a CI runner reads as a command (GitHub's ``::error``,
``::add-mask::``, ``::stop-commands::``), and other control characters move
the cursor or rewrite what a terminal shows.

``printable`` renders one output line: every C0 and C1 control character, DEL
and the Unicode line and paragraph separators become JSON-style escapes
(``\\n``, ``\\u001b``, ``\\u2028``), so the line stays one line. Each text
renderer applies it to the lines it builds from repository text, before it
joins them. ``EscapingStream`` wraps the command line's standard output and
error and escapes the same characters except newline and tab, so text no
renderer passed through ``printable`` (an error message, a traceback) is
inert too. Both also break up the two command syntaxes GitHub's runner reads:
``::`` at the start of a line, after any whitespace (the runner trims it), and
the legacy ``##[``, which it finds anywhere in a line. The escapes are JSON's
own, so a JSON document keeps its meaning.
"""

from __future__ import annotations

import io
import re
import shutil
import sys
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from typing import TextIO, override

_LINE_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_STREAM_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
_SHORT_ESCAPES = {"\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}
_COMMAND_START = re.compile(r"^([^\S\n]*):(?=:)", re.MULTILINE)
_LEGACY_COMMAND = "##["
_LEGACY_COMMAND_ESCAPED = "##\\u005b"


def _escape(match: re.Match[str]) -> str:
    char = match.group()
    return _SHORT_ESCAPES.get(char) or f"\\u{ord(char):04x}"


def _escape_colon(match: re.Match[str]) -> str:
    return f"{match.group(1)}\\u003a"


def printable(line: str) -> str:
    line = _LINE_CONTROLS.sub(_escape, line).replace(_LEGACY_COMMAND, _LEGACY_COMMAND_ESCAPED)
    return _COMMAND_START.sub(_escape_colon, line)


def printable_lines(lines: Iterable[str]) -> str:
    return "\n".join(printable(line) for line in lines)


@contextmanager
def progress(text: str) -> Generator[None]:
    """Show one progress line on standard error while the block runs: erased when it ends on a terminal, else
    printed once at the start.
    """
    sys.stdout.flush()
    if sys.stderr.isatty():
        stream = sys.stderr.raw if isinstance(sys.stderr, EscapingStream) else sys.stderr
        line = (printable(text) + "…")[: shutil.get_terminal_size((80, 24)).columns - 1]
        stream.write(line)
        stream.flush()
        try:
            yield
        finally:
            stream.write("\r" + " " * len(line) + "\r")
            stream.flush()
    else:
        print(text + "…", file=sys.stderr, flush=True)
        yield


class EscapingStream(io.TextIOBase):
    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        # Whether the physical line written so far is only whitespace, so a
        # write that continues it can still put `::` where the runner reads it.
        self._line_blank = True
        # A tail the next write could complete into `##[` or a line-start `::`
        # (`print` writes the text and its line end apart; callers write pieces).
        self._held = ""

    @override
    def write(self, text: str) -> int:
        data = self._held + text
        cut = len(data) - self._undecided(data)
        self._held = data[cut:]
        self._emit(data[:cut])
        return len(text)

    @property
    def raw(self) -> TextIO:
        return self._stream

    @override
    def flush(self) -> None:
        held, self._held = self._held, ""
        # IOBase's finalizer flushes too, and by then the wrapped stream may be closed.
        if getattr(self._stream, "closed", False):
            return
        self._emit(held)
        self._stream.flush()

    def _undecided(self, data: str) -> int:
        hashes = len(data) - len(data.rstrip("#"))
        if hashes:
            return min(hashes, 2)
        line = data.rpartition("\n")[2]
        if line.endswith(":") and not line[:-1].strip() and ("\n" in data or self._line_blank):
            return 1
        return 0

    def _emit(self, text: str) -> None:
        if not text:
            return
        escaped = _STREAM_CONTROLS.sub(_escape, text).replace(_LEGACY_COMMAND, _LEGACY_COMMAND_ESCAPED)
        escaped = _COMMAND_START.sub(self._escape_command_start, escaped)
        self._stream.write(escaped)
        self._line_blank = ("\n" in escaped or self._line_blank) and not escaped.rpartition("\n")[2].strip()

    def _escape_command_start(self, match: re.Match[str]) -> str:
        if match.start() == 0 and not self._line_blank:
            return match.group()
        return _escape_colon(match)

    @override
    def writable(self) -> bool:
        return True

    @override
    def isatty(self) -> bool:
        return self._stream.isatty()

    @override
    def fileno(self) -> int:
        return self._stream.fileno()
