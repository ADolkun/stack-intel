"""Justfiles as just 1.59 reads them, for the docs check's ``just`` commands
and the ``commands`` region kind.

``just_file_from_bytes`` reads one file with a port of just's lexer (strings,
format strings, interpolations, delimiters, line continuations and recipe
bodies, so text at column 0 inside a string or parentheses is never read as
an item) and the item grammar of its parser. What it reads: recipes (with
whether they take parameters), aliases, ``import`` and ``mod`` items,
assignments and settings. Anything else just would reject or that changes
which names exist in ways not modelled (an unknown setting or attribute, an
unstable feature, a non-literal ``import`` or ``mod`` path, ``set fallback``)
makes the file ``opaque``.

``JustProject`` puts a repository's justfiles together the way just does from
a working directory: the nearest justfile at or above it, its imports, its
modules, and the words of a command line grouped into recipes.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from stack_intel.definition_files import Target, Unreadable, unreadable
from stack_intel.problems import raise_if_strict

JUSTFILE_NAMES = ("justfile", ".justfile")
JUSTFILE_LOWER_NAMES = frozenset(JUSTFILE_NAMES)
_SOLID_RE = re.compile(r"[^ \t\r\n]")
_BODY_STOP_RE = re.compile(r"\{\{\{\{|\{\{|\r\n|\n")
_LINE_END_RE = re.compile(r"\r\n|\n")
_KEYWORD_SETTINGS = frozenset(
    """allow-duplicate-recipes allow-duplicate-variables default-list default-script dotenv-load dotenv-override
    dotenv-required export fallback guards ignore-comments lazy no-cd no-exit-message positional-arguments quiet
    unstable windows-powershell""".split()
)
_VALUE_SETTINGS = frozenset(
    """dotenv-command dotenv-filename dotenv-path indentation minimum-version script-interpreter shell tempdir
    windows-shell working-directory""".split()
)
_SYSTEMS = frozenset({"android", "dragonfly", "freebsd", "linux", "macos", "netbsd", "openbsd", "unix", "windows"})
_ATTRIBUTES = _SYSTEMS | frozenset(
    """arg confirm continue default doc env exit-message extension group metadata no-cd no-exit-message no-quiet
    parallel positional-arguments private script shell timestamp working-directory""".split()
)
_OPEN = {"ParenL": "ParenR", "BracketL": "BracketR", "BraceL": "BraceR", "FormatStringStart": "FormatStringEnd"}


def is_justfile_name(name: str) -> bool:
    return name.lower() in JUSTFILE_NAMES


def is_just_file(rel: str) -> bool:
    """A justfile, or a ``.just`` file an ``import`` or ``mod`` reads."""
    name = posixpath.basename(rel)
    return is_justfile_name(name) or name.endswith(".just")


class _Token(NamedTuple):
    kind: str
    text: str
    line: int


class _Rejected(Exception):
    """What just itself would reject, or what this reader does not model."""


class _Lexer:
    """just's ``Lexer``: the same states, transitions and errors."""

    def __init__(self, src: str) -> None:
        self.src = src
        self.lines = src.count("\n") + (0 if src.endswith("\n") or not src else 1)
        self.start = self.end = 0
        self.start_line = self.line = 0
        self.start_column = self.column = 0
        self.indentation = [""]
        self.interpolations = 0
        self.delimiters: list[tuple[str, str]] = []
        self.recipe_body = False
        self.recipe_body_pending = False
        self.tokens: list[_Token] = []
        self.solid = -1

    def dedents_after_blank_lines(self) -> bool:
        """just's ``[ \t\r\n]*\n[^ \t\r\n]`` from here: the blank lines end at column 0. The end of a
        blank run is found once for all its lines, so a long run stays linear.
        """  # noqa: D301, D403 -- a raw string would be another text; the first word is a command or an identifier
        if self.solid < self.end:
            found = _SOLID_RE.search(self.src, self.end)
            self.solid = found.start() if found is not None else len(self.src)
        return self.end < self.solid < len(self.src) and self.src[self.solid - 1] == "\n"

    def at(self, *prefixes: str) -> bool:
        return any(self.src.startswith(prefix, self.end) for prefix in prefixes)

    def next(self) -> str | None:
        return self.src[self.end] if self.end < len(self.src) else None

    def advance(self) -> None:
        char = self.src[self.end]
        self.end += 1
        self.column += 1
        if char == "\n" and self.line + 1 < self.lines:
            self.column = 0
            self.line += 1

    def skip_to(self, position: int) -> None:
        """Past text with no line break in it."""
        self.column += position - self.end
        self.end = position

    def accepted(self, char: str) -> bool:
        if self.next() == char:
            self.advance()
            return True
        return False

    def presume(self, text: str) -> None:
        for _ in text:
            self.advance()

    def token(self, kind: str) -> None:
        self.tokens.append(_Token(kind, self.src[self.start : self.end], self.start_line))
        self.start, self.start_line, self.start_column = self.end, self.line, self.column

    def open_or_interpolating(self) -> bool:
        return bool(self.delimiters) or self.interpolations > 0

    def at_eol_or_eof(self) -> bool:
        return self.next() in ("\n", None) or self.at("\r\n")

    def whitespace(self) -> None:
        while self.next() in (" ", "\t"):
            self.advance()

    def tokenize(self) -> list[_Token]:
        while True:
            if self.start_column == 0:
                self.line_start()
            first = self.next()
            if first is None:
                break
            if self.interpolations:
                self.interpolation(first)
            elif self.recipe_body:
                self.body()
            else:
                self.normal(first)
        if self.interpolations:
            raise _Rejected("an unterminated interpolation")
        while self.indentation[-1]:
            self.dedent()
        self.token("Eof")
        return self.tokens

    def line_start(self) -> None:
        blank_at = self.end
        while blank_at < len(self.src) and self.src[blank_at] in " \t":
            blank_at += 1
        whitespace = self.src[self.end : blank_at]
        after_eol = self.src.startswith(("\n", "\r\n"), blank_at) or blank_at == len(self.src)
        if self.open_or_interpolating():
            if whitespace:
                self.whitespace()
                self.token("Whitespace")
            return
        current = self.indentation[-1]
        body_whitespace = whitespace[: len(current)]
        if after_eol:
            if self.indentation[-1] and self.dedents_after_blank_lines():
                while self.indentation[-1]:
                    self.dedent()
            if whitespace:
                self.whitespace()
                self.token("Whitespace")
            return
        if whitespace == current:
            if current:
                self.presume(current)
                self.token("Whitespace")
            return
        if whitespace in self.indentation:
            while self.indentation[-1] != whitespace:
                self.dedent()
            if whitespace:
                self.whitespace()
                self.token("Whitespace")
            return
        if self.recipe_body and whitespace.startswith(current):
            if current:
                self.presume(current)
                self.token("Whitespace")
            return
        mixed = body_whitespace if self.recipe_body else whitespace
        if " " in mixed and "\t" in mixed:
            raise _Rejected("mixed leading whitespace")
        if len(whitespace) < len(current) or not whitespace.startswith(current):
            raise _Rejected("inconsistent leading whitespace")
        self.whitespace()
        self.indentation.append(self.src[self.start : self.end])
        self.token("Indent")
        if self.recipe_body_pending:
            self.recipe_body = True

    def normal(self, start: str) -> None:
        if start in " \t":
            self.whitespace()
            self.token("Whitespace")
        elif start == "!":
            self.advance()
            if not self.accepted("="):
                self.accepted("~")
            self.token("Bang")
        elif start == "#":
            found = _LINE_END_RE.search(self.src, self.end)
            self.skip_to(found.start() if found is not None else len(self.src))
            self.token("Comment")
        elif start in "&|":
            self.advance()
            if not self.accepted(start):
                raise _Rejected(f"a lone {start!r}")
            self.token("Operator")
        elif start in "([{":
            kind = {"(": "ParenL", "[": "BracketL", "{": "BraceL"}[start]
            self.delimiters.append((kind, ""))
            self.advance()
            self.token(kind)
        elif start in ")]":
            self.close({")": "ParenR", "]": "BracketR"}[start])
        elif start == "}":
            top = self.delimiters[-1] if self.delimiters else None
            if top is not None and top[0] == "FormatStringStart" and self.at("}}"):
                self.string(top[1])
            else:
                self.close("BraceR")
        elif start == ":":
            self.advance()
            if self.accepted("="):
                self.token("ColonEquals")
            elif self.accepted(":"):
                self.token("ColonColon")
            else:
                self.token("Colon")
                self.recipe_body_pending = True
        elif start == "=":
            self.advance()
            if not self.accepted("="):
                self.accepted("~")
            self.token("Equals" if self.tokens_text() == "=" else "Operator")
        elif start == "\\":
            self.escape()
        elif start in "\r\n":
            self.eol()
        elif start in "`\"'":
            self.string(None)
        elif start.isascii() and (start.isalpha() or start == "_"):
            self.advance()
            while (char := self.next()) is not None and char.isascii() and (char.isalnum() or char in "_-"):
                self.advance()
            self.token("Identifier")
        else:
            singles = {
                "$": "Dollar",
                "*": "Asterisk",
                "+": "Plus",
                ",": "Comma",
                "/": "Slash",
                "?": "QuestionMark",
                "@": "At",
                "﻿": "ByteOrderMark",
            }
            if start not in singles:
                raise _Rejected(f"an unknown start of token {start!r}")
            self.advance()
            if start == "+" and self.accepted("+"):
                self.token("Operator")
            else:
                self.token(singles[start])

    def tokens_text(self) -> str:
        return self.src[self.start : self.end]

    def close(self, kind: str) -> None:
        if not self.delimiters or _OPEN.get(self.delimiters[-1][0]) != kind:
            raise _Rejected("a mismatched closing delimiter")
        self.delimiters.pop()
        self.advance()
        self.token(kind)

    def interpolation(self, start: str) -> None:
        if self.at("}}") and not self.delimiters:
            self.interpolations -= 1
            self.presume("}}")
            self.token("InterpolationEnd")
        elif self.next() is None and not self.delimiters:
            raise _Rejected("an unterminated interpolation")
        else:
            self.normal(start)

    def body(self) -> None:
        while True:
            found = _BODY_STOP_RE.search(self.src, self.end)
            stop = found.start() if found is not None else len(self.src)
            self.skip_to(stop)
            if found is None or found[0] != "{{{{":
                break
            self.skip_to(found.end())
        if self.end > self.start:
            self.token("Text")
        if self.at("\n"):
            self.advance()
            self.token("Eol")
        elif self.at("\r\n"):
            self.presume("\r\n")
            self.token("Eol")
        elif self.at("{{"):
            self.presume("{{")
            self.token("InterpolationStart")
            self.interpolations += 1

    def dedent(self) -> None:
        self.token("Dedent")
        self.indentation.pop()
        self.recipe_body_pending = self.recipe_body = False

    def escape(self) -> None:
        self.advance()
        if self.accepted("\r") and self.next() != "\n":
            raise _Rejected("an unpaired carriage return")
        if not self.accepted("\n"):
            raise _Rejected("an invalid escape sequence")
        self.whitespace()
        self.token("Whitespace")

    def eol(self) -> None:
        if self.accepted("\r") and self.next() != "\n":
            raise _Rejected("an unpaired carriage return")
        self.advance()
        self.token("Whitespace" if self.open_or_interpolating() else "Eol")

    def string(self, continued: str | None) -> None:
        if continued is not None:
            self.presume("}}")
            delimiter = continued
        else:
            delimiter = next(d for d in ("```", "`", '"""', '"', "'''", "'") if self.at(d))
            self.presume(delimiter)
        cooked = delimiter.startswith('"')
        last = self.tokens[-1] if self.tokens else None
        formatted = continued is not None or (
            not delimiter.startswith("`") and last is not None and last.kind == "Identifier" and last.text == "f"
        )
        escaped = False
        while True:
            char = self.next()
            if char is None:
                raise _Rejected("an unterminated string")
            if not escaped and cooked and char == "\\":
                escaped = True
            elif escaped and cooked and char == "u":
                escaped = False
            elif formatted and self.at("{{{{"):
                escaped = False
                self.presume("{{{")
            elif not escaped and (self.at(delimiter) or (formatted and self.at("{{"))):
                break
            else:
                escaped = False
            self.advance()
        if formatted and self.at("{{"):
            self.presume("{{")
            if continued is not None:
                self.token("FormatStringContinue")
            else:
                self.token("FormatStringStart")
                self.delimiters.append(("FormatStringStart", delimiter))
            return
        self.presume(delimiter)
        if continued is not None:
            self.delimiters.pop()
            self.token("FormatStringEnd")
        else:
            self.token("Backtick" if delimiter.startswith("`") else "StringToken")


