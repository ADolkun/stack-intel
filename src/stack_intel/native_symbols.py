"""Rust and Go source read without a compiler: the code a file holds once its
comments are gone, and the names it defines.

Each language has a small lexer. Comments go, literals stay (a name inside a
string constant counts, as it does for Python's ``ast`` words), and a Rust
``'a`` is a lifetime unless one character or escape and a closing ``'``
follow. The comment before a Go ``import "C"`` is C code (cgo), so it stays.
A file the lexer cannot read (an unterminated comment or string) has no
tokens (``lex`` is None): its words are every word of the file, and it
defines nothing.

Definitions come from one walk over the tokens with brace depth tracked. The
docs check only proves names with them (``NativeIndex``): macros, derives,
outside traits and generated code define names no file shows, so in a
repository with Rust or Go a name nothing defines or uses is never a finding.

Functions are pure over ``(rel, text)`` or a ``Lexed``, so their results can
be kept per file content.
"""

from __future__ import annotations

import bisect
import posixpath
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType
from typing import NamedTuple

from stack_intel.symbol_row import SymbolRow

RUST_SUFFIX = ".rs"
GO_SUFFIX = ".go"


class _LexError(ValueError):
    pass


class Token(NamedTuple):
    """``kind``: ``ident``, ``punct``, ``lit`` (a string, char or number) or
    ``life`` (a Rust lifetime or label). ``newline``: in Go, a line break separates
    it from the token before.
    """

    kind: str
    text: str
    start: int
    newline: bool


# Each match is one token or comment with the whitespace before it. Every character but
# trailing whitespace is in some match, so `finditer` skips nothing.
_RUST_TOKEN = re.compile(
    r"""
    \s*(?:
      (?P<line>//[^\n]*)
    | (?P<block>/\*)
    | (?P<raw>(?:br|cr|r)(?P<hashes>\#*)")
    | (?P<rawid>r\#[^\W\d]\w*)
    | (?P<char>b?'(?:[^'\\\n]|\\(?:u\{[0-9A-Fa-f_]{1,8}\}|x[0-9A-Fa-f]{2}|[^\n]))')
    | (?P<life>'[^\W\d]\w*)
    | (?P<str>[bc]?"(?:[^"\\]|\\.)*")
    | (?P<ident>[^\W\d]\w*)
    | (?P<num>\d\w*)
    | (?P<punct>::|->|=>|[^\s\w])
    )
    """,
    re.VERBOSE | re.DOTALL,
)
_GO_TOKEN = re.compile(
    r"""
    \s*(?:
      (?P<line>//[^\n]*)
    | (?P<block>/\*.*?\*/)
    | (?P<open>/\*)
    | (?P<str>"(?:[^"\\\n]|\\.)*")
    | (?P<raw>`[^`]*`)
    | (?P<char>'(?:[^'\\\n]|\\[^\n][^'\n]*)')
    | (?P<ident>[^\W\d]\w*)
    | (?P<num>\d\w*)
    | (?P<punct>[^\s\w])
    )
    """,
    re.VERBOSE | re.DOTALL,
)
_RUST_BLOCK_EDGE = re.compile(r"/\*|\*/")
_QUOTES = frozenset({'"', "'", "`"})
_TOKEN_KINDS: Mapping[str, str] = MappingProxyType(
    {"rawid": "ident", "ident": "ident", "punct": "punct", "life": "life"}
)


class Lexed(NamedTuple):
    tokens: list[Token]
    # The source with every comment replaced by a space; literals and a cgo preamble kept.
    code: str
    newlines: list[int]

    def line(self, token: Token) -> int:
        return bisect.bisect_right(self.newlines, token.start) + 1


def _block_end(text: str, start: int) -> int:
    depth, pos = 1, start + 2
    while depth:
        edge = _RUST_BLOCK_EDGE.search(text, pos)
        if edge is None:
            raise _LexError("unterminated block comment")
        depth += 1 if edge.group() == "/*" else -1
        pos = edge.end()
    return pos


