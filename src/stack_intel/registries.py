"""Registry keys: which class or call provides each value of a configured ``[[registries]]`` key.

A ``constructor`` registry names a class: each call of it, of an in-repo subclass, or of an alias of
either (``Spec = PluginSpec``, ``import ... as``), is a binding, and its key is the argument passed for
``key``: by keyword, by position (through the ``__init__`` parameters, or the fields of a dataclass or
NamedTuple, nearest in the lineage), through ``**mapping``, else the parameter's default. A ``protocol``
registry names a Protocol: the providers are its implementers (``protocol_match``) and each class that fails
it only by holding ``key`` as a property, and the key is the value of the ``key`` member nearest in the lineage
(a class attribute, a property returning one expression, ``self.<key> = ...`` in ``__init__``); when that
value is an ``__init__`` parameter or a dataclass field, each instantiation of the class is a binding of its
own, read as for a constructor registry. A class whose key member has no value and that has in-repo
subclasses is a base, not a provider.

A key is reported only when ``py_values`` proves its string: literals, module constants through imports,
re-exports and ``import *``, names a function binds once at the top of its body, and a parameter of a
module-level helper function, followed to each call of the helper (each call its own binding, ``via``
the helper) up to ``MAX_HELPERS`` helpers deep. An f-string with an unknown part is a ``Pattern``. Any
other binding is ``Unresolved`` with its reason, never dropped: a callee that spells a target's name but
does not resolve, a value with several reaching definitions, a class whose lineage reaches outside the
repository, an undecided implementer (with its key when that is proven), a file that is not read.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal

from stack_intel import py_types, router_bases
from stack_intel.backend_model import Def, External, Located, Unknown, Value
from stack_intel.code_paths import in_dot_dir, is_test_path
from stack_intel.config import RegistryConfig
from stack_intel.problems import Problem
from stack_intel.protocol_match import ClassRec, ClassTable, Matcher, Outside, ProtocolVerdict
from stack_intel.py_index import control_flow_bodies
from stack_intel.py_locals import FnInfo, FunctionLocals, UnknownParameter, enclosing_function, short_qualname
from stack_intel.py_values import LocalFound, LocalLookup, ValueEvaluator

if TYPE_CHECKING:
    from stack_intel.backend_model import Target
    from stack_intel.protocol_match import ClassShape, Decorator
    from stack_intel.repo_modules import RepoModules
    from stack_intel.symbol_resolve import SymbolIndex

MAX_HELPERS = 3
# Stands for "any registry" where a helper's calls are read for another purpose than a binding.
_ANY_REGISTRY = RegistryConfig("", "constructor", "", "")
MAX_WIRING = 3
# Class decorators that leave the class, its attributes and its constructor as written.
_PLAIN_DECORATORS = frozenset(
    {
        "typing.final",
        "typing_extensions.final",
        "typing.runtime_checkable",
        "typing_extensions.runtime_checkable",
        "functools.total_ordering",
    }
)
_DATACLASS = "dataclasses.dataclass"
_TRANSFORMS = frozenset({"typing.dataclass_transform", "typing_extensions.dataclass_transform"})
_FIELD_CALLS = frozenset({"field", "dataclasses.field"})
_ALIAS_DEPTH = 8
_HANDING_ATTRIBUTES = frozenset({"__subclasses__", "__dict__", "__init__", "__new__"})
_REPLACE = frozenset({"dataclasses.replace", "copy.replace"})
_SETTERS = frozenset({"setattr", "delattr"})
_RAW_SETTERS = frozenset({"__setattr__", "__delattr__"})
# The methods of a dict that change it, as called on ``vars(x)`` or ``x.__dict__``.
_DICT_WRITES = frozenset({"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__"})
_CONTAINERS = frozenset(
    {
        "builtins.list",
        "builtins.dict",
        "builtins.set",
        "builtins.tuple",
        "collections.defaultdict",
        "collections.OrderedDict",
    }
)
_CONTAINER_WRITES = frozenset({"append", "extend", "insert", "add", "setdefault", "update"})


@dataclass(frozen=True)
class Place:
    file: str
    line: int
    text: str


@dataclass(frozen=True)
class Provider:
    """The class, or the call, that provides a key. ``bound`` is the module-level name a call is assigned to."""

    kind: Literal["class", "call"]
    name: str
    file: str
    line: int
    bound: str | None = None


@dataclass(frozen=True)
class Via:
    """A helper function the key was passed through, at its call that leads to the binding."""

    name: str
    file: str
    line: int


@dataclass(frozen=True)
class Constant:
    """The module-level (or class-level) name the key's string is bound to."""

    name: str
    file: str
    line: int


@dataclass(frozen=True)
class Pattern:
    """An f-string with unknown parts: ``parts`` holds its literal text, None for each unknown part,
    whose source text is in ``holes``.
    """

    parts: tuple[str | None, ...]
    holes: tuple[str, ...]

    @property
    def text(self) -> str:
        holes = iter(self.holes)
        return "".join(part if part is not None else f"{{{next(holes)}}}" for part in self.parts)

    def matches(self, key: str) -> bool:
        """Whether ``key`` fits, each unknown part standing for any text, the empty one included."""
        regex = "".join(re.escape(part) if part is not None else "(?:.*)" for part in self.parts)
        return re.fullmatch(regex, key, re.DOTALL) is not None


@dataclass(frozen=True)
class Entry:
    registry: str
    key: str | None
    pattern: Pattern | None
    is_test: bool
    provider: Provider
    via: tuple[Via, ...]
    value: Place
    constant: Constant | None
    wiring: tuple[Place, ...]
    wiring_count: int


@dataclass(frozen=True)
class Unresolved:
    """A binding whose key is not proven. ``key`` is set for an undecided implementer whose key is."""

    registry: str
    file: str
    line: int
    text: str
    reason: str
    is_test: bool
    key: str | None = None


@dataclass(frozen=True)
class Checked:
    """What the config's ``[[registries]]`` entry ``number`` (from 1) names. ``error`` says why it names
    nothing usable; ``note`` says what could not be checked.
    """

    registry: RegistryConfig
    number: int
    target: ClassRec | None
    error: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class Resolved:
    checked: Checked
    entries: tuple[Entry, ...] = ()
    unresolved: tuple[Unresolved, ...] = ()


@dataclass(frozen=True)
class Answer:
    registries: tuple[Resolved, ...]
    problems: tuple[Problem, ...]


def key_match(entry: Entry, key: str) -> Literal["exact", "pattern"] | None:
    if entry.key == key:
        return "exact"
    if entry.pattern is not None and entry.pattern.matches(key):
        return "pattern"
    return None


def check(index: SymbolIndex, modules: RepoModules, registries: Iterable[RegistryConfig]) -> list[Checked]:
    """What each registry names, for ``config-check``; ``modules`` is loaded."""
    resolver = Registries(index, modules)
    return [resolver.check(registry, number) for number, registry in enumerate(registries, start=1)]


def resolve(index: SymbolIndex, modules: RepoModules, registries: Iterable[RegistryConfig]) -> Answer:
    """Every binding of each registry; ``modules`` is loaded."""
    resolver = Registries(index, modules)
    found = tuple(resolver.resolve(resolver.check(registry, number)) for number, registry in enumerate(registries, 1))
    return Answer(found, tuple(resolver.problems))


@dataclass(frozen=True)
class _Ctx:
    """Where code runs: ``owner`` is the innermost function whose body holds it; ``class_names`` the names
    of the class body it sits in directly; ``hidden`` the comprehension and lambda variables in scope;
    ``deferred`` marks a lambda body at module level, which does not run on import.
    """

    owner: str | None = None
    class_names: frozenset[str] = frozenset()
    hidden: frozenset[str] = frozenset()
    deferred: bool = False


_TOP = _Ctx()


@dataclass(frozen=True)
class _Use:
    node: ast.AST
    ctx: _Ctx
    stmt: ast.stmt
    parent: ast.AST | None = None


@dataclass
class _Code:
    """One module's code, indexed once: calls by the last name of their callee, loads and attribute
    stores by their last name, the names an assignment or ``import ... as`` binds to a name, the target
    of each single-target assignment by its value, and the classes by line and name.
    """

    module: str
    rel: str
    tree: ast.Module
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]
    calls: dict[str, list[_Use]]
    loads: dict[str, list[_Use]]
    stores: dict[str, list[_Use]]
    callees: set[int]
    bases: set[int]
    aliases: dict[str, set[str]]
    type_checks: set[int] = field(default_factory=set)
    types: dict[int, tuple[ast.expr | None, ...]] = field(default_factory=dict)
    top: set[int] = field(default_factory=set)
    assigned: dict[int, tuple[ast.expr, int]] = field(default_factory=dict)
    classes: dict[tuple[int, str], ast.ClassDef] = field(default_factory=dict)


@dataclass(frozen=True)
class _Hit:
    """A use found in a file that spells a name; ``code`` is None, and ``unread`` says why, for a file
    that is not read.
    """

    rel: str
    code: _Code | None
    use: _Use | None
    unread: str | None = None


def _comprehension_names(node: ast.AST) -> set[str]:
    return {
        name.id
        for generator in getattr(node, "generators", ())
        for name in ast.walk(generator.target)
        if isinstance(name, ast.Name)
    }


def _code(module: str, rel: str, tree: ast.Module) -> _Code:
    qualnames, functions = router_bases.module_defs(tree)
    code = _Code(module, rel, tree, functions, {}, {}, {}, set(), set(), {})
    code.top.update(id(stmt) for stmt in tree.body)
    stack: list[tuple[ast.AST, _Ctx, ast.stmt | None, ast.AST | None]] = [
        (stmt, _TOP, None, None) for stmt in reversed(tree.body)
    ]
    while stack:
        node, ctx, stmt, parent = stack.pop()
        if isinstance(node, ast.stmt):
            stmt = node
        assert stmt is not None
        if isinstance(node, ast.Call):
            if (name := _last_name(node.func)) is not None:
                code.calls.setdefault(name, []).append(_Use(node, ctx, stmt, parent))
            code.callees.add(id(node.func))
            if _last_name(node.func) in ("isinstance", "issubclass") and len(node.args) == 2:
                code.type_checks.update(id(n) for n in ast.walk(node.args[1]))
            _mark_types(code.types, (), *_type_arguments(node))
        elif isinstance(node, ast.Subscript) or (isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)):
            read = isinstance(parent, ast.Attribute) and parent.value is node
            gates = (*code.types.get(id(node), ()), None if read else node)
            if isinstance(node, ast.Subscript):
                # Annotated's metadata is no type: a framework may read it at runtime.
                held = node.slice
                if _last_name(node.value) == "Annotated" and isinstance(held, ast.Tuple) and held.elts:
                    held = held.elts[0]
                _mark_types(code.types, gates, held)
            else:
                _mark_types(code.types, gates, node.left, node.right)
        elif isinstance(node, ast.AnnAssign) and node.value is not None and _last_name(node.annotation) == "TypeAlias":
            _mark_types(code.types, (), node.value)
        elif isinstance(node, (ast.Name, ast.Attribute)) and (name := _last_name(node)) is not None:
            target = code.loads if isinstance(node.ctx, ast.Load) else code.stores
            if target is code.loads or isinstance(node, ast.Attribute):
                target.setdefault(name, []).append(_Use(node, ctx, stmt, parent))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = _last_name(node.value) if node.value is not None else None
            if value is not None and len(targets) == 1 and isinstance(targets[0], ast.Name):
                code.aliases.setdefault(value, set()).add(targets[0].id)
            if node.value is not None and len(targets) == 1:
                code.assigned[id(node.value)] = (targets[0], node.lineno)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname:
                    code.aliases.setdefault(alias.name, set()).add(alias.asname)
        children: list[tuple[ast.AST, _Ctx]]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = _Ctx(qualnames[id(node)])
            outer = [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            children = [(child, ctx) for child in outer] + [(child, inner) for child in node.body]
        elif isinstance(node, ast.ClassDef):
            code.classes.setdefault((node.lineno, node.name), node)
            code.bases.update(id(base) for base in node.bases)
            inner = _Ctx(ctx.owner, frozenset(router_bases.scope_names(node.body)[0]), ctx.hidden, ctx.deferred)
            outer = [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]
            children = [(child, ctx) for child in outer] + [(child, inner) for child in node.body]
        elif isinstance(node, ast.Lambda):
            names = {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}
            inner = _Ctx(ctx.owner, frozenset(), ctx.hidden | names, deferred=True)
            outer = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            children = [(child, ctx) for child in outer] + [(node.body, inner)]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            inner = _Ctx(ctx.owner, frozenset(), ctx.hidden | _comprehension_names(node), ctx.deferred)
            children = [(child, inner) for child in ast.iter_child_nodes(node)]
        elif isinstance(node, (ast.Import, ast.ImportFrom, ast.TypeAlias)):
            children = []
        elif isinstance(node, ast.AnnAssign):
            children = [(child, ctx) for child in (node.target, node.value) if child is not None]
        elif isinstance(node, ast.arg):
            children = []
        else:
            children = [(child, ctx) for child in ast.iter_child_nodes(node)]
        stack.extend((child, child_ctx, stmt, node) for child, child_ctx in reversed(children))
    return code


_GENERIC_MODULES = frozenset({"typing", "typing_extensions", "collections.abc"})
_GENERIC_CLASSES = frozenset(
    {
        "builtins.dict",
        "builtins.list",
        "builtins.set",
        "builtins.frozenset",
        "builtins.tuple",
        "builtins.type",
        "collections.defaultdict",
        "collections.OrderedDict",
        "collections.Counter",
        "collections.deque",
        "collections.ChainMap",
    }
)


def _is_generic(dotted: str) -> bool:
    return dotted in _GENERIC_CLASSES or dotted.rpartition(".")[0] in _GENERIC_MODULES


def _type_arguments(call: ast.Call) -> list[ast.expr]:
    """The arguments a call reads as types: ``cast``'s first, ``TypeVar``'s constraints and ``bound=``,
    ``NewType``'s second.
    """
    name = _last_name(call.func)
    if name == "cast":
        return call.args[:1]
    if name == "TypeVar":
        return [*call.args[1:], *(k.value for k in call.keywords if k.arg == "bound")]
    if name == "NewType":
        return call.args[1:2]
    return []


def _mark_types(
    types: dict[int, tuple[ast.expr | None, ...]], gates: tuple[ast.expr | None, ...], *nodes: ast.expr
) -> None:
    """Mark the names in what may be a type expression, through tuples and lists (``Callable[[str], X]``),
    with the subscripts and ``|`` unions holding them: each is a type expression only if what it subscripts
    or joins is a type, checked when a name is read. ``None`` among them: an attribute of the expression
    is read (``Union[X, int].__args__``), so it is handed on.
    """
    todo = list(nodes)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.BinOp)):
            types[id(node)] = gates
        elif isinstance(node, (ast.Tuple, ast.List)):
            todo.extend(node.elts)


