"""The Python symbol indexer: every module-, class- and function-nested definition of one module.

Depends on the standard library and ``code_paths`` only, so a caller that needs the definitions of a
file (the code delta of a change) does not load the symbol index and what it imports.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from stack_intel.code_paths import split_source_lines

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
CONTROL_FLOW: tuple[type, ...] = (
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
class Import:
    """``level`` leading dots, ``module`` and, for ``from module import attr``, ``attr`` (``*`` for a star import)."""

    level: int
    module: str | None
    attr: str | None


def star_key(level: int, module: str | None) -> str:
    """The key ``module_imports`` gives ``from module import *``: no Python name starts with ``*``."""
    return f"*{'.' * level}{module or ''}"


def module_imports(tree: ast.Module) -> dict[str, Import]:
    """Every name a module-level import binds, also under ``if``/``try``, in source order: the last binding
    wins and holds the last place. A star import is there under ``star_key``.

    Function bodies are not walked: it would cost a pass over every node of the
    backend, and a base class or a decorator is named at module or class level.
    """
    found: list[ast.Import | ast.ImportFrom] = []
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif isinstance(node, CONTROL_FLOW):
            for inner in control_flow_bodies(node):
                pending.extend(inner)
    out: dict[str, Import] = {}
    for node in sorted(found, key=lambda node: (node.lineno, node.col_offset)):
        for alias in node.names:
            if isinstance(node, ast.Import):
                # `import a.b` binds `a`; `import a.b as m` binds `m` to a.b.
                module = alias.name if alias.asname else alias.name.split(".")[0]
                key, value = alias.asname or module, Import(0, module, None)
            elif alias.name == "*":
                key, value = star_key(node.level, node.module), Import(node.level, node.module, "*")
            else:
                key, value = alias.asname or alias.name, Import(node.level, node.module, alias.name)
            out.pop(key, None)
            out[key] = value
    return out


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


def target_names(target: ast.expr) -> Iterator[ast.Name]:
    if isinstance(target, ast.Name):
        yield target
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from target_names(target.value)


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


def control_flow_bodies(node: ast.stmt) -> list[list[ast.stmt]]:
    bodies = [getattr(node, "body", []) or [], getattr(node, "orelse", []) or [], getattr(node, "finalbody", []) or []]
    bodies.extend(handler.body for handler in getattr(node, "handlers", []) or [])
    bodies.extend(case.body for case in getattr(node, "cases", []) or [])
    return bodies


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
    the class names is walked whole.
    """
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
    """``(line, name)`` of each ``for name.attr`` in ``text``: a superset of the comprehension targets that store on
    a name.
    """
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
            for name in target_names(target):
                self.add(name.id, node, _assignment_kind(name.id, node), scope, container, at=name)

    def definitions(self, body: list[ast.stmt], scope: str, container: str | None) -> None:
        """Statements that run in a module or class body: their definitions
        belong to that scope, through any control-flow nesting.
        """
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
        elif isinstance(node, CONTROL_FLOW):
            if isinstance(node, (ast.For, ast.AsyncFor)):
                for name in target_names(node.target):
                    self.add(name.id, node, "variable", scope, container, at=name)
            for inner in control_flow_bodies(node):
                self.definitions(inner, scope, container)

    def walrus_targets(self, node: ast.stmt, scope: str, container: str | None) -> None:
        roots = _control_flow_headers(node) if isinstance(node, CONTROL_FLOW) else [node]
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
            elif isinstance(node, CONTROL_FLOW):
                for inner in control_flow_bodies(node):
                    self.nested(inner)
