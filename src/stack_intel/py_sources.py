"""Backend Python sources: walk, read, decode and parse one package, name its
modules, resolve imports, and record which module-level bindings reach a use.

``PySources`` loads ``<import_root>/<package>/**/*.py``, or with no package every
top-level module and regular package under ``import_root`` (``flat_tops``). Each step has its own
diagnostic (``list directory``, ``stat file``, ``read file``, ``decode file``,
``parse file``), and any other per-file exception becomes ``analysis_failed``
at step ``analyze module``, so one bad file never hides the others and never
passes as complete. Parsed modules are cached per file stamp; a file modified
within git's racy window is also checked by content hash. Given
``SharedModules``, a load hands each file's name, package flag, text and digest
to them, which may share the module's tree and scope with other loads of the
same bytes and parse it only when it is first read.

``ModuleScope`` lists the module-level bindings made by statements that run at
import (the top level and the bodies of ``if``, ``try``, ``with``, ``for``,
``while`` and ``match``; never an ``if TYPE_CHECKING:`` body or an
``if __name__ == "__main__":`` body) and answers which of them can reach a use,
which modules each statement imports, and where a name's value is changed in
place (``X.append(...)``, ``X[k] = v``, ``X.attr = v``).
"""

from __future__ import annotations

import ast
import bisect
import functools
import re
import sys
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from stack_intel import code_paths, py_escapes
from stack_intel.ast_nodes import (
    ExprCtx,
    FunctionNode,
    body_nodes,
    evaluated_children,
    literal_strings,
    start_position,
    statements,
)
from stack_intel.backend_model import Binding, BindingKind, PyModule
from stack_intel.code_paths import FileStamp, SourceFile
from stack_intel.code_words import python_tree_words
from stack_intel.problems import Problem, diagnostic, limitation

if TYPE_CHECKING:
    from stack_intel.module_changes import ChangesElsewhere, ImportCycles, ModuleUses, WordIndex

STAGE = "load backend sources"

_SEGMENT_ERRORS: tuple[type[Exception], ...] = (TypeError, ValueError, IndexError, UnicodeError)
_UNPARSE_ERRORS: tuple[type[BaseException], ...] = (RecursionError, ValueError, AttributeError, TypeError)

# One block a statement sits in: (id of the compound statement, branch label).
# A binding inside a conditional block reaches a use only "maybe", unless the
# use sits in that same block.
_Block = tuple[int, str]
# Where a binding sits: statement index, end position, enclosing blocks, and which of them may be skipped.
_At = tuple[int, tuple[int, int], tuple[_Block, ...], tuple[bool, ...]]

_TYPING_MODULES = frozenset({"typing", "typing_extensions"})
# Methods that change a list, dict or set in place.
MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "remove",
        "pop",
        "clear",
        "sort",
        "reverse",
        "update",
        "setdefault",
        "popitem",
        "add",
        "discard",
        "difference_update",
        "intersection_update",
        "symmetric_difference_update",
        "__setitem__",
        "__delitem__",
    }
)


@dataclass(frozen=True)
class StaticNames:
    """Names whose truth is known without running the module: ``flags`` bound to
    ``typing.TYPE_CHECKING`` (False at runtime), ``typing_modules`` bound to the
    ``typing`` module, and whether ``__name__`` keeps its import-time value (an
    imported module is never ``"__main__"``).
    """

    flags: frozenset[str]
    typing_modules: frozenset[str]
    dunder_name: bool

    def truth(self, test: ast.expr, depth: int = 0) -> bool | None:
        """False when ``test`` is never true when the module is imported, True
        when always, else None: ``TYPE_CHECKING`` and ``__name__ == "__main__"``
        combined with ``not``, ``and`` and ``or``.
        """
        if depth > _MAX_TRUTH_DEPTH:
            return None
        if isinstance(test, ast.Name):
            return False if test.id in self.flags else None
        if isinstance(test, ast.Attribute):
            is_flag = (
                test.attr == "TYPE_CHECKING"
                and isinstance(test.value, ast.Name)
                and test.value.id in self.typing_modules
            )
            return False if is_flag else None
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            inner = self.truth(test.operand, depth + 1)
            return None if inner is None else not inner
        if isinstance(test, ast.BoolOp):
            return self._bool_op_truth(test, depth)
        if isinstance(test, ast.Compare):
            return self._main_check_truth(test)
        return None

    def _bool_op_truth(self, test: ast.BoolOp, depth: int) -> bool | None:
        values = [self.truth(v, depth + 1) for v in test.values]
        stop = isinstance(test.op, ast.Or)
        if stop in values:
            return stop
        return (not stop) if all(v is not None for v in values) else None

    def _main_check_truth(self, test: ast.Compare) -> bool | None:
        """``__name__ == "__main__"`` is False on import, ``!=`` True."""
        if not self.dunder_name or len(test.ops) != 1:
            return None
        sides = (test.left, test.comparators[0])
        names = [s for s in sides if isinstance(s, ast.Name) and s.id == "__name__"]
        mains = [s for s in sides if isinstance(s, ast.Constant) and s.value == "__main__"]
        if len(names) != 1 or len(mains) != 1:
            return None
        if isinstance(test.ops[0], (ast.Eq, ast.Is)):
            return False
        if isinstance(test.ops[0], (ast.NotEq, ast.IsNot)):
            return True
        return None


_MAX_TRUTH_DEPTH = 50


def static_names(tree: ast.Module, *, nested: bool = False) -> StaticNames:
    """The ``StaticNames`` of a module, leaving out any name the module also binds
    some other way (``TYPE_CHECKING = True``, or a function's ``global
    TYPE_CHECKING`` and assignment). With ``nested``, they are the names for
    tests inside function and class bodies too, so a name any scope binds (a
    parameter ``TYPE_CHECKING``) is left out as well.
    """
    flags: set[str] = set()
    modules: set[str] = set()
    other: set[str] = set()
    for node in ast.walk(tree) if nested else _module_scope_nodes(tree):
        if isinstance(node, ast.ImportFrom):
            _from_import_names(node, flags, other)
        elif isinstance(node, ast.Import):
            _import_names(node, modules, other)
        else:
            name = bound_name(node)
            if name:
                other.add(name)
    return StaticNames(frozenset(flags - other), frozenset(modules - other), "__name__" not in other)


def _from_import_names(node: ast.ImportFrom, flags: set[str], other: set[str]) -> None:
    from_typing = node.level == 0 and node.module in _TYPING_MODULES
    for alias in node.names:
        if from_typing and alias.name == "TYPE_CHECKING":
            flags.add(alias.asname or alias.name)
        elif alias.name != "*":
            other.add(alias.asname or alias.name)


def _import_names(node: ast.Import, modules: set[str], other: set[str]) -> None:
    for alias in node.names:
        if alias.asname:
            bound, module = alias.asname, alias.name
        else:
            bound = module = alias.name.split(".")[0]
        (modules if module in _TYPING_MODULES else other).add(bound)


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _module_scope_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    """The nodes whose bindings are module names: what runs in the module's own
    scope (a ``def``'s decorators and defaults, not its body), and a binding in
    a function or class body of a name that body declares ``global``.
    """
    declares = any(isinstance(node, ast.Global) for node in statements(tree))
    todo: list[ast.AST] = list(ast.iter_child_nodes(tree))
    while todo:
        node = todo.pop()
        yield node
        todo.extend(_module_scope_children(node, declares=declares))


def _module_scope_children(node: ast.AST, *, declares: bool = True) -> list[ast.AST]:
    if isinstance(node, _SCOPES):
        args = getattr(node, "args", None)
        outer: list[ast.AST] = [*getattr(node, "decorator_list", ()), *getattr(node, "bases", ())]
        outer += [kw.value for kw in getattr(node, "keywords", ())]
        if args is not None:
            outer += [*args.defaults, *(d for d in args.kw_defaults if d is not None)]
        return outer + ([] if isinstance(node, ast.Lambda) or not declares else _global_bindings(node))
    if isinstance(node, _COMPREHENSIONS):
        # The loop targets are the comprehension's own; a walrus binds the module name.
        return [
            *(getattr(node, field) for field in ("elt", "key", "value") if hasattr(node, field)),
            *(part for gen in node.generators for part in (gen.iter, *gen.ifs)),
        ]
    return list(ast.iter_child_nodes(node))


def _global_bindings(scope: ast.AST) -> list[ast.AST]:
    """Bindings in ``scope``'s body, or in a scope nested in it, of names that
    scope declares ``global``.
    """
    declared: set[str] = set()
    found: list[ast.AST] = []
    nested: list[ast.AST] = []
    todo: list[ast.AST] = list(getattr(scope, "body", ()))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Global):
            declared.update(node.names)
        if isinstance(node, _SCOPES):
            nested.append(node)
            found.append(node)  # a nested def binds its name in this scope
            continue
        found.append(node)
        todo.extend(ast.iter_child_nodes(node))
    out = [node for node in found if _binds_any(node, declared)]
    for inner in nested:
        if not isinstance(inner, ast.Lambda):  # a lambda has no statements, so no `global`
            out.extend(_global_bindings(inner))
    return out


def _binds_any(node: ast.AST, names: set[str]) -> bool:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return any((a.asname or a.name).split(".")[0] in names for a in node.names)
    return bound_name(node) in names


def bound_name(node: ast.AST) -> str | None:
    """The name a node other than an import binds, if any."""
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.id
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def module_name_for(path: Path, import_root: Path) -> str | None:
    """Dotted module name of ``path`` under ``import_root`` (``pkg/__init__.py`` -> ``pkg``)."""
    try:
        parts = list(path.relative_to(import_root).parts)
    except ValueError:
        return None
    if not parts or not parts[-1].endswith(".py"):
        return None
    parts[-1] = parts[-1][: -len(".py")]
    if parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def resolve_relative(module: str, *, is_package: bool, level: int, target: str | None) -> str | None:
    """Absolute module for ``from <level dots><target> import ...`` written in ``module``.

    Returns None when the dots climb above the top-level package, as Python
    would raise ``ImportError`` there.
    """
    if level == 0:
        return target or None
    parts = module.split(".")
    package = parts if is_package else parts[:-1]
    keep = len(package) - (level - 1)
    if keep <= 0:
        return None
    base = package[:keep]
    if target:
        base = [*base, target]
    return ".".join(base)