def _last_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


def _docstring_free(body: list[ast.stmt]) -> list[ast.stmt]:
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        return body[1:]
    return body


def _is_stub(body: list[ast.stmt]) -> bool:
    """A body that does nothing (``...``, ``pass``) or raises."""
    rest = _docstring_free(body)
    return not rest or all(
        isinstance(s, (ast.Pass, ast.Raise))
        or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis)
        for s in rest
    )


def _annotation_names(node: ast.expr | None) -> set[str]:
    return (
        {
            n.id if isinstance(n, ast.Name) else n.attr
            for n in ast.walk(node)
            if isinstance(n, (ast.Name, ast.Attribute))
        }
        if node
        else set()
    )


@dataclass(frozen=True)
class _Site:
    """A call: ``module``, the node, and where it runs."""

    module: str
    node: ast.Call
    ctx: _Ctx
    stmt: ast.stmt


@dataclass(eq=False)
class _Frame:
    """Function ``qualname`` of ``module`` run by the call ``site``, which runs in ``parent``
    (``py_locals.Running``).
    """

    module: str
    qualname: str
    site: Located
    ctx: _Ctx
    parent: _Frame | None
    key: tuple[int, ...]


@dataclass(frozen=True)
class _Params:
    """What a class's constructor takes: ``names`` by keyword, ``order`` by position (None: not known),
    each default with the module it is evaluated in and the class whose body holds it (None for a
    function default).
    """

    names: frozenset[str]
    order: tuple[str, ...] | None
    defaults: dict[str, tuple[str, ast.expr, ast.ClassDef | None, int | None]]
    var_keyword: bool = False
    note: str | None = None  # why the parameters are not known, when they are not
    positional_only: frozenset[str] = frozenset()

    def takes(self, name: str) -> bool:
        return name in self.names or name in (self.order or ()) or self.var_keyword

    def by_keyword(self, name: str) -> bool:
        """Whether a keyword argument ``name`` is the parameter ``name`` (not one ``**kwargs`` collects)."""
        return self.note is not None or name in self.names or (self.var_keyword and name not in self.positional_only)


@dataclass(frozen=True)
class _Static:
    """A key member with one value: ``node`` evaluated in ``module`` under ``ctx``."""

    module: str
    node: ast.expr
    ctx: _Ctx
    stmt: ast.stmt
    owner: ClassRec


@dataclass(frozen=True)
class _PerInstance:
    """A key member set from constructor parameter ``param``: each instantiation gives the value."""

    param: str


@dataclass(frozen=True)
class _Abstract:
    reason: str


@dataclass(frozen=True)
class _Unproven:
    reason: str


_Member = _Static | _PerInstance | _Abstract | _Unproven


@dataclass(frozen=True)
class _Store:
    """A write of the key attribute on an object other than a class: ``reaches`` holds the ids of the calls
    whose instance the object may be, ``callees`` the last names of their callees, and ``names`` the
    ``(module, function, name)`` of the name the write goes through. ``raw`` marks a write that bypasses
    the class's ``__setattr__`` (``object.__setattr__``, ``vars(x)``, ``x.__dict__``), which a frozen
    dataclass does not refuse.
    """

    place: Place
    raw: bool
    reaches: frozenset[int]
    callees: frozenset[str]
    names: frozenset[tuple[str, str | None, str]]
    # Why some object the write may reach is not followed, with the call whose result it is, if one is.
    opaque: tuple[tuple[str, int | None], ...] = ()
    # The write is ``self.<key> = …`` in a method, which a class's own lineage rules decide.
    on_self: bool = False
    # What the annotation of the parameter the write goes through names, when it names something.
    annotation: tuple[object, ...] = ()
    # The files that call, or hand on, the functions whose parameters the write goes through.
    files: frozenset[str] = frozenset()


@dataclass
class _Reached:
    reaches: set[int] = field(default_factory=set)
    callees: set[str] = field(default_factory=set)
    opaque: list[tuple[str, int | None]] = field(default_factory=list)
    files: set[str] = field(default_factory=set)


@dataclass
class _Found:
    entries: list[Entry] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)

    def extend(self, other: _Found) -> None:
        self.entries.extend(other.entries)
        self.unresolved.extend(other.unresolved)


