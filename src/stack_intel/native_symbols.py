"""Rust and Go source read without a compiler: the code a file holds once its
comments are gone, the names it defines, and what may give a type members that
no definition in the repository shows.

Each language has a small lexer. Comments go, literals stay (a name inside a
string constant counts, as it does for Python's ``ast`` words), and a Rust
``'a`` is a lifetime unless one character or escape and a closing ``'``
follow. A file the lexer cannot read (an unterminated comment or string) has
no code text (``code_text`` is None), so its words fall back to every word
of the file, and its facts are ``OPAQUE``: no definitions, and every type of
its language is treated as open.

Definitions come from one walk over the comment-free tokens with brace depth
tracked. Only what decides a verdict is modelled: a ``Type::member`` or
``Type.Member`` mention fails only for a type whose members the repository
shows in full (``NativeIndex.open``), and a member any Rust type has, or one
a standard or serde derive adds, passes (``NativeIndex.members``).

Functions are pure over ``(rel, text)``, so their results can be kept per
file content (``NATIVE_FACTS``).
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

from stack_intel.doc_report import SymbolRow
from stack_intel.fact_store import Fact

RUST_SUFFIX = ".rs"
GO_SUFFIX = ".go"


class _LexError(ValueError):
    pass


class Token(NamedTuple):
    """``kind``: ``ident``, ``punct``, ``lit`` (a string, char or number) or
    ``life`` (a Rust lifetime or label). ``newline``: a line break separates it
    from the token before."""

    kind: str
    text: str
    start: int
    newline: bool


_RUST_TOKEN = re.compile(
    r"""
      (?P<space>\s+)
    | (?P<line>//[^\n]*)
    | (?P<block>/\*)
    | (?P<raw>(?:br|cr|r)(?P<hashes>\#*)")
    | (?P<rawid>r\#[^\W\d]\w*)
    | (?P<char>b?'(?:[^'\\\n]|\\(?:u\{[0-9A-Fa-f_]{1,8}\}|x[0-9A-Fa-f]{2}|[^\n]))')
    | (?P<life>'[^\W\d]\w*)
    | (?P<str>[bc]?"(?:[^"\\]|\\.)*")
    | (?P<ident>[^\W\d]\w*)
    | (?P<num>\d\w*)
    | (?P<punct>::|->|=>|[^\s\w])
    """,
    re.VERBOSE | re.DOTALL,
)
_GO_TOKEN = re.compile(
    r"""
      (?P<space>\s+)
    | (?P<line>//[^\n]*)
    | (?P<block>/\*)
    | (?P<str>"(?:[^"\\\n]|\\.)*")
    | (?P<raw>`[^`]*`)
    | (?P<char>'(?:[^'\\\n]|\\[^\n][^'\n]*)')
    | (?P<ident>[^\W\d]\w*)
    | (?P<num>\d\w*)
    | (?P<punct>[^\s\w])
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
    # The source with every comment replaced by a space; literals kept.
    code: str
    newlines: list[int]

    def line(self, token: Token) -> int:
        return bisect.bisect_right(self.newlines, token.start) + 1


def _block_end(text: str, start: int, nested: bool) -> int:
    if not nested:
        end = text.find("*/", start + 2)
        if end < 0:
            raise _LexError("unterminated block comment")
        return end + 2
    depth, pos = 1, start + 2
    while depth:
        edge = _RUST_BLOCK_EDGE.search(text, pos)
        if edge is None:
            raise _LexError("unterminated block comment")
        depth += 1 if edge.group() == "/*" else -1
        pos = edge.end()
    return pos


def _lex(text: str, rust: bool) -> Lexed:
    pattern = _RUST_TOKEN if rust else _GO_TOKEN
    match = pattern.match
    tokens: list[Token] = []
    code: list[str] = []
    pos, size, newline = 0, len(text), False
    while pos < size:
        found = match(text, pos)
        assert found is not None  # every character is space, a word character or punctuation
        kind, end = found.lastgroup, found.end()
        if kind == "block":
            end = _block_end(text, pos, rust)
        if kind in ("space", "line", "block"):
            newline = newline or "\n" in text[pos:end]
            code.append(" ")
            pos = end
            continue
        if kind == "raw" and rust:
            closer = '"' + (found.group("hashes") or "")
            close = text.find(closer, end)
            if close < 0:
                raise _LexError("unterminated raw string")
            end = close + len(closer)
        elif kind == "punct" and text[pos] in _QUOTES:
            raise _LexError("unterminated literal")
        token_kind = _TOKEN_KINDS.get(kind or "", "lit")
        token_text = text[pos + 2 : end] if kind == "rawid" else text[pos:end]
        tokens.append(Token(token_kind, token_text, pos, newline))
        code.append(text[pos:end])
        newline = False
        pos = end
    return Lexed(tokens, "".join(code), [m.start() for m in re.finditer("\n", text)])


def lex(rel: str, text: str) -> Lexed | None:
    """The tokens and comment-free code of a Rust or Go file; None for another
    file, or one the lexer cannot read."""
    if not rel.endswith((RUST_SUFFIX, GO_SUFFIX)):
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
    """What one Rust or Go file defines, and what it says about members it does not define.

    ``open_types``: types that may have members no definition shows (a Rust
    derive or attribute macro outside the known ones, a Rust type alias or
    trait with supertraits; a Go embedded field or a type defined from
    another named type). ``derived``: ``(type, member)`` a known derive adds.
    ``trait_impls``: Rust ``(trait, type)`` of each ``impl Trait for Type``;
    ``blanket``: traits implemented for a generic parameter. ``macro_names``:
    capitalized names passed to a macro that may generate code. ``paths``:
    ``(root, Name)`` for a capitalized name a Rust path reaches from ``root``,
    or ``(import path, Name)`` for a Go selector on an imported package.
    ``globs``: the roots of Rust ``pub use …::*``. ``opaque``: names may come
    from where this file does not say (``include!``, a Go dot import, a file
    the lexer could not read). ``package``: a Go file's package clause."""

    definitions: tuple[NativeDefinition, ...] = ()
    open_types: tuple[str, ...] = ()
    derived: tuple[tuple[str, str], ...] = ()
    trait_impls: tuple[tuple[str, str], ...] = ()
    blanket: tuple[str, ...] = ()
    macro_names: tuple[str, ...] = ()
    paths: tuple[tuple[str, str], ...] = ()
    globs: tuple[str, ...] = ()
    opaque: bool = False
    package: str = ""

    def rows(self, rel: str) -> list[SymbolRow]:
        language = "rust" if rel.endswith(RUST_SUFFIX) else "go"
        return [SymbolRow(d.name, d.kind, d.container, rel, d.line, language, d.scope) for d in self.definitions]


OPAQUE = NativeFacts(opaque=True)
RUST_FACTS = Fact("native_symbols.rust_facts", NativeFacts)
GO_FACTS = Fact("native_symbols.go_facts", NativeFacts)


def native_facts_fact(rel: str) -> Fact:
    return RUST_FACTS if rel.endswith(RUST_SUFFIX) else GO_FACTS


def native_facts(rel: str, text: str) -> NativeFacts:
    lexed = lex(rel, text)
    if lexed is None:
        return OPAQUE
    return _RustWalk(lexed).facts() if rel.endswith(RUST_SUFFIX) else _GoWalk(lexed).facts()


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

# The members each standard or serde derive adds, with what its trait's
# blanket implementations add (`Clone` brings `ToOwned`). Any other derive may
# add anything (`thiserror::Error` adds `Display`, so `to_string`).
_DERIVED: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "Debug": ("fmt",),
        "Clone": ("clone", "clone_from", "to_owned", "clone_into"),
        "Copy": (),
        "Default": ("default",),
        "PartialEq": ("eq", "ne"),
        "Eq": (),
        "PartialOrd": ("partial_cmp", "lt", "le", "gt", "ge"),
        "Ord": ("cmp", "max", "min", "clamp"),
        "Hash": ("hash", "hash_slice"),
        "Serialize": ("serialize",),
        "Deserialize": ("deserialize",),
    }
)
# Attributes that add no member to the item they sit on.
_INERT_ATTRIBUTES = frozenset(
    "doc allow warn deny forbid expect cfg repr non_exhaustive must_use deprecated serde default "
    "automatically_derived rustfmt clippy".split()
)
# Macros that expand to an expression or a statement, never to an item.
_EXPRESSION_MACROS = frozenset(
    "assert assert_eq assert_ne debug_assert debug_assert_eq debug_assert_ne dbg eprint eprintln format "
    "format_args matches panic print println todo unimplemented unreachable vec write writeln trace debug "
    "info warn error".split()
)
_ITEM_FOLLOWS = frozenset({"}", ";", "{", "]"})
_USE_FOLLOWS = _ITEM_FOLLOWS | {"pub", ")"}
_IMPL_FOLLOWS = _ITEM_FOLLOWS | {"unsafe", "default"}
_TYPE_KEYWORDS = frozenset({"dyn", "mut", "const", "unsafe", "for", "where", "impl"})
_CONST_NOT_NAMES = frozenset({"fn", "unsafe", "async", "extern", "_"})
RUST_PATH_ANCHORS = ("crate", "self", "super")


class _Frame:
    __slots__ = ("kind", "name", "expect")

    def __init__(self, kind: str, name: str | None = None, *, expect: bool = False) -> None:
        self.kind = kind
        self.name = name
        self.expect = expect


class _RustWalk:
    def __init__(self, lexed: Lexed) -> None:
        self.lexed = lexed
        self.tokens = lexed.tokens
        self.definitions: list[NativeDefinition] = []
        self.open_types: list[str] = []
        self.derived: list[tuple[str, str]] = []
        self.trait_impls: list[tuple[str, str]] = []
        self.blanket: list[str] = []
        self.macro_names: set[str] = set()
        self.paths: set[tuple[str, str]] = set()
        self.globs: list[str] = []
        self.opaque = False
        # Open brackets, each with the frame a `{` opened and whether a fn body encloses it.
        self.stack: list[tuple[str, _Frame | None, bool]] = []
        self.root = _Frame("mod")
        self.pending: _Frame | None = None
        self.pending_depth = 0
        self.attributes: list[tuple[str, tuple[str, ...]]] = []

    def facts(self) -> NativeFacts:
        tokens = self.tokens
        index = 0
        while index < len(tokens):
            index = self._step(index)
        return NativeFacts(
            tuple(self.definitions),
            tuple(dict.fromkeys(self.open_types)),
            tuple(dict.fromkeys(self.derived)),
            tuple(dict.fromkeys(self.trait_impls)),
            tuple(dict.fromkeys(self.blanket)),
            tuple(sorted(self.macro_names)),
            tuple(sorted(self.paths)),
            tuple(dict.fromkeys(self.globs)),
            self.opaque,
        )

    @property
    def _frame(self) -> _Frame | None:
        """The frame whose items sit directly here; None inside parentheses or brackets."""
        if not self.stack:
            return self.root
        return self.stack[-1][1]

    @property
    def _local(self) -> bool:
        return bool(self.stack) and self.stack[-1][2]

    def _define(self, index: int, kind: str, *, member: bool = False) -> str:
        token = self.tokens[index]
        frame = self._frame
        container = frame.name if member and frame is not None and frame.kind in ("impl", "trait") else None
        scope = "class" if container is not None else ("local" if self._local else "module")
        self.definitions.append(NativeDefinition(token.text, kind, container, self.lexed.line(token), scope))
        return token.text

    def _expect_frame(self, frame: _Frame) -> None:
        self.pending = frame
        self.pending_depth = len(self.stack)

    def _type_attributes(self, name: str) -> None:
        for attribute, derives in self.attributes:
            if attribute == "derive":
                for derive in derives:
                    members = _DERIVED.get(derive)
                    if members is None:
                        self.open_types.append(name)
                    else:
                        self.derived.extend((name, member) for member in members)
            elif attribute.split("::", 1)[0] not in _INERT_ATTRIBUTES:
                self.open_types.append(name)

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
            self.attributes.clear()
            self._expect_frame(_Frame("fn"))
            return index + 2
        if text in ("struct", "enum", "trait", "union") and name is not None:
            if text == "union" and not (_is(tokens, index + 2, "{") or _is(tokens, index + 2, "<")):
                return index + 1
            self._define(index + 1, text)
            self._type_attributes(name)
            self.attributes.clear()
            if text == "trait" and self._has_supertraits(index + 2):
                self.open_types.append(name)
            frame_kind = {"enum": "enum", "trait": "trait"}.get(text, "other")
            self._expect_frame(_Frame(frame_kind, name, expect=text == "enum"))
            return index + 2
        if text == "type" and name is not None:
            member = frame is not None and frame.kind in ("impl", "trait")
            self._define(index + 1, "type", member=True)
            if not member:
                self.open_types.append(name)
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
            self._define(index + 1, "module")
            if _is(tokens, index + 2, "{"):
                self._expect_frame(_Frame("mod", name))
            return index + 2
        if text == "macro_rules" and _is(tokens, index + 1, "!") and _ident(tokens, index + 2) is not None:
            self._define(index + 2, "macro")
            body = index + 3
            if body < len(tokens) and tokens[body].text in "([{":
                return _matching(tokens, body) + 1
            return index + 3
        if text == "impl" and (previous is None or previous in _IMPL_FOLLOWS):
            return self._impl(index)
        if text == "use" and (previous is None or previous in _USE_FOLLOWS):
            self._use(index, public=previous in ("pub", ")"))
            return index + 1
        if _is(tokens, index + 1, "!") and index + 2 < len(tokens) and tokens[index + 2].text in "([{":
            self._macro(text, index + 2)
            return index + 1
        if _is(tokens, index + 1, "::") and previous != "::":
            self._path(index)
        return index + 1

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
                self.attributes.clear()
                local = local or frame.kind == "fn"
            self.stack.append((text, frame, local))
            return index + 1
        if text in (")", "]", "}"):
            if self.stack:
                self.stack.pop()
            if text == "}":
                self.attributes.clear()
                if self.pending is not None and len(self.stack) < self.pending_depth:
                    self.pending = None
            return index + 1
        if text == ";":
            if self.pending is not None and len(self.stack) == self.pending_depth:
                self.pending = None
            self.attributes.clear()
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
            end = _matching(tokens, bracket)
            if not inner:
                self.attributes.append(self._attribute(bracket + 1, end))
            return end + 1
        return index + 1

    def _attribute(self, start: int, end: int) -> tuple[str, tuple[str, ...]]:
        tokens = self.tokens
        parts: list[str] = []
        index = start
        while index < end and tokens[index].kind == "ident":
            parts.append(tokens[index].text)
            if not _is(tokens, index + 1, "::"):
                break
            index += 2
        name = "::".join(parts)
        if name != "derive":
            return name, ()
        derives = tuple(
            tokens[at].text
            for at in range(index + 1, end)
            if tokens[at].kind == "ident" and at + 1 < len(tokens) and tokens[at + 1].text in (",", ")")
        )
        return name, derives

    def _has_supertraits(self, index: int) -> bool:
        tokens = self.tokens
        if _is(tokens, index, "<"):
            index = self._angle_end(index) + 1
        return _is(tokens, index, ":")

    def _angle_end(self, start: int) -> int:
        """The ``>`` closing the ``<`` at ``start``; ``->`` and ``=>`` are tokens of their own."""
        depth = 0
        for index in range(start, len(self.tokens)):
            text = self.tokens[index].text
            if text == "<":
                depth += 1
            elif text == ">":
                depth -= 1
                if depth == 0:
                    return index
            elif text in ("{", ";"):
                return index - 1
        return len(self.tokens)

    @staticmethod
    def _type_name(tokens: Sequence[Token]) -> str | None:
        """The last name outside angle brackets: ``fmt::Display`` → ``Display``, ``&'a Foo<T>`` → ``Foo``."""
        depth = 0
        found = None
        for token in tokens:
            if token.text == "<":
                depth += 1
            elif token.text == ">":
                depth -= 1
            elif depth == 0 and token.kind == "ident" and token.text not in _TYPE_KEYWORDS:
                found = token.text
        return found

    def _impl(self, index: int) -> int:
        tokens = self.tokens
        at = index + 1
        params: set[str] = set()
        if _is(tokens, at, "<"):
            end = self._angle_end(at)
            depth = 0
            for position in range(at, min(end, len(tokens))):
                text = tokens[position].text
                if text == "<":
                    depth += 1
                elif text == ">":
                    depth -= 1
                elif depth == 1 and tokens[position].kind == "ident" and tokens[position - 1].text in ("<", ","):
                    params.add(text)
            at = end + 1
        header: list[Token] = []
        depth = 0
        while at < len(tokens):
            token = tokens[at]
            if depth == 0 and (token.text in ("{", ";") or (token.kind == "ident" and token.text == "where")):
                break
            if token.text == "<":
                depth += 1
            elif token.text == ">":
                depth -= 1
            header.append(token)
            at += 1
        split = next(
            (
                position
                for position, token in enumerate(header)
                if token.kind == "ident" and token.text == "for" and not _is(header, position + 1, "<")
            ),
            None,
        )
        self_name = self._type_name(header if split is None else header[split + 1 :])
        if split is not None:
            trait = self._type_name(header[:split])
            if trait is not None and self_name is not None:
                self.trait_impls.append((trait, self_name))
                if self_name in params:
                    self.blanket.append(trait)
        self.attributes.clear()
        if self_name is not None:
            self._expect_frame(_Frame("impl", self_name))
        return at

    def _use(self, index: int, *, public: bool) -> None:
        tokens = self.tokens
        at = index + 1
        if _is(tokens, at, "::"):
            at += 1
        root = _ident(tokens, at) or "{"
        position = at
        glob = False
        while position < len(tokens) and not _is(tokens, position, ";"):
            token = tokens[position]
            if token.kind == "ident" and position != at and token.text[:1].isupper():
                self.paths.add((root, token.text))
            glob = glob or token.text == "*"
            position += 1
        if public and glob:
            self.globs.append(root)

    def _macro(self, name: str, bracket: int) -> None:
        if name == "include":
            self.opaque = True
            return
        if name in _EXPRESSION_MACROS:
            return
        tokens = self.tokens
        for position in range(bracket + 1, _matching(tokens, bracket)):
            token = tokens[position]
            if token.kind == "ident" and token.text[:1].isupper():
                self.macro_names.add(token.text)

    def _path(self, index: int) -> None:
        tokens = self.tokens
        root = tokens[index].text
        at = index + 1
        while _is(tokens, at, "::") and (name := _ident(tokens, at + 1)) is not None:
            if name[:1].isupper():
                self.paths.add((root, name))
            at += 2


# ── Go ───────────────────────────────────────────────────────────────────

# Predeclared types: a type defined from one has only the methods declared on it.
_GO_BASIC = frozenset(
    "bool byte complex64 complex128 error float32 float64 int int8 int16 int32 int64 rune string uint "
    "uint8 uint16 uint32 uint64 uintptr any".split()
)
_GO_MAJOR = re.compile(r"v\d+")
_GO_DOT_MAJOR = re.compile(r"\.v\d+$")


def _go_package_name(path: str) -> str:
    """The name an import binds without an alias: the last path segment, past a
    ``/vN`` major version, without a ``.vN`` suffix or a ``go-`` prefix."""
    segments = path.split("/")
    name = segments[-1]
    if _GO_MAJOR.fullmatch(name) and len(segments) > 1:
        name = segments[-2]
    name = _GO_DOT_MAJOR.sub("", name)
    return name.removeprefix("go-")


class _GoWalk:
    def __init__(self, lexed: Lexed) -> None:
        self.lexed = lexed
        self.tokens = lexed.tokens
        self.definitions: list[NativeDefinition] = []
        self.open_types: list[str] = []
        self.imports: dict[str, str] = {}
        self.paths: set[tuple[str, str]] = set()
        self.opaque = False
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
                elif token.text == "import":
                    self._specs(index + 1, self._import)
                elif token.text == "func":
                    self._func(index + 1)
                elif token.text == "type":
                    self._specs(index + 1, self._type)
                elif token.text in ("var", "const"):
                    kind = "variable" if token.text == "var" else "constant"
                    self._specs(index + 1, partial(self._values, kind=kind))
            self._selector(index)
        return NativeFacts(
            definitions=tuple(self.definitions),
            open_types=tuple(dict.fromkeys(self.open_types)),
            paths=tuple(sorted(self.paths)),
            opaque=self.opaque,
            package=self.package,
        )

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
        nested brackets ends a line, as Go's automatic semicolons do."""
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

    def _import(self, index: int) -> None:
        tokens = self.tokens
        alias = None
        if index < len(tokens) and tokens[index].kind != "lit":
            alias = tokens[index].text
            index += 1
        if index >= len(tokens) or tokens[index].kind != "lit":
            return
        path = tokens[index].text[1:-1]
        if alias == ".":
            self.opaque = True
        elif alias != "_":
            self.imports[alias or _go_package_name(path)] = path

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
            self.open_types.append(name)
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
        if shape is not None and (shape not in _GO_BASIC or _is(tokens, at + 1, ".")):
            self.open_types.append(name)

    def _embedded(self, line: Sequence[int]) -> bool:
        """``T``, ``*T``, ``pkg.T`` or ``T[P]``, with an optional tag: a field whose members are promoted."""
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
                self.open_types.append(owner)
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
            else:
                self.open_types.append(owner)

    def _selector(self, index: int) -> None:
        tokens = self.tokens
        package = self.imports.get(tokens[index].text)
        if package is None or not _is(tokens, index + 1, ".") or (index and tokens[index - 1].text == "."):
            return
        name = _ident(tokens, index + 2)
        if name is not None and name[:1].isupper():
            self.paths.add((package, name))


# ── The repository's index ───────────────────────────────────────────────

# What every Rust type has through the standard library's blanket
# implementations (`impl<T> From<T> for T`, `Into`, `TryFrom`, `TryInto`,
# `Borrow`, `BorrowMut`, `Any`).
EVERY_RUST_TYPE_HAS = frozenset({"from", "into", "try_from", "try_into", "borrow", "borrow_mut", "type_id"})
# Names the prelude or the standard library gives every module: a repository
# type of the same name is not the only thing a doc may mean by it.
_RUST_PRELUDE = frozenset(
    "Box Option Result String Vec Default Clone Copy Send Sync Sized Unpin Drop Fn FnMut FnOnce From Into "
    "TryFrom TryInto AsRef AsMut Iterator IntoIterator DoubleEndedIterator ExactSizeIterator Extend "
    "FromIterator PartialEq Eq PartialOrd Ord ToOwned ToString".split()
)
_RUST_TYPE_KINDS = frozenset({"struct", "enum", "union", "trait", "type"})
_GO_TYPE_KINDS = frozenset({"struct", "interface", "type"})


@dataclass(frozen=True)
class NativeIndex:
    """The Rust and Go definitions of a repository, and which of its types may
    have members no definition shows (``open``). ``crates``: the names a
    tracked ``Cargo.toml``'s directory gives a crate, which a path may start
    with. ``modules_open``: a Rust module may hold names no definition shows
    (a ``pub use`` glob of another crate, ``include!``)."""

    rows: tuple[SymbolRow, ...] = ()
    rust_types: frozenset[str] = frozenset()
    rust_modules: frozenset[str] = frozenset()
    go_types: frozenset[str] = frozenset()
    # Each Go package of the repository by its clause and its directory's name; empty without Go.
    go_packages: frozenset[str] = frozenset()
    crates: frozenset[str] = frozenset()
    open: frozenset[str] = frozenset()
    derived: Mapping[str, frozenset[str]] = MappingProxyType({})
    modules_open: bool = False

    @property
    def types(self) -> frozenset[str]:
        return self.rust_types | self.go_types

    def members(self, name: str) -> frozenset[str]:
        """The members a Rust type has without a definition in the repository showing them."""
        if name not in self.rust_types:
            return frozenset()
        return EVERY_RUST_TYPE_HAS | self.derived.get(name, frozenset())

    def strip(self, parts: Sequence[str]) -> tuple[tuple[str, ...], bool]:
        """A Rust path without its leading ``crate``, ``self``, ``super`` or crate name,
        and whether it had one: then it names this repository's items."""
        at = 0
        while at < len(parts) - 1 and parts[at] in RUST_PATH_ANCHORS:
            at += 1
        if at == 0 and len(parts) > 1 and parts[0] in self.crates:
            at = 1
        return tuple(parts[at:]), at > 0

    def path_tier_a(self, parts: Sequence[str]) -> bool:
        """``Type::member`` of a repository type, or a path through repository
        modules that starts at ``crate``, ``self``, ``super`` or a crate name.
        A bare ``io::stdin`` may be the standard library's though a repository
        module is named ``io``, so a module qualifies only an anchored path."""
        stripped, anchored = self.strip(parts)
        if len(stripped) < 2:
            return False
        qualifier, middle = stripped[-2], stripped[:-2]
        if middle and not (anchored and all(part in self.rust_modules for part in middle)):
            return False
        return qualifier in self.rust_types or (anchored and qualifier in self.rust_modules)

    def unseen_members(self, qualifier: str) -> bool:
        """Whether ``qualifier`` may have members no definition shows."""
        if qualifier in self.open:
            return True
        return self.modules_open and qualifier in self.rust_modules and qualifier not in self.rust_types


NO_NATIVE = NativeIndex()


def crate_names(paths: Collection[str]) -> frozenset[str]:
    """The crate name each tracked ``Cargo.toml`` directory suggests (``my-tool`` → ``my_tool``)."""
    return frozenset(
        posixpath.basename(directory).replace("-", "_")
        for path in paths
        if posixpath.basename(path) == "Cargo.toml" and (directory := posixpath.dirname(path))
    )


def native_index(facts: Mapping[str, NativeFacts], crates: frozenset[str] = frozenset()) -> NativeIndex:
    rows: list[SymbolRow] = []
    rust_types: set[str] = set()
    rust_traits: set[str] = set()
    rust_modules: set[str] = set()
    go_types: set[str] = set()
    go_dirs: dict[str, set[str]] = {}
    go_packages: set[str] = set()
    open_types: set[str] = set()
    derived: dict[str, set[str]] = {}
    rust_opaque = go_opaque = False
    for rel in sorted(facts):
        found = facts[rel]
        rust = rel.endswith(RUST_SUFFIX)
        rows.extend(found.rows(rel))
        for definition in found.definitions:
            if definition.scope == "local" or definition.container is not None:
                continue
            if rust and definition.kind in _RUST_TYPE_KINDS:
                rust_types.add(definition.name)
                if definition.kind == "trait":
                    rust_traits.add(definition.name)
            elif rust and definition.kind == "module":
                rust_modules.add(definition.name)
            elif not rust and definition.kind in _GO_TYPE_KINDS:
                go_types.add(definition.name)
                go_dirs.setdefault(definition.name, set()).add(posixpath.dirname(rel))
        if not rust:
            go_packages.update(name for name in (found.package, posixpath.basename(posixpath.dirname(rel))) if name)
        open_types.update(found.open_types)
        for name, member in found.derived:
            derived.setdefault(name, set()).add(member)
        if found.opaque:
            if rust:
                rust_opaque = True
            else:
                go_opaque = True
    internal = {*RUST_PATH_ANCHORS, "Self", *rust_modules, *rust_types, *crates}
    modules_open = rust_opaque
    every_rust_type_open = rust_opaque
    for rel in sorted(facts):
        found = facts[rel]
        if rel.endswith(RUST_SUFFIX):
            open_types.update(name for trait, name in found.trait_impls if trait not in rust_traits)
            # `impl<T: Bound> ForeignTrait for T` gives its methods to every type that meets the bound.
            every_rust_type_open = every_rust_type_open or any(trait not in rust_traits for trait in found.blanket)
            open_types.update(found.macro_names)
            open_types.update(name for root, name in found.paths if root not in internal)
            modules_open = modules_open or any(root not in internal for root in found.globs)
            continue
        for path, name in found.paths:
            # The same name from another package: a doc's `Server.Shutdown` may mean `http.Server`'s.
            if name in go_types and not any(
                directory and (path == directory or path.endswith("/" + directory)) for directory in go_dirs[name]
            ):
                open_types.add(name)
    open_types |= rust_types & _RUST_PRELUDE
    if every_rust_type_open:
        open_types |= rust_types
    if go_opaque:
        open_types |= go_types
    types = rust_types | go_types
    return NativeIndex(
        rows=tuple(rows),
        rust_types=frozenset(rust_types),
        rust_modules=frozenset(rust_modules),
        go_types=frozenset(go_types),
        go_packages=frozenset(go_packages),
        crates=crates,
        open=frozenset(open_types & types),
        derived=MappingProxyType({name: frozenset(members) for name, members in derived.items()}),
        modules_open=modules_open,
    )
