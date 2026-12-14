"""Registry keys: which class or call provides each value of a configured ``[[registries]]`` key.

A ``constructor`` registry names a class: each call of it, of an in-repo subclass, or of an alias of
either (``Spec = PluginSpec``, ``import ... as``), is a binding, and its key is the argument passed for
``key``: by keyword, by position (through the ``__init__`` parameters, or the fields of a dataclass or
NamedTuple, nearest in the lineage), through ``**mapping``, else the parameter's default. A ``protocol``
registry names a Protocol: its implementers (``protocol_match``) are the providers, and the key is the
value of the ``key`` member nearest in the lineage (a class attribute, a property returning one
expression, ``self.<key> = ...`` in ``__init__``); when that value is an ``__init__`` parameter or a
dataclass field, each instantiation of the class is a binding of its own, read as for a constructor
registry. A class whose key member has no value and that has in-repo subclasses is a base, not a
provider.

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
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from stack_intel import router_bases
from stack_intel.backend_model import Def, Located, Unknown, Value
from stack_intel.code_paths import is_test_path
from stack_intel.config import RegistryConfig
from stack_intel.problems import Problem
from stack_intel.protocol_match import ClassRec, ClassTable, Matcher, Outside, ProtocolVerdict
from stack_intel.py_locals import FnInfo, FunctionLocals, UnknownParameter, enclosing_function, short_qualname
from stack_intel.py_values import LocalFound, LocalLookup, ValueEvaluator

if TYPE_CHECKING:
    from stack_intel.repo_modules import RepoModules
    from stack_intel.symbol_resolve import SymbolIndex

MAX_HELPERS = 3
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


# ── Answer ───────────────────────────────────────────────────────────────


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
    whose source text is in ``holes``."""

    parts: tuple[str | None, ...]
    holes: tuple[str, ...]

    @property
    def text(self) -> str:
        holes = iter(self.holes)
        return "".join(part if part is not None else f"{{{next(holes)}}}" for part in self.parts)

    def matches(self, key: str) -> bool:
        """Whether ``key`` fits, each unknown part standing for one or more characters."""
        regex = "".join(re.escape(part) if part is not None else "(?:.+)" for part in self.parts)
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
    nothing usable; ``note`` says what could not be checked."""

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


# ── Code of one module ───────────────────────────────────────────────────


@dataclass(frozen=True)
class _Ctx:
    """Where code runs: ``owner`` is the innermost function whose body holds it; ``class_names`` the names
    of the class body it sits in directly; ``hidden`` the comprehension and lambda variables in scope;
    ``deferred`` marks a lambda body at module level, which does not run on import."""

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


@dataclass
class _Code:
    module: str
    rel: str
    tree: ast.Module
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]
    calls: list[_Use]
    loads: list[_Use]
    callees: set[int]
    bases: set[int]


@dataclass(frozen=True)
class _Hit:
    """A use found in a file that spells a name; ``code`` is None, and ``unread`` says why, for a file
    that is not read."""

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


def _walk(tree: ast.Module, qualnames: dict[int, str]) -> tuple[list[_Use], list[_Use], set[int], set[int]]:
    calls: list[_Use] = []
    loads: list[_Use] = []
    callees: set[int] = set()
    bases: set[int] = set()
    stack: list[tuple[ast.AST, _Ctx, ast.stmt | None]] = [(stmt, _TOP, None) for stmt in reversed(tree.body)]
    while stack:
        node, ctx, stmt = stack.pop()
        if isinstance(node, ast.stmt):
            stmt = node
        assert stmt is not None
        if isinstance(node, ast.Call):
            calls.append(_Use(node, ctx, stmt))
            callees.add(id(node.func))
        elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            loads.append(_Use(node, ctx, stmt))
        children: list[tuple[ast.AST, _Ctx]]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = _Ctx(qualnames[id(node)])
            outer = [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            children = [(child, ctx) for child in outer] + [(child, inner) for child in node.body]
        elif isinstance(node, ast.ClassDef):
            bases.update(id(base) for base in node.bases)
            inner = _Ctx(ctx.owner, frozenset(router_bases.scope_names(node.body)[0]), ctx.hidden, ctx.deferred)
            outer = [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]
            children = [(child, ctx) for child in outer] + [(child, inner) for child in node.body]
        elif isinstance(node, ast.Lambda):
            names = {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}
            inner = _Ctx(ctx.owner, frozenset(), ctx.hidden | names, True)
            outer = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            children = [(child, ctx) for child in outer] + [(node.body, inner)]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            inner = _Ctx(ctx.owner, frozenset(), ctx.hidden | _comprehension_names(node), ctx.deferred)
            children = [(child, inner) for child in ast.iter_child_nodes(node)]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            children = []
        elif isinstance(node, ast.AnnAssign):
            children = [(child, ctx) for child in (node.target, node.value) if child is not None]
        elif isinstance(node, ast.arg):
            children = []
        else:
            children = [(child, ctx) for child in ast.iter_child_nodes(node)]
        stack.extend((child, child_ctx, stmt) for child, child_ctx in reversed(children))
    return calls, loads, callees, bases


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
        isinstance(s, ast.Pass)
        or isinstance(s, ast.Raise)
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


# ── Frames for helper parameters ─────────────────────────────────────────


@dataclass(frozen=True)
class _Site:
    """A call: ``module``, the node, and where it runs."""

    module: str
    node: ast.Call
    ctx: _Ctx
    stmt: ast.stmt


@dataclass(eq=False)
class _Frame:
    """Function ``qualname`` of ``module`` run by the call ``site``, which runs in ``parent`` (``py_locals.Running``)."""

    module: str
    qualname: str
    site: Located
    ctx: _Ctx
    parent: _Frame | None
    key: tuple


@dataclass(frozen=True)
class _Params:
    """What a class's constructor takes: ``names`` by keyword, ``order`` by position (None: not known),
    each default with the module it is evaluated in and the class whose body holds it (None for a
    function default)."""

    names: frozenset[str]
    order: tuple[str, ...] | None
    defaults: dict[str, tuple[str, ast.expr, ast.ClassDef | None, int | None]]
    var_keyword: bool = False
    note: str | None = None  # why the parameters are not known, when they are not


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

    # ── Targets ──────────────────────────────────────────────────────────

    def check(self, registry: RegistryConfig, number: int) -> Checked:
        what = f'{registry.kind} "{registry.target}"'
        module, colon, qualname = registry.target.rpartition(":")
        if colon:
            found = self.table.by_id(f"{module}:{qualname}")
            candidates = [found] if found is not None else []
        else:
            candidates = [rec for rec in self.table.records if not rec.local and rec.qualname == registry.target]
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
        if registry.key not in params.names and not params.var_keyword:
            listed = ", ".join(sorted(params.names)) or "none"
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
        entries = sorted(found.entries, key=lambda e: (e.is_test, e.provider.file, e.provider.line, e.value.line))
        unresolved = sorted(found.unresolved, key=lambda u: (u.is_test, u.file, u.line, u.reason))
        return Resolved(checked, tuple(_unique(entries)), tuple(_unique(unresolved)))

    # ── Modules and functions ────────────────────────────────────────────

    def _module_code(self, module: str) -> _Code | None:
        if module in self._code:
            return self._code[module]
        found: _Code | None = None
        parsed = self.modules.module(module)
        source = self.modules.source(module)
        if parsed is not None and source is not None:
            qualnames, functions = router_bases.module_defs(parsed.tree)
            found = _Code(module, source.rel, parsed.tree, functions, *_walk(parsed.tree, qualnames))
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
                found = next(
                    (
                        node
                        for node in ast.walk(code.tree)
                        if isinstance(node, ast.ClassDef) and node.lineno == rec.line and node.name == rec.name
                    ),
                    None,
                )
            self._class_nodes[rec.key] = found
        return self._class_nodes[rec.key]

    def _class_of(self, target: object) -> ClassRec | None:
        if isinstance(target, Def) and isinstance(target.node, ast.ClassDef):
            source = self.modules.source(target.module)
            if source is not None:
                return self._by_key.get((source.rel, target.node.lineno))
        return None

    # ── Names that reach a definition ────────────────────────────────────

    def _spelled(self, seeds: frozenset[str]) -> frozenset[str]:
        """``seeds`` and every name bound to one of them by an assignment of the bare name or attribute
        (``Spec = PluginSpec``, ``P = plugins.PluginSpec``) or by ``import ... as``, in any file, closed."""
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
                    if code is None:
                        continue
                    for node in ast.walk(code.tree):
                        if isinstance(node, ast.Assign) and len(node.targets) == 1:
                            target, value = node.targets[0], node.value
                        elif isinstance(node, ast.AnnAssign) and node.value is not None:
                            target, value = node.target, node.value
                        elif isinstance(node, ast.ImportFrom):
                            todo.update(a.asname for a in node.names if a.asname and a.name in words)
                            continue
                        else:
                            continue
                        if isinstance(target, ast.Name) and _last_name(value) in words:
                            todo.add(target.id)
            todo -= words
            words |= todo
        held = self._words[seeds] = frozenset(words)
        return held

    def _uses(self, seeds: frozenset[str], kind: Literal["calls", "loads"]) -> Iterator[_Hit]:
        """Each call (or load) whose callee (or name) spells one of ``seeds`` or a name bound to one, in the
        files that spell it, and each such file that is not read."""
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
                for use in code.calls if kind == "calls" else code.loads:
                    name = _last_name(use.node.func) if isinstance(use.node, ast.Call) else _last_name(use.node)
                    if name in words:
                        yield _Hit(speller.rel, code, use)

    def _targets(self, loc: Located, local: LocalLookup | None, depth: int = 0) -> list:
        """What a callee or a loaded name is, through the running function's local aliases."""
        found = self.ev.local_value(loc.node, local)
        if isinstance(found, Unknown):
            return [found]
        if found is not None:
            if depth >= _ALIAS_DEPTH:
                return [Unknown("depth", self._text(loc.module, loc.node))]
            return self._targets(found[0], found[1], depth + 1)
        return self.ev.resolve_expr(loc)

    # ── Constructor calls ────────────────────────────────────────────────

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
            out.extend(self._follow(registry, rec, param, site, (), None, provider_class))
        return out

    def _constructor(self, rec: ClassRec) -> _Params:
        """The parameters of ``rec``'s constructor: the nearest ``__init__`` of its lineage, or the fields of a
        dataclass, NamedTuple or ``dataclass_transform`` class."""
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
                return self._fields(rec, lineage, ordered=False)
            if shape.dataclass:
                if any("init=False" in d.text.replace(" ", "") for d in shape.decorators):
                    continue
                dataclasses = [
                    c for c in lineage if isinstance(c, ClassRec) and (s := self.matcher.shape(c)) and s.dataclass
                ]
                return self._fields(rec, dataclasses, ordered=not any("kw_only" in d.text for d in shape.decorators))
            if shape.namedtuple and any(_last_name(base) == "NamedTuple" for base in class_node.bases):
                return self._fields(node, (node,), ordered=True)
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
        return _Params(frozenset(keyword), tuple(positional), defaults, var_keyword=args.kwarg is not None)

    def _fields(self, rec: ClassRec, lineage: Iterable[ClassRec | Outside], *, ordered: bool) -> _Params:
        """The fields of a dataclass-like class: the annotated class attributes of its lineage, base first."""
        order: list[str] = []
        defaults: dict[str, tuple[str, ast.expr, ast.ClassDef | None, int | None]] = {}
        classes = [node for node in lineage if isinstance(node, ClassRec)]
        for owner in reversed(classes):
            class_node = self._class_node(owner)
            if class_node is None:
                return _note(f"{owner.name}'s file is not read")
            at = self.modules.scope(owner.module).index_of(class_node) if not owner.local else None
            for stmt in class_node.body:
                if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                    continue
                marks = _annotation_names(stmt.annotation)
                if "ClassVar" in marks:
                    continue
                if "KW_ONLY" in marks or "InitVar" in marks:
                    ordered = False
                    continue
                name = stmt.target.id
                value = stmt.value
                if isinstance(value, ast.Call) and _dotted(value.func) in _FIELD_CALLS:
                    keywords = {k.arg: k.value for k in value.keywords}
                    if "kw_only" in keywords or "init" in keywords or None in keywords or value.args:
                        ordered = False
                    value = keywords.get("default")
                if name not in order:
                    order.append(name)
                if value is not None:
                    defaults[name] = (owner.module, value, class_node, at)
                else:
                    defaults.pop(name, None)
        return _Params(frozenset(order), tuple(order) if ordered else None, defaults)

    def _argument(
        self, site: _Site, rec: ClassRec, param: str, local: LocalLookup | None
    ) -> tuple[Located, LocalLookup | None, str] | Unknown:
        """The expression ``site`` passes for ``param`` of ``rec``'s constructor, with the lookup to evaluate
        it in and its text; else its default."""
        call = site.node
        at = self._at(site.module, call, site.ctx)
        params = self._constructor(rec)
        for keyword in call.keywords:
            if keyword.arg == param:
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
        first); a key that is a parameter of the outermost helper is followed to each of its calls."""
        out = _Found()
        frame = self._frames(inner, chain)
        argument = self._argument(inner, rec, param, self._lookup(inner.module, inner.ctx, frame))
        outermost = chain[-1] if chain else inner
        if isinstance(argument, Unknown):
            out.unresolved.append(self._unresolved(registry, outermost, argument.reason))
            return out
        loc, local, text = argument
        found = self._value(loc, local)
        if isinstance(found, UnknownParameter) and (found.module, found.qualname) == (
            outermost.module,
            outermost.ctx.owner,
        ):
            return self._through_helper(registry, rec, param, inner, chain, found, provider_class)
        if isinstance(found, Unknown):
            out.unresolved.append(self._unresolved(registry, outermost, _reason(found)))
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
        that is no call (it is handed on, so its callers are not all known) or a call that does not resolve."""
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

    # ── Values ───────────────────────────────────────────────────────────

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
                    if isinstance(part, UnknownParameter):
                        return part
                    holes.append(self._text(loc.module, value.value))
                else:
                    inner = value.value if isinstance(value, ast.FormattedValue) else value
                    holes.append(self._text(loc.module, inner))
                parts.append(None)
            if not holes:
                return "".join(p for p in parts if p is not None)
            return Pattern(tuple(_merge(parts)), tuple(holes))
        found = self.ev.string(loc, local)
        if isinstance(found, Unknown) and found.reason == "ambiguous":
            values = self._reaching(loc, local)
            if len(values) > 1:
                listed = ", ".join(self._listed(v) for v in values)
                return Unknown(f"{found.text} has {len(values)} values: {listed}", found.text)
        return found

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
        if code is None:
            return None
        for node in ast.walk(code.tree):
            if isinstance(node, ast.Assign) and node.value is literal.node and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign) and node.value is literal.node:
                target = node.target
            else:
                continue
            return Constant(self._text(literal.module, target), code.rel, node.lineno)
        return None

    # ── Providers and wiring ─────────────────────────────────────────────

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
            and any(top is stmt for top in code.tree.body)
        ):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name):
                bound = targets[0].id
        callee = self._text(site.module, site.node.func, 60)
        return Provider("call", callee, place.file, place.line, bound)

    def _call_wiring(self, site: _Site, provider: Provider) -> tuple[Place, ...]:
        """Where the call's value is used: the loads of the module-level name it is bound to, else the
        call's own statement."""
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

    def _loads_of(self, seeds: frozenset[str], holds, *, calls: bool = False) -> tuple[Place, ...]:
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

    # ── Protocol registries ──────────────────────────────────────────────

    def _protocol(self, registry: RegistryConfig, protocol: ClassRec) -> _Found:
        out = _Found()
        found = self.matcher.implementers(protocol)
        for verdict in found.implementers:
            out.extend(self._provider_class(registry, verdict.cls, None))
        for verdict in found.undecided:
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
        value = self._value(loc, local)
        if isinstance(value, Unknown):
            reason = f"{undecided}; {_reason(value)}" if undecided else _reason(value)
            out.unresolved.append(_at_class(registry, class_place, reason))
            return out
        if undecided is not None:
            key = value if isinstance(value, str) else None
            out.unresolved.append(_at_class(registry, class_place, undecided, key))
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
            classes.append((node, class_node))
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