class Registries:
    """The resolution of one query over a loaded ``RepoModules``."""

    def __init__(self, index: SymbolIndex, modules: RepoModules) -> None:
        self.problems: list[Problem] = list(modules.problems)
        self.modules = modules
        self.table: ClassTable = index.class_table(self.problems)
        self.matcher = Matcher(self.table, index, self.problems)
        self.ev = ValueEvaluator(modules)
        self.locals: FunctionLocals[_Frame] = FunctionLocals(self.ev, self._fn_info, self._site_lookup)
        self._by_key = {rec.key: rec for rec in self.table.records}
        self._code: dict[str, _Code | None] = {}
        self._fn_infos: dict[tuple[str, str], FnInfo | None] = {}
        self._class_nodes: dict[tuple[str, int], ast.ClassDef | None] = {}
        self._params: dict[tuple[str, int], _Params] = {}
        self._words: dict[frozenset[str], frozenset[str]] = {}
        self._recursive: dict[tuple[str, str], list[tuple[str, _Site]] | None] = {}
        self._stores: dict[str, list[_Store]] = {}
        self._callers: dict[tuple[str, str], tuple[list[_Site], bool, frozenset[str]]] = {}
        self._outermost: set[int] = set()

    def check(self, registry: RegistryConfig, number: int) -> Checked:
        what = f'{registry.kind} "{registry.target}"'
        module, colon, qualname = registry.target.rpartition(":")
        if colon:
            found = self.table.by_id(f"{module}:{qualname}")
            candidates = [found] if found is not None else []
        else:
            candidates = [rec for rec in self.table.records if not rec.local and rec.qualname == registry.target]
        # A skill's example class of the same name does not make the application's ambiguous.
        candidates = [rec for rec in candidates if not in_dot_dir(rec.file)] or candidates
        if not candidates:
            return Checked(registry, number, None, f"{what} names no class of the repository")
        if len(candidates) > 1:
            places = ", ".join(f"{rec.file}:{rec.line}" for rec in sorted(candidates, key=lambda r: r.key))
            return Checked(
                registry, number, None, f"{what} names {len(candidates)} classes ({places}); write module:Qualname"
            )
        target = candidates[0]
        if registry.kind == "protocol":
            if not target.protocol:
                return Checked(registry, number, target, f"{what} is not a Protocol ({target.file}:{target.line})")
            members = [member.name for member in self.matcher.spec(target).members]
            if registry.key not in members:
                listed = ", ".join(members) or "none"
                return Checked(
                    registry,
                    number,
                    target,
                    f'key "{registry.key}" is not a member of {target.name} (members: {listed})',
                )
            return Checked(registry, number, target)
        params = self._constructor(target)
        if params.note is not None:
            return Checked(registry, number, target, note=f"not checked: {params.note}")
        if not params.takes(registry.key):
            listed = ", ".join(sorted(params.names | set(params.order or ()))) or "none"
            return Checked(
                registry,
                number,
                target,
                f'key "{registry.key}" is not a parameter of {target.name} (parameters: {listed})',
            )
        return Checked(registry, number, target)

    def resolve(self, checked: Checked) -> Resolved:
        if checked.error is not None or checked.target is None:
            return Resolved(checked)
        if checked.registry.kind == "protocol":
            found = self._protocol(checked.registry, checked.target)
        else:
            targets = self.table.with_subclasses([checked.target])
            found = self._instantiations(checked.registry, targets, checked.registry.key, None)
        found.unresolved.extend(self._unfollowed_writes(checked.registry, checked.target, found))
        entries = sorted(found.entries, key=lambda e: (e.is_test, e.provider.file, e.provider.line, e.value.line))
        unresolved = sorted(found.unresolved, key=lambda u: (u.is_test, u.file, u.line, u.reason))
        return Resolved(checked, tuple(_unique(entries)), tuple(_unique(unresolved)))

    def _module_code(self, module: str) -> _Code | None:
        if module in self._code:
            return self._code[module]
        found: _Code | None = None
        parsed = self.modules.module(module)
        source = self.modules.source(module)
        if parsed is not None and source is not None:
            found = _code(module, source.rel, parsed.tree)
        self._code[module] = found
        return found

    def _fn_info(self, module: str, qualname: str) -> FnInfo | None:
        key = (module, qualname)
        if key not in self._fn_infos:
            code = self._module_code(module)
            fn = code.functions.get(qualname) if code is not None else None
            info = None
            if fn is not None:
                def_at = self.modules.scope(module).index_of(fn) if enclosing_function(qualname) is None else None
                info = FnInfo.of(fn, qualname, def_at=def_at)
            self._fn_infos[key] = info
        return self._fn_infos[key]

    def _reads_own_instance(self, part: UnknownParameter, node: ast.expr) -> bool:
        """``self.x`` or ``self.a.b`` in a method: its value is the instance's own, which no caller passes."""
        if not isinstance(node, ast.Attribute):
            return False
        while isinstance(node, ast.Attribute):
            node = node.value
        code = self._module_code(part.module)
        owner = part.qualname.rpartition(".")[0]
        nested = not owner or owner.endswith("<locals>") or (code is not None and owner in code.functions)
        if code is None or nested or not isinstance(node, ast.Name):
            return False
        fn = code.functions.get(part.qualname)
        return fn is not None and _self_name(fn) == node.id

    def _site_lookup(self, frame: _Frame) -> LocalLookup | None:
        return self._lookup(frame.site.module, frame.ctx, frame.parent)

    def _lookup(self, module: str, ctx: _Ctx, frame: _Frame | None) -> LocalLookup | None:
        base = self.locals.lookup(module, ctx.owner, frame)
        if not ctx.hidden and not ctx.class_names:
            return base

        def local(name: str) -> LocalFound | Unknown | None:
            if name in ctx.hidden:
                return Unknown("a comprehension or lambda variable", name)
            if name in ctx.class_names:
                return Unknown("a name of the class body", name)
            return base(name) if base is not None else None

        return local

    def _at(self, module: str, node: ast.AST, ctx: _Ctx) -> int | None:
        if ctx.owner is not None or ctx.deferred:
            return None
        return self.modules.scope(module).index_of(node)

    def _text(self, module: str, node: ast.AST, limit: int = 120) -> str:
        return self.modules.text(module, node, limit)

    def _place(self, module: str, node: ast.AST, text: str | None = None) -> Place:
        source = self.modules.source(module)
        rel = source.rel if source is not None else module
        return Place(rel, getattr(node, "lineno", 0), text if text is not None else self._text(module, node))

    def _class_node(self, rec: ClassRec) -> ast.ClassDef | None:
        if rec.key not in self._class_nodes:
            found = None
            code = self._module_code(rec.module)
            if code is not None and code.rel == rec.file:
                found = code.classes.get((rec.line, rec.name))
            self._class_nodes[rec.key] = found
        return self._class_nodes[rec.key]

    def _class_of(self, target: object) -> ClassRec | None:
        if isinstance(target, Def) and isinstance(target.node, ast.ClassDef):
            source = self.modules.source(target.module)
            if source is not None:
                return self._by_key.get((source.rel, target.node.lineno))
        return None

    def _spelled(self, seeds: frozenset[str]) -> frozenset[str]:
        """``seeds`` and every name bound to one of them by an assignment of the bare name or attribute
        (``Spec = PluginSpec``, ``P = plugins.PluginSpec``) or by ``import ... as``, in any file, closed.
        """
        held = self._words.get(seeds)
        if held is not None:
            return held
        words = set(seeds)
        todo = set(seeds)
        while todo:
            found = self.modules.spellers(todo)
            todo = set()
            for spellers in found.values():
                for speller in spellers:
                    code = self._module_code(speller.module) if speller.module else None
                    if code is not None:
                        for word in words & code.aliases.keys():
                            todo.update(code.aliases[word])
            todo -= words
            words |= todo
        held = self._words[seeds] = frozenset(words)
        return held

    def _uses(self, seeds: frozenset[str], kind: Literal["calls", "loads", "stores"]) -> Iterator[_Hit]:
        """Each call (or load) whose callee (or name) spells one of ``seeds`` or a name bound to one, in the
        files that spell it, and each such file that is not read.
        """
        words = self._spelled(seeds)
        seen: set[str] = set()
        for spellers in self.modules.spellers(words).values():
            for speller in spellers:
                if speller.rel in seen:
                    continue
                seen.add(speller.rel)
                code = self._module_code(speller.module) if speller.module and speller.unread is None else None
                if code is None:
                    yield _Hit(
                        speller.rel, None, None, speller.unread or f"{speller.rel} cannot be read or does not parse"
                    )
                    continue
                by_name = code.calls if kind == "calls" else code.loads if kind == "loads" else code.stores
                for word in words & by_name.keys():
                    for use in by_name[word]:
                        yield _Hit(speller.rel, code, use)

    def _targets(self, loc: Located, local: LocalLookup | None, depth: int = 0) -> list[Target]:
        """What a callee or a loaded name is, through the running function's local aliases."""
        found = self.ev.local_value(loc.node, local)
        if isinstance(found, Unknown):
            return [found]
        if found is not None:
            if depth >= _ALIAS_DEPTH:
                return [Unknown("depth", self._text(loc.module, loc.node))]
            return self._targets(found[0], found[1], depth + 1)
        return self.ev.resolve_expr(loc)

    def _instantiations(
        self, registry: RegistryConfig, targets: list[ClassRec], param: str, provider_class: ClassRec | None
    ) -> _Found:
        """The bindings of every call of ``targets``, each keyed by the argument for ``param``."""
        out = _Found()
        keys = {rec.key for rec in targets}
        names = frozenset(rec.name for rec in targets)
        for hit in self._uses(names, "calls"):
            code, use = hit.code, hit.use
            if code is None or use is None:
                reason = f"{' or '.join(sorted(names))} may be called there: {hit.unread}"
                out.unresolved.append(Unresolved(registry.name, hit.rel, 0, "", reason, is_test_path(hit.rel)))
                continue
            call = use.node
            assert isinstance(call, ast.Call)
            site = _Site(code.module, call, use.ctx, use.stmt)
            at = self._at(code.module, call, use.ctx)
            callee = self._targets(Located(code.module, call.func, at), self._lookup(code.module, use.ctx, None))
            classes = [self._class_of(t) for t in callee]
            hits = {rec.key: rec for rec in classes if rec is not None and rec.key in keys}
            outside = next(
                (t for t in callee if isinstance(t, External) and t.dotted.rpartition(".")[2] in names), None
            )
            if not hits and outside is not None:
                reason = f"callee is {outside.dotted}, outside the repository, which may be the same class"
                out.unresolved.append(self._unresolved(registry, site, reason))
                continue
            if not hits and not any(isinstance(t, Unknown) for t in callee):
                continue
            if len(hits) != 1 or len(callee) != 1:
                unknown = next((t for t in callee if isinstance(t, Unknown)), None)
                reason = (
                    f"callee not resolved: {unknown.reason}"
                    if unknown is not None
                    else f"callee may be any of {', '.join(sorted(_describe(t) for t in callee))}"
                )
                out.unresolved.append(self._unresolved(registry, site, reason))
                continue
            rec = next(iter(hits.values()))
            own = self._param_for(rec, targets[0], param)
            if isinstance(own, Unknown):
                out.unresolved.append(self._unresolved(registry, site, own.reason))
                continue
            if (reset := self._resets(rec, registry.key)) is not None:
                out.unresolved.append(self._unresolved(registry, site, reset))
                continue
            out.extend(self._follow(registry, rec, own, site, (), None, provider_class))
        out.unresolved.extend(self._handed_on(registry, targets))
        out.unresolved.extend(self._built_inside(registry, targets))
        return out

    def _handed_on(self, registry: RegistryConfig, targets: list[ClassRec]) -> Iterator[Unresolved]:
        """A binding for each use of a target class other than a call of it or a read that cannot call it
        (an attribute of it, ``isinstance``, a comparison, a base, a type argument, an ``except`` or
        ``case`` pattern): handed on (``partial(PluginSpec)``, ``[PluginSpec]``, a default), it may be
        called anywhere.
        """
        keys = {rec.key for rec in targets}
        for hit in self._uses(frozenset(rec.name for rec in targets), "loads"):
            code, use = hit.code, hit.use
            if code is None or use is None or _reads_only(use, code):
                continue
            gates = code.types.get(id(use.node))
            if gates is not None and all(g is not None and self._is_type(code, g, use.ctx) for g in gates):
                continue
            if self._names_class(code, use.node, use, keys):
                place = self._place(code.module, use.stmt)
                name = self._text(code.module, use.node, 60)
                yield _at_class(registry, place, f"{name} is handed on there, so its calls are not all known")

    def _is_type(self, code: _Code, node: ast.expr, ctx: _Ctx) -> bool:
        """Whether ``node`` is a type: a class, a generic of ``typing``, ``collections.abc`` or the builtins,
        ``None``, a string, a subscript of a type or a ``|`` of types.
        """
        if isinstance(node, ast.Constant):
            return node.value is None or isinstance(node.value, str)
        if isinstance(node, ast.Subscript):
            return self._is_type(code, node.value, ctx)
        if isinstance(node, ast.BinOp):
            return (
                isinstance(node.op, ast.BitOr)
                and self._is_type(code, node.left, ctx)
                and self._is_type(code, node.right, ctx)
            )
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return False
        targets = self._targets(
            Located(code.module, node, self._at(code.module, node, ctx)), self._lookup(code.module, ctx, None)
        )
        return bool(targets) and all(
            self._class_of(t) is not None or (isinstance(t, External) and _is_generic(t.dotted)) for t in targets
        )

    def _built_inside(self, registry: RegistryConfig, targets: list[ClassRec]) -> Iterator[Unresolved]:
        """A binding for each call in a target's lineage that builds an instance without naming the class
        (``cls(...)``, ``type(self)(...)``, ``self.__class__(...)``), and for each ``replace()`` of a
        dataclass instance, which copies one with other field values.
        """
        seen: set[tuple[str, int]] = set()
        for rec in targets:
            for owner in self.table.lineage(rec):
                class_node = self._class_node(owner)
                if class_node is None or owner.key in seen:
                    continue
                seen.add(owner.key)
                for fn in class_node.body:
                    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    binds_class = fn.name in ("__new__", "__init_subclass__") or any(
                        _last_name(d) == "classmethod" for d in fn.decorator_list
                    )
                    first = _self_name(fn) if binds_class else None
                    for call in ast.walk(fn):
                        if isinstance(call, ast.Call) and _builds_own_class(call, first):
                            place = self._place(owner.module, call)
                            reason = f"{place.text} builds a {owner.name} or subclass without naming it"
                            yield _at_class(registry, place, reason)
        if any((shape := self.matcher.shape(rec)) is not None and shape.dataclass for rec in targets):
            for hit in self._uses(frozenset({"replace"}), "calls"):
                if hit.code is None or hit.use is None:
                    continue
                call = hit.use.node
                assert isinstance(call, ast.Call)
                at = self._at(hit.code.module, call, hit.use.ctx)
                callee = self._targets(
                    Located(hit.code.module, call.func, at), self._lookup(hit.code.module, hit.use.ctx, None)
                )
                if any(isinstance(t, External) and t.dotted in _REPLACE for t in callee):
                    place = self._place(hit.code.module, call)
                    yield _at_class(registry, place, f"{place.text} may copy an instance with another {registry.key}")

    def _param_for(self, rec: ClassRec, base: ClassRec, param: str) -> str | Unknown:
        """The parameter of ``rec``'s constructor that stands for ``base``'s parameter ``param``: the same
        name while ``rec`` inherits ``base``'s ``__init__``, else the parameter of ``rec``'s own
        ``__init__`` that it passes on unchanged to ``super().__init__`` as ``param``.
        """
        if rec.key == base.key:
            return param
        for node in self.table.ancestry(rec).order:
            if isinstance(node, Outside) or node.key == base.key:
                return param
            class_node = self._class_node(node)
            if class_node is None:
                return Unknown(f"{node.name}'s file is not read", node.name)
            init = next(
                (
                    s
                    for s in class_node.body
                    if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == "__init__"
                ),
                None,
            )
            if init is None:
                continue
            parents = self.table.bases(node)
            parent = parents[0] if len(parents) == 1 else None
            if not isinstance(parent, ClassRec) or all(c.key != base.key for c in self.table.lineage(parent)):
                return Unknown(f"{node.name}.__init__ does not reach {base.name}'s through one base", node.name)
            above = self._param_for(parent, base, param)
            if isinstance(above, Unknown):
                return above
            return self._forwarded(node, init, parent, above)
        return param

    def _forwarded(
        self, owner: ClassRec, init: ast.FunctionDef | ast.AsyncFunctionDef, parent: ClassRec, name: str
    ) -> str | Unknown:
        """The parameter of ``init`` that its one ``super().__init__`` call passes unchanged as ``name``."""
        calls = [node for node in ast.walk(init) if isinstance(node, ast.Call) and _is_init_call(node, parent)]
        if len(calls) != 1:
            return Unknown(f"{owner.name}.__init__ does not call {parent.name}.__init__ once", owner.name)
        call = calls[0]
        args = init.args
        own = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)][1:]
        rebound = router_bases.scope_names(init.body)[0]
        passed: ast.expr | None = next((k.value for k in call.keywords if k.arg == name), None)
        positional = call.args[0 if _is_super(call) else 1 :]
        if any(isinstance(a, ast.Starred) for a in positional):
            return Unknown(f"{owner.name}.__init__ passes *args on", owner.name)
        order = self._constructor(parent).order
        if passed is None and order is not None and name in order and order.index(name) < len(positional):
            passed = positional[order.index(name)]
        if passed is None:
            kwarg = args.kwarg.arg if args.kwarg is not None else None
            spread = [k.value for k in call.keywords if k.arg is None]
            uses = sum(1 for n in ast.walk(init) if isinstance(n, ast.Name) and n.id == kwarg)
            if (
                kwarg
                and name not in own
                and uses == 1
                and any(isinstance(v, ast.Name) and v.id == kwarg for v in spread)
            ):
                return name
            return Unknown(f"{owner.name}.__init__ does not pass {name} on to {parent.name}", owner.name)
        if isinstance(passed, ast.Name) and passed.id in own and passed.id not in rebound:
            return passed.id
        text = ast.unparse(passed)
        return Unknown(f"{owner.name}.__init__ passes {text} as {name}, not a parameter of its own", text)

    def _resets(self, rec: ClassRec, key: str) -> str | None:
        """Why ``rec``'s instances may hold another ``key`` than the one the call passes: a method of its
        lineage other than ``__init__`` sets ``self.<key>`` (``__post_init__``, a setter), or an
        ``__init__`` sets it to anything but one of its own parameters.
        """
        for owner in self.table.lineage(rec):
            class_node = self._class_node(owner)
            if class_node is None:
                return f"{owner.name}'s file is not read"
            for fn in class_node.body:
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _sets_attribute(fn, key):
                    continue
                if fn.name != "__init__" or not _assigns_parameter(fn, key):
                    return f"{key} is set by {owner.name}.{fn.name}()"
        return None

    def _constructor(self, rec: ClassRec) -> _Params:
        """The parameters of ``rec``'s constructor: the nearest ``__init__`` of its lineage, or the fields of a
        dataclass, NamedTuple or ``dataclass_transform`` class.
        """
        held = self._params.get(rec.key)
        if held is None:
            held = self._params[rec.key] = self._read_constructor(rec)
        return held

    def _read_constructor(self, rec: ClassRec) -> _Params:
        ancestry = self.table.ancestry(rec)
        if not ancestry.consistent:
            return _note(f"{rec.name}'s bases have no consistent order")
        lineage = ancestry.order
        for node in lineage:
            if isinstance(node, Outside):
                return _note(f"{rec.name}'s parameters come from {node.name}")
            shape = self.matcher.shape(node)
            class_node = self._class_node(node)
            if shape is None or class_node is None:
                return _note(f"{node.name}'s file is not read")
            if shape.keywords:
                return _note(f"{node.name} is built through {', '.join(f'{k}=' for k in shape.keywords)}")
            if (odd := _odd_decorator(shape.decorators)) is not None:
                return _note(f"{node.name}'s parameters may come from @{odd}")
            own = {s.name: s for s in class_node.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))}
            if "__init__" in own:
                return self._init_params(node, own["__init__"])
            if "__new__" in own:
                return _note(f"{node.name}'s parameters come from its __new__")
            if any(d.resolved in _TRANSFORMS for d in shape.decorators):
                return self._fields(lineage, transform=True)
            if shape.dataclass:
                options = _dataclass_options(class_node, shape)
                if options.get("init") is False:
                    continue
                if options.get("init", True) is not True or "**" in options:
                    return _note(f"{node.name}'s dataclass options are not literals")
                if ancestry.outside:
                    return _note(f"{rec.name}'s fields may come from {ancestry.outside[0].name}")
                return self._fields(lineage)
            if shape.namedtuple and any(_last_name(base) == "NamedTuple" for base in class_node.bases):
                return self._fields((node,))
        return _Params(frozenset(), (), {})

    def _init_params(self, owner: ClassRec, init: ast.FunctionDef | ast.AsyncFunctionDef) -> _Params:
        args = init.args
        positional = [a.arg for a in (*args.posonlyargs, *args.args)][1:]
        keyword = [a.arg for a in args.args][1 if not args.posonlyargs else 0 :] + [a.arg for a in args.kwonlyargs]
        defaults: dict[str, tuple[str, ast.expr, ast.ClassDef | None, int | None]] = {}
        at = self.modules.scope(owner.module).index_of(init) if not owner.local else None
        everything = [a.arg for a in (*args.posonlyargs, *args.args)]
        for name, default in zip(everything[len(everything) - len(args.defaults) :], args.defaults, strict=False):
            defaults[name] = (owner.module, default, None, at)
        for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=False):
            if default is not None:
                defaults[arg.arg] = (owner.module, default, None, at)
        return _Params(
            frozenset(keyword),
            tuple(positional),
            defaults,
            var_keyword=args.kwarg is not None,
            positional_only=frozenset(a.arg for a in args.posonlyargs[1:]),
        )

    def _fields(self, lineage: Iterable[ClassRec | Outside], *, transform: bool = False) -> _Params:
        """The ``__init__`` parameters a dataclass-like class gets: the annotated class attributes of its
        lineage, base first, each keyword-only as its own class decides (``kw_only=``, ``KW_ONLY``,
        ``field(kw_only=)``); a ``field(init=False)`` is none. Keyword-only fields come after the others,
        as dataclasses orders them. Under ``dataclass_transform`` the order is not known.
        """
        fields: dict[str, bool | None] = {}  # name -> keyword-only (None: not known)
        defaults: dict[str, tuple[str, ast.expr, ast.ClassDef | None, int | None]] = {}
        classes = [node for node in lineage if isinstance(node, ClassRec)]
        for owner in reversed(classes):
            class_node = self._class_node(owner)
            shape = self.matcher.shape(owner)
            if class_node is None or shape is None:
                return _note(f"{owner.name}'s file is not read")
            if not transform and not shape.dataclass and not shape.namedtuple:
                continue
            option = _dataclass_options(class_node, shape).get("kw_only", False) if shape.dataclass else False
            kw_only: bool | None = option if isinstance(option, bool) else None
            at = self.modules.scope(owner.module).index_of(class_node) if not owner.local else None
            for stmt in class_node.body:
                if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                    continue
                marks = _annotation_names(stmt.annotation)
                if "ClassVar" in marks:
                    continue
                if "KW_ONLY" in marks:
                    kw_only = True
                    continue
                name = stmt.target.id
                value = stmt.value
                this = kw_only
                if isinstance(value, ast.Call) and _dotted(value.func) in _FIELD_CALLS:
                    keywords = {k.arg: k.value for k in value.keywords}
                    if None in keywords or value.args:
                        return _note(f"{owner.name}.{name} is a field() whose options are not read")
                    init = _literal(keywords.get("init", ast.Constant(value=True)))
                    if init not in (True, False):
                        return _note(f"{owner.name}.{name} is a field() whose init= is not a literal")
                    if init is False:
                        fields.pop(name, None)
                        defaults.pop(name, None)
                        continue
                    if "kw_only" in keywords:
                        given = _literal(keywords["kw_only"])
                        this = given if isinstance(given, bool) else None
                    value = keywords.get("default")
                if name in fields:
                    fields[name] = this if fields[name] is not None else None
                else:
                    fields[name] = this
                if value is not None:
                    defaults[name] = (owner.module, value, class_node, at)
                else:
                    defaults.pop(name, None)
        known = not transform and all(flag is not None for flag in fields.values())
        order = tuple(name for name, flag in fields.items() if flag is False) if known else None
        return _Params(frozenset(fields), order, defaults)

    def _argument(
        self, site: _Site, rec: ClassRec, param: str, local: LocalLookup | None
    ) -> tuple[Located, LocalLookup | None, str] | Unknown:
        """The expression ``site`` passes for ``param`` of ``rec``'s constructor, with the lookup to evaluate
        it in and its text; else its default.
        """
        call = site.node
        at = self._at(site.module, call, site.ctx)
        params = self._constructor(rec)
        for keyword in call.keywords:
            if keyword.arg == param and params.by_keyword(param):
                text = f"{param}={self._text(site.module, keyword.value)}"
                return Located(site.module, keyword.value, at), local, text
        for k, arg in enumerate(call.args):
            if isinstance(arg, ast.Starred):
                return Unknown("argument passed through *args", self._text(site.module, call))
            if params.order is None:
                why = params.note or f"{rec.name}'s fields may be keyword-only"
                return Unknown(f"{param} may be passed by position, and {why}", self._text(site.module, call))
            if k < len(params.order) and params.order[k] == param:
                return Located(site.module, arg, at), local, self._text(site.module, arg)
        for keyword in call.keywords:
            if keyword.arg is None:
                items = self.ev.mapping_items(Located(site.module, keyword.value, at), local)
                if isinstance(items, Unknown):
                    return Unknown(f"**{self._text(site.module, keyword.value)}: {items.reason}", items.text)
                if param in items:
                    found, found_local = items[param]
                    return found, found_local, f"{param}={self._text(found.module, found.node)}"
        default = params.defaults.get(param)
        if default is not None:
            module, node, class_node, def_at = default
            ctx = _Ctx(class_names=frozenset(router_bases.scope_names(class_node.body)[0])) if class_node else _TOP
            return Located(module, node, def_at), self._lookup(module, ctx, None), self._text(module, node)
        if params.note is not None:
            return Unknown(f"passes no {param}, and {params.note}", self._text(site.module, call))
        return Unknown(f"passes no {param}", self._text(site.module, call))

    def _follow(
        self,
        registry: RegistryConfig,
        rec: ClassRec,
        param: str,
        inner: _Site,
        chain: tuple[_Site, ...],
        value: Place | None,
        provider_class: ClassRec | None,
    ) -> _Found:
        """The binding of the constructor call ``inner``, run through the helper calls ``chain`` (innermost
        first); a key that is a parameter of the outermost helper is followed to each of its calls.
        """
        out = _Found()
        frame = self._frames(inner, chain)
        argument = self._argument(inner, rec, param, self._lookup(inner.module, inner.ctx, frame))
        outermost = chain[-1] if chain else inner
        if isinstance(argument, Unknown):
            out.unresolved.append(self._unresolved(registry, outermost, argument.reason))
            return out
        loc, local, text = argument
        in_app = not any(is_test_path(self._place(s.module, s.node).file) for s in (inner, *chain))
        with self.modules.apart_from_tests(in_app):
            found = self._value(loc, local)
        if isinstance(found, UnknownParameter) and (found.module, found.qualname) == (
            outermost.module,
            outermost.ctx.owner,
        ):
            return self._through_helper(registry, rec, param, inner, chain, found, provider_class)
        if isinstance(found, Unknown):
            out.unresolved.append(self._unresolved(registry, outermost, _reason(found)))
            return out
        self._outermost.add(id(outermost.node))
        if (changed := self._changed_after(outermost, rec, registry.key)) is not None:
            out.unresolved.append(self._unresolved(registry, outermost, changed))
            return out
        place = value if value is not None else self._place(loc.module, loc.node, text)
        key, pattern = (found, None) if isinstance(found, str) else (None, found)
        provider = self._call_provider(outermost)
        via = (
            tuple(
                Via(short_qualname(site.ctx.owner or ""), self._place(site.module, site.node).file, site.node.lineno)
                for site in reversed((inner, *chain[:-1]))
            )
            if chain
            else ()
        )
        wiring = self._call_wiring(outermost, provider)
        if provider_class is not None:
            provider = Provider("call", provider_class.name, provider.file, provider.line, provider.bound)
        out.entries.append(
            Entry(
                registry.name,
                key,
                pattern,
                is_test_path(provider.file),
                provider,
                via,
                place,
                self._constant(loc, local),
                wiring[:MAX_WIRING],
                len(wiring),
            )
        )
        return out

    def _through_helper(
        self,
        registry: RegistryConfig,
        rec: ClassRec,
        param: str,
        inner: _Site,
        chain: tuple[_Site, ...],
        found: UnknownParameter,
        provider_class: ClassRec | None,
    ) -> _Found:
        out = _Found()
        outermost = chain[-1] if chain else inner
        helper = found.qualname
        label = f"{short_qualname(helper)}()"
        if "." in helper:
            reason = f"{found.text} is a parameter of {label}, whose callers are not followed"
            out.unresolved.append(self._unresolved(registry, outermost, reason))
            return out
        if len(chain) >= MAX_HELPERS:
            reason = f"{found.text} is a parameter of {label}, past {MAX_HELPERS} helpers"
            out.unresolved.append(self._unresolved(registry, outermost, reason))
            return out
        sites, escapes = self._helper_calls(registry, found.module, helper)
        out.unresolved.extend(escapes)
        if not sites and not escapes:
            reason = f"{found.text} is a parameter of {label}, which nothing calls"
            out.unresolved.append(self._unresolved(registry, outermost, reason))
        if (calls := self._recursion(registry, found.module, helper)) is not None:
            for callee, site in calls:
                reason = f"{label} is a recursive helper"
                if callee != helper:
                    reason = f"{short_qualname(callee)}() reaches the recursive helper {label}"
                out.unresolved.append(self._unresolved(registry, site, reason))
            return out
        info = self._fn_info(found.module, helper)
        for site in sites:
            longer = (*chain, site)
            frame = self._frames(inner, longer)
            value = None
            if info is not None and frame is not None:
                outer = frame
                while outer.parent is not None:
                    outer = outer.parent
                passed = self.locals.argument(outer, info, found.text)
                if isinstance(passed, tuple):
                    value = self._place(passed[0].module, passed[0].node)
            out.extend(self._follow(registry, rec, param, inner, longer, value, provider_class))
        return out

    def _recursion(self, registry: RegistryConfig, module: str, helper: str) -> list[tuple[str, _Site]] | None:
        """When ``helper`` calls itself, directly or through other module-level functions, each call of it
        and of the functions that reach it (with the function called): what one call builds then depends
        on how deep it goes, so no call's argument is the key. None when it does not.
        """
        if (module, helper) not in self._recursive:
            seen = {(module, helper)}
            todo = [(module, helper)]
            calls: list[tuple[str, _Site]] = []
            recursive = False
            while todo:
                callee = todo.pop()
                for site in self._helper_calls(registry, *callee)[0]:
                    calls.append((callee[1], site))
                    caller = (site.module, site.ctx.owner)
                    recursive = recursive or caller == (module, helper)
                    if site.ctx.owner is not None and "." not in site.ctx.owner and caller not in seen:
                        seen.add((site.module, site.ctx.owner))
                        todo.append((site.module, site.ctx.owner))
            self._recursive[module, helper] = calls if recursive else None
        return self._recursive[module, helper]

    def _frames(self, inner: _Site, chain: tuple[_Site, ...]) -> _Frame | None:
        """The frame that runs ``inner``'s function as ``chain`` calls it (None without a chain)."""
        frame: _Frame | None = None
        for k in range(len(chain) - 1, -1, -1):
            called = chain[k - 1] if k > 0 else inner
            site = chain[k]
            assert called.ctx.owner is not None
            frame = _Frame(
                called.module,
                called.ctx.owner,
                Located(site.module, site.node, self._at(site.module, site.node, site.ctx)),
                site.ctx,
                frame,
                (id(site.node), *(frame.key if frame is not None else ())),
            )
        return frame

    def _helper_calls(
        self, registry: RegistryConfig, module: str, qualname: str
    ) -> tuple[list[_Site], list[Unresolved]]:
        """The calls of the module-level function ``qualname``, and an unresolved binding for each use of it
        that is no call (it is handed on, so its callers are not all known) or a call that does not resolve.
        """
        sites: list[_Site] = []
        unresolved: list[Unresolved] = []
        seeds = frozenset({qualname})
        label = f"{qualname}()"
        for hit in self._uses(seeds, "calls"):
            code, use = hit.code, hit.use
            if code is None or use is None:
                reason = f"{label} may be called there: {hit.unread}"
                unresolved.append(Unresolved(registry.name, hit.rel, 0, "", reason, is_test_path(hit.rel)))
                continue
            call = use.node
            assert isinstance(call, ast.Call)
            site = _Site(code.module, call, use.ctx, use.stmt)
            targets = self._targets(
                Located(code.module, call.func, self._at(code.module, call, use.ctx)),
                self._lookup(code.module, use.ctx, None),
            )
            if any(_is_function(t, module, qualname) for t in targets):
                if len(targets) == 1:
                    sites.append(site)
                else:
                    reason = f"callee may be {label} or another: {', '.join(sorted(_describe(t) for t in targets))}"
                    unresolved.append(self._unresolved(registry, site, reason))
            elif any(isinstance(t, Unknown) for t in targets):
                unknown = next(t for t in targets if isinstance(t, Unknown))
                unresolved.append(self._unresolved(registry, site, f"callee not resolved: {unknown.reason}"))
        for hit in self._uses(seeds, "loads"):
            code, use = hit.code, hit.use
            if code is None or use is None or id(use.node) in code.callees or _is_alias(use):
                continue
            targets = self._targets(
                Located(code.module, use.node, self._at(code.module, use.node, use.ctx)),
                self._lookup(code.module, use.ctx, None),
            )
            if any(_is_function(t, module, qualname) for t in targets):
                place = self._place(code.module, use.stmt)
                reason = f"{label} is handed on at {place.file}:{place.line}, so its calls are not all known"
                unresolved.append(_at_class(registry, place, reason))
        return sites, unresolved

    def _value(self, loc: Located, local: LocalLookup | None) -> str | Pattern | Unknown:
        node = loc.node
        if isinstance(node, ast.JoinedStr):
            parts: list[str | None] = []
            holes: list[str] = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                    continue
                if isinstance(value, ast.FormattedValue) and value.conversion == -1 and value.format_spec is None:
                    part = self.ev.string(Located(loc.module, value.value, loc.at), local)
                    if isinstance(part, str):
                        parts.append(part)
                        continue
                    # `self.x` is this instance's own value: no caller passes it, so it is a hole.
                    if isinstance(part, UnknownParameter) and not self._reads_own_instance(part, value.value):
                        return part
                    holes.append(self._text(loc.module, value.value))
                else:
                    inner = value.value if isinstance(value, ast.FormattedValue) else value
                    holes.append(self._text(loc.module, inner))
                parts.append(None)
            if (member := self._enum_member(loc, local, direct=False)) is not None:
                return Unknown(member, self._text(loc.module, loc.node))
            if not holes:
                return "".join(p for p in parts if p is not None)
            return Pattern(tuple(_merge(parts)), tuple(holes))
        found = self.ev.string(loc, local)
        if isinstance(found, str) and (member := self._enum_member(loc, local, direct=True)) is not None:
            return Unknown(member, self._text(loc.module, loc.node))
        if isinstance(found, Unknown) and found.reason == "ambiguous":
            values = self._reaching(loc, local)
            if len(values) > 1:
                listed = ", ".join(self._listed(v) for v in values)
                return Unknown(f"{found.text} has {len(values)} values: {listed}", found.text)
        return found

    def _enum_member(self, loc: Located, local: LocalLookup | None, *, direct: bool, depth: int = 0) -> str | None:
        """Why a value the expression reads is an Enum member's, if one is: its value is the member, not
        the string written in the class body. A ``StrEnum`` member that is the whole key is that string.
        """
        if depth > _ALIAS_DEPTH:
            return None
        for node in _value_names(loc.node):
            whole = direct and node is loc.node
            found = self.ev.local_value(node, local)
            if isinstance(found, tuple):
                if (why := self._enum_member(found[0], found[1], direct=whole, depth=depth + 1)) is not None:
                    return why
                continue
            if found is not None:
                continue
            for target in self.ev.resolve_expr(Located(loc.module, node, loc.at)):
                if not isinstance(target, Value):
                    continue
                kind = self._enum_kind(target.loc)
                if kind is not None and not (kind == "StrEnum" and whole):
                    text = self._text(loc.module, node, 60)
                    return f"{text} is a member of an Enum, which is no plain string"
                if (why := self._enum_member(target.loc, None, direct=whole, depth=depth + 1)) is not None:
                    return why
        return None

    def _enum_kind(self, loc: Located) -> str | None:
        """``StrEnum`` or ``Enum`` when ``loc`` is a value in the body of an Enum class."""
        source = self.modules.source(loc.module)
        line = getattr(loc.node, "lineno", 0)
        owner = self.table.owner_of(source.rel, line) if source is not None else None
        if owner is None:
            return None
        names = [node.name for node in self.table.ancestry(owner).outside]
        if not any(name.startswith("enum.") for name in names):
            return None
        return "StrEnum" if names and names[0] == "enum.StrEnum" else "Enum"

    def _listed(self, loc: Located) -> str:
        place = self._place(loc.module, loc.node, self._text(loc.module, loc.node, 60))
        return f"{place.text} ({place.file}:{place.line})"

    def _reaching(self, loc: Located, local: LocalLookup | None) -> list[Located]:
        found = self.ev.local_value(loc.node, local)
        if isinstance(found, Unknown):
            return []
        if found is not None:
            return self._reaching(found[0], found[1]) if isinstance(found[0].node, (ast.Name, ast.Attribute)) else []
        if not isinstance(loc.node, (ast.Name, ast.Attribute)):
            return []
        return [t.loc for t in self.ev.resolve_expr(loc) if isinstance(t, Value)]

    def _constant(self, loc: Located, local: LocalLookup | None) -> Constant | None:
        """The name the key's string is bound to, when the key expression is a name."""
        for _ in range(_ALIAS_DEPTH):
            if not isinstance(loc.node, (ast.Name, ast.Attribute)):
                return None
            found = self.ev.local_value(loc.node, local)
            if found is None:
                break
            if isinstance(found, Unknown):
                return None
            loc, local = found[0], found[1]
        if not isinstance(loc.node, (ast.Name, ast.Attribute)):
            return None
        values = [t for t in self.ev.resolve_expr(loc) if isinstance(t, Value)]
        if len(values) != 1:
            return None
        literal = values[0].loc
        code = self._module_code(literal.module)
        assigned = code.assigned.get(id(literal.node)) if code is not None else None
        if code is None or assigned is None:
            return None
        target, line = assigned
        return Constant(self._text(literal.module, target), code.rel, line)

    def _call_provider(self, site: _Site) -> Provider:
        place = self._place(site.module, site.node)
        bound = None
        stmt = site.stmt
        code = self._module_code(site.module)
        if (
            site.ctx == _TOP
            and code is not None
            and isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and stmt.value is site.node
            and id(stmt) in code.top
        ):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name):
                bound = targets[0].id
        callee = self._text(site.module, site.node.func, 60)
        return Provider("call", callee, place.file, place.line, bound)

    def _call_wiring(self, site: _Site, provider: Provider) -> tuple[Place, ...]:
        """Where the call's value is used: the loads of the module-level name it is bound to, else the
        call's own statement.
        """
        own = self._place(site.module, site.stmt)
        if provider.bound is None:
            return (own,)
        seeds = frozenset({provider.bound})

        def holds(target: object) -> bool:
            return isinstance(target, Value) and target.loc.node is site.node

        return self._loads_of(seeds, holds)

    def _class_wiring(self, rec: ClassRec) -> tuple[Place, ...]:
        """The loads that resolve to ``rec`` outside its own body and the imports."""

        def holds(target: object) -> bool:
            found = self._class_of(target)
            return found is not None and found.key == rec.key

        return tuple(
            place
            for place in self._loads_of(frozenset({rec.name}), holds, calls=True)
            if not (place.file == rec.file and rec.line <= place.line <= rec.end_line)
        )

    def _loads_of(
        self, seeds: frozenset[str], holds: Callable[[Target], bool], *, calls: bool = False
    ) -> tuple[Place, ...]:
        places: dict[tuple[str, int], Place] = {}
        for hit in self._uses(seeds, "loads"):
            code, use = hit.code, hit.use
            if code is None or use is None or id(use.node) in code.bases or _is_alias(use):
                continue
            if id(use.node) in code.callees and not calls:
                continue
            at = self._at(code.module, use.node, use.ctx)
            targets = self._targets(Located(code.module, use.node, at), self._lookup(code.module, use.ctx, None))
            if any(holds(t) for t in targets):
                place = self._place(code.module, use.stmt)
                places.setdefault((place.file, place.line), place)
        return tuple(sorted(places.values(), key=lambda p: (is_test_path(p.file), p.file, p.line)))

    def _unresolved(self, registry: RegistryConfig, site: _Site, reason: str, key: str | None = None) -> Unresolved:
        place = self._place(site.module, site.node)
        return Unresolved(registry.name, place.file, place.line, place.text, reason, is_test_path(place.file), key)

    def _changed_after(self, site: _Site, rec: ClassRec, key: str) -> str | None:
        """Where code may set ``key`` on the instance the call ``site`` builds: a write through the name the
        call is assigned to, or on an object that resolves to the call or to a value holding it.
        """
        stmt = site.stmt
        bound = None
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is site.node:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name):
                bound = (site.module, site.ctx.owner, targets[0].id)
        frozen = self._frozen(rec)
        for store in self._instance_stores(key):
            if frozen and not store.raw:
                continue
            if id(site.node) in store.reaches or (bound is not None and bound in store.names):
                return f"{key} is set after construction at {store.place.file}:{store.place.line}"
        return None

    def _instance_changed(self, rec: ClassRec, key: str) -> str | None:
        """Where code may set ``key`` on an instance of ``rec``, built by a call that spells its name."""
        names = self._spelled(frozenset({rec.name}))
        frozen = self._frozen(rec)
        for store in self._instance_stores(key):
            if (not frozen or store.raw) and store.callees & names:
                return f"{key} is set on an instance after construction at {store.place.file}:{store.place.line}"
        return None

    def _frozen(self, rec: ClassRec) -> bool:
        """Whether ``rec`` is a ``@dataclass(frozen=True)`` and no class of its lineage defines ``__setattr__``
        or ``__delattr__``, so a plain write of an attribute raises.
        """
        shape = self.matcher.shape(rec)
        class_node = self._class_node(rec)
        if shape is None or class_node is None or not shape.dataclass:
            return False
        if _dataclass_options(class_node, shape).get("frozen") is not True:
            return False
        ancestry = self.table.ancestry(rec)
        if ancestry.outside:
            return False
        for owner in self.table.lineage(rec):
            node = self._class_node(owner)
            if node is None or any(_binds(s, name) for s in node.body for name in _RAW_SETTERS):
                return False
        return True

    def _instance_stores(self, key: str) -> list[_Store]:
        """Every write of attribute ``key`` that is not a class's own: ``x.key = v``, ``del x.key``,
        ``setattr(x, "key", v)``, ``x.__setattr__("key", v)``, ``object.__setattr__(x, "key", v)`` and
        writes through ``vars(x)`` or ``x.__dict__``. A computed attribute name counts as ``key``.
        """
        held = self._stores.get(key)
        if held is not None:
            return held
        found: list[_Store] = []
        for hit in self._uses(frozenset({key}), "stores"):
            if hit.code is not None and hit.use is not None:
                node = hit.use.node
                if isinstance(node, ast.Attribute) and node.attr == key:
                    found.append(self._store(hit.code, hit.use, node.value, raw=False))
        for hit in self._uses(_SETTERS | _RAW_SETTERS, "calls"):
            if hit.code is None or hit.use is None:
                continue
            call = hit.use.node
            assert isinstance(call, ast.Call)
            args, raw = list(call.args), False
            if _last_name(call.func) in _RAW_SETTERS:
                if not isinstance(call.func, ast.Attribute) or isinstance(call.func.value, ast.Call):
                    continue
                if _last_name(call.func.value) == "object":
                    raw = True
                else:
                    args = [call.func.value, *args]
            if len(args) < 2 or _names_other(args[1], key):
                continue
            found.append(self._store(hit.code, hit.use, args[0], raw=raw))
        for hit in (*self._uses(frozenset({"vars"}), "calls"), *self._uses(frozenset({"__dict__"}), "loads")):
            if hit.code is None or hit.use is None:
                continue
            node, parent = hit.use.node, hit.use.parent
            if isinstance(node, ast.Call):
                if _last_name(node.func) != "vars" or len(node.args) != 1:
                    continue
                owner = node.args[0]
            elif isinstance(node, ast.Attribute) and node.attr == "__dict__":
                owner = node.value
            else:
                continue
            written = (
                isinstance(parent, ast.Subscript)
                and parent.value is node
                and isinstance(parent.ctx, (ast.Store, ast.Del))
                and not _names_other(parent.slice, key)
            ) or (isinstance(parent, ast.Attribute) and parent.value is node and parent.attr in _DICT_WRITES)
            if written:
                found.append(self._store(hit.code, hit.use, owner, raw=True))
        self._stores[key] = found
        return found

    def _store(self, code: _Code, use: _Use, obj: ast.expr, *, raw: bool) -> _Store:
        """The write ``use`` on ``obj``, with what ``obj`` may be."""
        reached = _Reached()
        self._reach(code.module, use.ctx, obj, reached, 0, whole=True)
        root = obj
        while isinstance(root, (ast.Attribute, ast.Subscript, ast.Starred)):
            root = root.value
        names: set[tuple[str, str | None, str]] = set()
        on_self, annotation = False, ()
        if isinstance(root, ast.Name):
            names.add((code.module, use.ctx.owner, root.id))
            fn = code.functions.get(use.ctx.owner) if use.ctx.owner is not None else None
            if fn is not None:
                owner = (use.ctx.owner or "").rpartition(".")[0]
                on_self = obj is root and bool(owner) and owner not in code.functions and _self_name(fn) == root.id
                annotation = self._annotation(code.module, fn, root.id)
        return _Store(
            self._place(code.module, use.stmt),
            raw,
            frozenset(reached.reaches),
            frozenset(reached.callees),
            frozenset(names),
            tuple(reached.opaque),
            on_self,
            annotation,
            frozenset(reached.files),
        )

    def _annotation(self, module: str, fn: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> tuple[object, ...]:
        args = fn.args
        arg = next((a for a in (*args.posonlyargs, *args.args, *args.kwonlyargs) if a.arg == name), None)
        if arg is None or arg.annotation is None or isinstance(arg.annotation, ast.Constant):
            return ()
        found = self.ev.resolve_expr(Located(module, arg.annotation))
        return () if any(isinstance(t, Unknown) for t in found) else tuple(found)

    def _reach(self, module: str, ctx: _Ctx, node: ast.expr, out: _Reached, depth: int, *, whole: bool) -> None:
        """What the expression ``node`` may be: the calls whose results it may hold (through names,
        attributes, items, loops, parameters and the containers it is read from), and, when ``whole``, why
        some of it is not followed.
        """
        if depth > MAX_HELPERS:
            if whole:
                out.opaque.append((f"{self._text(module, node, 60)} is followed too far", None))
            return
        if isinstance(node, (ast.Name, ast.Attribute)):
            at = self._at(module, node, ctx)
            targets = self._targets(Located(module, node, at), self._lookup(module, ctx, None))
            unknown = next((t for t in targets if isinstance(t, Unknown)), None)
            if targets and unknown is None:
                for target in targets:
                    if isinstance(target, Value):
                        self._reach_value(target.loc, out, depth, whole=whole)
                return
            if isinstance(node, ast.Attribute):
                self._reach(module, ctx, node.value, out, depth, whole=whole)
            else:
                self._reach_name(module, ctx, node, unknown, out, depth, whole=whole)
            return
        if isinstance(node, (ast.Subscript, ast.Starred)):
            self._reach(module, ctx, node.value, out, depth, whole=whole)
            return
        self._reach_value(Located(module, node, self._at(module, node, ctx)), out, depth, whole=whole)

    def _reach_value(self, loc: Located, out: _Reached, depth: int, *, whole: bool) -> None:
        """The calls a value may hold: the call itself (a class's instance, or a function's result, which is
        not followed), the items of a container and every value written into it later, and the arguments
        of a class call, any of which its instance may hold.
        """
        node = loc.node
        if isinstance(node, ast.Call):
            out.reaches.add(id(node))
            out.callees.add(_last_name(node.func) or "")
            callee = self.ev.resolve_expr(Located(loc.module, node.func, loc.at))
            container = any(isinstance(t, External) and t.dotted in _CONTAINERS for t in callee)
            built = any(self._class_of(t) is not None for t in callee)
            returns = None if container or built or len(callee) != 1 else self._returns(callee[0])
            for module, fn_ctx, value in returns or ():
                self._reach(module, fn_ctx, value, out, depth + 1, whole=whole)
            if not container and not built and returns is None and whole:
                out.opaque.append((f"{self._text(loc.module, node, 60)} returns it", id(node)))
            for arg in (*node.args, *(k.value for k in node.keywords)):
                self._reach_value(Located(loc.module, arg, loc.at), out, depth + 1, whole=container and whole)
            if container:
                self._reach_writes(loc, out, depth, whole=whole)
            return
        if isinstance(node, (ast.Name, ast.Attribute)):
            for target in self.ev.resolve_expr(loc):
                if isinstance(target, Value) and target.loc.node is not node:
                    self._reach_value(target.loc, out, depth + 1, whole=whole)
                elif isinstance(target, Unknown) and whole:
                    out.opaque.append((f"{self._text(loc.module, node, 60)}: {target.reason}", None))
            return
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for item in node.elts:
                self._reach_value(Located(loc.module, item, loc.at), out, depth, whole=whole)
            self._reach_writes(loc, out, depth, whole=whole)
        elif isinstance(node, ast.Dict):
            for item in node.values:
                self._reach_value(Located(loc.module, item, loc.at), out, depth, whole=whole)
            self._reach_writes(loc, out, depth, whole=whole)
        elif isinstance(node, ast.Starred):
            self._reach_value(Located(loc.module, node.value, loc.at), out, depth, whole=whole)
        elif not isinstance(node, ast.Constant) and whole:
            out.opaque.append((f"{self._text(loc.module, node, 60)} is not followed", None))

    def _reach_writes(self, loc: Located, out: _Reached, depth: int, *, whole: bool) -> None:
        """The values written into the container ``loc`` after it is built, through any name that holds it:
        ``append``, ``extend``, ``insert``, ``add``, ``setdefault``, ``update`` and ``x[k] = v``.
        """
        code = self._module_code(loc.module)
        if code is None:
            return
        held = {
            target.id
            for stmt in ast.walk(code.tree)
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is loc.node
            for target in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
            if isinstance(target, ast.Name)
        }
        if not held:
            return
        for hit in self._uses(frozenset(held), "loads"):
            if hit.code is None or hit.use is None:
                continue
            use, parent = hit.use, hit.use.parent
            at = self._at(hit.code.module, use.node, use.ctx)
            targets = self._targets(
                Located(hit.code.module, use.node, at), self._lookup(hit.code.module, use.ctx, None)
            )
            if not any(isinstance(t, Value) and t.loc.node is loc.node for t in targets):
                continue
            written: list[ast.expr] = []
            if isinstance(parent, ast.Subscript) and parent.value is use.node and isinstance(parent.ctx, ast.Store):
                stmt = use.stmt
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
                    written.append(stmt.value)
            elif isinstance(parent, ast.Attribute) and parent.value is use.node and parent.attr in _CONTAINER_WRITES:
                for call in ast.walk(use.stmt):
                    if isinstance(call, ast.Call) and call.func is parent:
                        args = call.args[1:] if parent.attr in ("insert", "setdefault") else call.args
                        written.extend(args)
                        written.extend(k.value for k in call.keywords)
            for value in written:
                spread = parent.attr in ("extend", "update") if isinstance(parent, ast.Attribute) else False
                if spread:
                    self._reach_value(Located(hit.code.module, value, at), out, depth + 1, whole=whole)
                else:
                    self._reach(hit.code.module, use.ctx, value, out, depth + 1, whole=whole)

    def _reach_name(
        self, module: str, ctx: _Ctx, node: ast.Name, unknown: Unknown | None, out: _Reached, depth: int, *, whole: bool
    ) -> None:
        """A name the evaluator cannot read: a loop variable is what the loop's iterable holds, and a parameter
        of a module-level function what each of its calls passes; anything else is not followed.
        """
        code = self._module_code(module)
        fn = code.functions.get(ctx.owner) if code is not None and ctx.owner is not None else None
        scope: ast.AST | None = fn if ctx.owner is not None else (code.tree if code is not None else None)
        loops = [
            loop
            for loop in (ast.walk(scope) if scope is not None else ())
            if isinstance(loop, (ast.For, ast.AsyncFor))
            and any(isinstance(n, ast.Name) and n.id == node.id for n in ast.walk(loop.target))
        ]
        for loop in loops:
            self._reach(module, ctx, loop.iter, out, depth + 1, whole=whole)
        if loops:
            return
        args = fn.args if fn is not None else None
        positional = [a.arg for a in (*args.posonlyargs, *args.args)] if args is not None else []
        keyword = [a.arg for a in args.kwonlyargs] if args is not None else []
        if fn is None or ctx.owner is None or node.id not in (*positional, *keyword):
            if whole:
                reason = unknown.reason if unknown is not None else "not resolved"
                out.opaque.append((f"{node.id}: {reason}", None))
            return
        label = f"{short_qualname(ctx.owner)}()"
        if "." in ctx.owner:
            if whole:
                out.opaque.append((f"{node.id} is a parameter of {label}, whose callers are not followed", None))
            return
        sites, all_followed, files = self._callers_of(module, ctx.owner)
        out.files.update(files)
        if not all_followed and whole:
            out.opaque.append((f"{node.id} is a parameter of {label}, whose calls are not all known", None))
        for site in sites:
            call = site.node
            assert isinstance(call, ast.Call)
            passed: ast.expr | None = next((k.value for k in call.keywords if k.arg == node.id), None)
            if passed is None and node.id in positional and positional.index(node.id) < len(call.args):
                passed = call.args[positional.index(node.id)]
            spread = any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)
            if spread and whole:
                out.opaque.append((f"{self._text(site.module, call, 60)} spreads its arguments", None))
            if passed is not None:
                self._reach(site.module, site.ctx, passed, out, depth + 1, whole=whole)

    def _returns(self, target: object) -> list[tuple[str, _Ctx, ast.expr]] | None:
        """What a call of a plain module-level function (not async or decorated) may give: its ``return`` and
        ``yield`` values and the iterables of its ``yield from``, each with the module and the function it runs
        in; None when they cannot be read.
        """
        if not isinstance(target, Def) or not isinstance(target.node, ast.FunctionDef) or "." in target.qualname:
            return None
        fn = target.node
        if fn.decorator_list:
            return None
        values: list[tuple[str, _Ctx, ast.expr]] = []
        todo: list[ast.AST] = list(fn.body)
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)) and node.value is not None:
                values.append((target.module, _Ctx(target.qualname), node.value))
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                todo.extend(ast.iter_child_nodes(node))
        return values

    def _callers_of(self, module: str, qualname: str) -> tuple[list[_Site], bool, frozenset[str]]:
        """The calls of the module-level function ``qualname``, whether they are all its calls, and the files
        that call it or hand it on.
        """
        key = (module, qualname)
        if key not in self._callers:
            sites, escapes = self._helper_calls(_ANY_REGISTRY, module, qualname)
            files = {self._place(site.module, site.node).file for site in sites} | {u.file for u in escapes}
            self._callers[key] = (sites, not escapes, frozenset(files))
        return self._callers[key]

    def providers(self, protocol: ClassRec, key: str) -> tuple[list[ProtocolVerdict], list[ProtocolVerdict]]:
        """The classes whose ``key`` a registry of ``protocol`` reads, and those that may implement it. A class
        that fails the Protocol only by holding ``key`` as a property, where the Protocol declares an attribute,
        provides it too: a type checker rejects it, but its key reads the same.
        """
        lists = self.matcher.implementers(protocol)
        reading = [verdict for verdict in lists.near_misses if self._holds_as_property(protocol, verdict, key)]
        return [*lists.implementers, *reading], lists.undecided

    def _holds_as_property(self, protocol: ClassRec, verdict: ProtocolVerdict, key: str) -> bool:
        """Whether only ``key`` fails, and it is a property that returns what ``protocol`` declares or says
        nothing of what it returns.
        """
        if [check.member for check in verdict.failed] != [key]:
            return False
        owner = next((rec for rec in self.table.lineage(verdict.cls) if key in rec.members), None)
        shape = self.matcher.shape(owner) if owner is not None else None
        member = shape.members.get(key) if shape is not None else None
        if owner is None or shape is None or member is None or member.property is None:
            return False
        if member.property.returns is None:
            return True
        spec = self.matcher.spec(protocol)
        wanted = next(found for found in spec.members if found.name == key)
        if wanted.member.property is not None:
            declared = wanted.member.property.returns
        elif wanted.member.attribute is not None:
            declared = wanted.member.attribute.annotation
        else:
            return False
        given = self.matcher.class_side(owner, shape).term(member.property.returns)
        expected = self.matcher.protocol_side(spec, wanted).term(declared)
        self_id = None if verdict.cls.local else verdict.cls.id
        return py_types.assignable(given, expected, self.matcher.world, self_id).answer is py_types.Answer.YES

    def _unfollowed_writes(self, registry: RegistryConfig, target: ClassRec, found: _Found) -> list[Unresolved]:
        """A binding for each write of the key on an object that is not followed, so any instance may be
        the one it changes; writes on ``self``, through a parameter annotated with an unrelated class, or in a
        file that spells neither a target, a module-level name a binding is assigned to, nor a binding's
        module are left out.
        """
        if registry.kind == "protocol":
            implementers, undecided = self.providers(target, registry.key)
            seeds = [target, *(v.cls for v in (*implementers, *undecided))]
        else:
            seeds = [target]
        targets = self.table.with_subclasses(seeds)
        related = {rec.key for rec in targets} | {c.key for rec in targets for c in self.table.lineage(rec)}
        words = set(self._spelled(frozenset(rec.name for rec in targets)))
        for entry in found.entries:
            if entry.provider.bound:
                words.add(entry.provider.bound)
            path = PurePosixPath(entry.provider.file)
            words.add(path.parent.name if path.stem == "__init__" else path.stem)
        files = {speller.rel for spellers in self.modules.spellers(frozenset(words)).values() for speller in spellers}
        out: list[Unresolved] = []
        for store in self._instance_stores(registry.key):
            reasons = [reason for reason, call in store.opaque if call is None or call not in self._outermost]
            if not reasons or store.on_self or not ({store.place.file, *store.files} & files):
                continue
            if store.annotation and all(
                (rec := self._class_of(t)) is None or rec.key not in related for t in store.annotation
            ):
                continue
            reason = f"{registry.key} is set on an object that is not followed ({reasons[0]}), which may be any entry"
            out.append(
                Unresolved(
                    registry.name,
                    store.place.file,
                    store.place.line,
                    store.place.text,
                    reason,
                    is_test_path(store.place.file),
                )
            )
        return out

    def _protocol(self, registry: RegistryConfig, protocol: ClassRec) -> _Found:
        out = _Found()
        implementers, undecided = self.providers(protocol, registry.key)
        for verdict in implementers:
            out.extend(self._provider_class(registry, verdict.cls, None))
        for verdict in undecided:
            out.extend(self._provider_class(registry, verdict.cls, _undecided_reason(verdict, protocol)))
        return out

    def _provider_class(self, registry: RegistryConfig, rec: ClassRec, undecided: str | None) -> _Found:
        out = _Found()
        member = self._key_member(rec, registry.key)
        class_place = Place(rec.file, rec.line, f"class {rec.name}")
        if isinstance(member, _Abstract):
            if self.table.subclasses(rec):
                return out
            reason = undecided or member.reason
            out.unresolved.append(_at_class(registry, class_place, reason))
            return out
        if isinstance(member, _Unproven):
            reason = f"{undecided}; {member.reason}" if undecided else member.reason
            out.unresolved.append(_at_class(registry, class_place, reason))
            return out
        if isinstance(member, _PerInstance):
            found = self._instantiations(registry, [rec], member.param, rec)
            if not found.entries and not found.unresolved:
                reason = f"{registry.key} comes from each instantiation of {rec.name}, and none was found"
                found.unresolved.append(_at_class(registry, class_place, reason))
            if undecided is not None:
                found = _Found(
                    [],
                    [*found.unresolved, *(_from_entry(e, undecided) for e in found.entries)],
                )
            out.extend(found)
            return out
        local = self._lookup(member.module, member.ctx, None)
        at = self._at(member.module, member.node, member.ctx)
        loc = Located(member.module, member.node, at)
        with self.modules.apart_from_tests(not is_test_path(rec.file)):
            value = self._value(loc, local)
        if isinstance(value, Unknown):
            reason = f"{undecided}; {_reason(value)}" if undecided else _reason(value)
            out.unresolved.append(_at_class(registry, class_place, reason))
            return out
        if undecided is not None:
            key = value if isinstance(value, str) else None
            out.unresolved.append(_at_class(registry, class_place, undecided, key))
            return out
        if (changed := self._instance_changed(rec, registry.key)) is not None:
            out.unresolved.append(_at_class(registry, class_place, changed))
            return out
        wiring = self._class_wiring(rec)
        out.entries.append(
            Entry(
                registry.name,
                value if isinstance(value, str) else None,
                value if isinstance(value, Pattern) else None,
                is_test_path(rec.file),
                Provider("class", rec.name, rec.file, rec.line),
                (),
                self._place(member.module, member.stmt),
                self._constant(loc, local),
                wiring[:MAX_WIRING],
                len(wiring),
            )
        )
        return out

    def _key_member(self, rec: ClassRec, key: str) -> _Member:
        """Where ``rec``'s ``key`` gets its value, nearest in the lineage."""
        ancestry = self.table.ancestry(rec)
        if not ancestry.consistent:
            return _Unproven(f"{rec.name}'s bases have no consistent order")
        if local := next((c for c in ancestry.classes if c.local), None):
            return _Unproven(f"{local.name} is defined in a function, whose names are not read")
        outside = next((node for node in ancestry.outside if node.kind != "stdlib"), None)
        if outside is not None:
            return _Unproven(f"{rec.name} inherits {outside.name}, outside the repository, which may set {key}")
        classes: list[tuple[ClassRec, ast.ClassDef]] = []
        for node in ancestry.order:
            if isinstance(node, Outside):
                break
            class_node = self._class_node(node)
            shape = self.matcher.shape(node)
            if class_node is None or shape is None:
                return _Unproven(f"{node.name}'s file is not read")
            if (odd := _odd_decorator(shape.decorators)) is not None:
                return _Unproven(f"@{odd} on {node.name} may replace its attributes")
            if shape.keywords:
                return _Unproven(f"{node.name} is built through {', '.join(f'{k}=' for k in shape.keywords)}")
            classes.append((node, class_node))
        if (store := self._class_store(classes, key)) is not None:
            return _Unproven(store)
        setters = [
            (owner, fn)
            for owner, class_node in classes
            for fn in class_node.body
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and _sets_attribute(fn, key)
        ]
        init = next(
            (
                (owner, s)
                for owner, c in classes
                for s in c.body
                if isinstance(s, ast.FunctionDef) and s.name == "__init__"
            ),
            None,
        )
        if setters:
            if init is None or any(fn is not init[1] for _, fn in setters):
                owner, fn = next(((o, f) for o, f in setters if init is None or f is not init[1]), setters[0])
                return _Unproven(f"{key} is set by {owner.name}.{fn.name}()")
            return self._from_init(init[0], init[1], key)
        for owner, class_node in classes:
            found = self._class_level(owner, class_node, key)
            if found is not None:
                return found
        stop = next((node for node in ancestry.order if isinstance(node, Outside)), None)
        if stop is not None:
            return _Unproven(f"{key} may come from {stop.name}, outside the repository")
        return _Abstract(f"{rec.name} defines no {key}")

    def _class_store(self, classes: list[tuple[ClassRec, ast.ClassDef]], key: str) -> str | None:
        """Where code outside the classes sets ``key`` on one of them (``Cls.key = v``, ``setattr(Cls, ...)``)."""
        keys = {owner.key for owner, _ in classes}
        names = frozenset(owner.name for owner, _ in classes)
        for hit in self._uses(frozenset({key}), "stores"):
            if hit.code is None or hit.use is None:
                continue
            node = hit.use.node
            assert isinstance(node, ast.Attribute)
            if self._names_class(hit.code, node.value, hit.use, keys):
                place = self._place(hit.code.module, hit.use.stmt)
                return f"{key} is set at {place.file}:{place.line}"
        for setter in ("setattr", "delattr"):
            for hit in self._uses(frozenset({setter}), "calls"):
                if hit.code is None or hit.use is None:
                    continue
                call = hit.use.node
                assert isinstance(call, ast.Call)
                if (
                    call.args
                    and _last_name(call.args[0]) in self._spelled(names)
                    and self._names_class(hit.code, call.args[0], hit.use, keys)
                ):
                    place = self._place(hit.code.module, hit.use.stmt)
                    return f"{setter}() changes it at {place.file}:{place.line}"
        return None

    def _names_class(self, code: _Code, node: ast.AST, use: _Use, keys: set[tuple[str, int]]) -> bool:
        at = self._at(code.module, node, use.ctx)
        targets = self._targets(Located(code.module, node, at), self._lookup(code.module, use.ctx, None))
        return any((rec := self._class_of(t)) is not None and rec.key in keys for t in targets)

    def _from_init(self, owner: ClassRec, init: ast.FunctionDef, key: str) -> _Member:
        assigned = [
            stmt
            for stmt in init.body
            if isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and any(
                _is_self_attribute(t, init, key)
                for t in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
            )
        ]
        nested = sum(
            1
            for node in ast.walk(init)
            if isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)
            and _is_self_attribute(node, init, key)
        )
        if len(assigned) != 1 or nested != 1 or assigned[0].value is None:
            return _Unproven(f"{owner.name}.__init__ sets {key} more than once or under a condition")
        value = assigned[0].value
        params = {a.arg for a in (*init.args.posonlyargs, *init.args.args, *init.args.kwonlyargs)}
        if isinstance(value, ast.Name) and value.id in params:
            return _PerInstance(value.id)
        qualname = f"{owner.qualname}.__init__"
        return _Static(owner.module, value, _Ctx(qualname), assigned[0], owner)

    def _class_level(self, owner: ClassRec, class_node: ast.ClassDef, key: str) -> _Member | None:
        bound = [s for s in class_node.body if _binds(s, key)]
        if any(_binds(s, key) for s in _nested_class_statements(class_node)):
            return _Unproven(f"{owner.name} binds {key} under a condition")
        if not bound:
            return None
        stmt = bound[-1]
        shape = self.matcher.shape(owner)
        names = frozenset(router_bases.scope_names(class_node.body)[0]) - {key}
        ctx = _Ctx(class_names=names)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            member = shape.members.get(key) if shape is not None else None
            if member is None or member.kind != "property" or member.property is None:
                return _Unproven(f"{key} is a method of {owner.name}")
            if any("abstract" in d.text for d in member.property.decorators) or _is_stub(stmt.body):
                return _Abstract(f"{owner.name}.{key} has no body")
            rest = _docstring_free(stmt.body)
            if len(rest) != 1 or not isinstance(rest[0], ast.Return) or rest[0].value is None:
                return _Unproven(f"{owner.name}.{key} is not one return statement")
            return _Static(owner.module, rest[0].value, _Ctx(f"{owner.qualname}.{key}"), rest[0], owner)
        if isinstance(stmt, ast.AnnAssign) and "ClassVar" not in _annotation_names(stmt.annotation):
            if shape is not None and (shape.dataclass or shape.namedtuple):
                return _PerInstance(key)
            if stmt.value is None:
                return _Abstract(f"{owner.name}.{key} is declared without a value")
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) != 1:
                return _Unproven(f"{owner.name} binds {key} in a multiple assignment")
            return _Static(owner.module, stmt.value, ctx, stmt, owner)
        if isinstance(stmt, ast.AnnAssign):
            return _Abstract(f"{owner.name}.{key} is declared without a value")
        return _Unproven(f"{owner.name} binds {key} by a {type(stmt).__name__} statement")


