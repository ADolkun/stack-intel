"""Resolve symbol names to candidate definitions across Python and TypeScript.

Disambiguates same-name symbols by listing file:line, kind, scope, signature and
a ranking score for each candidate.

- **TypeScript/JavaScript** (the configured ``frontend.root``, every TS and JS suffix): declarations
  come from the TypeScript compiler through the helper's ``facts`` mode, cached
  per file by ``ts_facts.FactsCache``. Kinds, scopes and the component rule are
  documented in docs/analysis.md, "Symbols".
- **Python** (every tracked file; ``backend.root`` decides module names under it): module-level definitions (including bodies of
  ``if``/``try``/``with``/``for``/``while``/``match`` and module-level loop and
  walrus targets), class members, and functions and classes nested in functions.
  Function-local variables are not indexed: Python has no declaration keyword,
  so every assignment would become a "definition"; use text search for those.
  Each file's index is cached by ``SymbolIndex`` under the same stamp and
  racy-clean rule as ``FactsCache``.

CLI:
    stack-intel dump symbols NAME [--side both] [--kind KIND] [--file-hint HINT] [--json]
    stack-intel dump symbols --dump-ts --json     # every TS declaration (oracle comparison)
    stack-intel dump symbols --dump-py --json     # every Python symbol
"""

from __future__ import annotations

import argparse
import ast
import contextvars
import copy
import fnmatch
import functools
import json
import posixpath
import re
import sys
import threading
import time
import typing
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

from stack_intel import fact_store
from stack_intel.cli import Context
from stack_intel.code_paths import (
    PARSE_ERRORS,
    PY_SUFFIXES,
    TS_SUFFIXES,
    FileStamp,
    SourceFile,
    cache_key,
    content_digest,
    is_racy,
    is_test_path,
    iter_source_files,
    read_bytes_with_digest,
    read_python_source,
    read_python_source_with_digest,
    split_source_lines,
)
from stack_intel.code_words import PARALLEL_WORKERS, PYTHON_WORDS, CodeWords, python_tree_facts
from stack_intel.config import Config, NotConfigured
from stack_intel.fact_store import NO_STORE, Fact, FactStore
from stack_intel.problems import Problem, diagnostic, limitation, partition
from stack_intel.protocol_match import BaseRef, ClassRec, ClassTable, MemberRec, ProtocolMatch
from stack_intel.provision import find_toolchain
from stack_intel.py_sources import module_name_for, resolve_relative
from stack_intel.repo_files import RepoFilesError, list_repo_files, one_listing
from stack_intel.result_types import SCHEMA_VERSION
from stack_intel.terminal import printable
from stack_intel.ts_bridge import HelperError, ToolchainProblem, frontend_not_found_problem
from stack_intel.ts_facts import FactsCache, FileFacts, ToolchainUnavailable, TsDecl, facts_problems

if TYPE_CHECKING:
    from stack_intel.doc_report import SymbolRow
    from stack_intel.doc_universe import PlainWords

Language = Literal["python", "typescript"]
SymbolKind = Literal[
    "function",
    "class",
    "component",
    "method",
    "const",
    "variable",
    "type_alias",
    "interface",
    "enum",
    "namespace",
]
SYMBOL_KINDS: tuple[str, ...] = typing.get_args(SymbolKind)
Scope = Literal["module", "namespace", "class", "object", "local"]
SCOPES: tuple[str, ...] = typing.get_args(Scope)
Side = Literal["backend", "frontend", "both"]
SIDES: tuple[str, ...] = typing.get_args(Side)

STAGE = "symbol resolve"

_HASH_ERRORS: tuple[type[Exception], ...] = (OSError,)


def _try_content_hash(path: Path) -> str | None:
    """The file's content hash, or None when it cannot be read."""
    try:
        return content_digest(path)
    except _HASH_ERRORS:
        return None


_UPPER_CONST_RE = re.compile(r"^_*[A-Z][A-Z0-9_]*$")
_ENUM_BASES = frozenset({"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"})
# Subscripting one of these builds a type, so `X = Name[...]` is a type alias.
_GENERIC_ALIAS_BASES = frozenset(
    {
        "Annotated",
        "Optional",
        "Union",
        "Literal",
        "Callable",
        "list",
        "dict",
        "set",
        "frozenset",
        "tuple",
        "type",
        "List",
        "Dict",
        "Set",
        "FrozenSet",
        "Tuple",
        "Type",
        "Sequence",
        "Mapping",
        "MutableMapping",
        "Iterable",
        "Iterator",
        "Generator",
        "AsyncIterator",
        "AsyncGenerator",
        "Awaitable",
        "Coroutine",
        "Collection",
        "AbstractSet",
        "MutableSequence",
        "MutableSet",
        "ClassVar",
        "Final",
        "Required",
        "NotRequired",
        "ReadOnly",
        "TypeGuard",
        "TypeIs",
        "Concatenate",
        "Unpack",
    }
)
_TYPE_CONSTRUCTORS = frozenset({"TypeVar", "ParamSpec", "TypeVarTuple", "NewType", "TypeAliasType"})
_BUILTIN_TYPES = frozenset(
    {
        "int",
        "str",
        "float",
        "bool",
        "bytes",
        "list",
        "dict",
        "set",
        "frozenset",
        "tuple",
        "type",
        "object",
        "complex",
        "bytearray",
    }
)
_CONTROL_FLOW: tuple[type, ...] = (
    ast.If,
    ast.Try,
    ast.TryStar,
    ast.With,
    ast.AsyncWith,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Match,
)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_SIGNATURE_LIMIT = 300
_VALUE_LIMIT = 80

# Ranking (docs/analysis.md, "Symbols"): where a file lives, then how deep the definition sits.
_SCOPE_PENALTY = {"object": 0.2, "local": 0.1, "class": 0.1}
_TEST_PENALTY = 0.3
_SCOPE_RANK = {scope: rank for rank, scope in enumerate(SCOPES)}


@dataclass(frozen=True)
class SymbolLayout:
    """Where the two sides live and which paths rank first, as ``config`` has them.

    Python is indexed in every tracked file, ``[backend]`` or not; the backend
    root only decides the module names under it and which files rank second.
    ``primary_prefixes`` are repository-relative path prefixes; a file under the
    backend or frontend root but under none of them ranks second, and with no
    backend root every file does. A backend root of ``.`` is the whole
    repository. The frontend root is None without ``[frontend]``: there are no
    TypeScript symbols.
    """

    backend_root: str | None
    frontend_root: str | None
    primary_prefixes: tuple[str, ...]

    @classmethod
    def from_config(cls, config: Config) -> SymbolLayout:
        backend, frontend = config.backend, config.frontend
        return cls(
            None if backend is None else backend.root,
            None if frontend is None else frontend.root,
            config.symbols.primary_prefixes,
        )

    @property
    def secondary_prefixes(self) -> tuple[str, ...]:
        if self.backend_root is None:
            return ("",)
        roots = (root for root in (self.frontend_root, self.backend_root) if root is not None)
        return tuple("" if root == "." else f"{root}/" for root in roots)