# The analysing interpreter's list, which may differ from the app's by a module added or removed
# in another Python version.
_STDLIB_NAMES = frozenset(sys.stdlib_module_names) | frozenset(sys.builtin_module_names)

NAMESPACE_REASON = (
    "a top-level directory without __init__.py, which Python imports only when no installed package "
    "has that name; if it is your code, add an __init__.py to it"
)
TEST_REASON = "a test file, which the analysis does not read; rename it if the app imports it"


def stdlib_reason(spelled: str, name: str) -> str:
    return f"{spelled} shadows the standard library module {name}; rename it"


@dataclass(frozen=True)
class FlatTops:
    """The top-level names of a backend with no package, from the Python files under its import root.

    ``modules`` (``x.py``) and ``packages`` (``x/__init__.py``; a package wins over a module of the same
    name) are what ``import x`` loads from the import root, which a server puts first on ``sys.path``.
    ``unseen`` maps each other top-level name to why nothing under it is analyzed:

    - a directory holding Python files but no ``__init__.py``: Python makes it a namespace package only
      when no entry of ``sys.path`` has a regular module or package of that name, which depends on the
      environment (one named like the standard library is the standard library's: Python always takes
      a regular package over a namespace portion, so it is none of these);
    - a module or package named like the standard library: which one an import gets depends on whether
      the interpreter or the server imported the standard one first;
    - a name only test files have (``test_main.py``, ``conftest.py``, ``tests/``): no app imports them,
      and a test's ``TestClient(app)`` would read as a call that may change the app.

    A test file under a package is not loaded either (``code_paths.is_test_path``).
    """

    modules: frozenset[str]
    packages: frozenset[str]
    unseen: Mapping[str, str]

    def loads(self, parts: tuple[str, ...]) -> bool:
        """Whether the file at ``parts`` under the import root is a module of the backend."""
        if code_paths.is_test_path("/".join(parts)):
            return False
        if len(parts) == 1:
            stem = parts[0].removesuffix(".py")
            return stem in self.modules and stem not in self.packages
        return parts[0] in self.packages

    def holds(self, top: str) -> bool:
        return top in self.modules or top in self.packages or top in self.unseen

    def unread_reason(self, parts: tuple[str, ...]) -> str | None:
        """Why the file at ``parts`` is not loaded, when an import of it would run code the app has."""
        top = parts[0].removesuffix(".py") if len(parts) == 1 else parts[0]
        if top in self.unseen:
            return self.unseen[top]
        return TEST_REASON if code_paths.is_test_path("/".join(parts)) else None


def flat_tops(paths: Iterable[tuple[str, ...]]) -> FlatTops:
    """``FlatTops`` of the Python files at ``paths``, each the parts of its path under the import root."""
    modules: set[str] = set()
    packages: set[str] = set()
    directories: set[str] = set()
    run: set[str] = set()
    for parts in paths:
        top = parts[0].removesuffix(".py") if len(parts) == 1 else parts[0]
        if not top.isidentifier():
            continue
        if not code_paths.is_test_path("/".join(parts)):
            run.add(top)
        if len(parts) == 1:
            modules.add(top)
        elif parts[1:] == ("__init__.py",):
            packages.add(top)
        else:
            directories.add(top)
    unseen: dict[str, str] = {}
    for top in sorted(modules | packages | directories):
        if top in _STDLIB_NAMES:
            if top in modules or top in packages:
                unseen[top] = stdlib_reason(f"{top}/" if top in packages else f"{top}.py", top)
        elif top not in modules and top not in packages:
            unseen[top] = NAMESPACE_REASON
        elif top not in run:
            unseen[top] = TEST_REASON
    return FlatTops(
        modules=frozenset(modules - _STDLIB_NAMES - unseen.keys()),
        packages=frozenset(packages - _STDLIB_NAMES - unseen.keys()),
        unseen=unseen,
    )


@functools.lru_cache(maxsize=1024)
def _source_lines(text: str) -> tuple[str, ...]:
    """The lines of ``text`` with their line breaks, split the way ``ast``
    counts lines; cached, so messages do not split a module again per node.
    """
    lines: list[str] = []
    start = 0
    for match in _LINE_END.finditer(text):
        lines.append(text[start : match.end()])
        start = match.end()
    if start < len(text):
        lines.append(text[start:])
    return tuple(lines)


_LINE_END = re.compile(r"\r\n|\r|\n")


def source_segment(text: str, node: ast.AST) -> str | None:
    """``ast.get_source_segment`` over the cached lines (columns are UTF-8 offsets)."""
    first, last = getattr(node, "lineno", None), getattr(node, "end_lineno", None)
    start, end = getattr(node, "col_offset", None), getattr(node, "end_col_offset", None)
    if first is None or last is None or start is None or end is None:
        return None
    first -= 1
    last -= 1
    lines = _source_lines(text)
    if not 0 <= first <= last < len(lines):
        return None
    if first == last:
        return lines[first].encode()[start:end].decode()
    head = lines[first].encode()[start:].decode()
    tail = lines[last].encode()[:end].decode()
    return head + "".join(lines[first + 1 : last]) + tail


def source_text(mod: PyModule, node: ast.AST, limit: int = 200) -> str:
    """Source text of ``node`` for messages, collapsed to one line and capped at ``limit``."""
    text = None
    try:
        text = source_segment(mod.text, node)
    except _SEGMENT_ERRORS:
        text = None
    if text is None:
        try:
            text = ast.unparse(node)
        except _UNPARSE_ERRORS:
            text = f"<{type(node).__name__}>"
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# A statement cannot be written without its keyword, and the walks for these two are much of a warm build.
_DEL = re.compile(r"\bdel\b")
_GLOBAL = re.compile(r"\bglobal\b")


class ParsedModule(Protocol):
    @property
    def text(self) -> str: ...

    @property
    def tree(self) -> ast.Module: ...


@dataclass(frozen=True)
class _ExecStmt:
    """A statement that runs at import, with its position and enclosing blocks."""

    node: ast.stmt
    index: int  # top-level statement index
    blocks: tuple[_Block, ...]  # enclosing compound blocks, outermost first
    conditional: tuple[bool, ...]  # per block: whether it may be skipped
    parent: _ExecStmt | None  # the compound statement whose block holds this one


# How an import is lazy (PEP 810): the ``lazy`` keyword, its module listed in a
# literal ``__lazy_modules__``, or a ``__lazy_modules__`` the analysis cannot read.
LazyHow = Literal["keyword", "listed", "unknown"]


@dataclass(frozen=True)
class ImportRun:
    """Modules an import statement runs, and where: in top-level statement
    ``index``, at source position ``pos`` (``_run_position`` of the import, or of
    the read that runs a lazy import). A lazy import runs them at the first use of the name it
    binds in code that runs at import (``use_line``); ``index`` is None when
    nothing there uses it, so they run later or never, unless another module
    reads the name first. ``line`` is the import's own.

    ``source`` and ``names`` are the module and names of a from-import (``*`` for
    a star import): reading a name another module binds lazily runs that lazy
    import too. ``binds`` is the name a lazy import binds, which such a read of
    this module reaches.
    """

    index: int | None
    modules: tuple[str, ...]
    conditional: bool
    line: int
    lazy: LazyHow | None = None
    use_line: int | None = None
    pos: tuple[int, int] = (0, 0)
    source: str | None = None
    names: tuple[str, ...] = ()
    binds: str | None = None


@dataclass(frozen=True)
class AttributeRead:
    """An attribute read at import on a name an import binds (``routers.users``
    after ``from . import routers``): ``modules`` are what the name may hold.
    """

    index: int
    pos: tuple[int, int]
    conditional: bool
    line: int
    modules: tuple[str, ...]
    attrs: tuple[str, ...]


@dataclass(frozen=True)
class _Load:
    """A read of a module name in code that runs at import, with the attributes
    read on it (``a.b.c`` reads ``("b", "c")`` on ``a``).
    """

    stmt: _ExecStmt
    name: ast.Name
    attrs: tuple[str, ...]
    conditional: bool
    at: tuple[int, int]  # start of the statement holding it, see ``_import_time_roots``


@dataclass(frozen=True)
class _Bound:
    binding: Binding
    end: tuple[int, int]  # position after which the name holds this value
    blocks: tuple[_Block, ...]
    conditional_blocks: frozenset[_Block]