def _note(reason: str) -> _Params:
    return _Params(frozenset(), None, {}, note=reason)


def _literal(node: ast.expr) -> object:
    """The value of a ``True``, ``False`` or ``None`` literal; ``node`` itself for anything else."""
    return node.value if isinstance(node, ast.Constant) and node.value in (True, False, None) else node


def _dataclass_options(class_node: ast.ClassDef, shape: ClassShape) -> dict[str, object]:
    """The keywords of the class's ``@dataclass(...)``, each a literal's value or its node."""
    for raw, decorator in zip(class_node.decorator_list, shape.decorators, strict=False):
        if decorator.resolved == _DATACLASS and isinstance(raw, ast.Call):
            return {k.arg or "**": _literal(k.value) for k in raw.keywords}
    return {}


def _odd_decorator(decorators: Iterable[Decorator]) -> str | None:
    for decorator in decorators:
        if decorator.resolved in _PLAIN_DECORATORS or decorator.resolved == _DATACLASS:
            continue
        if decorator.resolved in _TRANSFORMS:
            continue
        return decorator.text
    return None


def _is_alias(use: _Use) -> bool:
    """A use that only binds another name to the value (``make = plugin``), whose own uses ``_spelled``
    reaches.
    """
    stmt = use.stmt
    if isinstance(stmt, ast.Assign):
        return stmt.value is use.node and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
    return isinstance(stmt, ast.AnnAssign) and stmt.value is use.node and isinstance(stmt.target, ast.Name)