def _lex(text: str, rust: bool) -> Lexed:
    """One pass of ``finditer``, restarted after each Rust block comment or raw string, whose
    end no regular expression finds.
    """
    finditer = (_RUST_TOKEN if rust else _GO_TOKEN).finditer
    kinds = _TOKEN_KINDS
    tokens: list[Token] = []
    append = tokens.append
    comments: list[tuple[int, int]] = []
    # Comments since the last token start at `mark`; those before an `import` are its `preamble`.
    mark = 0
    preamble = (0, 0)
    kept: set[int] = set()
    newline = False
    pos, size = 0, len(text)
    while pos < size:
        restart = size
        for found in finditer(text, pos):
            kind = found.lastgroup
            start, end = found.span(kind)
            # Only Go reads line breaks (its automatic semicolons).
            if not rust and not newline and start > found.start() and text.find("\n", found.start(), start) >= 0:
                newline = True
            if kind == "line" or (kind == "block" and not rust):
                comments.append((start, end))
                if not rust:
                    newline = newline or "\n" in text[start:end]
                continue
            if kind == "open":
                raise _LexError("unterminated block comment")
            if rust and kind == "block":
                restart = _block_end(text, start)
                comments.append((start, restart))
                break
            if rust and kind == "raw":
                closer = '"' + (found.group("hashes") or "")
                close = text.find(closer, end)
                if close < 0:
                    raise _LexError("unterminated raw string")
                append(Token("lit", text[start : close + len(closer)], start, newline))
                newline = False
                restart = close + len(closer)
                break
            token_text = text[start + 2 : end] if kind == "rawid" else text[start:end]
            if kind == "punct" and token_text in _QUOTES:
                raise _LexError("unterminated literal")
            if not rust:
                if token_text == "import":
                    preamble = (mark, len(comments))
                elif token_text == '"C"' and tokens and tokens[-1].text == "import":
                    kept.update(range(*preamble))
                mark = len(comments)
            append(Token(kinds.get(kind, "lit"), token_text, start, newline))
            newline = False
        else:
            break
        pos = restart
    code: list[str] = []
    last = 0
    for index, (start, end) in enumerate(comments):
        if index not in kept:
            code.append(text[last:start])
            code.append(" ")
            last = end
    code.append(text[last:])
    return Lexed(tokens, "".join(code), [m.start() for m in re.finditer("\n", text)])


def lex(rel: str, text: str) -> Lexed | None:
    """The tokens and comment-free code of a Rust or Go file; None for another
    file, or one the lexer cannot read.
    """
    if not is_native_file(rel):
        return None
    try:
        return _lex(text, rel.endswith(RUST_SUFFIX))
    except _LexError:
        return None


def is_native_file(rel: str) -> bool:
    return rel.endswith((RUST_SUFFIX, GO_SUFFIX))


def tracks_rust(paths: Collection[str]) -> bool:
    return any(rel.endswith(RUST_SUFFIX) for rel in paths)


def tracks_go(paths: Collection[str]) -> bool:
    return any(rel.endswith(GO_SUFFIX) for rel in paths)


# ── Facts of one file ────────────────────────────────────────────────────


@dataclass(frozen=True)
class NativeDefinition:
    name: str
    kind: str
    container: str | None
    line: int
    scope: str


@dataclass(frozen=True)
class NativeFacts:
    """What one Rust or Go file defines; ``package``: a Go file's package clause."""

    definitions: tuple[NativeDefinition, ...] = ()
    package: str = ""

    def rows(self, rel: str) -> list[SymbolRow]:
        language = "rust" if rel.endswith(RUST_SUFFIX) else "go"
        return [SymbolRow(d.name, d.kind, d.container, rel, d.line, language, d.scope) for d in self.definitions]


NATIVE_LANGUAGES = frozenset({"rust", "go"})


def facts_of(rel: str, lexed: Lexed | None) -> NativeFacts:
    if lexed is None:
        return NativeFacts()
    return _RustWalk(lexed).facts() if rel.endswith(RUST_SUFFIX) else _GoWalk(lexed).facts()


def native_facts(rel: str, text: str) -> NativeFacts:
    return facts_of(rel, lex(rel, text))


def _matching(tokens: Sequence[Token], start: int) -> int:
    """The index of the bracket closing ``tokens[start]``; past the end when unbalanced."""
    depth = 0
    for index in range(start, len(tokens)):
        token = tokens[index]
        if token.kind != "punct":
            continue
        if token.text in "([{":
            depth += 1
        elif token.text in ")]}":
            depth -= 1
            if depth == 0:
                return index
    return len(tokens)


def _is(tokens: Sequence[Token], index: int, text: str) -> bool:
    return index < len(tokens) and tokens[index].text == text and tokens[index].kind in ("punct", "ident")


def _ident(tokens: Sequence[Token], index: int) -> str | None:
    return tokens[index].text if index < len(tokens) and tokens[index].kind == "ident" else None


# ── Rust ─────────────────────────────────────────────────────────────────