@dataclass(frozen=True)
class JustRecipe:
    """``parameters``: it takes any, so the words after it on a command line are its arguments.
    ``systems``: an OS attribute enables it on some systems only.
    """

    name: str
    parameters: bool
    private: bool
    description: str | None
    systems: bool


@dataclass(frozen=True)
class JustAlias:
    name: str
    target: tuple[str, ...]
    systems: bool


@dataclass(frozen=True)
class JustInclusion:
    """An ``import`` (``name`` None) or a ``mod``: ``path`` is the literal path, None for a ``mod``
    without one.
    """

    name: str | None
    path: str | None
    optional: bool
    line: int


@dataclass(frozen=True)
class JustFile:
    recipes: tuple[JustRecipe, ...] = ()
    aliases: tuple[JustAlias, ...] = ()
    imports: tuple[JustInclusion, ...] = ()
    modules: tuple[JustInclusion, ...] = ()
    variables: frozenset[str] = frozenset()
    duplicate_recipes: bool = False
    opaque: str | None = None
    unread_docs: bool = False


JustReader = Callable[[str], "JustFile | Unreadable"]


@dataclass
class _Attributes:
    names: set[str] = field(default_factory=set)
    doc: str | None = None
    has_doc: bool = False


class _Parser:
    """The item grammar of just's ``Parser``, over the significant tokens."""

    def __init__(self, tokens: Sequence[_Token]) -> None:
        self.tokens = [token for token in tokens if token.kind != "Whitespace"]
        self.index = 0
        self.items: list[tuple[str, str]] = []
        self.recipes: list[JustRecipe] = []
        self.aliases: list[JustAlias] = []
        self.imports: list[JustInclusion] = []
        self.modules: list[JustInclusion] = []
        self.variables: set[str] = set()
        self.settings: dict[str, bool] = {}
        self.unread_docs = False

    def peek(self, offset: int = 0) -> _Token:
        return self.tokens[min(self.index + offset, len(self.tokens) - 1)]

    def next_are(self, *kinds: str) -> bool:
        return all(self.peek(offset).kind == kind for offset, kind in enumerate(kinds))

    def line_is(self, *kinds: str) -> bool:
        return self.next_are(*kinds) and self.peek(len(kinds)).kind in ("Comment", "Eof", "Eol")

    def accept(self, kind: str) -> _Token | None:
        token = self.peek()
        if token.kind != kind:
            return None
        self.index += 1
        return token

    def expect(self, kind: str) -> _Token:
        token = self.accept(kind)
        if token is None:
            raise _Rejected(f"line {self.peek().line + 1}: unexpected {self.peek().text!r}")
        return token

    def expect_eol(self) -> None:
        self.accept("Comment")
        if self.peek().kind != "Eof":
            self.expect("Eol")

    def skip_to_eol(self) -> None:
        while self.peek().kind not in ("Eol", "Eof", "Comment"):
            self.index += 1

    def skip_balanced(self, stop: Collection[str]) -> None:
        """Past one expression: to the first of ``stop`` outside any delimiter."""
        depth = 0
        while True:
            kind = self.peek().kind
            if kind in ("Eof", "Eol"):
                raise _Rejected(f"line {self.peek().line + 1}: an unterminated expression")
            if depth == 0 and kind in stop:
                return
            if kind in _OPEN:
                depth += 1
            elif kind in _OPEN.values():
                depth -= 1
            self.index += 1

    def parse(self) -> JustFile:
        self.accept("ByteOrderMark")
        while self.accept("Eof") is None:
            attributes = self.attributes()
            kind = self.item(attributes)
            if kind in ("comment", "newline") and attributes is not None:
                raise _Rejected("attributes before no item")
            if kind == "recipe-with-body":
                self.items.append(("newline", ""))
            elif kind != "newline":
                if (comment := self.accept("Comment")) is not None:
                    self.items.append(("comment", comment.text))
                if self.peek().kind != "Eof":
                    self.expect("Eol")
                    self.items.append(("newline", ""))
        if self.settings.get("fallback", False):
            return JustFile(opaque="sets fallback, so just also looks in the justfiles above it")
        return JustFile(
            tuple(self.recipes),
            tuple(self.aliases),
            tuple(self.imports),
            tuple(self.modules),
            frozenset(self.variables),
            self.settings.get("allow-duplicate-recipes", False),
            unread_docs=self.unread_docs,
        )

    def attributes(self) -> _Attributes | None:
        found: _Attributes | None = None
        while self.accept("BracketL") is not None:
            found = found or _Attributes()
            while True:
                name = self.expect("Identifier").text
                if name not in _ATTRIBUTES:
                    raise _Rejected(f"the attribute [{name}], which the docs check does not read")
                found.names.add(name)
                start = self.index
                if self.accept("Colon") is not None:
                    self.skip_balanced(("Comma", "BracketR"))
                elif self.accept("ParenL") is not None:
                    self.index -= 1
                    self.skip_balanced(("Comma", "BracketR"))
                if name == "doc":
                    found.has_doc = True
                    known, found.doc = _doc_argument(self.tokens[start : self.index])
                    self.unread_docs = self.unread_docs or not known
                if self.accept("Comma") is None:
                    break
            self.expect("BracketR")
            self.expect_eol()
        return found

    def item(self, attributes: _Attributes | None) -> str:
        if (comment := self.accept("Comment")) is not None:
            self.items.append(("comment", comment.text))
            return "comment"
        if self.accept("Eol") is not None:
            self.items.append(("newline", ""))
            return "newline"
        names = attributes.names if attributes is not None else set()
        systems = bool(names & _SYSTEMS)
        if self.accept("At") is not None:
            return self.recipe(attributes)
        if self.peek().kind != "Identifier":
            raise _Rejected(f"line {self.peek().line + 1}: unexpected {self.peek().text!r}")
        keyword = self.peek().text
        if keyword == "alias" and self.next_are("Identifier", "Identifier", "ColonEquals"):
            self.index += 1
            name = self.expect("Identifier").text
            self.index += 1
            target = [self.expect("Identifier").text]
            while self.accept("ColonColon") is not None:
                target.append(self.expect("Identifier").text)
            self.aliases.append(JustAlias(name, tuple(target), systems))
            self.items.append(("alias", name))
            return "alias"
        if keyword in ("eager", "export") and self.next_are("Identifier", "Identifier", "ColonEquals"):
            self.index += 1
            return self.assignment()
        if keyword == "unexport" and self.line_is("Identifier", "Identifier"):
            self.index += 2
            self.items.append(("unexport", ""))
            return "unexport"
        if keyword == "import" and (
            self.next_are("Identifier", "Identifier", "StringToken")
            or self.next_are("Identifier", "QuestionMark")
            or self.next_are("Identifier", "StringToken")
        ):
            self.index += 1
            optional = self.accept("QuestionMark") is not None
            line = self.peek().line + 1
            self.imports.append(JustInclusion(None, self.path(systems=systems), optional, line))
            self.items.append(("import", ""))
            return "import"
        if keyword == "mod" and (
            self.line_is("Identifier", "Identifier")
            or self.next_are("Identifier", "Identifier", "Identifier", "StringToken")
            or self.next_are("Identifier", "Identifier", "StringToken")
            or self.next_are("Identifier", "QuestionMark")
        ):
            self.index += 1
            optional = self.accept("QuestionMark") is not None
            name_token = self.expect("Identifier")
            path = (
                self.path(systems=systems)
                if self.next_are("StringToken") or self.next_are("Identifier", "StringToken")
                else None
            )
            if systems:
                raise _Rejected(f"mod {name_token.text} is enabled on some systems only")
            self.modules.append(JustInclusion(name_token.text, path, optional, name_token.line + 1))
            self.items.append(("mod", name_token.text))
            return "mod"
        if keyword == "set" and (
            self.next_are("Identifier", "Identifier", "ColonEquals") or self.line_is("Identifier", "Identifier")
        ):
            self.index += 1
            return self.setting()
        if self.next_are("Identifier", "ParenL"):
            raise _Rejected("defines a function, an unstable feature")
        if self.next_are("Identifier", "ColonEquals"):
            return self.assignment()
        return self.recipe(attributes)

    def path(self, *, systems: bool) -> str:
        if self.peek().kind == "Identifier":
            raise _Rejected(f"line {self.peek().line + 1}: a path just expands, which the docs check does not")
        token = self.expect("StringToken")
        if systems:
            raise _Rejected(f"line {token.line + 1}: an import or module enabled on some systems only")
        literal = _literal(token.text)
        if literal is None or "{{" in literal:
            raise _Rejected(f"line {token.line + 1}: the path {token.text}, which the docs check does not read")
        return literal

    def assignment(self) -> str:
        self.variables.add(self.expect("Identifier").text)
        self.expect("ColonEquals")
        self.skip_to_eol()
        self.items.append(("assignment", ""))
        return "assignment"

    def setting(self) -> str:
        name = self.expect("Identifier").text
        if name == "lists":
            raise _Rejected("sets lists, an unstable feature")
        if name in _KEYWORD_SETTINGS:
            value = True
            if self.accept("ColonEquals") is not None:
                word = self.expect("Identifier").text
                if word not in ("true", "false"):
                    raise _Rejected(f"set {name} := {word}")
                value = word == "true"
            self.settings[name] = value
        elif name in _VALUE_SETTINGS:
            self.expect("ColonEquals")
            self.skip_to_eol()
        else:
            raise _Rejected(f"the unknown setting {name!r}")
        self.items.append(("set", name))
        return "set"

    def recipe(self, attributes: _Attributes | None) -> str:
        name = self.expect("Identifier")
        names = attributes.names if attributes is not None else set()
        if self.peek().kind not in ("Colon", "Identifier", "Dollar", "Plus", "Asterisk"):
            raise _Rejected(f"line {name.line + 1}: {name.text} is followed by {self.peek().text!r}")
        parameters = self.peek().kind != "Colon"
        while self.peek().kind != "Colon":
            if self.peek().kind in ("Eol", "Eof", "Comment"):
                raise _Rejected(f"line {name.line + 1}: a recipe header without ':'")
            self.index += 1
        self.index += 1
        self.skip_to_eol()
        description = self.description(attributes)
        recipe = JustRecipe(
            name.text, parameters, name.text.startswith("_") or "private" in names, description, bool(names & _SYSTEMS)
        )
        self.recipes.append(recipe)
        self.items.append(("recipe", name.text))
        if self.next_are("Comment", "Eol", "Indent") or self.next_are("Eol", "Indent"):
            self.expect_eol()
        if self.accept("Indent") is None:
            return "recipe"
        while self.accept("Dedent") is None:
            if self.peek().kind == "Eof":
                raise _Rejected(f"line {name.line + 1}: an unterminated recipe body")
            self.index += 1
        return "recipe-with-body"

    def description(self, attributes: _Attributes | None) -> str | None:
        """just's ``take_doc_comment``: the comment on the line above, unless ``[doc]`` says otherwise."""  # noqa: D403 -- the first word is a command or an identifier
        if attributes is not None and attributes.has_doc:
            return attributes.doc
        items = self.items[-1:-4:-1]
        if len(items) < 2 or items[0][0] != "newline" or items[1][0] != "comment":
            return None
        first = len(self.items) == 2
        if not first and items[2][0] != "newline":
            return None
        text = items[1][1]
        if first and text.startswith("#!"):
            return None
        return text[1:].strip() or None