@dataclass
class SymbolCandidate:
    """One candidate definition for a symbol name.

    ``exported`` is TypeScript-only (an ``export`` modifier or a local
    ``export { … }``); Python candidates carry None.
    """

    name: str
    file: str
    start_line: int
    end_line: int | None
    kind: str
    signature: str
    language: Language
    score: float = field(default=0.5)
    scope: str = "module"
    container: str | None = None
    exported: bool | None = None
    is_test: bool = False
    # Python methods only. A call typed as a Protocol resolves to the Protocol's
    # method, so a method of a class that matches one lists those methods here.
    protocol_method: bool = False
    protocols: list[ProtocolMatch] = field(default_factory=list)


@dataclass(frozen=True)
class SymbolResult:
    candidates: list[SymbolCandidate]
    complete: bool
    problems: list[Problem]
    # Set when side="both" ran without the frontend toolchain.
    frontend_problem: ToolchainProblem | None = None


@dataclass(frozen=True)
class PySymbol:
    name: str
    kind: str
    line: int
    end_line: int | None
    column: int
    scope: str
    container: str | None
    # (line, byte column) of the defining statement: finds the node again to build its header.
    node: tuple[int, int]
    # Class symbols only: each base as a dotted name (``typing.Protocol[T]`` is
    # ``typing.Protocol``), and the attributes its methods assign on ``self``.
    bases: tuple[str, ...] = ()
    instance_attrs: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Import:
    """``level`` leading dots, ``module`` and, for ``from module import attr``, ``attr``."""

    level: int
    module: str | None
    attr: str | None


@dataclass
class _PyEntry:
    stamp: object  # code_paths.FileStamp
    racy: bool
    content_hash: str | None
    by_name: dict[str, list[PySymbol]]
    problem: Problem | None
    # Local name -> where it was imported from, for resolving class bases.
    imports: dict[str, _Import] = field(default_factory=dict)
    # Built on the first Protocol lookup; lives and dies with the file's entry,
    # and is rebuilt when the module name changes (an ``__init__.py`` appeared or went).
    classes: list[ClassRec] | None = None
    module: str = ""
    # The docs check's code words of the file, from the tree the index parsed; built only when asked for.
    # ``words_attempted`` is set when they were asked for, so a file that does not parse is not parsed again.
    words: CodeWords | None = None
    words_attempted: bool = False
    # Headers built for answers so far, by ``PySymbol.node``; they go with the entry.
    signatures: dict[tuple[int, int], str] = field(default_factory=dict)


@dataclass
class _PlainEntry:
    """A file's symbol rows and code words for the docs check, read from its stored facts
    (``doc_universe``) and checked by stamp and racy hash as a ``_PyEntry`` is."""

    stamp: FileStamp
    racy: bool
    content_hash: str | None
    rows: list[SymbolRow]
    words: PlainWords


# ── Python ───────────────────────────────────────────────────────────────


def _base_name(node: ast.expr) -> str:
    """`Final`, `typing.Final`, `t.Protocol[T]` -> the last name part."""
    if isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _dotted_name(node: ast.expr) -> str:
    """`m.Name`, `Name`, `m.Name[T]` -> the dotted path; "" for any other expression."""
    if isinstance(node, ast.Subscript):
        node = node.value
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id, *reversed(parts)])


def _typeish(value: ast.expr) -> bool:
    """An operand that makes a `|` union a type: None, a builtin type or a generic subscript."""
    if isinstance(value, ast.Constant) and value.value is None:
        return True
    if isinstance(value, ast.Name) and value.id in _BUILTIN_TYPES:
        return True
    if isinstance(value, ast.Subscript) and _base_name(value) in _GENERIC_ALIAS_BASES:
        return True
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
        return _typeish(value.left) or _typeish(value.right)
    return False


def _assignment_kind(name: str, node: ast.Assign | ast.AnnAssign) -> str:
    if isinstance(node, ast.AnnAssign):
        annotation = _base_name(node.annotation)
        if annotation == "TypeAlias":
            return "type_alias"
        if annotation == "Final":
            return "const"
    value = node.value
    if isinstance(value, ast.Call) and _base_name(value.func) in _TYPE_CONSTRUCTORS:
        return "type_alias"
    if isinstance(value, ast.Subscript) and _base_name(value) in _GENERIC_ALIAS_BASES:
        return "type_alias"
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr) and _typeish(value):
        return "type_alias"
    # Python has no const; an UPPER_CASE name is one by convention.
    return "const" if _UPPER_CONST_RE.match(name) else "variable"


def _target_names(target: ast.expr) -> Iterator[ast.Name]:
    if isinstance(target, ast.Name):
        yield target
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)


def _walrus_targets(node: ast.AST) -> Iterator[ast.NamedExpr]:
    """Walrus expressions in ``node`` that bind in the enclosing scope (not inside lambdas or defs)."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.NamedExpr):
            yield current
        for child in ast.iter_child_nodes(current):
            if not isinstance(child, (ast.Lambda, *_DEFS)):
                stack.append(child)


def _control_flow_headers(node: ast.stmt) -> list[ast.AST]:
    """The expressions of a control-flow statement that run in its own scope (not its bodies)."""
    if isinstance(node, (ast.If, ast.While)):
        return [node.test]
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [node.iter]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [item.context_expr for item in node.items]
    if isinstance(node, ast.Match):
        return [node.subject, *(case.guard for case in node.cases if case.guard is not None)]
    return []


def _control_flow_bodies(node: ast.stmt) -> list[list[ast.stmt]]:
    bodies = [getattr(node, "body", []) or [], getattr(node, "orelse", []) or [], getattr(node, "finalbody", []) or []]
    bodies.extend(handler.body for handler in getattr(node, "handlers", []) or [])
    bodies.extend(case.body for case in getattr(node, "cases", []) or [])
    return bodies


def _one_line(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else f"{text[: limit - 2].rstrip()} …"


def _header(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    """The ``def``/``class`` line through its colon, from the AST: decorators, comments and the body are left out."""
    bare = copy.copy(node)
    bare.decorator_list = []
    bare.body = [ast.Pass()]
    return ast.unparse(bare).rpartition("\n")[0]


def _declaration(node: ast.AST) -> str | None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return _header(node)
    if isinstance(node, ast.AnnAssign):
        head = f"{ast.unparse(node.target)}: {ast.unparse(node.annotation)}"
        return head if node.value is None else f"{head} = {_one_line(ast.unparse(node.value), _VALUE_LIMIT)}"
    if isinstance(node, ast.Assign):
        targets = " = ".join(ast.unparse(target) for target in node.targets)
        return f"{targets} = {_one_line(ast.unparse(node.value), _VALUE_LIMIT)}"
    if isinstance(node, ast.TypeAlias):
        return ast.unparse(node)
    if isinstance(node, (ast.For, ast.AsyncFor)):
        prefix = "async for" if isinstance(node, ast.AsyncFor) else "for"
        return f"{prefix} {ast.unparse(node.target)} in {_one_line(ast.unparse(node.iter), _VALUE_LIMIT)}:"
    if isinstance(node, ast.NamedExpr):
        return f"{ast.unparse(node.target)} := {_one_line(ast.unparse(node.value), _VALUE_LIMIT)}"
    return None


def _python_signature(lines: list[str], node: ast.AST) -> str:
    """The declaration header of a definition on one line (at most ``_SIGNATURE_LIMIT`` characters).

    ``ast.unparse`` recurses once per operand, so a very long ``a + b + ...`` value
    overflows it; the node's first source line stands in then.
    """
    try:
        declared = _declaration(node)
    except RecursionError:
        declared = None
    if declared is not None:
        return _one_line(declared, _SIGNATURE_LIMIT)
    lineno = getattr(node, "lineno", 0)
    if 0 < lineno <= len(lines):
        line = lines[lineno - 1].encode("utf-8", "surrogatepass")
        end = getattr(node, "end_col_offset", None) if getattr(node, "end_lineno", None) == lineno else None
        return _one_line(line[getattr(node, "col_offset", 0) : end].decode("utf-8", "replace"), _SIGNATURE_LIMIT)
    return ""


def _binds(node: ast.AST, name: str) -> bool:
    """Whether ``node`` is a statement or expression that defines ``name``."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    if isinstance(node, ast.TypeAlias):
        return isinstance(node.name, ast.Name) and node.name.id == name
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
        targets = [node.target]
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        targets = [node.target]
    else:
        return False
    return any(target.id == name for expr in targets for target in _target_names(expr))