_IMPL_FOLLOWS = frozenset({"}", ";", "{", "]", "unsafe", "default"})
_CONST_NOT_NAMES = frozenset({"fn", "unsafe", "async", "extern", "_"})
RUST_PATH_ANCHORS = ("crate", "self", "super")


class _Frame:
    __slots__ = ("expect", "kind", "name")

    def __init__(self, kind: str, name: str | None = None, *, expect: bool = False) -> None:
        self.kind = kind
        self.name = name
        self.expect = expect


class _RustWalk:
    def __init__(self, lexed: Lexed) -> None:
        self.lexed = lexed
        self.tokens = lexed.tokens
        self.definitions: list[NativeDefinition] = []
        # Open brackets, each with the frame a `{` opened and whether a fn body encloses it.
        self.stack: list[tuple[str, _Frame | None, bool]] = []
        self.root = _Frame("mod")
        self.pending: _Frame | None = None
        self.pending_depth = 0

    def facts(self) -> NativeFacts:
        tokens = self.tokens
        index = 0
        while index < len(tokens):
            index = self._step(index)
        return NativeFacts(definitions=tuple(self.definitions))

    @property
    def _frame(self) -> _Frame | None:
        """The frame whose items sit directly here; None inside parentheses or brackets."""
        if not self.stack:
            return self.root
        return self.stack[-1][1]

    @property
    def _local(self) -> bool:
        return bool(self.stack) and self.stack[-1][2]

    def _define(self, index: int, kind: str, *, member: bool = False) -> None:
        token = self.tokens[index]
        frame = self._frame
        container = frame.name if member and frame is not None and frame.kind in ("impl", "trait") else None
        scope = "class" if container is not None else ("local" if self._local else "module")
        self.definitions.append(NativeDefinition(token.text, kind, container, self.lexed.line(token), scope))

    def _expect_frame(self, frame: _Frame) -> None:
        self.pending = frame
        self.pending_depth = len(self.stack)

    def _step(self, index: int) -> int:
        tokens = self.tokens
        token = tokens[index]
        if token.kind == "punct":
            return self._punct(index)
        if token.kind != "ident":
            return index + 1
        frame = self._frame
        text = token.text
        previous = tokens[index - 1].text if index else None
        if frame is not None and frame.kind == "enum" and frame.expect:
            frame.expect = False
            self.definitions.append(NativeDefinition(text, "variant", frame.name, self.lexed.line(token), "class"))
            return index + 1
        name = _ident(tokens, index + 1)
        if text == "fn" and name is not None:
            member = frame is not None and frame.kind in ("impl", "trait")
            self._define(index + 1, "method" if member else "function", member=True)
            self._expect_frame(_Frame("fn"))
            return index + 2
        if text in ("struct", "enum", "trait", "union") and name is not None:
            if text == "union" and not (_is(tokens, index + 2, "{") or _is(tokens, index + 2, "<")):
                return index + 1
            self._define(index + 1, text)
            frame_kind = {"enum": "enum", "trait": "trait"}.get(text, "other")
            self._expect_frame(_Frame(frame_kind, name, expect=text == "enum"))
            return index + 2
        if text == "type" and name is not None:
            self._define(index + 1, "type", member=True)
            return index + 2
        if text == "const" and name is not None and name not in _CONST_NOT_NAMES:
            self._define(index + 1, "constant", member=True)
            return index + 2
        if text == "static":
            at = index + 2 if name == "mut" else index + 1
            if _ident(tokens, at) is not None:
                self._define(at, "static")
                return at + 1
            return index + 1
        if text == "mod" and name is not None:
            self._module(index + 1)
            return index + 2
        if text == "macro_rules" and _is(tokens, index + 1, "!") and _ident(tokens, index + 2) is not None:
            self._define(index + 2, "macro")
            body = index + 3
            if body < len(tokens) and tokens[body].text in "([{":
                return _matching(tokens, body) + 1
            return index + 3
        if text == "impl" and (previous is None or previous in _IMPL_FOLLOWS):
            return self._impl(index)
        return index + 1

    def _module(self, index: int) -> None:
        self._define(index, "module")
        if _is(self.tokens, index + 1, "{"):
            self._expect_frame(_Frame("mod", self.tokens[index].text))

    def _punct(self, index: int) -> int:
        tokens = self.tokens
        text = tokens[index].text
        if text in ("(", "[", "{"):
            frame: _Frame | None = None
            local = self._local
            if text == "{":
                if self.pending is not None and len(self.stack) == self.pending_depth:
                    frame = self.pending
                else:
                    frame = _Frame("block")
                self.pending = None
                local = local or frame.kind == "fn"
            self.stack.append((text, frame, local))
            return index + 1
        if text in (")", "]", "}"):
            if self.stack:
                self.stack.pop()
            if text == "}":
                if self.pending is not None and len(self.stack) < self.pending_depth:
                    self.pending = None
            return index + 1
        if text == ";":
            if self.pending is not None and len(self.stack) == self.pending_depth:
                self.pending = None
            return index + 1
        if text == ",":
            frame = self._frame
            if frame is not None and frame.kind == "enum":
                frame.expect = True
            return index + 1
        if text == "#":
            inner = _is(tokens, index + 1, "!")
            bracket = index + 2 if inner else index + 1
            if not _is(tokens, bracket, "["):
                return index + 1
            return _matching(tokens, bracket) + 1
        return index + 1

    def _impl(self, index: int) -> int:
        """Where the ``impl`` block's body starts, with its self type as the frame's name:
        the last name outside angle brackets before the body, after ``for`` when there is one.
        """
        tokens = self.tokens
        at = index + 1
        depth = 0
        self_name = None
        while at < len(tokens):
            token = tokens[at]
            if depth == 0 and (token.text in ("{", ";") or (token.kind == "ident" and token.text == "where")):
                break
            if token.text == "<":
                depth += 1
            elif token.text == ">":
                depth -= 1
            elif depth == 0 and token.kind == "ident" and token.text not in _TYPE_KEYWORDS:
                self_name = token.text
            elif depth == 0 and token.kind == "ident" and token.text == "for":
                self_name = None
            at += 1
        if self_name is not None:
            self._expect_frame(_Frame("impl", self_name))
        return max(at, index + 1)