def _literal(text: str) -> str | None:
    """A string token's value, None for one whose value the reader does not compute (escapes, an indented string)."""
    if text.startswith(("'''", '"""', "```")):
        return None
    inner = text[1:-1]
    if text.startswith('"') and "\\" in inner:
        return None
    return inner


def _doc_argument(tokens: Sequence[_Token]) -> tuple[bool, str | None]:
    """Whether the reader knows the text of ``[doc]``, ``[doc('x')]`` or ``[doc: 'x']``, and the text
    (None for none). An argument that is not a plain string is not known.
    """
    kinds = [token.kind for token in tokens]
    if not kinds:
        return True, None
    if kinds in (["ParenL", "StringToken", "ParenR"], ["Colon", "StringToken"]):
        text = _literal(tokens[-2 if kinds[0] == "ParenL" else -1].text)
        return text is not None, text or None
    return False, None


def just_file_from_bytes(rel: str, data: bytes) -> JustFile | Unreadable:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return unreadable(rel, exc)
    try:
        return _Parser(_Lexer(text).tokenize()).parse()
    except _Rejected as exc:
        return JustFile(opaque=str(exc))
    except Exception as exc:  # noqa: BLE001 - a file this reader fails on must not stop the check
        raise_if_strict(exc)
        return JustFile(opaque=f"the docs check cannot read it ({type(exc).__name__})")