def python_signatures(text: str, symbols: Iterable[PySymbol]) -> dict[tuple[int, int], str]:
    """The header of each symbol's defining node, by ``PySymbol.node``, built from one parse of ``text``.

    Headers are built here, for the symbols an answer returns, not while indexing: ``ast.unparse``
    costs more than the rest of the index put together. A symbol whose node is not at its
    stored position, or does not define its name (the file changed since indexing), gets no
    entry. Raises what ``ast.parse`` raises.
    """
    wanted: dict[tuple[int, int], set[str]] = {}
    for symbol in symbols:
        wanted.setdefault(symbol.node, set()).add(symbol.name)
    lines = split_source_lines(text)
    found: dict[tuple[int, int], str] = {}
    for node in ast.walk(ast.parse(text)):
        key = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        if key in wanted and key not in found and all(_binds(node, name) for name in wanted[key]):
            found[key] = _python_signature(lines, node)
            if len(found) == len(wanted):
                break
    return found


def _column(lines: list[str], line: int, col_offset: int) -> int:
    """1-based column in code points; ``ast`` offsets count UTF-8 bytes."""
    if not 0 < line <= len(lines):
        return col_offset + 1
    text = lines[line - 1]
    if text.isascii():
        return col_offset + 1
    return len(text.encode("utf-8", "surrogatepass")[:col_offset].decode("utf-8", "replace")) + 1


# `for self.x in …`: a comprehension can hold one inside an expression, which the statement walk does not enter.
_LOOP_RECEIVERS = re.compile(r"for\s*\(?\s*(\w+)\.")
# Line breaks as ``ast`` counts them (``split_source_lines``).
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_NESTED_STATEMENTS: dict[type[ast.AST], tuple[str, ...]] = {
    ast.If: ("body", "orelse"),
    ast.For: ("body", "orelse"),
    ast.AsyncFor: ("body", "orelse"),
    ast.While: ("body", "orelse"),
    ast.With: ("body",),
    ast.AsyncWith: ("body",),
    ast.Try: ("body", "handlers", "orelse", "finalbody"),
    ast.TryStar: ("body", "handlers", "orelse", "finalbody"),
    ast.ExceptHandler: ("body",),
    ast.Match: ("cases",),
    ast.match_case: ("body",),
    ast.FunctionDef: ("body",),
    ast.AsyncFunctionDef: ("body",),
    ast.ClassDef: ("body",),
}


def _stored_attributes(target: ast.AST, receiver: str, found: dict[str, None]) -> None:
    if isinstance(target, ast.Attribute):
        if isinstance(target.value, ast.Name) and target.value.id == receiver:
            found[target.attr] = None
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            _stored_attributes(element, receiver, found)
    elif isinstance(target, ast.Starred):
        _stored_attributes(target.value, receiver, found)


def _whole_stores(method: ast.AST, receiver: str, found: dict[str, None]) -> None:
    for node in ast.walk(method):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)
            and isinstance(node.value, ast.Name)
            and node.value.id == receiver
        ):
            found[node.attr] = None