def _describe(target: object) -> str:
    if isinstance(target, Def):
        return f"{target.module}:{target.qualname}"
    if isinstance(target, Unknown):
        return target.text
    return getattr(target, "dotted", None) or type(target).__name__


def _is_function(target: object, module: str, qualname: str) -> bool:
    return (
        isinstance(target, Def)
        and isinstance(target.node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and (target.module, target.qualname) == (module, qualname)
    )


def _reason(found: Unknown) -> str:
    return found.reason if found.reason.startswith(f"{found.text} ") else f"{found.text}: {found.reason}"


def _merge(parts: list[str | None]) -> Iterator[str | None]:
    text = ""
    for part in parts:
        if part is None:
            if text:
                yield text
                text = ""
            yield None
        else:
            text += part
    if text:
        yield text


def _undecided_reason(verdict: ProtocolVerdict, protocol: ClassRec) -> str:
    why = verdict.reason or "; ".join(f"{c.member}: {c.reason}" for c in verdict.undecided if c.reason)
    return f"may implement {protocol.name}: {why}" if why else f"may implement {protocol.name}"


def _at_class(registry: RegistryConfig, place: Place, reason: str, key: str | None = None) -> Unresolved:
    return Unresolved(registry.name, place.file, place.line, place.text, reason, is_test_path(place.file), key)


def _from_entry(entry: Entry, reason: str) -> Unresolved:
    return Unresolved(
        entry.registry,
        entry.provider.file,
        entry.provider.line,
        entry.value.text,
        reason,
        entry.is_test,
        entry.key,
    )


def _unique[T](items: list[T]) -> list[T]:
    seen: set[T] = set()
    out: list[T] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _reads_only(use: _Use, code: _Code) -> bool:
    """A load of a class that does not hand it on: a call of it (read apart), its alias, a base, an
    attribute of it other than one that reaches its subclasses or methods' raw functions, a type check or
    comparison, a type expression, an ``except`` or ``case`` pattern.
    """
    node, parent = use.node, use.parent
    if id(node) in code.callees or id(node) in code.bases or id(node) in code.type_checks or _is_alias(use):
        return True
    if isinstance(parent, ast.Attribute) and parent.value is node:
        return parent.attr not in _HANDING_ATTRIBUTES
    return isinstance(parent, (ast.Compare, ast.ExceptHandler, ast.MatchClass))


def _builds_own_class(call: ast.Call, first: str | None) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and first is not None and func.id == first:
        return True
    if isinstance(func, ast.Call) and isinstance(func.func, ast.Name) and func.func.id == "type":
        return True
    return isinstance(func, ast.Attribute) and func.attr == "__class__"


def _value_names(node: ast.AST) -> Iterator[ast.Name | ast.Attribute]:
    """The names and attribute chains an expression reads as values, outermost chain only, callees not."""
    todo = [node]
    while todo:
        current = todo.pop()
        if isinstance(current, (ast.Name, ast.Attribute)):
            yield current
            continue
        if isinstance(current, ast.Call):
            todo.extend(current.args)
            todo.extend(k.value for k in current.keywords)
            continue
        todo.extend(ast.iter_child_nodes(current))


def _is_super(call: ast.Call) -> bool:
    value = call.func.value if isinstance(call.func, ast.Attribute) else None
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "super"


def _is_init_call(call: ast.Call, parent: ClassRec) -> bool:
    """``super().__init__(...)`` or ``Parent.__init__(self, ...)``."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "__init__"):
        return False
    return _is_super(call) or _last_name(call.func.value) == parent.name


def _assigns_parameter(fn: ast.FunctionDef | ast.AsyncFunctionDef, key: str) -> bool:
    """Whether every way ``fn`` sets ``self.<key>`` is ``self.<key> = <a parameter it never rebinds>``."""
    args = fn.args
    own = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)} - {_self_name(fn)}
    own -= router_bases.scope_names(fn.body)[0]
    for node in ast.walk(fn):
        if _writes_any_attribute(node):
            return False
        if (
            isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.Delete))
            and any(_is_self_attribute(t, fn, key) for t in ast.walk(node))
            and not (isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Name) and node.value.id in own)
        ):
            return False
        if (
            isinstance(node, ast.Assign)
            and any(_is_self_attribute(t, fn, key) for t in node.targets)
            and (len(node.targets) != 1 or not (isinstance(node.value, ast.Name) and node.value.id in own))
        ):
            return False
        if isinstance(node, ast.Assign) and any(
            _is_self_attribute(t, fn, key)
            for target in node.targets
            if not isinstance(target, ast.Attribute)
            for t in ast.walk(target)
        ):
            return False
    return True


def _self_name(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    args = [*fn.args.posonlyargs, *fn.args.args]
    return args[0].arg if args else None


def _is_self_attribute(node: ast.AST, fn: ast.FunctionDef | ast.AsyncFunctionDef, key: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == key
        and isinstance(node.value, ast.Name)
        and node.value.id == _self_name(fn)
    )


def _names_other(node: ast.expr, key: str) -> bool:
    """Whether ``node`` is a string literal other than ``key``."""
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != key


def _is_namespace(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and _last_name(node.func) == "vars") or (
        isinstance(node, ast.Attribute) and node.attr == "__dict__"
    )


def _writes_any_attribute(node: ast.AST) -> bool:
    """Whether ``node`` may set an attribute by a name it computes: ``setattr``, ``delattr``,
    ``__setattr__``, ``__delattr__``, or a write through ``vars()`` or ``__dict__``.
    """
    if isinstance(node, ast.Call):
        if _last_name(node.func) in _SETTERS | _RAW_SETTERS:
            return True
        func = node.func
        return isinstance(func, ast.Attribute) and func.attr in _DICT_WRITES and _is_namespace(func.value)
    return isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)) and _is_namespace(node.value)


def _sets_attribute(fn: ast.FunctionDef | ast.AsyncFunctionDef, key: str) -> bool:
    """Whether ``fn`` assigns ``self.<key>``, or sets an attribute by a computed name (which may be ``key``)."""
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and _is_self_attribute(node, fn, key)
        ):
            return True
        if _writes_any_attribute(node):
            return True
    return False


def _binds(stmt: ast.AST, key: str) -> bool:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return stmt.name == key
    if isinstance(stmt, ast.Assign):
        return any(isinstance(n, ast.Name) and n.id == key for t in stmt.targets for n in ast.walk(t))
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        return isinstance(stmt.target, ast.Name) and stmt.target.id == key
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return any(isinstance(n, ast.Name) and n.id == key for n in ast.walk(stmt.target))
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return any((a.asname or a.name).split(".")[0] == key for a in stmt.names)
    return False


def _nested_class_statements(class_node: ast.ClassDef) -> Iterator[ast.stmt]:
    """The statements under the control flow of ``class_node``'s body (``if``, ``try``, loops), which run
    in the class scope but may not run.
    """
    todo: list[ast.stmt] = [
        s for s in class_node.body if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    while todo:
        current = todo.pop()
        for child in (child for block in control_flow_bodies(current) for child in block):
            yield child
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                todo.append(child)