def recipes(rel: str, data: bytes) -> frozenset[str] | Unreadable:
    """The recipe and alias names one justfile defines itself, imports and modules aside."""
    found = just_file_from_bytes(rel, data)
    if isinstance(found, Unreadable):
        return found
    return frozenset({recipe.name for recipe in found.recipes} | {alias.name for alias in found.aliases})


def ordered_recipes(rel: str, data: bytes) -> list[Target] | Unreadable:
    """The recipes one justfile defines, in file order, with their descriptions."""
    found = just_file_from_bytes(rel, data)
    if isinstance(found, Unreadable):
        return found
    return ordered_recipes_of(found)


def ordered_recipes_of(found: JustFile) -> list[Target]:
    return [Target(recipe.name, recipe.description, recipe.private) for recipe in found.recipes]


@dataclass(frozen=True)
class _Callable:
    """A recipe or an alias as the command line finds it: its definition file, and whether it takes parameters
    (None: not known, for a duplicated recipe whose definitions differ and whose winner is not settled).
    """

    file: str
    parameters: bool | None


@dataclass
class _Module:
    """One namespace: a justfile with its imports, and its modules."""

    root: str
    names: dict[str, _Callable] = field(default_factory=dict)
    systems: set[str] = field(default_factory=set)
    modules: dict[str, _Module] = field(default_factory=dict)
    variables: set[str] = field(default_factory=set)
    shadows: list[str] = field(default_factory=list)
    aliases: set[str] = field(default_factory=set)