class ModuleScope:
    """Module-level bindings of one module, in execution order.

    A use sees the bindings made before it (by source position, which is
    execution order for straight-line module code). Walking back from the use,
    every binding counts until one that certainly ran: a binding in a block that
    may be skipped (``if``/``elif``/``else``, a loop body, an ``except`` handler,
    ``try``'s ``else``, a ``match`` case) only "maybe" replaces the earlier ones,
    unless the use sits inside that same block. ``try`` and ``with`` bodies count
    as running. Function and class bodies bind no module names here. A block
    that never runs on import (``if TYPE_CHECKING:``) is left out, and the
    ``else`` of such a test always runs.
    """

    def __init__(self, mod: ParsedModule, resolve_import: Callable[[int, str | None], str | None]) -> None:
        self.module = mod
        self._resolve_import = resolve_import
        self._static = static_names(mod.tree)
        self._stmts: list[_ExecStmt] = []
        self._by_name: dict[str, list[_Bound]] = {}
        self._stars: list[_Bound] = []
        self._top_starts: list[tuple[int, int]] = []
        self._top_ends: list[tuple[int, int]] = []
        for _index, stmt in enumerate(mod.tree.body):
            self._top_starts.append(_stmt_start(stmt))
            self._top_ends.append(_end(stmt))
        self._collect()
        self._stmts_by_index: dict[int, list[_ExecStmt]] = {}
        for exec_stmt in self._stmts:
            self._stmts_by_index.setdefault(exec_stmt.index, []).append(exec_stmt)
        self._starts_by_index: dict[int, list[tuple[int, int]]] = {
            index: [_stmt_start(s.node) for s in stmts] for index, stmts in self._stmts_by_index.items()
        }
        self._mutations: _Mutations | None = None
        self._escapes: py_escapes.Escapes | None = None
        self._loads: dict[str, list[_Load]] | None = None
        self._global_names: frozenset[str] | None = None
        self._deleted: frozenset[str] | None = None
        self._uses: ModuleUses | None = None
        for bound_list in self._by_name.values():
            bound_list.sort(key=lambda b: b.end)
        self._stars.sort(key=lambda b: b.end)
        self.bindings: Mapping[str, tuple[Binding, ...]] = {
            name: tuple(b.binding for b in bound) for name, bound in self._by_name.items()
        }
        self.star_imports: tuple[Binding, ...] = tuple(b.binding for b in self._stars)

    def _collect(self) -> None:
        todo: list[tuple[list[ast.stmt], int | None, tuple[_Block, ...], tuple[bool, ...], _ExecStmt | None]] = [
            (self.module.tree.body, None, (), (), None)
        ]
        while todo:
            body, top, blocks, cond, parent = todo.pop()
            for position, stmt in enumerate(body):
                index = position if top is None else top
                exec_stmt = _ExecStmt(stmt, index, blocks, cond, parent)
                self._stmts.append(exec_stmt)
                self._bind_stmt(stmt, index, blocks, cond)
                for label, sub, may_skip in _child_blocks(stmt, self._static):
                    todo.append((sub, index, (*blocks, (id(stmt), label)), (*cond, may_skip), exec_stmt))
        self._stmts.sort(key=lambda s: _stmt_start(s.node))

    def _add(
        self,
        name: str,
        kind: BindingKind,
        node: ast.AST,
        value: ast.expr | None,
        index: int,
        end: tuple[int, int],
        blocks: tuple[_Block, ...],
        cond: tuple[bool, ...],
        *,
        imported_from: str | None = None,
        imported_name: str | None = None,
        always_maybe: bool = False,
    ) -> None:
        conditional_blocks = frozenset(b for b, c in zip(blocks, cond, strict=False) if c)
        binding = Binding(
            name=name,
            index=index,
            kind=kind,
            node=node,
            value=value,
            conditional=bool(conditional_blocks) or always_maybe,
            imported_from=imported_from,
            imported_name=imported_name,
        )
        if always_maybe:
            # A loop target may never be bound (an empty iterable).
            conditional_blocks = conditional_blocks | {(id(node), "maybe")}
        bound = _Bound(binding, end, blocks, conditional_blocks)
        if kind == "star_import":
            self._stars.append(bound)
        else:
            self._by_name.setdefault(name, []).append(bound)

    def _bind_target(
        self, target: ast.expr, value: ast.expr | None, kind: BindingKind, stmt: ast.stmt, *ctx: *_At
    ) -> None:
        if isinstance(target, ast.Name):
            self._add(target.id, kind, stmt, value, *ctx)
        elif isinstance(target, (ast.Tuple, ast.List)):
            pairwise = (
                isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)
                and not any(isinstance(e, ast.Starred) for e in (*target.elts, *value.elts))
            )
            for k, elt in enumerate(target.elts):
                inner = value.elts[k] if pairwise and isinstance(value, (ast.Tuple, ast.List)) else None
                self._bind_target(elt.value if isinstance(elt, ast.Starred) else elt, inner, kind, stmt, *ctx)
        elif isinstance(target, ast.Starred):
            self._bind_target(target.value, None, kind, stmt, *ctx)

    def _bind_stmt(self, stmt: ast.stmt, index: int, blocks: tuple[_Block, ...], cond: tuple[bool, ...]) -> None:
        end = _end(stmt)
        ctx = (index, end, blocks, cond)
        for walrus in _executed_walrus(stmt):
            assert isinstance(walrus.target, ast.Name)
            self._add(walrus.target.id, "walrus", walrus, walrus.value, index, _end(walrus), blocks, cond)
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            self._bind_assignment(stmt, ctx)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._add(stmt.name, "def", stmt, None, *ctx)
        elif isinstance(stmt, ast.ClassDef):
            self._add(stmt.name, "class", stmt, None, *ctx)
        elif isinstance(stmt, ast.TypeAlias):
            name = stmt.name
            if isinstance(name, ast.Name):
                self._add(name.id, "type_alias", stmt, stmt.value, *ctx)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            self._bind_import(stmt, ctx)
        else:
            self._bind_block_names(stmt, ctx)

    def _bind_assignment(self, stmt: ast.Assign | ast.AnnAssign | ast.AugAssign, ctx: _At) -> None:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                self._bind_target(target, stmt.value, "assign", stmt, *ctx)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self._bind_target(stmt.target, stmt.value, "annotated_assign", stmt, *ctx)
        else:
            self._bind_target(stmt.target, None, "augmented_assign", stmt, *ctx)

    def _bind_import(self, stmt: ast.Import | ast.ImportFrom, ctx: _At) -> None:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    self._add(alias.asname, "import", stmt, None, *ctx, imported_from=alias.name)
                else:
                    top = alias.name.split(".")[0]
                    self._add(top, "import", stmt, None, *ctx, imported_from=top)
            return
        source = self._resolve_import(stmt.level or 0, stmt.module)
        for alias in stmt.names:
            if alias.name == "*":
                self._add("*", "star_import", stmt, None, *ctx, imported_from=source)
            else:
                self._add(
                    alias.asname or alias.name,
                    "from_import",
                    stmt,
                    None,
                    *ctx,
                    imported_from=source,
                    imported_name=alias.name,
                )

    def _bind_block_names(self, stmt: ast.stmt, ctx: _At) -> None:
        """Names a compound statement binds itself: a loop target, ``with ... as``,
        an ``except ... as`` name, a ``match`` capture.
        """
        index, _end_pos, blocks, cond = ctx
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._bind_loop_target(stmt.target, stmt, *ctx)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    self._bind_target(item.optional_vars, None, "with", stmt, *ctx)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            for k, handler in enumerate(stmt.handlers):
                if handler.name:
                    hblocks = (*blocks, (id(stmt), f"handler{k}"))
                    self._add(handler.name, "except", handler, None, index, _end(handler), hblocks, (*cond, True))
        elif isinstance(stmt, ast.Match):
            for k, case in enumerate(stmt.cases):
                cblocks = (*blocks, (id(stmt), f"case{k}"))
                for capture in _match_captures(case.pattern):
                    self._add(capture[0], "match", capture[1], None, index, _end(case.pattern), cblocks, (*cond, True))

    def _bind_loop_target(
        self,
        target: ast.expr,
        stmt: ast.stmt,
        index: int,
        _end_pos: tuple[int, int],
        blocks: tuple[_Block, ...],
        cond: tuple[bool, ...],
    ) -> None:
        # The target is bound before the body runs, so uses in the body see it.
        names: list[ast.Name] = []
        _target_names(target, names)
        start = (stmt.lineno, stmt.col_offset)
        for name in names:
            self._add(name.id, "for", stmt, None, index, start, blocks, cond, always_maybe=True)

    def resolve_import(self, level: int, target: str | None) -> str | None:
        """Absolute module that ``from <level dots><target> import ...`` here reads."""
        return self._resolve_import(level, target)

    def index_of(self, node: ast.AST) -> int | None:
        """Top-level statement index whose source span holds ``node``, if any."""
        pos = start_position(node)
        if pos is None:
            return None
        k = bisect.bisect_right(self._top_starts, pos) - 1
        if k < 0:
            return None
        return k if pos <= self._top_ends[k] else None

    def _use_blocks(self, at: int, pos: tuple[int, int]) -> tuple[_Block, ...]:
        """Blocks enclosing the deepest import-time statement at ``pos`` in statement ``at``.

        Statements nest, so the deepest one holding ``pos`` is the last one
        starting at or before it, or the nearest enclosing statement of that one
        (a bisect and a short walk up, not a scan of every nested statement).
        """
        stmts = self._stmts_by_index.get(at)
        if not stmts:
            return ()
        k = bisect.bisect_right(self._starts_by_index[at], pos) - 1
        found: _ExecStmt | None = stmts[k] if k >= 0 else None
        while found is not None and not (_stmt_start(found.node) <= pos <= _end(found.node)):
            found = found.parent
        return found.blocks if found is not None else ()

    def _use_position(self, at: int | None, node: ast.AST | None) -> tuple[int, int] | None:
        if at is None:
            return None
        pos = start_position(node)
        if pos is None or node is None or self.index_of(node) != at:
            pos = self._top_starts[at] if 0 <= at < len(self._top_starts) else None
        return pos

    def reaching(self, name: str, at: int | None, node: ast.AST | None = None) -> list[Binding]:
        """Bindings of ``name`` that may hold when the use runs, latest first.

        ``at`` is the top-level statement index of the use (None: after import,
        for function bodies and other deferred code); ``node`` places the use
        inside that statement. Star imports that ran after every certain
        binding are included; the caller checks whether they export ``name``.
        """
        pos = self._use_position(at, node)
        use_blocks = frozenset(self._use_blocks(at, pos)) if pos is not None and at is not None else frozenset()
        found: list[_Bound] = []
        certain_end: tuple[int, int] | None = None
        for bound in reversed(self._by_name.get(name, ())):
            if pos is not None and bound.end > pos:
                continue
            found.append(bound)
            if bound.conditional_blocks <= use_blocks:
                certain_end = bound.end
                break
        for star in self._stars:
            if pos is not None and star.end > pos:
                continue
            if certain_end is not None and star.end < certain_end:
                continue
            found.append(star)
        found.sort(key=lambda b: b.end, reverse=True)
        return [b.binding for b in found]

    def import_targets(self, *, lazy_modules: bool = True) -> list[ImportRun]:
        """The modules each import that runs at import runs, in source order.
        ``import a.b`` lists ``a`` then ``a.b``; ``from p import x`` lists ``p``
        then ``p.x`` (which is a module only when ``x`` is a submodule). Relative
        imports are absolute here; ones that climb above the package are left
        out. An import under a branch, loop or handler may be skipped.

        A lazy import (PEP 810) runs nothing where it stands: ``lazy import a.b``
        runs ``a`` at the first use of ``a`` and ``a.b`` at the first use of
        ``a.b``; ``lazy import a.b as c`` and ``lazy from p import x`` run all of
        their modules at the first use of the name they bind. ``lazy_modules``
        False ignores ``__lazy_modules__``, as Python before 3.15 does.
        """
        out: list[ImportRun] = []
        for exec_stmt in self._stmts:
            stmt = exec_stmt.node
            if isinstance(stmt, ast.Import):
                self._import_runs(exec_stmt, stmt, lazy_modules=lazy_modules, out=out)
            elif isinstance(stmt, ast.ImportFrom):
                self._from_import_runs(exec_stmt, stmt, lazy_modules=lazy_modules, out=out)
        return out

    def _import_runs(self, exec_stmt: _ExecStmt, stmt: ast.Import, *, lazy_modules: bool, out: list[ImportRun]) -> None:
        eager: list[str] = []
        for alias in stmt.names:
            chain = _module_and_parents(alias.name)
            how = self._lazy_how(exec_stmt, alias.name, lazy_modules=lazy_modules)
            if how is None:
                eager += chain
            elif alias.asname:
                out.append(self._lazy_run(exec_stmt, how, alias.asname, (), tuple(chain)))
            else:
                parts = alias.name.split(".")
                for depth, module in enumerate(chain):
                    run = self._lazy_run(exec_stmt, how, parts[0], tuple(parts[1 : depth + 1]), (module,), package=True)
                    out.append(run)
        if eager:
            out.append(
                ImportRun(
                    exec_stmt.index, tuple(eager), any(exec_stmt.conditional), stmt.lineno, pos=_run_position(exec_stmt)
                )
            )

    def _from_import_runs(
        self, exec_stmt: _ExecStmt, stmt: ast.ImportFrom, *, lazy_modules: bool, out: list[ImportRun]
    ) -> None:
        source = self._resolve_import(stmt.level or 0, stmt.module)
        if source is None:
            return
        chain = tuple(_module_and_parents(source))
        names = [alias for alias in stmt.names if alias.name != "*"]
        how = self._lazy_how(exec_stmt, source, lazy_modules=lazy_modules) if len(names) == len(stmt.names) else None
        if how is None:
            submodules = tuple(f"{source}.{alias.name}" for alias in names)
            out.append(
                ImportRun(
                    exec_stmt.index,
                    (*chain, *submodules),
                    any(exec_stmt.conditional),
                    stmt.lineno,
                    pos=_run_position(exec_stmt),
                    source=source,
                    names=tuple(alias.name for alias in stmt.names),
                )
            )
            return
        for alias in names:
            run = self._lazy_run(exec_stmt, how, alias.asname or alias.name, (), (*chain, f"{source}.{alias.name}"))
            out.append(replace(run, source=source, names=(alias.name,)))

    def _lazy_how(self, exec_stmt: _ExecStmt, module: str, *, lazy_modules: bool) -> LazyHow | None:
        """How an import of ``module`` is lazy, or None when it runs where it stands."""
        stmt = exec_stmt.node
        if getattr(stmt, "is_lazy", 0):
            return "keyword"
        if not lazy_modules or (isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__") or _in_try(exec_stmt):
            return None
        listed = self._lazy_modules(exec_stmt)
        if listed is None or listed == "unknown":
            return listed
        return "listed" if module in listed else None

    def _lazy_modules(self, exec_stmt: _ExecStmt) -> frozenset[str] | Literal["unknown"] | None:
        """The ``__lazy_modules__`` an import statement sees: None when there is
        none, "unknown" unless it is one unconditional literal list, tuple or set
        of strings that nothing may have changed.
        """
        name = "__lazy_modules__"
        at, node = exec_stmt.index, exec_stmt.node
        found = [b for b in self.reaching(name, at, node) if b.kind != "star_import"]
        if not found:
            return None
        value = found[0].value
        if (
            len(found) != 1
            or found[0].kind not in ("assign", "annotated_assign")
            or found[0].conditional
            or not isinstance(value, (ast.List, ast.Tuple, ast.Set))
            or self.mutated(name, at, node)
            or self.escaped(name, at, node)
        ):
            return "unknown"
        names = literal_strings(value.elts)
        return "unknown" if names is None else frozenset(names)

    def _lazy_run(
        self,
        exec_stmt: _ExecStmt,
        how: LazyHow,
        name: str,
        attrs: tuple[str, ...],
        modules: tuple[str, ...],
        *,
        package: bool = False,
    ) -> ImportRun:
        """Where the modules of a lazy import run: at the first read of ``name``
        followed by ``attrs`` that the import's binding reaches. With ``package``,
        ``name`` is the top package of ``import a.b``: a lazily imported submodule
        is an attribute of the package, so a read through any ``import a`` binding
        runs it too. A name a function may rebind through ``global`` may hold
        something else by then, so a read of it only maybe runs the import.
        """
        stmt = exec_stmt.node
        end = _end(stmt)
        rebound = name in self._global_names_bound()
        first: _Load | None = None
        conditional = True
        for load in self._import_time_loads().get(name, ()):
            if first is not None and load.stmt.index != first.stmt.index:
                break
            if load.attrs[: len(attrs)] != attrs or (load.name.lineno, load.name.col_offset) <= end:
                continue
            reaching = self.reaching(name, load.stmt.index, load.name)
            refers = [
                b for b in reaching if b.node is stmt or (package and b.kind == "import" and b.imported_from == name)
            ]
            if not refers:
                continue
            first = first or load
            maybe = (
                rebound
                or load.conditional
                or any(load.stmt.conditional)
                or len(refers) != len(reaching)
                or all(b.conditional for b in refers)
            )
            conditional = conditional and maybe
        binds = name if not attrs else None
        line = stmt.lineno
        if first is None:
            return ImportRun(None, modules, conditional=True, line=line, lazy=how, binds=binds)
        pos = _run_position(first.stmt, first.at)
        return ImportRun(first.stmt.index, modules, conditional, line, how, first.name.lineno, pos, binds=binds)

    def _global_names_bound(self) -> frozenset[str]:
        """Module names a function or class body rebinds through ``global``."""
        if self._global_names is None:
            names: set[str] = set()
            for node in ast.walk(self.module.tree) if _GLOBAL.search(self.module.text) else ():
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    for bound in _global_bindings(node):
                        if isinstance(bound, (ast.Import, ast.ImportFrom)):
                            names.update((a.asname or a.name).split(".")[0] for a in bound.names)
                        elif (found := bound_name(bound)) is not None:
                            names.add(found)
            self._global_names = frozenset(names)
        return self._global_names

    def attribute_reads(self) -> list[AttributeRead]:
        """Attribute reads at import on names an import binds, in source order:
        another module's lazy binding they reach runs there.
        """
        out: list[AttributeRead] = []
        for name, loads in self._import_time_loads().items():
            imports = [b for b in self._by_name.get(name, ()) if b.binding.kind in ("import", "from_import")]
            if not imports:
                continue
            longest: dict[int, _Load] = {}
            for load in loads:
                known = longest.get(id(load.name))
                if load.attrs and (known is None or len(load.attrs) > len(known.attrs)):
                    longest[id(load.name)] = load
            for load in longest.values():
                reaching = self.reaching(name, load.stmt.index, load.name)
                modules = tuple(dict.fromkeys(m for b in reaching if (m := _bound_module(b)) is not None))
                if not modules:
                    continue
                maybe = load.conditional or any(load.stmt.conditional) or len(modules) != len(reaching)
                pos = _run_position(load.stmt, load.at)
                out.append(AttributeRead(load.stmt.index, pos, maybe, load.name.lineno, modules, load.attrs))
        out.sort(key=lambda read: read.pos)
        return out

    def _import_time_loads(self) -> dict[str, list[_Load]]:
        """Reads of module names in the code that runs at import, by name, in
        source order: also class bodies and ``match`` patterns, but not function
        and lambda bodies, generator expressions or annotations, which may run
        later or never.
        """
        if self._loads is None:
            loads: dict[str, list[_Load]] = {}
            for exec_stmt in self._stmts:
                todo = _import_time_roots(exec_stmt.node, ExprCtx())
                while todo:
                    node, ctx, maybe, at = todo.pop()
                    if ctx.lazy:
                        continue
                    if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                        attrs: list[str] = []
                        base: ast.expr = node
                        while isinstance(base, ast.Attribute):
                            attrs.append(base.attr)
                            base = base.value
                        if isinstance(base, ast.Name) and base.id not in ctx.shadow:
                            conditional = ctx.conditional or base.id in maybe
                            load = _Load(exec_stmt, base, tuple(reversed(attrs)), conditional, at)
                            loads.setdefault(base.id, []).append(load)
                    todo.extend((child, child_ctx, maybe, at) for child, child_ctx in evaluated_children(node, ctx))
            for found in loads.values():
                found.sort(key=lambda load: (load.name.lineno, load.name.col_offset))
            self._loads = loads
        return self._loads

    def mutated(self, name: str, at: int | None, node: ast.AST | None = None) -> bool:
        """Whether the value of module name ``name`` may have been changed in place
        (``name.append(...)``, ``name[k] = v``, ``name.attr = v``, or a function
        assigning it through ``global``) by the time a use at ``at`` runs. A
        change made inside a function may run at any time, so it always counts.
        """
        found = self.mutations()
        if name in found.anytime:
            return True
        positions = found.at_import.get(name)
        if not positions:
            return False
        pos = self._use_position(at, node)
        return pos is None or positions[0] < pos

    def escaped(self, name: str, at: int | None, node: ast.AST | None = None) -> bool:
        """Whether module name ``name`` is used, by the time a use at ``at``
        runs, anywhere but where its value is only read (``py_escapes``): a
        container bound to it may then have been changed in place. A use inside
        a function may run at any time, so it always counts.
        """
        found = self.escapes()
        if name in found.anytime:
            return True
        positions = found.at_import.get(name)
        if not positions:
            return False
        pos = self._use_position(at, node)
        return pos is None or positions[0] < pos

    def escapes(self) -> py_escapes.Escapes:
        if self._escapes is None:
            self._escapes = py_escapes.collect_escapes(self.module.tree)
        return self._escapes

    def mutation_receivers(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """``(root name, attribute chain)`` of every in-place change in the module,
        e.g. ``("config", ("COMMON",))`` for ``config.COMMON.append(x)``; used to
        find changes another module makes to this one's names.
        """
        return self.mutations().receivers

    def mutations(self) -> _Mutations:
        if self._mutations is None:
            self._mutations = _collect_mutations(self.module.tree)
        return self._mutations

    def uses(self) -> ModuleUses:
        """What the module does to other modules (``module_changes.module_uses``), read from its tree once."""
        if self._uses is None:
            from stack_intel.module_changes import module_uses  # deferred: it imports this module

            self._uses = module_uses(self)
        return self._uses

    def deleted(self) -> frozenset[str]:
        """Module names a ``del`` may remove: one at module level (in any block there), or
        in a function or class body that declares the name ``global``. Bindings do not record
        a ``del``, so a binding of one of these names may be gone by the time it is read.
        """
        if self._deleted is None:
            found = _module_deletes(self.module.tree) if _DEL.search(self.module.text) else set()
            self._deleted = frozenset(found)
        return self._deleted

    def exports(self) -> tuple[str, ...] | None:
        """Names ``from <module> import *`` binds: a literal ``__all__``, else every
        public module-level name. None when the names are not known for certain:
        ``__all__`` is not one unconditional assignment of a literal list or tuple
        of strings, the module changes it in place (``+=``, ``append``, ...), or the
        module star-imports names it re-exports. A caller then resolves the name
        as if exported, which can only add a binding, never hide one.
        """
        all_bindings = self._by_name.get("__all__")
        if all_bindings:
            if len(all_bindings) != 1 or self.mutated("__all__", None):
                return None
            binding = all_bindings[0].binding
            value = binding.value
            if (
                binding.kind not in ("assign", "annotated_assign")
                or binding.conditional
                or not isinstance(value, (ast.List, ast.Tuple))
            ):
                return None
            names = literal_strings(value.elts)
            return None if names is None else tuple(names)
        if self._stars:
            return None  # names a star import brings in are re-exported too
        return tuple(sorted(n for n in self._by_name if not n.startswith("_")))


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _own_scope(node: ast.AST) -> Iterator[ast.AST]:
    """The nodes of ``node``'s scope, without those of the scopes nested in it."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        yield child
        if not isinstance(child, _SCOPES):
            todo.extend(ast.iter_child_nodes(child))


def _module_deletes(tree: ast.Module) -> set[str]:
    out: set[str] = set()
    todo: list[tuple[ast.AST, frozenset[str] | None]] = [(tree, None)]
    while todo:
        scope, declared = todo.pop()
        for node in _own_scope(scope):
            if isinstance(node, ast.Delete):
                out.update(n for n in deleted_names(node) if declared is None or n in declared)
            elif isinstance(node, _SCOPES):
                own = frozenset(n for g in _own_scope(node) if isinstance(g, ast.Global) for n in g.names)
                todo.append((node, own))
    return out


def _stmt_start(stmt: ast.stmt) -> tuple[int, int]:
    """Where a statement's source starts: a decorated definition starts at its
    first decorator, which ``lineno`` (the ``def``/``class`` line) does not cover.
    """
    start = (stmt.lineno, stmt.col_offset)
    for dec in getattr(stmt, "decorator_list", ()):
        start = min(start, (dec.lineno, dec.col_offset))
    return start


def _end(node: ast.AST) -> tuple[int, int]:
    end_lineno = getattr(node, "end_lineno", None) or getattr(node, "lineno", 0)
    end_col = getattr(node, "end_col_offset", None)
    return (end_lineno, end_col if end_col is not None else 0)


def _child_blocks(stmt: ast.stmt, static: StaticNames | None = None) -> Iterator[tuple[str, list[ast.stmt], bool]]:
    """(label, body, may be skipped) for each nested block that runs at import."""
    if isinstance(stmt, ast.If):
        truth = static.truth(stmt.test) if static is not None else None
        if truth is not False:
            yield "body", stmt.body, truth is None
        if stmt.orelse and truth is not True:
            yield "orelse", stmt.orelse, truth is None
    elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
        yield "body", stmt.body, True
        if stmt.orelse:
            yield "orelse", stmt.orelse, True
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        yield "body", stmt.body, False
    elif isinstance(stmt, (ast.Try, ast.TryStar)):
        yield "body", stmt.body, False
        for k, handler in enumerate(stmt.handlers):
            yield f"handler{k}", handler.body, True
        if stmt.orelse:
            yield "orelse", stmt.orelse, True
        if stmt.finalbody:
            yield "finalbody", stmt.finalbody, False
    elif isinstance(stmt, ast.Match):
        for k, case in enumerate(stmt.cases):
            yield f"case{k}", case.body, True


def deleted_names(stmt: ast.Delete) -> list[str]:
    """The names ``stmt`` removes, through tuple and list targets (``del (a, b)``)."""
    out: list[ast.Name] = []
    for target in stmt.targets:
        _target_names(target, out)
    return [n.id for n in out]


def _target_names(target: ast.expr, out: list[ast.Name]) -> None:
    if isinstance(target, ast.Name):
        out.append(target)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _target_names(target.value, out)


def _match_captures(pattern: ast.AST) -> list[tuple[str, ast.AST]]:
    out: list[tuple[str, ast.AST]] = []
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            out.append((node.name, node))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            out.append((node.rest, node))
    return out


def _own_expressions(stmt: ast.stmt) -> list[ast.AST]:
    """The expressions a statement evaluates itself when it runs. Nested statement
    bodies are separate statements; function and class bodies run later or in
    their own namespace; annotations are evaluated lazily.
    """
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [*stmt.decorator_list, *stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)]
    if isinstance(stmt, ast.ClassDef):
        return [*stmt.decorator_list, *stmt.bases, *(k.value for k in stmt.keywords)]
    if isinstance(stmt, ast.Match):
        return [stmt.subject]
    if isinstance(stmt, ast.TypeAlias):
        return []
    roots: list[ast.AST] = []
    for field_name, value in ast.iter_fields(stmt):
        if field_name in ("body", "orelse", "finalbody", "handlers", "cases", "annotation", "returns", "type_params"):
            continue
        if isinstance(value, ast.AST):
            roots.append(value)
        elif isinstance(value, list):
            roots.extend(v for v in value if isinstance(v, ast.AST))
    return roots


def may_import_lazily(mod: PyModule) -> bool:
    """Whether a module may have a lazy import: the ``lazy`` keyword, which only a
    module-level statement (or one in its blocks) may carry, or ``__lazy_modules__``.
    """
    if "__lazy_modules__" in mod.text:
        return True
    todo: list[ast.stmt] = list(mod.tree.body)
    while todo:
        stmt = todo.pop()
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) and getattr(stmt, "is_lazy", 0):
            return True
        todo.extend(child for _label, body, _skip in _child_blocks(stmt) for child in body)
    return False


# A root of import-time code, with its context, the names that may, but need
# not, be bound in the class scope there (a read of one maybe reads the module's),
# and where it runs (see ``_import_time_roots``).
_Root = tuple[ast.AST, ExprCtx, frozenset[str], tuple[int, int]]

_LOOPS = (ast.For, ast.AsyncFor, ast.While)


def _import_time_roots(
    stmt: ast.stmt, ctx: ExprCtx, maybe: frozenset[str] = frozenset(), loop_at: tuple[int, int] | None = None
) -> list[_Root]:
    """The expressions ``stmt`` evaluates itself, with those of its ``match``
    patterns and, for a class, of its body (in the class's own scope: a name the
    body binds before a read is not the module's there). Each runs at the start
    of the statement holding it: a class's decorators, bases and keywords at the
    class's, a class-body statement's at its own, since the body runs in order,
    or at ``loop_at``, the start of the outermost class-body loop around it.
    """
    at = loop_at or _stmt_start(stmt)
    out: list[_Root] = [(root, ctx, maybe, at) for root in _own_expressions(stmt)]
    if isinstance(stmt, ast.Match):
        for k, case in enumerate(stmt.cases):
            pattern = case.pattern
            always = k == 0 and isinstance(pattern, (ast.MatchValue, ast.MatchClass))
            first = pattern.value if isinstance(pattern, ast.MatchValue) else getattr(pattern, "cls", None)
            later = ExprCtx(conditional=True, lazy=ctx.lazy, shadow=ctx.shadow)
            for node in ast.walk(pattern):
                if isinstance(node, ast.MatchValue):
                    out.append((node.value, ctx if always and node.value is first else later, maybe, at))
                elif isinstance(node, ast.MatchClass):
                    out.append((node.cls, ctx if always and node.cls is first else later, maybe, at))
                elif isinstance(node, ast.MatchMapping):
                    out.extend((key, later, maybe, at) for key in node.keys)
            if case.guard is not None:
                out.append((case.guard, later, maybe, at))
    elif isinstance(stmt, ast.ClassDef):
        bound: set[str] = set()
        maybe_bound: set[str] = set()
        for child, conditional, nested, child_loop in _class_statements(
            stmt.body, conditional=ctx.conditional, loop_at=loop_at
        ):
            child_ctx = ExprCtx(conditional, ctx.lazy, ctx.shadow | bound)
            out += _import_time_roots(child, child_ctx, maybe | frozenset(maybe_bound - bound), child_loop)
            names = _class_names([child])
            simple = next(_child_blocks(child), None) is None
            (bound if simple and not nested else maybe_bound).update(names)
    return out


def _class_statements(
    body: list[ast.stmt], *, conditional: bool, loop_at: tuple[int, int] | None, nested: bool = False
) -> Iterator[tuple[ast.stmt, bool, bool, tuple[int, int] | None]]:
    """The statements of a class body in the order they run, each with whether it
    may be skipped, whether it sits in a block of another statement, and the start
    of the outermost loop whose body holds it, if any.
    """
    for stmt in body:
        yield stmt, conditional, nested, loop_at
        for label, block, may_skip in _child_blocks(stmt):
            in_loop = loop_at or (_stmt_start(stmt) if isinstance(stmt, _LOOPS) and label == "body" else None)
            yield from _class_statements(block, conditional=conditional or may_skip, loop_at=in_loop, nested=True)


def _class_names(body: list[ast.stmt]) -> frozenset[str]:
    """Names a class body binds in its own scope, wherever they are bound in it."""
    names: set[str] = set()
    todo: list[ast.AST] = list(body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names if a.name != "*")
        elif (found := bound_name(node)) is not None:
            names.add(found)
        if isinstance(node, _SCOPES):
            todo.extend(_module_scope_children(node))
        else:
            todo.extend(ast.iter_child_nodes(node))
    return frozenset(names)


def _bound_module(binding: Binding) -> str | None:
    """The module an import binding may hold: ``import a.b`` binds ``a``, ``import
    a.b as c`` binds ``a.b``, and ``from p import x`` binds ``p.x`` when it is one.
    """
    if binding.kind == "import":
        return binding.imported_from
    if binding.kind == "from_import" and binding.imported_from and binding.imported_name:
        return f"{binding.imported_from}.{binding.imported_name}"
    return None


def _executed_walrus(stmt: ast.stmt) -> Iterator[ast.NamedExpr]:
    """Walrus expressions in ``stmt``'s own expressions that bind a module name."""
    todo = _own_expressions(stmt)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Lambda):
            todo.extend(node.args.defaults)
            todo.extend(d for d in node.args.kw_defaults if d is not None)
            continue
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            yield node
        if isinstance(node, ast.arg):
            continue
        todo.extend(ast.iter_child_nodes(node))


def _run_position(exec_stmt: _ExecStmt, at: tuple[int, int] | None = None) -> tuple[int, int]:
    """Where in its top-level statement an import, or a read that runs a lazy
    import, in ``exec_stmt`` runs: before ``exec_stmt``, or at ``at`` for a read in a
    class body, since Python evaluates the parts of one statement in an order other
    than the source's (a conditional expression's test first, a ``def``'s defaults
    before its decorators apply).
    Inside a loop body it is before the outermost such loop, whose next pass runs
    again the code before the import; a loop's ``else`` runs once, after it.
    """
    pos = at or _stmt_start(exec_stmt.node)
    child = exec_stmt
    while child.parent is not None:
        if isinstance(child.parent.node, _LOOPS) and child.blocks[-1][1] == "body":
            pos = _stmt_start(child.parent.node)
        child = child.parent
    return pos


def _in_try(exec_stmt: _ExecStmt) -> bool:
    """Whether a statement sits in a ``try`` body or an ``except`` handler, where
    ``__lazy_modules__`` does not make an import lazy.
    """
    child = exec_stmt
    while child.parent is not None:
        label = child.blocks[-1][1]
        if isinstance(child.parent.node, (ast.Try, ast.TryStar)) and (label == "body" or label.startswith("handler")):
            return True
        child = child.parent
    return False


@dataclass(frozen=True)
class _Mutations:
    at_import: Mapping[str, list[tuple[int, int]]]  # name -> sorted positions of import-time changes
    anytime: frozenset[str]  # names changed inside a function or lambda body
    receivers: tuple[tuple[str, tuple[str, ...]], ...]
    aliases: Mapping[str, frozenset[str]]  # name -> module names bound to the same object (itself included)


def _receiver(node: ast.expr) -> tuple[str, tuple[str, ...]] | None:
    """``(root name, attributes)`` of an expression like ``a.b[k].c``, or None."""
    attrs: list[str] = []
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        if isinstance(node, ast.Attribute):
            attrs.append(node.attr)
        else:
            attrs.clear()  # `a.b[k]` changes what `a.b` holds
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return node.id, tuple(reversed(attrs))


def _changed(node: ast.AST) -> list[ast.expr]:
    """The expressions ``node`` changes in place: the receiver of a mutating
    method call, the container of a subscript or attribute store or delete.
    """
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in MUTATING_METHODS:
        return [node.func.value]
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node.value]
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node]  # `a.b = v` rebinds `a.b`, which changes `a`
    return []