_TYPE_KEYWORDS = frozenset({"dyn", "mut", "const", "unsafe", "for", "where", "impl"})


# ── Go ───────────────────────────────────────────────────────────────────


class _GoWalk:
    def __init__(self, lexed: Lexed) -> None:
        self.lexed = lexed
        self.tokens = lexed.tokens
        self.definitions: list[NativeDefinition] = []
        self.package = ""

    def facts(self) -> NativeFacts:
        depth = 0
        for index, token in enumerate(self.tokens):
            if token.kind == "punct":
                if token.text in "([{":
                    depth += 1
                elif token.text in ")]}":
                    depth -= 1
                continue
            if token.kind != "ident":
                continue
            if depth == 0:
                if token.text == "package" and (name := _ident(self.tokens, index + 1)) is not None:
                    self.package = name
                elif token.text == "func":
                    self._func(index + 1)
                elif token.text == "type":
                    self._specs(index + 1, self._type)
                elif token.text in ("var", "const"):
                    kind = "variable" if token.text == "var" else "constant"
                    self._specs(index + 1, partial(self._values, kind=kind))
        return NativeFacts(definitions=tuple(self.definitions), package=self.package)

    def _define(self, index: int, kind: str, container: str | None = None) -> None:
        token = self.tokens[index]
        if token.text == "_":
            return
        scope = "class" if container is not None else "module"
        self.definitions.append(NativeDefinition(token.text, kind, container, self.lexed.line(token), scope))

    def _bracket(self, index: int, opening: bool) -> bool:
        token = self.tokens[index]
        return token.kind == "punct" and token.text in ("([{" if opening else ")]}")

    def _lines(self, start: int, end: int) -> list[list[int]]:
        """The token indexes of each line between two brackets, each bracketed
        group reduced to its opening bracket. A line break or ``;`` outside
        nested brackets ends a line, as Go's automatic semicolons do.
        """
        lines: list[list[int]] = []
        current: list[int] = []
        depth = 0
        for index in range(start, end):
            token = self.tokens[index]
            if depth == 0 and (token.newline or token.text == ";") and current:
                lines.append(current)
                current = []
            if self._bracket(index, opening=True):
                if depth == 0:
                    current.append(index)
                depth += 1
            elif self._bracket(index, opening=False):
                depth -= 1
            elif depth == 0 and token.text != ";":
                current.append(index)
        if current:
            lines.append(current)
        return lines

    def _specs(self, index: int, spec: Callable[[int], None]) -> None:
        """One declaration, or each line of a parenthesized group of them."""
        if not _is(self.tokens, index, "("):
            spec(index)
            return
        for line in self._lines(index + 1, _matching(self.tokens, index)):
            spec(line[0])

    def _func(self, index: int) -> None:
        tokens = self.tokens
        if not _is(tokens, index, "("):
            if _ident(tokens, index) is not None:
                self._define(index, "function")
            return
        end = _matching(tokens, index)
        receiver = [at for line in self._lines(index + 1, end) for at in line if tokens[at].kind == "ident"]
        if receiver and _ident(tokens, end + 1) is not None:
            self._define(end + 1, "method", tokens[receiver[-1]].text)

    def _values(self, index: int, kind: str) -> None:
        tokens = self.tokens
        while _ident(tokens, index) is not None:
            self._define(index, kind)
            if not _is(tokens, index + 1, ","):
                return
            index += 2

    def _type(self, index: int) -> None:
        tokens = self.tokens
        name = _ident(tokens, index)
        if name is None:
            return
        at = index + 1
        if _is(tokens, at, "="):
            self._define(index, "type")
            return
        if _is(tokens, at, "["):
            at = _matching(tokens, at) + 1
        shape = _ident(tokens, at)
        if shape in ("struct", "interface") and _is(tokens, at + 1, "{"):
            self._define(index, shape)
            body = at + 1
            lines = self._lines(body + 1, _matching(tokens, body))
            if shape == "struct":
                self._fields(name, lines)
            else:
                self._methods(name, lines)
            return
        self._define(index, "type")

    def _embedded(self, line: Sequence[int]) -> bool:
        """``T``, ``*T``, ``pkg.T`` or ``T[P]``, with an optional tag: an embedded field, which names no field."""
        tokens = self.tokens
        core = [tokens[at] for at in line]
        if core and core[-1].kind == "lit":
            core.pop()
        if core and core[0].text == "*":
            core = core[1:]
        if core and core[-1].text == "[":
            core.pop()
        if len(core) == 1:
            return core[0].kind == "ident"
        return len(core) == 3 and core[0].kind == "ident" and core[1].text == "." and core[2].kind == "ident"

    def _fields(self, owner: str, lines: Sequence[Sequence[int]]) -> None:
        tokens = self.tokens
        for line in lines:
            if self._embedded(line):
                continue
            position = 0
            while position < len(line) and tokens[line[position]].kind == "ident":
                self._define(line[position], "field", owner)
                if position + 1 < len(line) and tokens[line[position + 1]].text == ",":
                    position += 2
                else:
                    break

    def _methods(self, owner: str, lines: Sequence[Sequence[int]]) -> None:
        tokens = self.tokens
        for line in lines:
            if len(line) >= 2 and tokens[line[0]].kind == "ident" and tokens[line[1]].text == "(":
                self._define(line[0], "method", owner)


