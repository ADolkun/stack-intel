"""C and C++ source with its comments removed, for the identifier words of the docs check.

One regular expression finds every comment and literal from the left, so a
``//`` or ``/*`` inside a string or character literal is no comment, and a
quote inside a comment opens no string. Comments become a space; literals stay,
as they do for Python, Rust and Go: ``#include "scandir.h"`` names
``scandir``. A string or character literal ends at its line, so a quote the
expression cannot pair (a C++14 digit separator, an apostrophe in an
``#error``) leaves the rest of the file as code. An unterminated block
comment or raw string runs to the end of the file, as a compiler reads it,
so no stray ``/*`` makes the scan start over.
"""

from __future__ import annotations

import re

C_SUFFIXES: tuple[str, ...] = (".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".inl")

_COMMENT_OR_LITERAL = re.compile(
    r"""
      (?P<line>//(?:[^\n\\]|\\.)*)
    | (?P<block>/\*.*?(?:\*/|\Z))
    | (?<!\w)(?:u8|[uUL])?R"(?P<delim>[^()\\\s"]{0,16})\(.*?(?:\)(?P=delim)"|\Z)
    | "(?:[^"\\\n]|\\.)*"
    | '(?:[^'\\\n]|\\.)*'
    """,
    re.VERBOSE | re.DOTALL,
)


def is_c_file(rel: str) -> bool:
    return rel.endswith(C_SUFFIXES)


def _replace(match: re.Match[str]) -> str:
    return " " if match.lastgroup in ("line", "block") else match.group()


def without_comments(text: str) -> str:
    return _COMMENT_OR_LITERAL.sub(_replace, text)