def _set_attribute(node: ast.AST, shadowed: frozenset[str]) -> tuple[str, tuple[str, ...]] | None:
    """The receiver ``setattr(a.b, "c", v)`` or ``delattr(a.b, "c")`` changes:
    ``a.b.c``, or all of ``a.b`` when the attribute name is not a literal.
    """
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("setattr", "delattr")
        and node.func.id not in shadowed
        and len(node.args) >= 2
    ):
        return None
    found = _receiver(node.args[0])
    if found is None:
        return None
    name = node.args[1]
    if isinstance(name, ast.Constant) and isinstance(name.value, str):
        return found[0], (*found[1], name.value)
    return found


def _module_aliases(tree: ast.Module) -> list[tuple[str, tuple[str, tuple[str, ...]]]]:
    """``(name, (root, attributes))`` for each ``name = root.attr`` (or
    ``name = root``): both then hold the same object, so a change in place
    through one is a change through the other. A function's local name that the
    function only reads (``_passed_on``) is left out: the object cannot leave
    under it, and it would join the module's name spelled alike.
    """
    found: list[tuple[FunctionNode | None, str, tuple[str, tuple[str, ...]]]] = []
    # (node, the function whose body it is in; None at module or class level)
    todo: deque[tuple[ast.AST, FunctionNode | None]] = deque([(tree, None)])
    while todo:
        node, fn = todo.popleft()
        if isinstance(node, FunctionNode):
            fn = node
        elif isinstance(node, ast.ClassDef):
            fn = None
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, (ast.Name, ast.Attribute)):
            source = _receiver(node.value)
            if source is not None and not any(isinstance(n, ast.Subscript) for n in ast.walk(node.value)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                found.extend((fn, t.id, source) for t in targets if isinstance(t, ast.Name))
        todo.extend((child, fn) for child in ast.iter_child_nodes(node))
    local: dict[FunctionNode, set[str]] = {}
    for fn, name, _ in found:
        if fn is not None:
            local.setdefault(fn, set()).add(name)
    passed = {fn: _passed_on(fn, names, tree) for fn, names in local.items()}
    return [(name, source) for fn, name, source in found if fn is None or name in passed[fn]]


def _passed_on(fn: FunctionNode, names: set[str], tree: ast.Module) -> set[str]:
    """The ``names`` that ``fn`` uses as more than a read (``py_escapes``), so
    the object may leave under another name, or that a ``global`` or ``nonlocal``
    in it declares.
    """
    passed: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            passed.update(names.intersection(node.names))
        elif (
            isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names and node.id not in passed
        ):
            ctx = py_escapes.tree_context(tree)
            call = ctx.parents.get(id(node))
            # ``type(x)`` reads ``x`` and hands on its class, which shares its attributes.
            typed = isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "type"
            if typed or not ctx.reads_only(node):
                passed.add(node.id)
    return passed


def _alias_classes(
    pairs: list[tuple[str, tuple[str, tuple[str, ...]]]],
) -> tuple[dict[str, frozenset[str]], dict[str, list[tuple[str, tuple[str, ...]]]]]:
    """Names bound to one another (``a = b``), grouped; and for each name, the
    attribute paths it was bound from (``a = m.x``).
    """
    parent: dict[str, str] = {}

    def find(name: str) -> str:
        root = name
        while parent.get(root, root) != root:
            root = parent[root]
        parent[name] = root
        return root

    paths: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for name, (root, attrs) in pairs:
        if attrs:
            paths.setdefault(name, []).append((root, attrs))
        else:
            parent[find(name)] = find(root)
    groups: dict[str, set[str]] = {}
    for name in list(parent):
        groups.setdefault(find(name), set()).add(name)
    # One set for each group, not for each name: a group can hold thousands.
    classes = {
        name: members for group in groups.values() if len(group) > 1 for members in [frozenset(group)] for name in group
    }
    return classes, paths


_SPELLINGS = 256


def _looping_aliases(
    classes: Mapping[str, frozenset[str]], paths: Mapping[str, list[tuple[str, tuple[str, ...]]]]
) -> frozenset[tuple[str, str, tuple[str, ...]]]:
    """The aliases ``name = base.path`` that a chain of aliases can come round to again."""
    from stack_intel.module_changes import ImportCycles  # deferred: it imports this module

    group: dict[str, str] = {}
    for name, members in classes.items():
        if name not in group:
            group.update(dict.fromkeys(members, name))
    edges: dict[str, set[str]] = {}
    for name, found in paths.items():
        edges.setdefault(group.get(name, name), set()).update(group.get(base, base) for base, _ in found)
    cycles = ImportCycles(lambda node: edges.get(node, ()))
    return frozenset(
        (name, base, path)
        for name, found in paths.items()
        for base, path in found
        if group.get(name, name) == group.get(base, base) or cycles.same(group.get(name, name), group.get(base, base))
    )


def _alias_spellings(
    root: str,
    classes: Mapping[str, frozenset[str]],
    paths: Mapping[str, list[tuple[str, tuple[str, ...]]]],
    looping: frozenset[tuple[str, str, tuple[str, ...]]],
) -> tuple[list[tuple[str, tuple[str, ...]]], list[str]]:
    """Every ``(name, attrs)`` that spells the object ``root`` holds through
    module-level aliases; and the names that object may be anywhere under.

    A chain takes no looping alias twice: ``node = node.next`` would otherwise
    spell ``node.next.next...`` without end. Aliases that do not loop can still
    multiply, so past ``_SPELLINGS`` spellings of one name the rest are not
    listed, and every name reached counts as a whole instead.
    """
    start: tuple[str, tuple[str, ...]] = (root, ())
    out: list[tuple[str, tuple[str, ...]]] = []
    seen = {start}
    spelled = Counter((root,))
    overflow = False
    grouped: set[tuple[frozenset[str], tuple[str, ...]]] = set()
    todo = deque([(start, frozenset[tuple[str, str, tuple[str, ...]]]())])
    while todo:
        found, taken = todo.popleft()
        out.append(found)
        name, attrs = found
        steps: list[tuple[tuple[str, tuple[str, ...]], frozenset[tuple[str, str, tuple[str, ...]]]]] = []
        members = classes.get(name)
        if members is not None and (members, attrs) not in grouped:
            grouped.add((members, attrs))
            steps = [((other, attrs), taken) for other in members]
        for base, path in paths.get(name, ()):
            alias = (name, base, path)
            if alias not in taken:
                steps.append(((base, (*path, *attrs)), taken | {alias} if alias in looping else taken))
        for step, chain in steps:
            if step in seen:
                continue
            if spelled[step[0]] == _SPELLINGS:
                overflow = True
                continue
            seen.add(step)
            spelled[step[0]] += 1
            todo.append((step, chain))
    # Names that count as wholes cover their other spellings, which each change would multiply.
    return ([start], list(spelled)) if overflow else (out, [])


def _function_locals(fn: FunctionNode) -> tuple[set[str], set[str]]:
    """(local names, names declared ``global``) of one function or lambda scope."""
    names = _parameter_names(fn.args)
    declared: set[str] = set()
    todo = body_nodes(fn)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # A nested def or class binds its name here; its body is its own scope.
            names.add(node.name)
        elif not isinstance(node, ast.Lambda):
            _note_binding(node, names, declared)
            todo.extend(ast.iter_child_nodes(node))
    return names - declared, declared


def _parameter_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    names.update(extra.arg for extra in (args.vararg, args.kwarg) if extra is not None)
    return names


def _note_binding(node: ast.AST, names: set[str], declared: set[str]) -> None:
    """Add the names ``node`` binds in its scope to ``names``, and the names it
    declares ``global`` or ``nonlocal`` to ``declared``.
    """
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        names.add(node.id)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        names.update((a.asname or a.name).split(".")[0] for a in node.names if a.name != "*")
    elif isinstance(node, (ast.Global, ast.Nonlocal)):
        declared.update(node.names)


def _collect_mutations(tree: ast.Module) -> _Mutations:
    """Every in-place change of a module-level name. One pass over the tree;
    inside a function a change counts only when the name is not local there.
    """
    changes, anytime = _changes_in(tree)
    at_import: dict[str, list[tuple[int, int]]] = {}
    receivers: dict[tuple[str, tuple[str, ...]], None] = {}
    classes, paths = _alias_classes(_module_aliases(tree))
    looping = _looping_aliases(classes, paths)
    wanted: dict[str, set[tuple[str, ...]]] = {}
    for (root, attrs), _, _ in changes:
        wanted.setdefault(root, set()).add(attrs)
    reached: dict[tuple[str, tuple[str, ...]], dict[str, None]] = {}
    for root, chains in wanted.items():
        spelled, whole = _alias_spellings(root, classes, paths, looping)
        for attrs in chains:
            added = [(name, (*prefix, *attrs)) for name, prefix in spelled]
            added += [(name, ()) for name in whole]
            receivers.update(dict.fromkeys(added))
            reached[root, attrs] = dict.fromkeys(name for name, _ in added)
    for found_receiver, deferred, pos in changes:
        for name in reached[found_receiver]:
            if deferred:
                anytime.add(name)
            else:
                at_import.setdefault(name, []).append(pos)
    for positions in at_import.values():
        positions.sort()
    return _Mutations(at_import, frozenset(anytime), tuple(receivers), classes)


def _changes_in(
    tree: ast.Module,
) -> tuple[list[tuple[tuple[str, tuple[str, ...]], bool, tuple[int, int]]], set[str]]:
    """``(receiver, inside a function body, position)`` of each in-place change,
    before aliases are followed; and the names a function rebinds through ``global``.
    """
    changes: list[tuple[tuple[str, tuple[str, ...]], bool, tuple[int, int]]] = []
    rebound: set[str] = set()
    # (node, local names of the enclosing functions, inside a function body)
    todo: list[tuple[ast.AST, frozenset[str], bool]] = [(tree, frozenset(), False)]
    while todo:
        node, shadowed, deferred = todo.pop()
        if isinstance(node, FunctionNode):
            todo.extend(_function_parts(node, shadowed, deferred=deferred, rebound=rebound))
            continue
        found_receivers = [_receiver(target) for target in _changed(node)]
        found_receivers.append(_set_attribute(node, shadowed))
        changes.extend(
            (found_receiver, deferred, start_position(node) or (0, 0))
            for found_receiver in found_receivers
            if found_receiver is not None and found_receiver[0] not in shadowed
        )
        todo.extend((child, shadowed, deferred) for child in ast.iter_child_nodes(node))
    return changes, rebound


def _function_parts(
    node: FunctionNode, shadowed: frozenset[str], *, deferred: bool, rebound: set[str]
) -> list[tuple[ast.AST, frozenset[str], bool]]:
    """The parts of a function to scan, with the names local there: decorators
    and defaults run where the ``def`` is, the body later. Names the body
    assigns through ``global`` are added to ``rebound``.
    """
    local, declared = _function_locals(node)
    inner = frozenset((shadowed | local) - declared)
    body = body_nodes(node)
    if declared:
        for sub in body:
            for found in ast.walk(sub):
                if isinstance(found, ast.Name) and isinstance(found.ctx, ast.Store) and found.id in declared:
                    rebound.add(found.id)
    args = node.args
    outer = [*getattr(node, "decorator_list", ()), *args.defaults, *(d for d in args.kw_defaults if d is not None)]
    return [*((child, shadowed, deferred) for child in outer), *((child, inner, True) for child in body)]


class SharedModules(Protocol):
    """Modules kept by content across loads (``router_facts.ModuleCache``)."""

    def module(self, file: SourceFile, name: str, *, is_package: bool, text: str, digest: str) -> PyModule:
        """The module of ``text`` (whose bytes have SHA-256 ``digest``) at ``file``; raises
        one of ``code_paths.PARSE_ERRORS`` when it must be parsed now and does not parse.
        """
        ...

    def scope(self, mod: PyModule) -> ModuleScope | None:
        """The scope of a module ``module`` made, shared with its other loads; None for any other module."""
        ...

    def words(self, mod: PyModule) -> frozenset[str] | None:
        """The words of the code of a module ``module`` made, kept by content; None for any other module."""
        ...

    def uses(self, mod: PyModule) -> ModuleUses | None:
        """``module_changes.module_uses`` of a module ``module`` made, kept by content; None for any other."""
        ...


@dataclass(frozen=True)
class _CacheEntry:
    stamp: FileStamp
    content_hash: str | None  # content hash when the stamp was racy at caching time
    module: PyModule


@dataclass(frozen=True)
class _ModuleFile:
    """A loaded module as ``module_changes.ModuleFile``."""

    name: str
    rel: str
    spelled: frozenset[str]

    @property
    def key(self) -> str:
        return self.name


class PySources:
    """Every module of one backend package, or with ``package`` None of every top-level module and
    regular package under ``import_root`` (``FlatTops``), loaded with per-step diagnostics.

    ``load()`` may run again after files change: modules whose stamp (and, for
    racy stamps, content) is unchanged are reused, so a one-file edit re-parses
    one file. ``changed`` names the modules re-parsed by the last load.
    """

    def __init__(
        self,
        import_root: Path,
        package: str | None,
        repo_root: Path,
        *,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        self.import_root = Path(import_root)
        self.package = package
        self.repo_root = Path(repo_root)
        self._clock = clock
        self._cache: dict[str, _CacheEntry] = {}
        self._scopes: dict[str, tuple[PyModule, ModuleScope]] = {}
        self.modules: dict[str, PyModule] = {}
        self.files: tuple[SourceFile, ...] = ()
        self.problems: tuple[Problem, ...] = ()
        self.changed: frozenset[str] = frozenset()
        self._known: frozenset[str] = frozenset()
        self._elsewhere: ChangesElsewhere[_ModuleFile] | None = None
        self._words: dict[str, tuple[PyModule, frozenset[str]]] = {}
        self._word_index: WordIndex[_ModuleFile] | None = None
        self._files_by_name: dict[str, _ModuleFile] | None = None
        self._cycles: ImportCycles | None = None
        self._edges: dict[str, tuple[PyModule, frozenset[str]]] = {}
        self._shared: SharedModules | None = None
        self._tops: FlatTops | None = None
        self._unread: dict[str, str] = {}
        self.unread_files: dict[str, tuple[SourceFile, str]] = {}

    @property
    def files_scanned(self) -> int:
        return len(self.files)

    def load(self, visible: AbstractSet[str] | None = None, shared: SharedModules | None = None) -> PySources:
        """``visible``: the git-visible files (``RepoFiles.files``); only they
        are read, so ignored build output never is. None walks every file, for
        a package that is not in a git work tree. ``shared``: where the files
        this load reads become modules.
        """
        problems: list[Problem] = []
        self._shared = shared
        root = self.import_root.joinpath(*self.package.split(".")) if self.package is not None else self.import_root
        files = code_paths.iter_source_files(
            root, code_paths.PY_SUFFIXES, self.repo_root, problems, stage=STAGE, visible=visible
        )
        if self.package is None:
            under = {file: file.path.relative_to(self.import_root).parts for file in files}
            self._tops = tops = flat_tops(under.values())
            self._unread = {}
            self.unread_files = {}
            for file, parts in under.items():
                reason = None if tops.loads(parts) else tops.unread_reason(parts)
                name = module_name_for(file.path, self.import_root) if reason is not None else None
                if name is not None and reason is not None:
                    self._unread[name] = reason
                    self.unread_files[name] = (file, reason)
            files = [file for file in files if tops.loads(under[file])]
        modules: dict[str, PyModule] = {}
        cache: dict[str, _CacheEntry] = {}
        changed: set[str] = set()
        for file in files:
            key = code_paths.cache_key(file.path)
            try:
                entry = self._reuse(key, file)
                if entry is None:
                    entry = self._parse(file, problems)
                    if entry is None:
                        continue
                    changed.add(entry.module.name)
            except Exception as exc:  # noqa: BLE001 - one module never stops the analysis
                problems.append(
                    diagnostic("analysis_failed", stage=STAGE, step="analyze module", file=file.rel, exc=exc)
                )
                continue
            cache[key] = entry
            modules[entry.module.name] = entry.module
        self._cache = cache
        self.modules = dict(sorted(modules.items()))
        self.files = tuple(files)
        self.problems = tuple(problems)
        self.changed = frozenset(changed)
        self._known = frozenset(self._module_prefixes(self.modules))
        self._scopes = {name: v for name, v in self._scopes.items() if self.modules.get(name) is v[0]}
        self._words = {name: v for name, v in self._words.items() if self.modules.get(name) is v[0]}
        self._edges = {name: v for name, v in self._edges.items() if self.modules.get(name) is v[0]}
        self._elsewhere = None
        self._word_index = None
        self._files_by_name = None
        self._cycles = None
        return self

    @staticmethod
    def _module_prefixes(modules: Mapping[str, PyModule]) -> set[str]:
        known: set[str] = set()
        for name in modules:
            parts = name.split(".")
            for k in range(1, len(parts) + 1):
                known.add(".".join(parts[:k]))
        return known

    def _reuse(self, key: str, file: SourceFile) -> _CacheEntry | None:
        entry = self._cache.get(key)
        if entry is None or entry.stamp != file.stamp:
            return None
        if entry.content_hash is not None:
            try:
                if code_paths.content_digest(file.path) != entry.content_hash:
                    return None
            except OSError:
                return None
        return entry

    def _parse(self, file: SourceFile, problems: list[Problem]) -> _CacheEntry | None:
        name = module_name_for(file.path, self.import_root)
        if name is None:
            return None
        racy = code_paths.is_racy(file.stamp, self._clock())
        digest: str | None = None
        if racy or self._shared is not None:
            text, digest, problem = code_paths.read_python_source_with_digest(file.path, file.rel, stage=STAGE)
        else:
            text, problem = code_paths.read_python_source(file.path, file.rel, stage=STAGE)
        if problem is not None:
            problems.append(problem)
            return None
        assert text is not None
        is_package = file.path.name == "__init__.py"
        try:
            if self._shared is not None:
                assert digest is not None
                module = self._shared.module(file, name, is_package=is_package, text=text, digest=digest)
            else:
                module = PyModule(
                    name=name,
                    path=file.path,
                    rel=file.rel,
                    stamp=file.stamp,
                    tree=code_paths.parse_python(text, file.rel),
                    text=text,
                    is_package=is_package,
                )
        except code_paths.SourceTooLarge:
            # Generated, not hand-written, at this size: a gap that keeps a route mention it could serve
            # from failing, not a failure of the analysis.
            problems.append(
                limitation(
                    "oversized_code_file",
                    stage=STAGE,
                    file=file.rel,
                    line=None,
                    message=f"is over the {code_paths.MAX_PARSE_SIZE // (1024 * 1024)} MiB parse limit for Python, "
                    "so it is not parsed; a route it defines is not seen, so a route only it could serve is not "
                    "checked",
                )
            )
            return None
        except code_paths.PARSE_ERRORS as exc:
            problems.append(diagnostic("parse_failed", stage=STAGE, step="parse file", file=file.rel, exc=exc))
            return None
        # A racy stamp cannot tell a same-size edit apart, so the digest of the
        # very bytes parsed is kept to compare the next time.
        return _CacheEntry(stamp=file.stamp, content_hash=digest if racy else None, module=module)

    def module(self, name: str) -> PyModule | None:
        return self.modules.get(name)

    def has_module(self, name: str) -> bool:
        """True for an analyzed module, or a package that holds one (namespace packages too)."""
        return name in self._known

    def in_package(self, dotted: str) -> bool:
        """True when ``dotted`` names the analyzed package or something inside it; with no package,
        when its first part is a top-level name under the import root (``FlatTops``).
        """
        if self.package is None:
            return self._tops is not None and self._tops.holds(dotted.partition(".")[0])
        return dotted == self.package or dotted.startswith(self.package + ".")

    def unseen_reason(self, dotted: str) -> str | None:
        """Why the module ``dotted`` (or the one it is in) is found but not read (``FlatTops``), if it is."""
        if self._tops is None:
            return None
        parts = dotted.split(".")
        for depth in range(len(parts), 1, -1):
            found = self._unread.get(".".join(parts[:depth]))
            if found is not None:
                return found
        return self._tops.unseen.get(parts[0])

    def resolve_import(self, module: str, level: int, target: str | None) -> str | None:
        """Absolute module that ``from <level dots><target> import ...`` in ``module`` reads."""
        mod = self.modules.get(module)
        is_package = mod.is_package if mod is not None else False
        return resolve_relative(module, is_package=is_package, level=level, target=target)

    def scope(self, name: str) -> ModuleScope:
        mod = self.modules[name]
        shared = self._shared.scope(mod) if self._shared is not None else None
        if shared is not None:
            return shared
        cached = self._scopes.get(name)
        if cached is not None and cached[0] is mod:
            return cached[1]
        scope = ModuleScope(mod, lambda level, target, _m=name: self.resolve_import(_m, level, target))
        self._scopes[name] = (mod, scope)
        return scope

    def changed_elsewhere(self, module: str, name: str) -> str | None:
        """Why another module of the package may change ``module.name`` in place or rebind it
        (``module_changes``); None when none does.
        """
        return self._changes().changed_elsewhere(module, name)

    def escaped_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import.
        """
        return self._changes().escaped_elsewhere(module, name)

    def import_cycle(self, reader: str, module: str) -> bool:
        """Whether ``reader`` and ``module`` import each other, directly or through other modules of the
        package, by any import statement: in a function body or lazy ones too, since either may run while
        the other is still being imported.
        """
        if reader not in self.modules or module not in self.modules:
            return False
        if self._cycles is None:
            from stack_intel.module_changes import ImportCycles  # deferred: it imports this module

            self._cycles = ImportCycles(self._import_edges)
        return self._cycles.same(reader, module)

    def _import_edges(self, module: str) -> list[str]:
        from stack_intel.module_changes import import_edges  # deferred: it imports this module

        mod = self.modules[module]
        held = self._edges.get(module)
        if held is None or held[0] is not mod:
            held = self._edges[module] = (mod, import_edges(self.scope(module), module))
        return [target for target in held[1] if target in self.modules]

    def _changes(self) -> ChangesElsewhere[_ModuleFile]:
        if self._elsewhere is None:
            from stack_intel.module_changes import ChangesElsewhere  # deferred: it imports this module

            self._elsewhere = ChangesElsewhere(self)
        return self._elsewhere

    def own_file(self, module: str) -> _ModuleFile | None:
        return self._module_files().get(module)

    def module_scope(self, module: str) -> ModuleScope | None:
        return self.scope(module) if module in self.modules else None

    def file_scope(self, file: _ModuleFile) -> ModuleScope | None:
        return self.module_scope(file.name)

    def file_uses(self, file: _ModuleFile) -> ModuleUses | None:
        if self._shared is not None and (kept := self._shared.uses(self.modules[file.name])) is not None:
            return kept
        return self.scope(file.name).uses()

    def word_spellers(self, word: str) -> list[_ModuleFile]:
        if self._word_index is None:
            from stack_intel.module_changes import WordIndex  # deferred: it imports this module

            self._word_index = WordIndex([(f.spelled, f) for f in self._module_files().values()])
        return self._word_index.get(word)

    def readings(self, dotted: str) -> Iterator[str]:
        yield dotted

    def full_names(self, module: str) -> Iterator[str]:  # noqa: ARG002 -- ModuleHost's signature
        """None: Python imports a module under another dotted name as another module object."""
        return iter(())

    def opaque_spellers(self, word: str) -> list[str]:  # noqa: ARG002 -- ModuleHost's signature
        """None: a file that does not parse is no module, and an oversized one is reported on its own."""
        return []

    def _module_files(self) -> dict[str, _ModuleFile]:
        """One file per loaded module, built once per load: ``ChangesElsewhere`` tells files apart by identity."""
        if self._files_by_name is None:
            self._files_by_name = {
                name: _ModuleFile(name, mod.rel, self._words_of(name, mod)) for name, mod in self.modules.items()
            }
        return self._files_by_name

    def _words_of(self, name: str, mod: PyModule) -> frozenset[str]:
        if self._shared is not None and (kept := self._shared.words(mod)) is not None:
            return kept
        held = self._words.get(name)
        if held is not None and held[0] is mod:
            return held[1]
        words = python_tree_words(mod.tree).words
        self._words[name] = (mod, words)
        return words

    def text(self, module: str, node: ast.AST, limit: int = 200) -> str:
        return module_text(self.modules.get(module), node, limit)


def module_text(mod: PyModule | None, node: ast.AST, limit: int = 200) -> str:
    """``source_text`` of ``node`` in ``mod``; without a module, the node unparsed."""
    if mod is None:
        try:
            return ast.unparse(node)[:limit]
        except _UNPARSE_ERRORS:
            return f"<{type(node).__name__}>"
    return source_text(mod, node, limit)


def bound_import_bases(scope: ModuleScope, root: str) -> list[str]:
    """The dotted names the module's own imports of ``root`` stand for."""
    out: list[str] = []
    for binding in scope.bindings.get(root, ()):
        if binding.kind == "from_import" and binding.imported_from:
            out.append(f"{binding.imported_from}.{binding.imported_name}")
        elif binding.kind == "import" and binding.imported_from:
            out.append(binding.imported_from)
    return out


def import_bases(scope: ModuleScope, root: str) -> list[str]:
    """The dotted names an imported module-level name may stand for."""
    out = bound_import_bases(scope, root)
    # A name the module does not bind may come from any of its star imports.
    if root not in scope.bindings:
        out.extend(f"{star.imported_from}.{root}" for star in scope.star_imports if star.imported_from)
    return out


def _module_and_parents(module: str) -> list[str]:
    """``a``, ``a.b``, ``a.b.c`` for ``a.b.c``: importing a module imports its parents first."""
    parts = module.split(".")
    return [".".join(parts[: k + 1]) for k in range(len(parts))]
