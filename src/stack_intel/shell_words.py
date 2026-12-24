"""Shell command lines read as words, shared by the run references of ``app_runs`` and the Dockerfile stages
of ``docker_stages``: splitting a line into words and simple commands, the words that may change the shell's
directory, and repository paths joined from a directory.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Iterator, Sequence
from typing import cast

SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
SHELL_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "for", "select", "do", "done", "case", "esac"}
    | {"function"}
    | {"{", "}", "!", "time"}
)
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_PUNCTUATION = re.compile(r"[();<>|&]+")
_OPERATOR = re.compile(r"&&|\|\||;;|&>>?|[<>]+&?|[();|&]")


def repo_join(base: str | None, rel: str) -> str | None:
    """``rel`` under the repository directory ``base``; None for an absolute path, a variable or one above
    the repository.
    """
    if base is None or not rel or rel.startswith("/") or "$" in rel or "~" in rel or "*" in rel:
        return None
    joined = posixpath.normpath(posixpath.join(base, rel)) if base else posixpath.normpath(rel)
    if joined == ".":
        return ""
    return None if joined.startswith("..") else joined


def shell_tokens(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return command.split()
    # shlex joins a run of punctuation into one token (`);`, `)&&`); a separator is each operator in it.
    return [
        part for token in tokens for part in (_OPERATOR.findall(token) if _PUNCTUATION.fullmatch(token) else [token])
    ]


def command_items(tokens: Sequence[str]) -> list[list[str] | str]:
    """``tokens`` as simple commands (lists of words) and the separators between them."""
    items: list[list[str] | str] = []
    for token in tokens:
        if token in SEPARATORS or token == ";;":  # noqa: S105 -- a shell word
            items.append(token)
        elif items and isinstance(items[-1], list):
            items[-1].append(token)
        else:
            items.append([token])
    return items


def changes_directory(words: Sequence[str]) -> bool:
    """Whether a simple command may change the shell's directory: ``cd``, ``pushd``, ``popd``, ``builtin cd``,
    ``eval``, or a ``source`` or ``.`` of anything but a virtualenv's ``bin/activate``.
    """
    head = words[0] if words else ""
    if head in ("cd", "pushd", "popd", "eval") or (head in ("builtin", "command") and words[1:2] == ["cd"]):
        return True
    activate = len(words) > 1 and posixpath.basename(words[1]) == "activate" and words[1].endswith("bin/activate")
    return head in ("source", ".") and not activate


def logical_lines(text: str, comment: tuple[str, ...] = ("#",)) -> Iterator[tuple[tuple[int, ...], str]]:
    """Lines joined over a trailing backslash, each with the lines it spans; comment and blank lines dropped."""
    pending: list[str] = []
    numbers: list[int] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.lower().startswith(comment) or (not stripped and not pending):
            continue
        numbers.append(number)
        if stripped.endswith("\\"):
            pending.append(stripped[:-1])
            continue
        pending.append(stripped)
        yield tuple(numbers), " ".join(pending)
        pending, numbers = cast("list[str]", []), cast("list[int]", [])
    if pending:
        yield tuple(numbers), " ".join(pending)


def option_table(flags: str, valued: str) -> dict[str, int]:
    """Each option of a command and the number of values it takes."""
    return {**dict.fromkeys(flags.split(), 0), **dict.fromkeys(valued.split(), 1)}


def read_options(words: Sequence[str], at: int, table: dict[str, int], *, ends: bool = False) -> tuple[int, str | None]:
    """Where the options from ``words[at]`` on end, reading each with ``table``, and the first option it does
    not hold (None when every one is held). With ``ends``, a ``--`` ends them.
    """
    while at < len(words) and words[at].startswith("-"):
        if ends and words[at] == "--":
            return at + 1, None
        option, equals, _ = words[at].partition("=")
        values = table.get(option)
        if values is None or (equals and not values):
            return at, option
        at += 1 + (values if not equals else 0)
    return at, None


def python_m(words: Sequence[str]) -> bool:
    return len(words) == 2 and PYTHON.fullmatch(posixpath.basename(words[0])) is not None and words[1] == "-m"