# ── Helpers ──────────────────────────────────────────────────────────────


def _note(reason: str) -> _Params:
    return _Params(frozenset(), None, {}, note=reason)


def _odd_decorator(decorators) -> str | None:
    for decorator in decorators:
        if decorator.resolved in _PLAIN_DECORATORS or decorator.resolved == _DATACLASS:
            continue
        if decorator.resolved in _TRANSFORMS:
            continue
        return decorator.text
    return None


def _is_alias(use: _Use) -> bool:
    """A use that only binds another name to the value (``make = plugin``), whose own uses ``_spelled``
    reaches."""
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


def _sets_attribute(fn: ast.FunctionDef | ast.AsyncFunctionDef, key: str) -> bool:
    """Whether ``fn`` assigns ``self.<key>``, or calls ``setattr`` (whose name may be ``key``)."""
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and _is_self_attribute(node, fn, key)
        ):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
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
    in the class scope but may not run."""
    todo: list[ast.stmt] = [
        s for s in class_node.body if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    while todo:
        current = todo.pop()
        children: list[ast.stmt] = []
        for name in ("body", "orelse", "finalbody"):
            children.extend(getattr(current, name, ()))
        for handler in (*getattr(current, "handlers", ()), *getattr(current, "cases", ())):
            children.extend(handler.body)
        for child in children:
            yield child
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                todo.append(child)
