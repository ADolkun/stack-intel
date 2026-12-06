"""The environment variable names a source file reads through a literal, for the
``env`` generated region.

Python is read with ``ast``: ``os.environ["X"]``, ``os.environ.get("X")``,
``os.getenv("X")`` and ``"X" in os.environ``, also through ``import os as o``
and ``from os import environ, getenv``. TypeScript and JavaScript have no
parser here, so a small scanner skips comments, strings, template text and
regular-expression literals and reads ``process.env.X``, ``process.env["X"]``,
``import.meta.env.X`` and ``Bun.env.X`` (also ``?.``); a ``${...}`` inside a
template is code. A write (``os.environ["X"] = v``, ``process.env.X = v``) reads
nothing.

A read the file makes that this reader cannot name is ``Unseen``: a computed
name (``os.getenv(key)``, ``process.env[key]``), any other use of the whole
environment (copying, iterating, passing it on, destructuring it), or a Python
file that does not parse. The caller must not present its list as complete then.
A file that holds none of the words it looks for is never parsed.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

PYTHON_SUFFIXES = (".py", ".pyi")
SCRIPT_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

_PY_WORDS = (b"environ", b"getenv")
_SCRIPT_WORDS = (b"process", b"Bun", b"import")
_ENV_WRITES = frozenset({"setdefault", "pop", "popitem", "update", "clear", "__setitem__", "__delitem__"})


@dataclass(frozen=True)
class EnvReads:
    """``names``: the literal names read. ``unseen``: ``(line, why)`` of each read whose name is not literal,
    or ``(1, why)`` when the file could not be read at all."""

    names: frozenset[str] = frozenset()
    unseen: tuple[tuple[int, str], ...] = ()


NONE = EnvReads()


def is_scanned(rel: str) -> bool:
    return rel.endswith(PYTHON_SUFFIXES + SCRIPT_SUFFIXES)


def env_reads(rel: str, data: bytes) -> EnvReads:
    if rel.endswith(PYTHON_SUFFIXES):
        return _python(data) if any(word in data for word in _PY_WORDS) else NONE
    if b"env" in data and any(word in data for word in _SCRIPT_WORDS):
        return _script(data.decode("utf-8", "replace"))
    return NONE


# ── Python ───────────────────────────────────────────────────────────────


def _python(data: bytes) -> EnvReads:
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return EnvReads(unseen=((1, f"could not be parsed as Python ({type(exc).__name__})"),))
    return _PythonReads(tree).read()


def _literal(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _PythonReads:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.os: set[str] = set()
        self.environ: set[str] = set()
        self.getenv: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.os.update(
                    alias.asname or "os"
                    for alias in node.names
                    if alias.name == "os" or (alias.name.startswith("os.") and not alias.asname)
                )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "os":
                for alias in node.names:
                    if alias.name == "environ":
                        self.environ.add(alias.asname or alias.name)
                    elif alias.name == "getenv":
                        self.getenv.add(alias.asname or alias.name)
        self.names: set[str] = set()
        self.unseen: list[tuple[int, str]] = []
        self.handled: set[int] = set()

    def is_environ(self, node: ast.AST) -> bool:
        return self._is(node, "environ", self.environ)

    def is_getenv(self, node: ast.AST) -> bool:
        return self._is(node, "getenv", self.getenv)

    def _is(self, node: ast.AST, attr: str, bare: set[str]) -> bool:
        if isinstance(node, ast.Name):
            return node.id in bare
        return (
            isinstance(node, ast.Attribute)
            and node.attr == attr
            and isinstance(node.value, ast.Name)
            and node.value.id in self.os
        )

    def read(self) -> EnvReads:
        if not (self.os or self.environ or self.getenv):
            return NONE
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Subscript) and self.is_environ(node.value):
                self.handled.add(id(node.value))
                if isinstance(node.ctx, ast.Load):
                    self.name(node, node.slice)
            elif isinstance(node, ast.Call):
                self.call(node)
            elif (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], ast.In | ast.NotIn)
                and self.is_environ(node.comparators[0])
            ):
                self.handled.add(id(node.comparators[0]))
                self.name(node, node.left)
        for node in ast.walk(self.tree):
            if id(node) in self.handled or not isinstance(node, ast.Name | ast.Attribute):
                continue
            if isinstance(node.ctx, ast.Load) and (self.is_environ(node) or self.is_getenv(node)):
                self.unseen.append((node.lineno, "uses the whole environment"))
        return EnvReads(frozenset(self.names), tuple(sorted(set(self.unseen))))

    def call(self, node: ast.Call) -> None:
        func = node.func
        if self.is_getenv(func):
            self.handled.add(id(func))
            key = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "key"), None)
            if key is not None:
                self.name(node, key)
        elif isinstance(func, ast.Attribute) and self.is_environ(func.value):
            if func.attr == "get":
                self.handled.add(id(func.value))
                if node.args:
                    self.name(node, node.args[0])
            elif func.attr in _ENV_WRITES:
                self.handled.add(id(func.value))

    def name(self, node: ast.expr, key: ast.expr) -> None:
        literal = _literal(key)
        if literal is None:
            self.unseen.append((node.lineno, "reads a name that is not a string literal"))
        else:
            self.names.add(literal)


# ── TypeScript and JavaScript ────────────────────────────────────────────

_WORD = re.compile(r"[A-Za-z_$][\w$]*")
_SPACE = re.compile(r"\s+")
# After one of these a `/` starts a regular expression; after anything else it divides.
_REGEX_AFTER = frozenset("(,=:[!&|?{;+-*%~^")
_REGEX_KEYWORDS = frozenset(
    {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "instanceof", "yield"}
)
_ENV_OBJECTS = (
    re.compile(r"process\s*\??\.\s*env\b"),
    re.compile(r"Bun\s*\??\.\s*env\b"),
    re.compile(r"import\s*\.\s*meta\s*\.\s*env\b"),
)
_DOT_NAME = re.compile(r"\s*\??\.\s*([A-Za-z_$][\w$]*)")
_BRACKET = re.compile(r"\s*\??\.?\s*\[\s*(?:'((?:[^'\\\n]|\\.)*)'|\"((?:[^\"\\\n]|\\.)*)\")\s*\]")
_BRACKET_OPEN = re.compile(r"\s*\??\.?\s*\[")
_ASSIGNS = re.compile(r"\s*(?:=(?![=>])|\+=|-=|\*=|\+\+|--)")


def _script(text: str) -> EnvReads:
    names: set[str] = set()
    unseen: list[tuple[int, str]] = []
    # Positions of template literals still open: each entry is the brace depth of its `${` expression.
    templates: list[int] = []
    position, length = 0, len(text)
    last = ""
    while position < length:
        char = text[position]
        if space := _SPACE.match(text, position):
            position = space.end()
            continue
        if text.startswith("//", position):
            end = text.find("\n", position)
            position = length if end == -1 else end
        elif text.startswith("/*", position):
            end = text.find("*/", position + 2)
            position = length if end == -1 else end + 2
        elif char in "'\"":
            position = _string(text, position)
            last = "x"
        elif char == "`":
            position = _template(text, position + 1, templates)
            last = "x"
        elif char == "/" and (last == "" or last in _REGEX_AFTER or last in _REGEX_KEYWORDS):
            position = _regex(text, position)
            last = "x"
        elif char == "}" and templates and templates[-1] == 0:
            templates.pop()
            position = _template(text, position + 1, templates)
            last = "x"
        elif (word := _WORD.match(text, position)) is not None:
            found = _env_object(text, position)
            if found is not None:
                position = _read(text, found, names, unseen)
                last = "x"
            else:
                position = word.end()
                last = word.group()
        else:
            if templates:
                templates[-1] += (char == "{") - (char == "}")
            position += 1
            last = char
    return EnvReads(frozenset(names), tuple(sorted(set(unseen))))


def _string(text: str, start: int) -> int:
    """The position after the quoted string at ``start``; a quote that never closes on its
    line (an apostrophe in JSX text) is one character."""
    quote = text[start]
    position = start + 1
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
        elif char == quote:
            return position + 1
        elif char == "\n":
            return start + 1
        else:
            position += 1
    return start + 1


def _template(text: str, start: int, templates: list[int]) -> int:
    """The position after the template text from ``start``: past its closing backtick, or at the
    code of a ``${`` (pushed on ``templates``, popped by its closing brace)."""
    position = start
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
        elif char == "`":
            return position + 1
        elif char == "$" and text.startswith("${", position):
            templates.append(0)
            return position + 2
        else:
            position += 1
    return len(text)


def _regex(text: str, start: int) -> int:
    position = start + 1
    in_class = False
    while position < len(text):
        char = text[position]
        if char == "\n":
            return start + 1
        if char == "\\":
            position += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            end = position + 1
            while end < len(text) and text[end].isalpha():
                end += 1
            return end
        position += 1
    return start + 1


def _env_object(text: str, position: int) -> re.Match[str] | None:
    if text[max(position - 1, 0) : position] == "." and text[max(position - 3, 0) : position] != "...":
        return None
    return next((m for pattern in _ENV_OBJECTS if (m := pattern.match(text, position))), None)


def _read(text: str, env: re.Match[str], names: set[str], unseen: list[tuple[int, str]]) -> int:
    """Classify the use of the environment object that ends at ``env.end()``; the position after it."""
    line = text.count("\n", 0, env.start()) + 1
    end = env.end()
    if m := _DOT_NAME.match(text, end):
        if not _ASSIGNS.match(text, m.end()):
            names.add(m.group(1))
        return m.end()
    if m := _BRACKET.match(text, end):
        if not _ASSIGNS.match(text, m.end()):
            names.add(m.group(1) if m.group(1) is not None else m.group(2))
        return m.end()
    if m := _BRACKET_OPEN.match(text, end):
        unseen.append((line, "reads a name that is not a string literal"))
        return m.end()
    unseen.append((line, "uses the whole environment"))
    return end
