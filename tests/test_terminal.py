from __future__ import annotations

import io
import json

import pytest

from stack_intel.terminal import EscapingStream, printable, printable_lines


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


def test_printable_lines_keeps_only_the_separators_it_adds() -> None:
    assert printable_lines(["a\nb", "c"]) == "a\\nb\nc"


def test_the_stream_keeps_newline_and_tab_and_escapes_the_rest() -> None:
    target = io.StringIO()
    stream = EscapingStream(target)
    assert stream.write("a\tb\r\x1b\u2028\n") == 7
    assert target.getvalue() == "a\tb\\r\\u001b\\u2028\n"


def test_the_stream_keeps_a_json_document_equal() -> None:
    document = json.dumps({"text": "a\x85b\u2028c\x7f"}, ensure_ascii=False)
    target = io.StringIO()
    EscapingStream(target).write(document)
    assert json.loads(target.getvalue()) == json.loads(document)