Outcome = Literal["ok", "fail", "other", "unknown", "module", "argument", "after"]


class Step(NamedTuple):
    """What just makes of one word of a command line: ``ok`` (``file`` defines it), ``fail`` (just's
    unknown-recipe error), ``other`` (another error: a missing module, a recipe where a module
    should be), ``unknown``, or ``module``, ``argument`` and ``after``, which give the word no
    verdict of its own: a module on the way to a recipe, an argument of the recipe before it, or a word
    after one just stops at. ``parameters``: the recipe takes some, so the words after it are its.
    """

    outcome: Outcome
    detail: str
    file: str | None = None
    parameters: bool | None = False


class JustProject:
    """A repository's justfiles read through ``read``. ``files`` are the files the repository shows,
    ``tracked`` the ones it tracks (only those are read) and ``dirs`` its directories; ``on_disk``
    lists a directory of the work tree, where a file git ignores may sit. Where just's answer depends
    on something this reading cannot settle, a method raises ``Unsettled`` or returns the reason as a
    string.
    """

    def __init__(
        self,
        files: Collection[str],
        tracked: Collection[str],
        dirs: Collection[str],
        read: JustReader,
        on_disk: Callable[[str], Collection[str]] = lambda _: (),
    ) -> None:
        self._read = read
        self._on_disk = on_disk
        self._tracked = frozenset(tracked)
        self._by_dir: dict[str, list[str]] = {}
        for path in sorted(files):
            directory, name = posixpath.split(path)
            self._by_dir.setdefault(directory, []).append(name)
        self._dir_names: dict[str, list[str]] = {}
        for path in sorted(dirs):
            directory, name = posixpath.split(path)
            self._dir_names.setdefault(directory, []).append(name)
        self.justfiles = {
            directory: [posixpath.join(directory, name) for name in names if is_justfile_name(name)]
            for directory, names in self._by_dir.items()
            if any(is_justfile_name(name) for name in names)
        }
        self._modules: dict[str, _Module | str] = {}
        self._steps: dict[tuple[str, tuple[str, ...], frozenset[str]], list[Step] | str] = {}

    def justfile(self, directory: str) -> str | None:
        """The justfile just finds from ``directory``: the nearest at or above it, None for none in the
        repository (just then looks above the repository root). Raises ``Unsettled``.
        """
        for current in (directory, *_parents(directory)):
            found = self.justfiles.get(current, [])
            folders = [name for name in self._dir_names.get(current, []) if is_justfile_name(name)]
            if len(found) + len(folders) > 1 or folders:
                names = ", ".join(sorted([*found, *(posixpath.join(current, name) for name in folders)]))
                raise Unsettled(f"just finds more than one justfile, or a directory of that name, in {names}")
            if found:
                if found[0] not in self._tracked:
                    raise Unsettled(f"just reads {found[0]}, which the repository does not track")
                return found[0]
        return None

    def candidates(self, directory: str, justfile: str) -> list[str]:
        """Where a justfile git ignores would be read before or beside ``justfile``, searched from
        ``directory``, and the module files a ``mod`` it reaches would also find. just matches the
        name in any letter case, so each case variant in the work tree is one.
        """
        stop = posixpath.dirname(justfile)
        out: list[str] = []
        for current in (directory, *_parents(directory)):
            names = [*JUSTFILE_NAMES, "Justfile", *(n for n in self._on_disk(current) if is_justfile_name(n))]
            out.extend(posixpath.join(current, name) for name in dict.fromkeys(names))
            if current == stop:
                break
        root = self.module(justfile) if justfile else None
        if isinstance(root, _Module):
            out.extend(root.shadows)
        return [path for path in dict.fromkeys(out) if path != justfile]

    def steps(self, cwd: str, words: Sequence[str], overrides: frozenset[str]) -> list[Step]:
        """What just makes of each of ``words`` run from ``cwd``. Raises ``Unsettled``."""
        key = (cwd, tuple(words), overrides)
        if key not in self._steps:
            try:
                self._steps[key] = self._walk_from(cwd, words, overrides)
            except Unsettled as exc:
                self._steps[key] = str(exc)
        found = self._steps[key]
        if isinstance(found, str):
            raise Unsettled(found)
        return found

    def _walk_from(self, cwd: str, words: Sequence[str], overrides: frozenset[str]) -> list[Step]:
        rel = self.justfile(cwd)
        if rel is None:
            raise Unsettled(
                f"no justfile at or above {cwd or 'the repository root'} in the repository, so just looks above it"
            )
        root = self.module(rel)
        if isinstance(root, str):
            raise Unsettled(root)
        for name in sorted(overrides):
            if name not in root.variables:
                raise Unsettled(
                    f"the command sets {name}, which {rel} does not assign, so just fails before it looks up a recipe"
                )
        return _walk(root, words)

    def module(self, rel: str, chain: tuple[str, ...] = ()) -> _Module | str:
        """The namespace ``rel`` roots, or why just's reading of it cannot be settled."""
        if rel in chain:
            return f"{rel} is a module of itself"
        if rel not in self._modules:
            self._modules[rel] = self._build(rel, (*chain, rel))
        return self._modules[rel]

    def names(self, rel: str) -> dict[str, str] | None:
        """Every name the command line reaches from the justfile ``rel`` (``db``, ``db::migrate``),
        each with the file that defines it (a module, its file), None when ``rel`` is not settled.
        """
        root = self.module(rel)
        if isinstance(root, str):
            return None
        out: dict[str, str] = {}

        def walk(module: _Module, prefix: str, seen: tuple[str, ...]) -> None:
            for name in sorted(module.systems):
                out.setdefault(prefix + name, module.root)
            for name, callable_ in sorted(module.names.items()):
                out.setdefault(prefix + name, callable_.file)
            for name, sub in sorted(module.modules.items()):
                out.setdefault(prefix + name, sub.root)
                if sub.root not in seen:
                    walk(sub, f"{prefix}{name}::", (*seen, sub.root))

        walk(root, "", (root.root,))
        return out

    def read(self, rel: str) -> JustFile | str:
        found = self._read(rel)
        if isinstance(found, Unreadable):
            return found.reason
        if found.opaque is not None:
            return f"{rel} {found.opaque}" if found.opaque.startswith("sets") else f"{rel}: {found.opaque}"
        return found

    def _build(self, rel: str, chain: tuple[str, ...]) -> _Module | str:
        files: list[tuple[str, JustFile, int]] = []
        reason = self._imports(rel, (rel,), files, set())
        if reason is not None:
            return reason
        module = _Module(rel)
        kinds: dict[str, str] = {}
        duplicates = any(found.duplicate_recipes for _, found, _ in files)
        definitions: dict[str, list[tuple[int, str, bool]]] = {}
        for path, found, depth in files:
            module.variables.update(found.variables)
            for recipe in found.recipes:
                if recipe.systems:
                    module.systems.add(recipe.name)
                    continue
                if kinds.get(recipe.name, "recipe") != "recipe" or (recipe.name in kinds and not duplicates):
                    return f"{rel} defines {recipe.name!r} twice, which just rejects"
                kinds[recipe.name] = "recipe"
                definitions.setdefault(recipe.name, []).append((depth, path, recipe.parameters))
        for name, found_at in definitions.items():
            module.names[name] = _winner(found_at)
        for path, found, _ in files:
            for inclusion in found.modules:
                name = inclusion.name or ""
                if name in kinds:
                    return f"{rel} defines {name!r} twice, which just rejects"
                kinds[name] = "module"
                try:
                    target = self._module_file(path, inclusion)
                except Unsettled as exc:
                    return str(exc)
                sub = self.module(target, chain)
                if isinstance(sub, str):
                    return sub
                module.modules[name] = sub
                module.shadows.extend(self._module_shadows(path, inclusion, target))
                module.shadows.extend(sub.shadows)
        for path, found, _ in files:
            for alias in found.aliases:
                if alias.name in kinds:
                    return f"{rel} defines {alias.name!r} twice, which just rejects"
                kinds[alias.name] = "alias"
                if alias.systems:
                    module.systems.add(alias.name)
                    continue
                target = _alias_target(module, alias.target)
                if target is None:
                    return f"{path}: the alias {alias.name} names {'::'.join(alias.target)}, which just rejects"
                if isinstance(target, _Module):
                    module.modules[alias.name] = target
                elif target == "systems":
                    module.systems.add(alias.name)
                else:
                    module.names[alias.name] = _Callable(path, target.parameters)
                    module.aliases.add(alias.name)
        return module

    def _imports(
        self, rel: str, chain: tuple[str, ...], files: list[tuple[str, JustFile, int]], seen: set[str]
    ) -> str | None:
        """Read ``rel`` and every file it imports, recursively, into ``files``."""
        if rel in seen:
            return None
        seen.add(rel)
        found = self.read(rel)
        if isinstance(found, str):
            return found
        files.append((rel, found, len(chain) - 1))
        for inclusion in found.imports:
            target = _join(posixpath.dirname(rel), inclusion.path or "")
            if target is None:
                return f"{rel} line {inclusion.line} imports {inclusion.path}, outside the repository"
            if target not in self._tracked:
                return f"{rel} line {inclusion.line} imports {inclusion.path}, which the repository does not track"
            if target in chain:
                return f"{rel} line {inclusion.line} imports {inclusion.path}, which imports it"
            reason = self._imports(target, (*chain, target), files, seen)
            if reason is not None:
                return reason
        return None

    def _module_shadows(self, rel: str, inclusion: JustInclusion, target: str) -> list[str]:
        """The other files just would look at for a ``mod``: one git ignores there makes just fail
        before it looks up a recipe.
        """
        parent = posixpath.dirname(rel)
        if inclusion.path is not None:
            full = _join(parent, inclusion.path) or ""
            paths = [full, posixpath.join(full, "mod.just")]
            paths += [posixpath.join(full, name) for name in (*JUSTFILE_NAMES, "Justfile")]
        else:
            name = inclusion.name or ""
            paths = [_join(parent, f"{name}.just") or "", _join(parent, f"{name}/mod.just") or ""]
            paths += [_join(parent, f"{name}/{n}") or "" for n in (*JUSTFILE_NAMES, "Justfile")]
        return [path for path in paths if path and path != target]

    def _module_file(self, rel: str, inclusion: JustInclusion) -> str:
        """just's ``find_module_file``: the file of a ``mod``. Raises ``Unsettled``, also for an absent
        ``mod?``, whose file may exist outside the repository's view.
        """  # noqa: D403 -- the first word is a command or an identifier
        parent = posixpath.dirname(rel)
        candidates: list[tuple[str, bool]]
        if inclusion.path is not None:
            full = _join(parent, inclusion.path)
            if full is None:
                raise Unsettled(f"{rel} line {inclusion.line}: the module path {inclusion.path} leaves the repository")
            if full in self._tracked:
                return full
            candidates = [(posixpath.join(full, "mod.just"), True)]
            candidates += [(posixpath.join(full, name), False) for name in JUSTFILE_NAMES]
        else:
            name = inclusion.name or ""
            candidates = [(_join(parent, f"{name}.just") or "", True), (_join(parent, f"{name}/mod.just") or "", True)]
            candidates += [(_join(parent, f"{name}/{justfile}") or "", False) for justfile in JUSTFILE_NAMES]
        found: set[str] = set()
        for candidate, exact in candidates:
            directory, wanted = posixpath.split(candidate)
            for entry in (*self._by_dir.get(directory, ()), *self._dir_names.get(directory, ())):
                if entry == wanted if exact else entry.lower() == wanted.lower():
                    found.add(posixpath.join(directory, entry))
        if len(found) > 1:
            raise Unsettled(f"{rel} line {inclusion.line}: the module {inclusion.name} has more than one file")
        if not found:
            if inclusion.optional:
                raise Unsettled(
                    f"{rel} line {inclusion.line}: the optional module {inclusion.name} has no file in the repository"
                )
            raise Unsettled(
                f"{rel} line {inclusion.line}: the module {inclusion.name} has no file, so just fails every command"
            )
        target = found.pop()
        if target not in self._tracked:
            raise Unsettled(
                f"{rel} line {inclusion.line}: the module {inclusion.name} reads {target}, which the repository"
                " does not track"
            )
        return target