# ── The repository's index ───────────────────────────────────────────────

_RUST_TYPE_KINDS = frozenset({"struct", "enum", "union", "trait", "type"})
_GO_TYPE_KINDS = frozenset({"struct", "interface", "type"})


@dataclass(frozen=True)
class NativeIndex:
    """The Rust and Go definitions of a repository. ``types``: its top-level Rust and Go
    types; ``go_packages``: each Go package by its clause and its directory's name;
    ``go_file_packages``: those two names of each Go file.
    """

    rows: tuple[SymbolRow, ...] = ()
    types: frozenset[str] = frozenset()
    go_packages: frozenset[str] = frozenset()
    go_file_packages: Mapping[str, frozenset[str]] = MappingProxyType({})


NO_NATIVE = NativeIndex()


def go_package_dirs(tracked: Collection[str]) -> frozenset[str]:
    """The directories that hold a tracked ``.go`` file."""
    return frozenset(posixpath.dirname(rel) for rel in tracked if rel.endswith(GO_SUFFIX))


def native_index(facts: Mapping[str, NativeFacts]) -> NativeIndex:
    rows: list[SymbolRow] = []
    types: set[str] = set()
    go_file_packages: dict[str, frozenset[str]] = {}
    for rel in sorted(facts):
        found = facts[rel]
        rows.extend(found.rows(rel))
        kinds = _RUST_TYPE_KINDS if rel.endswith(RUST_SUFFIX) else _GO_TYPE_KINDS
        types.update(d.name for d in found.definitions if d.kind in kinds and d.container is None)
        if rel.endswith(GO_SUFFIX):
            directory = posixpath.dirname(rel)
            go_file_packages[rel] = frozenset(name for name in (found.package, posixpath.basename(directory)) if name)
    return NativeIndex(
        rows=tuple(rows),
        types=frozenset(types),
        go_packages=frozenset(name for names in go_file_packages.values() for name in names),
        go_file_packages=MappingProxyType(go_file_packages),
    )
