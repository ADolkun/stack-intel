from __future__ import annotations

import io
import json
import os
import shutil
import sys
from collections.abc import Callable
from typing import TextIO, cast

import pytest

from stack_intel.terminal import EscapingStream, printable, printable_lines, progress


class RecordingStream:
    def __init__(self, events: list[str], name: str, *, tty: bool = False) -> None:
        self.events = events
        self.name = name
        self.tty = tty
        self.text = ""

    def write(self, text: str) -> int:
        self.text += text
        self.events.append(f"{self.name}.write")
        return len(text)

    def flush(self) -> None:
        self.events.append(f"{self.name}.flush")

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("a\nb", "a\\nb"),
        ("a\r\nb", "a\\r\\nb"),
        ("\t\b\f", "\\t\\b\\f"),
        ("\x1b[31mred", "\\u001b[31mred"),
        ("\x00\x0b\x1c\x7f", "\\u0000\\u000b\\u001c\\u007f"),
        ("\x85\x9b", "\\u0085\\u009b"),
        ("a\u2028b\u2029c", "a\\u2028b\\u2029c"),
    ],
)
def test_printable_escapes_every_control_character(raw: str, shown: str) -> None:
    assert printable(raw) == shown


def test_printable_leaves_ordinary_text_alone() -> None:
    text = "docs/a.md:3: broken link: ü → ⓘ • 名前 `x` \\n"
    assert printable(text) == text


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("see ##[error]x", "see ##\\u005berror]x"),
        ("##[add-mask]y", "##\\u005badd-mask]y"),
        ("::error::x", "\\u003a:error::x"),
        (" \u00a0::warning::x", " \u00a0\\u003a:warning::x"),
        ("docs/a.md:3: a::b ## [c]", "docs/a.md:3: a::b ## [c]"),
    ],
)
def test_printable_breaks_up_workflow_command_syntax(raw: str, shown: str) -> None:
    assert printable(raw) == shown


def test_printable_lines_keeps_only_the_separators_it_adds() -> None:
    assert printable_lines(["a\nb", "c"]) == "a\\nb\nc"


def test_the_stream_keeps_newline_and_tab_and_escapes_the_rest() -> None:
    target = io.StringIO()
    stream = EscapingStream(target)
    assert stream.write("a\tb\r\x1b\u2028\n") == 7
    assert target.getvalue() == "a\tb\\r\\u001b\\u2028\n"


def test_the_stream_breaks_up_workflow_commands_on_every_line() -> None:
    target = io.StringIO()
    stream = EscapingStream(target)
    stream.write("error: gone\n::error::x\n  ::stop-commands::t ##[add-mask]y")
    stream.write("\n")
    assert target.getvalue() == "error: gone\n\\u003a:error::x\n  \\u003a:stop-commands::t ##\\u005badd-mask]y\n"


def test_the_stream_reads_line_starts_across_writes() -> None:
    target = io.StringIO()
    stream = EscapingStream(target)
    for text in ("a", "::kept", "\n", "  ", "::error::x", "\n"):
        stream.write(text)
    assert target.getvalue() == "a::kept\n  \\u003a:error::x\n"


def test_the_stream_keeps_a_json_document_equal() -> None:
    document = json.dumps(
        {"text": "a\x85b\u2028c\x7f ##[error]x", "lines": ["::error::y"]}, ensure_ascii=False, indent=2
    )
    target = io.StringIO()
    EscapingStream(target).write(document)
    assert json.loads(target.getvalue()) == json.loads(document)


@pytest.mark.parametrize(
    ("pieces", "shown"),
    [
        (["#", "#[x]\n"], "##\\u005bx]\n"),
        (["##", "[x]\n"], "##\\u005bx]\n"),
        (["a #", "#", "[x]\n"], "a ##\\u005bx]\n"),
        ([":", ":error::x\n"], "\\u003a:error::x\n"),
        (["ok\n  :", ":error::x\n"], "ok\n  \\u003a:error::x\n"),
        (["a:", ":kept\n"], "a::kept\n"),
        (["#", "\n"], "#\n"),
    ],
)
def test_the_stream_reads_a_command_split_across_writes(pieces: list[str], shown: str) -> None:
    target = io.StringIO()
    stream = EscapingStream(target)
    for piece in pieces:
        stream.write(piece)
    assert target.getvalue() == shown


@pytest.mark.parametrize("tail", ["issue ##", ""])
@pytest.mark.parametrize("make", [io.StringIO, lambda: io.TextIOWrapper(io.BytesIO())])
def test_flushing_onto_a_closed_stream_is_quiet(tail: str, make: Callable[[], TextIO]) -> None:
    target = make()
    stream = EscapingStream(target)
    stream.write(tail)
    target.close()
    stream.flush()
    stream.close()


def test_a_stream_without_a_closed_attribute_is_flushed() -> None:
    class Bare:
        def __init__(self) -> None:
            self.text = ""

        def write(self, text: str) -> int:
            self.text += text
            return len(text)

        def flush(self) -> None:
            pass

    target = Bare()
    stream = EscapingStream(cast("TextIO", target))
    stream.write("issue ##")
    stream.flush()
    assert target.text == "issue ##"


def test_flush_writes_a_held_tail() -> None:
    target = io.StringIO()
    stream = EscapingStream(target)
    stream.write("issue ##")
    assert target.getvalue() == "issue "
    stream.flush()
    assert target.getvalue() == "issue ##"


def test_the_stream_exposes_the_wrapped_stream() -> None:
    target = io.StringIO()
    assert EscapingStream(target).raw is target


def test_progress_on_a_terminal_writes_a_line_then_erases_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    out = RecordingStream(events, "out")
    err = RecordingStream(events, "err", tty=True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with progress("working"):
        assert err.text == "working…"
    assert err.text == "working…\r        \r"
    assert events == ["out.flush", "err.write", "err.flush", "err.write", "err.flush"]


def test_progress_not_on_a_terminal_prints_its_line_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    out = RecordingStream(events, "out")
    err = RecordingStream(events, "err")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with progress("working"):
        assert err.text == "working…\n"
        seen = list(events)
    assert err.text == "working…\n"
    assert events == seen
    assert events[0] == "out.flush"


def test_progress_erases_its_line_when_the_block_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    out = RecordingStream(events, "out")
    err = RecordingStream(events, "err", tty=True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with pytest.raises(RuntimeError, match="boom"):
        with progress("working"):
            raise RuntimeError("boom")
    assert err.text == "working…\r        \r"


def test_progress_writes_the_erase_to_an_escaping_streams_wrapped_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    out = RecordingStream(events, "out")
    raw = RecordingStream(events, "err", tty=True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", EscapingStream(cast("TextIO", raw)))
    with progress("working"):
        assert raw.text == "working…"
    assert raw.text == "working…\r        \r"


def test_progress_escapes_the_text_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    out = RecordingStream(events, "out")
    err = RecordingStream(events, "err", tty=True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with progress("a\nb"):
        assert err.text == "a\\nb…"


def test_progress_on_a_terminal_cuts_the_line_to_the_terminal_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    out = RecordingStream(events, "out")
    err = RecordingStream(events, "err", tty=True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback: os.terminal_size((6, 24)))
    with progress("abcdefghij"):
        assert err.text == "abcde"
    assert err.text == "abcde\r     \r"