class Unsettled(Exception):
    pass


def _winner(definitions: Sequence[tuple[int, str, bool]]) -> _Callable:
    """The definition just keeps of a recipe ``set allow-duplicate-recipes`` lets several files or lines
    define: the one at the shallowest import depth, the last there. Which file comes last at one depth
    follows just's import stack, which is not modelled, so there it is settled only within one file.
    """
    shallowest = min(depth for depth, _, _ in definitions)
    kept = [(path, parameters) for depth, path, parameters in definitions if depth == shallowest]
    path, parameters = kept[-1]
    if len({path for path, _ in kept}) > 1 and len({parameters for _, parameters in kept}) > 1:
        return _Callable(path, None)
    return _Callable(path, parameters)


def _alias_target(module: _Module, target: Sequence[str]) -> _Module | _Callable | Literal["systems"] | None:
    current = module
    for index, part in enumerate(target):
        last = index == len(target) - 1
        if part in current.modules:
            current = current.modules[part]
            if last:
                return current
        elif last and part in current.names and part not in current.aliases:
            return current.names[part]
        elif last and part in current.systems:
            return "systems"
        else:
            return None
    return None


def _walk(root: _Module, words: Sequence[str]) -> list[Step]:
    """just's ``InvocationParser`` over ``words``, one ``Step`` per word."""  # noqa: D403 -- the first word is a command or an identifier
    steps: list[Step] = []
    while len(steps) < len(words):
        start = len(steps)
        word = words[start]
        if ":" in word:
            found = _module_path(root, word, last=start + 1 == len(words))
            steps.append(found)
        else:
            steps.extend(_spaced(root, words[start:]))
        last = steps[-1]
        if last.parameters is None:
            reason = "the recipe before it is defined more than once, so whether it takes arguments is not settled"
            steps.extend(Step("unknown", reason) for _ in words[len(steps) :])
        elif last.parameters:
            steps.extend(Step("argument", "an argument of the recipe before it") for _ in words[len(steps) :])
        elif last.outcome in ("fail", "other", "unknown"):
            steps.extend(Step("after", "after a word just stops at") for _ in words[len(steps) :])
    return steps