def _instance_attributes(node: ast.ClassDef, loops: Iterable[tuple[int, str]]) -> tuple[str, ...]:
    """What each method assigns on its first parameter (``self``, or ``cls`` in a classmethod), nested
    functions included. Only assignment targets are searched, because that is where a store can be; the
    one exception is a comprehension target: a method whose receiver a ``loop_receivers`` entry inside
    the class names is walked whole."""
    end = node.end_lineno or node.lineno
    receivers = {name for line, name in loops if node.lineno <= line <= end}
    found: dict[str, None] = {}
    for method in node.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        positional = [*method.args.posonlyargs, *method.args.args]
        if not positional:
            continue
        receiver = positional[0].arg
        if receiver in receivers:
            _whole_stores(method, receiver, found)
            continue
        stack: list[ast.AST] = list(method.body)
        while stack:
            current = stack.pop()
            if isinstance(current, ast.Assign):
                for target in current.targets:
                    _stored_attributes(target, receiver, found)
            elif isinstance(current, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
                _stored_attributes(current.target, receiver, found)
            elif isinstance(current, (ast.With, ast.AsyncWith)):
                for item in current.items:
                    if item.optional_vars is not None:
                        _stored_attributes(item.optional_vars, receiver, found)
            for attribute in _NESTED_STATEMENTS.get(type(current), ()):
                stack.extend(getattr(current, attribute))
    return tuple(found)


def loop_receivers(text: str) -> tuple[tuple[int, str], ...]:
    """``(line, name)`` of each ``for name.attr`` in ``text``: a superset of the comprehension targets that store on a name."""
    found: list[tuple[int, str]] = []
    line, previous = 1, 0
    for match in _LOOP_RECEIVERS.finditer(text):
        line += len(_LINE_BREAK.findall(text, previous, match.start()))
        previous = match.start()
        found.append((line, match.group(1)))
    return tuple(found)


def index_python_module(tree: ast.Module, text: str) -> list[PySymbol]:
    """Every indexed Python definition in one module (``tree`` parsed from ``text``), in source order of discovery."""
    indexer = _PyIndexer(text)
    indexer.definitions(tree.body, "module", None)
    return indexer.out


class _PyIndexer:
    """One module's definitions, collected by a walk that tracks scope."""

    def __init__(self, text: str) -> None:
        # Columns need the lines only where a byte offset and a code point differ.
        self.lines = None if text.isascii() else split_source_lines(text)
        self.loops = loop_receivers(text)
        self.out: list[PySymbol] = []
        # Enum classes seen so far, so a subclass of one is an enum too.
        self.enums: set[str] = set()

    def add(
        self,
        name: str,
        node: ast.AST,
        kind: str,
        scope: str,
        container: str | None,
        at: ast.AST | None = None,
        bases: tuple[str, ...] = (),
        instance_attrs: tuple[str, ...] = (),
    ) -> None:
        anchor = at if at is not None else node
        line = getattr(anchor, "lineno", 0)
        self.out.append(
            PySymbol(
                name=name,
                kind=kind,
                line=line,
                end_line=getattr(node, "end_lineno", None),
                column=(
                    getattr(anchor, "col_offset", 0) + 1
                    if self.lines is None
                    else _column(self.lines, line, getattr(anchor, "col_offset", 0))
                ),
                scope=scope,
                container=container,
                node=(getattr(node, "lineno", 0), getattr(node, "col_offset", 0)),
                bases=bases,
                instance_attrs=instance_attrs,
            )
        )

    def class_kind(self, node: ast.ClassDef) -> str:
        bases = {_base_name(base) for base in node.bases}
        if bases & _ENUM_BASES or bases & self.enums:
            self.enums.add(node.name)
            return "enum"
        if "Protocol" in bases:
            return "interface"
        return "class"

    def add_class(self, node: ast.ClassDef, scope: str, container: str | None) -> None:
        self.add(
            node.name,
            node,
            self.class_kind(node),
            scope,
            container,
            bases=tuple(filter(None, (_dotted_name(base) for base in node.bases))),
            instance_attrs=_instance_attributes(node, self.loops),
        )
        qualname = f"{container}.{node.name}" if scope == "class" and container else node.name
        self.definitions(node.body, "class", qualname)

    def add_assignment(self, node: ast.Assign | ast.AnnAssign, scope: str, container: str | None) -> None:
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                self.add(node.target.id, node, _assignment_kind(node.target.id, node), scope, container)
            return
        for target in node.targets:
            for name in _target_names(target):
                self.add(name.id, node, _assignment_kind(name.id, node), scope, container, at=name)

    def definitions(self, body: list[ast.stmt], scope: str, container: str | None) -> None:
        """Statements that run in a module or class body: their definitions
        belong to that scope, through any control-flow nesting."""
        for node in body:
            self.definition(node, scope, container)
            if scope == "module" and not isinstance(node, _DEFS):
                self.walrus_targets(node, scope, container)

    def definition(self, node: ast.stmt, scope: str, container: str | None) -> None:
        if isinstance(node, ast.ClassDef):
            self.add_class(node, scope, container)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.add(node.name, node, "method" if scope == "class" else "function", scope, container)
            self.nested(node.body)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            self.add_assignment(node, scope, container)
        elif isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
            self.add(node.name.id, node, "type_alias", scope, container)
        elif isinstance(node, _CONTROL_FLOW):
            if isinstance(node, (ast.For, ast.AsyncFor)):
                for name in _target_names(node.target):
                    self.add(name.id, node, "variable", scope, container, at=name)
            for inner in _control_flow_bodies(node):
                self.definitions(inner, scope, container)

    def walrus_targets(self, node: ast.stmt, scope: str, container: str | None) -> None:
        roots = _control_flow_headers(node) if isinstance(node, _CONTROL_FLOW) else [node]
        for expr_root in roots:
            for walrus in _walrus_targets(expr_root):
                if isinstance(walrus.target, ast.Name):
                    self.add(walrus.target.id, walrus, "variable", scope, container, at=walrus.target)

    def nested(self, body: list[ast.stmt]) -> None:
        """A function body: only nested defs and classes are indexed (scope local)."""
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.add(node.name, node, "function", "local", None)
                self.nested(node.body)
            elif isinstance(node, ast.ClassDef):
                self.add_class(node, "local", None)
            elif isinstance(node, _CONTROL_FLOW):
                for inner in _control_flow_bodies(node):
                    self.nested(inner)


def _module_imports(tree: ast.Module) -> dict[str, _Import]:
    """Every name a module-level import binds, also under ``if``/``try`` (the last binding wins).

    Function bodies are not walked: it would cost a pass over every node of the
    backend, and a base class is named at module or class level.
    """
    out: dict[str, _Import] = {}
    stack: list[ast.stmt] = list(tree.body)
    while stack:
        node = stack.pop(0)
        if isinstance(node, ast.Import):
            for alias in node.names:
                # `import a.b` binds `a`; `import a.b as m` binds `m` to a.b.
                module = alias.name if alias.asname else alias.name.split(".")[0]
                out[alias.asname or module] = _Import(0, module, None)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    out[alias.asname or alias.name] = _Import(node.level, node.module, alias.name)
        elif isinstance(node, _CONTROL_FLOW):
            for inner in _control_flow_bodies(node):
                stack.extend(inner)
    return out


def _resolve_base(path: str, module: str, is_package: bool, entry: _PyEntry) -> BaseRef:
    """What a base written as ``path`` in ``module`` names, from the file's own definitions and imports."""
    head, *rest = path.split(".")
    imported = entry.imports.get(head)
    if imported is None:
        if any(s.scope == "module" and s.kind in ("class", "interface", "enum") for s in entry.by_name.get(head, ())):
            return BaseRef(path, f"{module}:{path}")
        # A name the file neither defines nor imports is a builtin; one it binds some other way is unknown.
        return BaseRef(path, external=head not in entry.by_name)
    source_module = (
        resolve_relative(module, is_package, imported.level, imported.module) if imported.level else imported.module
    )
    if source_module is None:
        return BaseRef(path)
    if imported.attr is None:
        # `import a.b as m` / `import a`: the path goes on through submodules to the class.
        if not rest:
            return BaseRef(path, module=source_module)
        return BaseRef(path, f"{'.'.join([source_module, *rest[:-1]])}:{rest[-1]}", source_module)
    if not rest:
        return BaseRef(path, f"{source_module}:{imported.attr}", source_module)
    # `from a import b` where b is a submodule: b.Name
    return BaseRef(path, f"{'.'.join([source_module, imported.attr, *rest[:-1]])}:{rest[-1]}", source_module)


@dataclass(frozen=True)
class _PyFacts:
    """What ``_index_python_file`` keeps in a fact store for a file that parsed:
    its symbols by name and its imports, both in the order they were found."""

    symbols: tuple[tuple[str, tuple[PySymbol, ...]], ...]
    imports: tuple[tuple[str, _Import], ...]


PY_FACTS = Fact("symbol_resolve.index_python_file", _PyFacts)


class _Indexed(NamedTuple):
    by_name: dict[str, list[PySymbol]]
    problem: Problem | None
    content_hash: str | None
    imports: dict[str, _Import]
    words: CodeWords | None


def _index_python_file(
    source: SourceFile, *, digest: bool = False, words: bool = False, store: FactStore = NO_STORE
) -> _Indexed:
    """The file's symbols by name, problem and imports; with ``digest`` or a
    ``store``, the SHA-256 of exactly the bytes indexed, from the same read (None when the read failed). With
    ``words``, the code words come from the same parse, so the docs check does not parse the file
    again; they are None when the file did not parse or was not asked for.

    With a ``store``, the index of a file that parsed is kept there under that
    digest, and its words under the same digest in the row the docs check
    reads (``code_words.PYTHON_WORDS``); a file whose rows are both there is
    not parsed."""
    if digest or store is not NO_STORE:
        text, content_hash, problem = read_python_source_with_digest(source.path, source.rel, stage=STAGE)
    else:
        (text, problem), content_hash = read_python_source(source.path, source.rel, stage=STAGE), None
    if text is None:
        return _Indexed({}, problem, content_hash, {}, None)
    stored = PY_FACTS.load(store, content_hash) if content_hash is not None else None
    stored_words = PYTHON_WORDS.load(store, content_hash) if words and content_hash is not None else None
    if stored is not None and (stored_words is not None or not words):
        by_name = {name: list(symbols) for name, symbols in stored.symbols}
        return _Indexed(by_name, None, content_hash, dict(stored.imports), stored_words)
    try:
        tree = ast.parse(text, filename=source.rel)
    except PARSE_ERRORS as exc:
        problem = diagnostic("parse_failed", stage=STAGE, step="parse file", file=source.rel, exc=exc)
        return _Indexed({}, problem, content_hash, {}, None)
    by_name: dict[str, list[PySymbol]] = {}
    for symbol in index_python_module(tree, text):
        by_name.setdefault(symbol.name, []).append(symbol)
    imports = _module_imports(tree)
    found_words = python_tree_facts(tree) if words else None
    if content_hash is not None:
        facts = _PyFacts(tuple((name, tuple(symbols)) for name, symbols in by_name.items()), tuple(imports.items()))
        PY_FACTS.save(store, content_hash, facts)
        if found_words is not None:
            PYTHON_WORDS.save(store, content_hash, found_words)
    return _Indexed(by_name, None, content_hash, imports, found_words)


# ── Ranking ──────────────────────────────────────────────────────────────


def file_hint_matches(rel_path: str, file_hint: str) -> bool:
    """True when ``file_hint`` is a substring of the repo-relative POSIX path, or
    a glob matching part of it. Case-sensitive on every platform, so a hint means
    the same thing on Windows and POSIX."""
    normalized = rel_path.replace("\\", "/")
    hint = file_hint.replace("\\", "/")
    return hint in normalized or fnmatch.fnmatchcase(normalized, f"*{hint}*")


def score_candidate(candidate: SymbolCandidate, file_hint: str | None, layout: SymbolLayout) -> float:
    if file_hint and file_hint_matches(candidate.file, file_hint):
        return 1.0
    if candidate.file.startswith(layout.primary_prefixes):
        score = 0.5
    elif candidate.file.startswith(layout.secondary_prefixes):
        score = 0.4
    else:
        score = 0.1
    if candidate.is_test:
        score -= _TEST_PENALTY
    score -= _SCOPE_PENALTY.get(candidate.scope, 0.0)
    return round(max(score, 0.0), 2)


def rank(candidates: list[SymbolCandidate], file_hint: str | None, layout: SymbolLayout) -> list[SymbolCandidate]:
    """Score every candidate, then sort by score, scope, path depth, file and line."""
    for candidate in candidates:
        candidate.score = score_candidate(candidate, file_hint, layout)
    return sorted(
        candidates,
        key=lambda c: (
            -c.score,
            _SCOPE_RANK.get(c.scope, len(SCOPES)),
            c.file.count("/"),
            c.file,
            c.start_line,
        ),
    )


def normalize_kind_filter(kind_filter: str | None) -> str | None:
    """None or "none" mean no filter; anything else must be a ``SymbolKind``."""
    if kind_filter is None or kind_filter == "none":
        return None
    if kind_filter not in SYMBOL_KINDS:
        raise ValueError(f"kind {kind_filter!r} is not one of {', '.join(SYMBOL_KINDS)} (or 'none')")
    return kind_filter


def configured_side(config: Config, side: str) -> tuple[str, Problem | None]:
    """The side a ``side`` search covers under ``config``, and the
    `not_configured` limitation when ``both`` narrowed to Python because the
    config has no ``[frontend]``. Python needs no table; ``frontend`` without
    one raises `NotConfigured`."""
    if side == "frontend":
        config.require("frontend")
    if side != "both" or config.frontend is not None:
        return side, None
    note = limitation(
        "not_configured",
        stage=STAGE,
        file=config.display,
        line=None,
        message="no [frontend] table: TypeScript definitions were not searched",
    )
    return "backend", note


# ── Index ────────────────────────────────────────────────────────────────


class SymbolIndex:
    """Symbol lookup over every Python file in the repository and the frontend root (TS/JS).

    Owns the per-file Python index; TypeScript declarations come from the shared
    ``FactsCache``. Each query walks its roots, so new and deleted files are seen
    without any root-level cache.
    """

    def __init__(
        self,
        repo_root: Path,
        facts: FactsCache,
        layout: SymbolLayout,
        *,
        clock: Callable[[], int] = time.time_ns,
        store: FactStore | None = None,
    ) -> None:
        """``store``: where each Python file's index is kept between processes (default: nowhere)."""
        self.repo_root = repo_root.resolve()
        self.facts = facts
        self.layout = layout
        self._clock = clock
        self._store = store if store is not None else NO_STORE
        self._lock = threading.RLock()
        self._py: dict[str, _PyEntry] = {}
        self._plain: dict[str, _PlainEntry] = {}
        # ``module_name_for`` by normalized path, with the path and import root it was computed from.
        self._modules: dict[str, tuple[str, str, str | None]] = {}

    @property
    def backend_root(self) -> Path | None:
        root = self.layout.backend_root
        return None if root is None else self.repo_root / root

    def _visible_files(self) -> frozenset[str]:
        """The files git sees, so ignored build output never ranks. Raises ``RepoFilesError``."""
        return list_repo_files(self.repo_root).files

    def clear(self) -> None:
        with self._lock:
            self._py.clear()
            self._plain.clear()
            self._modules.clear()

    # Python ----------------------------------------------------------------

    def _python_entry(self, source: SourceFile, *, words: bool = False) -> _PyEntry:
        key = cache_key(source.path)
        entry = self._py.get(key)
        if entry is not None and self._entry_still_valid(entry, source) and (entry.words_attempted or not words):
            return entry
        racy = is_racy(source.stamp, self._clock())
        indexed = _index_python_file(source, digest=racy, words=words, store=self._store)
        content_hash = indexed.content_hash if racy else None
        entry = _PyEntry(
            source.stamp,
            racy,
            content_hash,
            indexed.by_name,
            indexed.problem,
            indexed.imports,
            words=indexed.words,
            words_attempted=words,
        )
        # A read failure can clear without a stamp change (permissions), and a
        # racy entry without a hash cannot be validated later.
        if not (indexed.problem is not None and indexed.problem.step == "read file") and not (
            racy and content_hash is None
        ):
            self._py[key] = entry
        return entry

    def _entry_still_valid(self, entry: _PyEntry | _PlainEntry, source: SourceFile) -> bool:
        """Same stamp, and for an entry stored inside the racy window, same
        content; an entry confirmed after the window drops its hash."""
        if entry.stamp != source.stamp:
            return False
        if not entry.racy:
            return True
        if _try_content_hash(source.path) != entry.content_hash:
            return False
        if not is_racy(source.stamp, self._clock()):
            entry.racy = False
            entry.content_hash = None
        return True

    def _module_name(self, source: SourceFile, package_dirs: AbstractSet[str]) -> str:
        """The dotted name Python imports the file by.

        Under the backend root that is its path from the root. Elsewhere the
        import root is the first directory up the tree without an
        ``__init__.py`` (``package_dirs`` holds those that have one), so
        ``src/pkg/mod.py`` is ``pkg.mod`` and a loose script is its stem. A
        path that is no module name falls back to the repository path.
        """
        backend_root = self.backend_root
        if backend_root is not None and source.path.is_relative_to(backend_root):
            import_root = backend_root
        else:
            directory = posixpath.dirname(source.rel)
            while directory and directory in package_dirs:
                directory = posixpath.dirname(directory)
            import_root = self.repo_root / directory
        key = cache_key(source.path)
        path, root = str(source.path), str(import_root)
        held = self._modules.get(key)
        if held is None or held[0] != path or held[1] != root:
            held = self._modules[key] = (path, root, module_name_for(source.path, import_root))
        return held[2] or source.rel

    def _python_sources(self, problems: list[Problem]) -> list[SourceFile]:
        return iter_source_files(
            self.repo_root, PY_SUFFIXES, self.repo_root, problems, stage=STAGE, visible=self._visible_files()
        )

    def _build(self, files: list[SourceFile], *, words: bool) -> list[_PyEntry | Problem]:
        def build(source: SourceFile) -> _PyEntry | Problem:
            try:
                return self._python_entry(source, words=words)
            except Exception as exc:  # noqa: BLE001 - one file must not stop the index
                return diagnostic("analysis_failed", stage=STAGE, step="index symbols", file=source.rel, exc=exc)

        # Threads only on a free-threaded Python: under the GIL the parse and walk are serial anyway.
        if sys._is_gil_enabled():
            return list(map(build, files))
        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
            return list(pool.map(build, files))

    def _forget_others(self, files: list[SourceFile]) -> None:
        """Drops the entries of files the walk no longer returned."""
        seen = {cache_key(source.path) for source in files}
        for held in (self._py, self._plain, self._modules):
            for key in [k for k in held if k not in seen]:
                del held[key]

    def _python_files(self, problems: list[Problem], *, words: bool = False) -> list[tuple[SourceFile, _PyEntry]]:
        files = self._python_sources(problems)
        package_dirs = {posixpath.dirname(f.rel) for f in files if f.path.name == "__init__.py"}
        built = self._build(files, words=words)
        entries = []
        for source, entry in zip(files, built, strict=True):
            if isinstance(entry, Problem):
                problems.append(entry)
                continue
            if entry.problem is not None:
                problems.append(entry.problem)
            module = self._module_name(source, package_dirs)
            if entry.module != module:
                entry.module, entry.classes = module, None
            entries.append((source, entry))
        self._forget_others(files)
        return entries

    def _class_records(self, source: SourceFile, entry: _PyEntry) -> list[ClassRec]:
        """The file's classes with their members, built once per cached entry from its symbols.

        A class-scope symbol belongs to the innermost class whose line range holds it,
        not to the class its ``container`` names: that is only a name, and a
        function-local class shares it with a module-level one.
        """
        if entry.classes is None:
            module = entry.module
            is_package = source.path.name == "__init__.py"
            symbols = [symbol for group in entry.by_name.values() for symbol in group]
            classes = sorted(
                (s for s in symbols if s.kind in ("class", "interface", "enum")),
                key=lambda s: (s.line, -(s.end_line or s.line)),
            )

            def innermost(symbol: PySymbol) -> PySymbol | None:
                inside = [c for c in classes if c is not symbol and c.line <= symbol.line <= (c.end_line or c.line)]
                return max(inside, key=lambda c: c.line, default=None)

            members: dict[int, dict[str, MemberRec]] = {}
            for symbol in symbols:
                if symbol.scope == "class" and (parent := innermost(symbol)) is not None:
                    members.setdefault(id(parent), {})[symbol.name] = MemberRec(symbol.line, symbol.kind)
            records: list[ClassRec] = []
            qualnames: dict[int, str] = {}
            for symbol in classes:
                parent = innermost(symbol) if symbol.scope == "class" else None
                qualname = (
                    f"{qualnames[id(parent)]}.{symbol.name}"
                    if parent is not None and id(parent) in qualnames
                    else symbol.name
                )
                qualnames[id(symbol)] = qualname
                own = dict(members.get(id(symbol), {}))
                own.update((attr, MemberRec(symbol.line, "variable")) for attr in symbol.instance_attrs)
                records.append(
                    ClassRec(
                        symbol.name,
                        qualname,
                        source.rel,
                        module,
                        symbol.line,
                        symbol.end_line or symbol.line,
                        tuple(_resolve_base(path, module, is_package, entry) for path in symbol.bases),
                        symbol.kind == "interface",
                        symbol.scope == "local",
                        own,
                    )
                )
            entry.classes = records
        return entry.classes

    def _annotate_protocols(
        self, candidates: list[SymbolCandidate], entries: list[tuple[SourceFile, _PyEntry]]
    ) -> None:
        """Set ``protocol_method`` and ``protocols`` on the Python method candidates."""
        methods = [c for c in candidates if c.kind == "method" and c.scope == "class"]
        if not methods:
            return
        table = ClassTable(rec for source, entry in entries for rec in self._class_records(source, entry))
        for candidate in methods:
            owner = table.owner_of(candidate.file, candidate.start_line)
            if owner is None:
                continue
            candidate.protocol_method = owner.protocol
            candidate.protocols = table.matching_protocols(owner, candidate.name)

    def _signatures(
        self, source: SourceFile, entry: _PyEntry, symbols: list[PySymbol], problems: list[Problem]
    ) -> list[str]:
        """Headers of ``symbols`` (all from ``source``), built at most once per cached entry.

        A header that could not be built is ``""`` and a problem, and is not cached: the next call tries again.
        """
        missing = [symbol for symbol in symbols if symbol.node not in entry.signatures]
        if missing:
            text, problem = read_python_source(source.path, source.rel, stage=STAGE)
            if text is None:
                problems.append(
                    problem
                    or diagnostic(
                        "read_failed",
                        stage=STAGE,
                        step="read file",
                        file=source.rel,
                        message=f"could not read {source.rel}",
                    )
                )
            else:
                try:
                    entry.signatures.update(python_signatures(text, missing))
                except PARSE_ERRORS as exc:
                    problems.append(
                        diagnostic("parse_failed", stage=STAGE, step="parse file", file=source.rel, exc=exc)
                    )
                else:
                    if any(symbol.node not in entry.signatures for symbol in missing):
                        problems.append(
                            diagnostic(
                                "analysis_failed",
                                stage=STAGE,
                                step="read signatures",
                                file=source.rel,
                                message=f"{source.rel} changed while it was read: some signatures are missing; run the query again",
                            )
                        )
        return [entry.signatures.get(symbol.node, "") for symbol in symbols]

    def python_candidates(self, name: str, kind_filter: str | None, problems: list[Problem]) -> list[SymbolCandidate]:
        out = []
        entries = self._python_files(problems)
        for source, entry in entries:
            symbols = [s for s in entry.by_name.get(name, ()) if kind_filter is None or s.kind == kind_filter]
            for symbol, signature in zip(symbols, self._signatures(source, entry, symbols, problems), strict=True):
                out.append(
                    SymbolCandidate(
                        name=symbol.name,
                        file=source.rel,
                        start_line=symbol.line,
                        end_line=symbol.end_line,
                        kind=symbol.kind,
                        signature=signature,
                        language="python",
                        scope=symbol.scope,
                        container=symbol.container,
                        exported=None,
                        is_test=is_test_path(source.rel),
                    )
                )
        self._annotate_protocols(out, entries)
        return out

    def python_universe(
        self, problems: list[Problem]
    ) -> tuple[list[SymbolRow], list[tuple[str, FileStamp, CodeWords | PlainWords]]]:
        """What the docs check takes from the Python index: every symbol as a ``SymbolRow``, and the
        code words of every indexed file that parses and whose stamp is settled, as ``(rel, stamp,
        words)``. Both come from one walk and, for a file not stored yet, one parse.

        A file whose stored facts read back plainly (``doc_universe``) builds no ``PySymbol``; its
        rows and words are kept by stamp beside ``_py``, under the same racy rule."""
        from stack_intel.doc_report import symbol_rows

        with self._lock:
            files = self._python_sources(problems)
            held = [self._universe_entry(source) for source in files]
            misses = [source for source, entry in zip(files, held, strict=True) if entry is None]
            built = iter(self._build(misses, words=True))
            rows: list[SymbolRow] = []
            words: list[tuple[str, FileStamp, CodeWords | PlainWords]] = []
            for source, entry in zip(files, held, strict=True):
                found = next(built) if entry is None else entry
                if isinstance(found, Problem):
                    problems.append(found)
                    continue
                if isinstance(found, _PlainEntry):
                    rows.extend(found.rows)
                else:
                    if found.problem is not None:
                        problems.append(found.problem)
                    rows.extend(
                        symbol_rows((source.rel, symbol) for group in found.by_name.values() for symbol in group)
                    )
                if found.words is not None and not found.racy:
                    words.append((source.rel, source.stamp, found.words))
            self._forget_others(files)
            return rows, words

    def _universe_entry(self, source: SourceFile) -> _PyEntry | _PlainEntry | None:
        """The file's entry with its words when one is still valid, else one read from its stored facts;
        None when it has to be indexed."""
        key = cache_key(source.path)
        entry = self._py.get(key)
        if entry is not None and entry.words_attempted and self._entry_still_valid(entry, source):
            return entry
        plain = self._plain.get(key)
        if plain is not None and self._entry_still_valid(plain, source):
            return plain
        plain = self._read_plain(source)
        if plain is None:
            self._plain.pop(key, None)
        else:
            self._plain[key] = plain
        return plain

    def _read_plain(self, source: SourceFile) -> _PlainEntry | None:
        if self._store is NO_STORE:
            return None
        racy = is_racy(source.stamp, self._clock())
        _, digest, _ = read_bytes_with_digest(source.path, source.rel, stage=STAGE)
        if digest is None:
            return None
        facts = self._store.get(PY_FACTS.extractor, digest)
        stored_words = self._store.get(PYTHON_WORDS.extractor, digest) if facts is not None else None
        if stored_words is None:
            return None
        from stack_intel import doc_universe

        rows = doc_universe.python_rows(facts, source.rel)
        words = doc_universe.plain_words(stored_words) if rows is not None else None
        if rows is None or words is None:
            return None
        return _PlainEntry(source.stamp, racy, digest if racy else None, rows, words)

    def python_symbols(self, problems: list[Problem]) -> list[tuple[str, PySymbol]]:
        """Every indexed Python symbol as ``(rel, symbol)``."""
        with self._lock:
            return self._symbols(self._python_files(problems))

    @staticmethod
    def _symbols(entries: list[tuple[SourceFile, _PyEntry]]) -> list[tuple[str, PySymbol]]:
        return [
            (source.rel, symbol)
            for source, entry in entries
            for symbols in entry.by_name.values()
            for symbol in symbols
        ]

    def python_symbol_signatures(self, problems: list[Problem]) -> list[tuple[str, PySymbol, str]]:
        """Every indexed Python symbol as ``(rel, symbol, signature)``: builds every header, for the dump."""
        with self._lock:
            out = []
            for source, entry in self._python_files(problems):
                symbols = [symbol for group in entry.by_name.values() for symbol in group]
                out.extend(
                    (source.rel, symbol, signature)
                    for symbol, signature in zip(
                        symbols, self._signatures(source, entry, symbols, problems), strict=True
                    )
                )
            return out

    # TypeScript ------------------------------------------------------------

    def _typescript_files(self, problems: list[Problem]) -> list[tuple[SourceFile, tuple[TsDecl, ...]]]:
        if self.layout.frontend_root is None:
            return []
        root, files = self._typescript_sources(problems)
        by_rel = self.facts.facts_for(files, root=root, suffixes=TS_SUFFIXES)
        out = []
        for source in files:
            file_facts = by_rel[source.rel]
            problems.extend(facts_problems(file_facts, stage=STAGE))
            out.append((source, file_facts.decls))
        return out

    def _typescript_sources(self, problems: list[Problem]) -> tuple[Path, list[SourceFile]]:
        frontend_root = self.layout.frontend_root
        if frontend_root is None:
            return self.repo_root, []
        missing_root = frontend_not_found_problem(self.repo_root, frontend_root)
        if missing_root is not None:
            raise ToolchainUnavailable(missing_root)
        root = self.repo_root / frontend_root
        files = iter_source_files(
            root,
            TS_SUFFIXES,
            self.repo_root,
            problems,
            stage=STAGE,
            generated_parent=root,
            visible=self._visible_files(),
        )
        return root, files

    @staticmethod
    def _typescript_named(
        name: str, kind_filter: str | None, files: Iterable[tuple[SourceFile, tuple[TsDecl, ...]]]
    ) -> list[SymbolCandidate]:
        return [
            SymbolCandidate(
                name=decl.name,
                file=source.rel,
                start_line=decl.line,
                end_line=decl.end_line,
                kind=decl.kind,
                signature=decl.signature,
                language="typescript",
                scope=decl.scope,
                container=decl.container,
                exported=decl.exported,
                is_test=is_test_path(source.rel),
            )
            for source, decls in files
            for decl in decls
            if decl.name == name and (kind_filter is None or decl.kind == kind_filter)
        ]

    def typescript_candidates(
        self, name: str, kind_filter: str | None, problems: list[Problem]
    ) -> list[SymbolCandidate]:
        return self._typescript_named(name, kind_filter, self._typescript_files(problems))

    def typescript_held(
        self, names: Collection[str], among: Collection[str]
    ) -> tuple[dict[str, list[SymbolCandidate]], list[str]]:
        """(the definitions of each of ``names`` in the frontend files ``among`` whose facts are
        already held, the files of ``among`` whose facts are not). Starts no helper and waits for
        none: while another thread reads the index, no file is held (`FactsCache.held`). Raises
        ``ToolchainUnavailable``."""
        if not self._lock.acquire(blocking=False):
            return {name: [] for name in names}, sorted(among)
        try:
            _, files = self._typescript_sources([])
            wanted = [source for source in files if source.rel in among]
            held = self.facts.held(wanted)
            read = [(source, held[source.rel].decls) for source in wanted if source.rel in held]
            found = {name: self._typescript_named(name, None, read) for name in names}
            return found, [source.rel for source in wanted if source.rel not in held]
        finally:
            self._lock.release()

    def typescript_universe(self, problems: list[Problem]) -> list[SymbolRow]:
        """``typescript_decls`` as symbol rows, most read straight from stored facts
        (``FactsCache.decl_rows_for``)."""
        from stack_intel.doc_report import symbol_rows

        if self.layout.frontend_root is None:
            return []
        root, files = self._typescript_sources(problems)
        by_rel = self.facts.decl_rows_for(files, root=root, suffixes=TS_SUFFIXES)
        rows: list[SymbolRow] = []
        for source in files:
            found = by_rel[source.rel]
            if isinstance(found, FileFacts):
                problems.extend(facts_problems(found, stage=STAGE))
                rows.extend(symbol_rows((source.rel, decl) for decl in found.decls))
            else:
                rows.extend(found)
        return rows

    def typescript_decls(self, problems: list[Problem]) -> list[tuple[str, TsDecl]]:
        """Every TypeScript declaration as ``(rel, decl)``."""
        return [(source.rel, decl) for source, decls in self._typescript_files(problems) for decl in decls]

    def _resolve_both(
        self, name: str, kind: str | None, candidates: list[SymbolCandidate], problems: list[Problem]
    ) -> ToolchainProblem | None:
        """Both sides into ``candidates``; the frontend's problem when it could not be searched."""
        frontend_problems: list[Problem] = []
        frontend_problem: ToolchainProblem | None = None
        # The helper is a separate process, so the Python index builds while it runs.
        with ThreadPoolExecutor(max_workers=1) as pool:
            # With this call's context, so the worker reads the caller's git listing (`one_listing`).
            run = contextvars.copy_context().run
            future = pool.submit(run, self.typescript_candidates, name, kind, frontend_problems)
            candidates.extend(self.python_candidates(name, kind, problems))
            try:
                candidates.extend(future.result())
            except ToolchainUnavailable as exc:
                frontend_problem = exc.problem
            except HelperError as exc:
                frontend_problem = exc.problem()
        if frontend_problem is not None:
            frontend_problems.append(
                diagnostic(
                    "frontend_unavailable",
                    stage=STAGE,
                    step="run typescript helper (facts mode)",
                    file=frontend_problem.missing,
                    message=f"frontend symbols were not searched: {frontend_problem.message}",
                    missing=frontend_problem.missing,
                    fix=frontend_problem.fix,
                    problem=frontend_problem.code,
                )
            )
        problems.extend(frontend_problems)
        return frontend_problem

    # Query -----------------------------------------------------------------

    def resolve(
        self,
        name: str,
        *,
        side: str = "both",
        kind_filter: str | None = None,
        file_hint: str | None = None,
    ) -> SymbolResult:
        """Ranked candidates whose name equals ``name`` exactly.

        ``side`` is ``backend``, ``frontend`` or ``both``. With ``frontend`` a
        missing frontend root or toolchain raises ``ToolchainUnavailable``
        (code ``frontend_not_found`` or the probe's code) and a failed helper
        run ``HelperError``; with ``both`` any of them keeps the backend
        candidates, with ``complete`` False, a ``frontend_unavailable``
        diagnostic carrying ``problem`` (the code), ``missing`` and ``fix``, and
        ``frontend_problem`` set (code ``helper_failed`` for a failed helper run).
        """
        if side not in SIDES:
            raise ValueError(f"side {side!r} is not one of {', '.join(SIDES)}")
        kind = normalize_kind_filter(kind_filter)
        problems: list[Problem] = []
        candidates: list[SymbolCandidate] = []
        frontend_problem: ToolchainProblem | None = None
        with self._lock, one_listing():
            if side == "backend":
                candidates.extend(self.python_candidates(name, kind, problems))
            elif side == "frontend":
                candidates.extend(self.typescript_candidates(name, kind, problems))
            else:
                frontend_problem = self._resolve_both(name, kind, candidates, problems)
        diagnostics, _ = partition(problems)
        return SymbolResult(
            candidates=rank(candidates, file_hint, self.layout),
            complete=not diagnostics,
            problems=problems,
            frontend_problem=frontend_problem,
        )


# ── CLI ──────────────────────────────────────────────────────────────────


def _envelope(problems: list[Problem], **payload: object) -> dict:
    diagnostics, limitations = partition(problems)
    return {
        "schema_version": SCHEMA_VERSION,
        "complete": not diagnostics,
        "diagnostics": [p.as_dict() for p in diagnostics],
        "analysis_limitations": [p.as_dict() for p in limitations],
        **payload,
    }


def add_arguments(parser: argparse.ArgumentParser) -> None:
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("name", nargs="?", help="exact symbol name")
    target.add_argument("--dump-ts", action="store_true", help="every TypeScript declaration under the frontend root")
    target.add_argument("--dump-py", action="store_true", help="every Python symbol in the repository")
    parser.add_argument("--side", choices=SIDES, default="both")
    parser.add_argument("--kind", choices=(*SYMBOL_KINDS, "none"))
    parser.add_argument("--file-hint")
    parser.add_argument("--json", action="store_true")


def _without_node(symbol: PySymbol) -> dict:
    return {key: value for key, value in asdict(symbol).items() if key != "node"}


def _dump_body(problems: list[Problem], key: str, rows: list[dict]) -> dict:
    counts = Counter(row["kind"] for row in rows)
    return _envelope(problems, counts=dict(sorted(counts.items())), **{key: rows})


def _cli_body(args: argparse.Namespace, index: SymbolIndex, config: Config) -> tuple[dict, list[Problem]]:
    """The JSON body for the CLI arguments and the problems found building it."""
    problems: list[Problem] = []
    if args.dump_ts:
        config.require_frontend()
        rows = [
            {"file": rel, **asdict(decl), "is_test": is_test_path(rel)}
            for rel, decl in index.typescript_decls(problems)
        ]
        return _dump_body(problems, "decls", rows), problems
    if args.dump_py:
        rows = [
            {"file": rel, **_without_node(symbol), "signature": signature, "is_test": is_test_path(rel)}
            for rel, symbol, signature in index.python_symbol_signatures(problems)
        ]
        rows.sort(key=lambda r: (r["file"], r["line"], r["column"], r["name"]))
        return _dump_body(problems, "symbols", rows), problems
    side, note = configured_side(config, args.side)
    result = index.resolve(args.name, side=side, kind_filter=args.kind, file_hint=args.file_hint)
    found = [*result.problems, *([note] if note is not None else [])]
    return _envelope(found, candidates=[asdict(c) for c in result.candidates]), found


def _print_text(body: dict, problems: list[Problem], *, dump: bool) -> None:
    for problem in problems:
        print(printable(f"warning: {problem.message}"), file=sys.stderr)
    if dump:
        for kind, count in body["counts"].items():
            print(f"{kind}: {count}")
        print(f"total: {sum(body['counts'].values())}")
        return
    for candidate in body["candidates"]:
        where = f"{candidate['file']}:{candidate['start_line']}-{candidate['end_line']}"
        print(
            printable(
                f"{candidate['score']:.2f} {candidate['kind']} ({candidate['scope']}) {where}  {candidate['signature']}"
            )
        )


def run(args: argparse.Namespace, context: Context) -> int:
    repo_root = context.repo_root
    config = context.config
    toolchain = functools.cache(functools.partial(find_toolchain, repo_root))
    # The shared store, so that what this reads is there for `symbol_refs` (`nav_ts.fix_index`).
    facts = FactsCache(repo_root, toolchain, store=fact_store.shared(repo_root))
    index = SymbolIndex(repo_root, facts, SymbolLayout.from_config(config), store=fact_store.shared(repo_root))
    try:
        body, problems = _cli_body(args, index, config)
    except NotConfigured as exc:
        print(f"stack-intel: {exc.describe('dump symbols')}", file=sys.stderr)
        return 2
    except ToolchainUnavailable as exc:
        print(printable(f"stack-intel: frontend toolchain unavailable: {exc}"), file=sys.stderr)
        return 2
    except HelperError as exc:
        problem = exc.problem()
        print(printable(f"stack-intel: {problem.message}. Fix: {problem.fix}"), file=sys.stderr)
        return 2
    except RepoFilesError as exc:
        print(printable(f"stack-intel: {exc}"), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(body, ensure_ascii=False))
    else:
        _print_text(body, problems, dump=args.dump_ts or args.dump_py)
    return 0