def _found(callable_: _Callable) -> Step:
    return Step("ok", f"defined in {callable_.file}", callable_.file, callable_.parameters)


def _module_path(root: _Module, word: str, *, last: bool) -> Step:
    path = word.removesuffix("::") if last else word
    if path.startswith(":") or path.endswith(":") or ":::" in path:
        return Step("fail", f"no recipe {word!r} in {root.root}")
    parts = path.split("::")
    current = root
    for index, part in enumerate(parts):
        final = index == len(parts) - 1
        if part in current.modules:
            current = current.modules[part]
            continue
        if part in current.systems:
            return Step("unknown", f"{part} is defined on some systems only")
        if part in current.names:
            if not final:
                return Step("other", f"just reports that {part} is a recipe, not a module")
            return _found(current.names[part])
        if not final:
            return Step("other", f"just reports the missing module of {word!r}, not a missing recipe")
        return Step("fail", f"no recipe {word!r} in {root.root}")
    return Step("ok", f"runs the default recipe of module {path} ({current.root})", None)


def _spaced(root: _Module, words: Sequence[str]) -> Iterator[Step]:
    current = root
    for index, word in enumerate(words):
        if word in current.modules:
            current = current.modules[word]
            if index == len(words) - 1:
                yield Step("ok", f"runs the default recipe of module {word} ({current.root})", None)
                return
            yield Step("module", f"module {word}")
            continue
        if word in current.systems:
            yield Step("unknown", f"{word} is defined on some systems only")
            return
        if word in current.names:
            yield _found(current.names[word])
            return
        shown = " ".join(words[: index + 1])
        yield Step("fail", f"no recipe {shown!r} in {root.root}")
        return


def _join(directory: str, path: str) -> str | None:
    """``path`` from ``directory`` as just cleans it, None for one outside the repository."""
    if path.startswith(("/", "~")) or not path:
        return None
    joined = posixpath.normpath(posixpath.join(directory, path))
    return None if joined.startswith("..") else ("" if joined == "." else joined)


def _parents(path: str) -> list[str]:
    out: list[str] = []
    while path:
        path = posixpath.dirname(path)
        out.append(path)
    return out
