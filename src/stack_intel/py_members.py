"""The shape of every class member of one Python module: binding, parameters, annotations, decorators.

``symbol_resolve`` keeps one ``FileShapes`` per file content in the fact store and builds it only for
the files a Protocol question reads. Annotations stay source text: resolving them needs other files.

A class's member names are exactly those ``ClassRec.members`` holds (``symbol_resolve``), because
both come from ``py_index``'s walk of a class body and its ``_instance_attributes``.

Names are resolved through the module's own imports only, so a shape depends on the file's bytes
alone: an absolute import gives the dotted name it binds (``import functools as ft`` makes
``ft.cache`` ``functools.cache``), a relative one keeps its leading dots (``.deco.cached``), and a
name the module neither imports nor binds that ``builtins`` has is ``builtins.<name>``.
"""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from stack_intel.py_index import (
    CONTROL_FLOW,
    Import,
    _instance_attributes,
    control_flow_bodies,
    loop_receivers,
    module_imports,
    target_names,
)

Binding = Literal["instance", "classmethod", "staticmethod"]
ParamKind = Literal["positional_only", "positional_or_keyword", "var_positional", "keyword_only", "var_keyword"]
MemberKind = Literal["method", "property", "attribute", "class"]
# Where an attribute's value came from: a ``literal`` (``text`` is its class: ``int``, ``None``),
# a ``parameter`` of the assigning method (``text`` is its annotation, None when it has none), a
# ``call`` or a ``name`` (``text`` is the callee or the name, as written), or anything ``other``.
InferredSource = Literal["literal", "parameter", "call", "name", "other"]

_PROTOCOL = frozenset({"typing.Protocol", "typing_extensions.Protocol"})
_GENERIC = frozenset({"typing.Generic", "typing_extensions.Generic"})
_TYPED_DICT = frozenset({"typing.TypedDict", "typing_extensions.TypedDict"})
_ENUM = frozenset(f"enum.{name}" for name in ("Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "ReprEnum")) | frozenset(
    {"typing_extensions.IntEnum"}
)
_NAMED_TUPLE_FACTORIES = frozenset({"collections.namedtuple", "typing.NamedTuple", "typing_extensions.NamedTuple"})
_DATACLASS = frozenset({"dataclasses.dataclass"})
_CLASSVAR = frozenset({"typing.ClassVar", "typing_extensions.ClassVar"})
_FINAL = frozenset({"typing.Final", "typing_extensions.Final"})
_OVERLOAD = frozenset({"typing.overload", "typing_extensions.overload"})
_STATICMETHOD = frozenset({"builtins.staticmethod", "abc.abstractstaticmethod"})
_CLASSMETHOD = frozenset({"builtins.classmethod", "abc.abstractclassmethod"})
_PROPERTY = frozenset({"builtins.property", "abc.abstractproperty", "types.DynamicClassAttribute", "enum.property"})
_CACHED_PROPERTY = frozenset({"functools.cached_property"})
_TYPE_VAR_FACTORIES = frozenset(
    {
        f"{module}.{name}"
        for module in ("typing", "typing_extensions")
        for name in ("TypeVar", "ParamSpec", "TypeVarTuple")
    }
)
_PLAIN_TYPE_VAR = frozenset({"typing.TypeVar", "typing_extensions.TypeVar"})
_VARIANCE_KEYWORDS = frozenset({"covariant", "contravariant", "infer_variance"})
# The library names this module reads, for a name bound only by a star import.
_KNOWN = (
    _PROTOCOL
    | _GENERIC
    | _NAMED_TUPLE_FACTORIES
    | _TYPED_DICT
    | _ENUM
    | _DATACLASS
    | _CLASSVAR
    | _FINAL
    | _OVERLOAD
    | _STATICMETHOD
    | _CLASSMETHOD
    | _PROPERTY
    | _CACHED_PROPERTY
    | _TYPE_VAR_FACTORIES
)
# Methods Python binds to the class without a decorator.
_IMPLICIT_CLASSMETHODS = frozenset({"__init_subclass__", "__class_getitem__"})
_IMPLICIT_STATICMETHODS = frozenset({"__new__"})
_LITERAL_CLASSES: tuple[tuple[type, str], ...] = (
    (bool, "bool"),
    (int, "int"),
    (float, "float"),
    (complex, "complex"),
    (str, "str"),
    (bytes, "bytes"),
)


@dataclass(frozen=True)
class Decorator:
    """``text`` as written; ``resolved`` is the dotted name of what it calls, None when the module binds it itself."""

    text: str
    resolved: str | None


@dataclass(frozen=True)
class Param:
    """A ``def`` parameter. A ``__x`` name before any other (after ``self`` or ``cls``) is positional-only,
    as PEP 484 spells it without ``/``.
    """

    name: str
    kind: ParamKind
    has_default: bool
    annotation: str | None


@dataclass(frozen=True)
class Function:
    """A method. ``has_yield`` is a ``yield`` in its own body, so ``is_async`` with it is an async generator.

    With ``@overload``s, the rest describes the implementation (the last overload when there is none) and
    ``overloads`` counts them. ``params`` include ``self`` or ``cls``.
    """

    binding: Binding
    is_async: bool
    has_yield: bool
    params: tuple[Param, ...]
    returns: str | None
    decorators: tuple[Decorator, ...]
    overloads: int

    @property
    def generator(self) -> bool:
        return self.has_yield and not self.is_async

    @property
    def async_generator(self) -> bool:
        return self.has_yield and self.is_async


@dataclass(frozen=True)
class Property:
    """``returns`` is the getter's annotation; ``settable`` means a ``.setter`` (or ``property(fget, fset)``).
    ``decorators`` are the getter's, ``@property`` included, so one stacked on another (``@classmethod``) shows.
    """

    returns: str | None
    settable: bool
    cached: bool
    decorators: tuple[Decorator, ...]


@dataclass(frozen=True)
class Inferred:
    source: InferredSource
    text: str | None


@dataclass(frozen=True)
class Attribute:
    """An annotated or assigned attribute. ``annotation`` is the declared type without its ``ClassVar`` or
    ``Final`` wrapper (None when there is none or it is bare); ``inferred`` holds one entry per assignment.
    ``instance`` marks a name only methods assign (``self.x = …``), never the class body.
    """

    annotation: str | None
    classvar: bool
    final: bool
    inferred: tuple[Inferred, ...]
    instance: bool


@dataclass(frozen=True)
class Member:
    """One member: ``kind`` says which of ``function``, ``property`` and ``attribute`` is set (none for a nested
    class).
    """

    kind: MemberKind
    line: int
    function: Function | None = None
    property: Property | None = None
    attribute: Attribute | None = None


@dataclass(frozen=True)
class ClassShape:
    """``type_params`` are the names of PEP 695 ``class C[T]``, ``Generic[T]`` or ``Protocol[T]``, else the
    type variables its bases are subscripted with, in order. ``keywords`` are the names of the class
    statement's keywords (``metaclass``, or one ``__init_subclass__`` takes), as written. ``plain_params``
    are the type parameters that are plain type variables of this module: no bound, constraints or default
    (``TypeVar("T")``, ``class C[T]``); only those read as ``Any`` when the class is taken as ``C[Any, ...]``.

    The flags come from this file alone: a base or decorator its imports resolve to the library's
    (``enum.Enum`` and its kin, ``typing.TypedDict``, ``typing.NamedTuple``, ``dataclasses.dataclass``),
    or a base that is such a class of the same file. Whether a class is a Protocol is not here: a
    re-export in another file can make it one, so ``ClassTable`` decides it.
    """

    qualname: str
    line: int
    end_line: int
    decorators: tuple[Decorator, ...]
    bases: tuple[str, ...]
    dataclass: bool
    frozen: bool
    namedtuple: bool
    typeddict: bool
    enum: bool
    type_params: tuple[str, ...]
    members: dict[str, Member]
    keywords: tuple[str, ...] = ()
    plain_params: tuple[str, ...] = ()


@dataclass(frozen=True)
class FileShapes:
    """``functions`` are the module-level ``def``s by name, each as a method would bind it (a class body's
    ``name = function`` makes one), the last ``def`` of a name deciding.
    """

    classes: tuple[ClassShape, ...]
    functions: dict[str, Function]


def file_shapes(tree: ast.Module, text: str) -> FileShapes:
    """Every class of the module ``tree`` (parsed from ``text``), function-local ones included, in source order."""
    module = _Module(tree, text)
    return FileShapes(
        tuple(module.shape(node, qualname) for node, qualname in _classes(tree.body, None)),
        module.functions(tree.body),
    )


def _classes(body: list[ast.stmt], container: str | None) -> Iterator[tuple[ast.ClassDef, str]]:
    """Each class with its qualname: a class in a class body is ``Outer.Inner``, any other has its bare name."""
    for node in body:
        if isinstance(node, ast.ClassDef):
            qualname = f"{container}.{node.name}" if container else node.name
            yield node, qualname
            yield from _classes(node.body, qualname)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _classes(node.body, None)
        elif isinstance(node, CONTROL_FLOW):
            for inner in control_flow_bodies(node):
                yield from _classes(inner, container)


def _scope_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements that run in a class or module body, through its control flow, in source order."""
    for node in body:
        yield node
        if isinstance(node, CONTROL_FLOW):
            for inner in control_flow_bodies(node):
                yield from _scope_statements(inner)


def _dotted(node: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


def _callee(node: ast.expr) -> ast.expr:
    """``f(...)`` and ``f[...]`` -> ``f``."""
    while isinstance(node, (ast.Call, ast.Subscript)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node


def _text(node: ast.expr | None) -> str | None:
    return None if node is None else ast.unparse(node)


def _import_target(imported: Import) -> str:
    """The dotted name an import binds: ``from .deco import traced`` -> ``.deco.traced``."""
    prefix = "." * imported.level + (imported.module or "")
    if imported.attr is None:
        return prefix
    return f"{prefix}{'' if not prefix or prefix.endswith('.') else '.'}{imported.attr}"


def _bound_names(body: list[ast.stmt]) -> set[str]:
    """What a module body binds other than by import."""
    out: set[str] = set()
    for node in _scope_statements(body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, ast.Assign):
            out.update(name.id for target in node.targets for name in target_names(target))
        elif isinstance(node, (ast.AnnAssign, ast.For, ast.AsyncFor)):
            out.update(name.id for name in target_names(node.target))
        elif isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
            out.add(node.name.id)
    return out


class _Module:
    def __init__(self, tree: ast.Module, text: str) -> None:
        imports = module_imports(tree)
        self.imports = {name: _import_target(found) for name, found in imports.items() if found.attr != "*"}
        self.stars = [
            "." * found.level + (found.module or "") for found in reversed(imports.values()) if found.attr == "*"
        ]
        self.bound = _bound_names(tree.body)
        self.enums: set[str] = set()
        self.typeddicts: set[str] = set()
        self.namedtuples: set[str] = set()
        self.loops = loop_receivers(text)
        self.plain_type_vars = {
            name.id
            for node in _scope_statements(tree.body)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            if self.resolve(node.value.func) in _PLAIN_TYPE_VAR
            and len(node.value.args) == 1
            and all(kw.arg in _VARIANCE_KEYWORDS for kw in node.value.keywords)
            for target in node.targets
            for name in target_names(target)
        }
        self.type_vars = {
            name.id
            for node in _scope_statements(tree.body)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            if self.resolve(node.value.func) in _TYPE_VAR_FACTORIES
            for target in node.targets
            for name in target_names(target)
        }

    def resolve(self, node: ast.expr) -> str | None:
        dotted = _dotted(_callee(node))
        if dotted is None:
            return None
        head, _, rest = dotted.partition(".")
        target = self.imports.get(head)
        if target is not None:
            return f"{target}.{rest}" if rest else target
        if head in self.bound:
            return None
        # A star import is only read for the names this module knows, the last one first.
        starred = next((f"{star}.{dotted}" for star in self.stars if f"{star}.{dotted}" in _KNOWN), None)
        if starred is not None:
            return starred
        if hasattr(builtins, head):
            return f"builtins.{dotted}"
        return None

    def inherits(
        self, node: ast.ClassDef, resolved_bases: list[str | None], library: frozenset[str], same_file: set[str]
    ) -> bool:
        """A base resolving to one of ``library``, or naming a class of this file in ``same_file``; then the class
        joins it.
        """
        found = any(base in library for base in resolved_bases) or any(
            _dotted(_callee(base)) in same_file for base in node.bases
        )
        if found:
            same_file.add(node.name)
        return found

    def decorators(self, nodes: list[ast.expr]) -> tuple[Decorator, ...]:
        return tuple(Decorator(ast.unparse(node), self.resolve(node)) for node in nodes)

    def functions(self, body: list[ast.stmt]) -> dict[str, Function]:
        defs: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        for node in _scope_statements(body):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.setdefault(node.name, []).append(node)
        out: dict[str, Function] = {}
        for name, found in defs.items():
            overloads = [d for d in found if any(self.resolve(raw) in _OVERLOAD for raw in d.decorator_list)]
            implementation = next((d for d in reversed(found) if d not in overloads), found[-1])
            out[name] = _function(self, implementation, "instance", len(overloads))
        return out

    def shape(self, node: ast.ClassDef, qualname: str) -> ClassShape:
        decorators = self.decorators(node.decorator_list)
        dataclass_decorators = [
            raw for raw, d in zip(node.decorator_list, decorators, strict=True) if d.resolved in _DATACLASS
        ]
        frozen = any(
            isinstance(raw, ast.Call)
            and any(
                kw.arg == "frozen" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in raw.keywords
            )
            for raw in dataclass_decorators
        )
        resolved_bases = [self.resolve(base) for base in node.bases]
        type_params = self.type_params(node, resolved_bases)
        return ClassShape(
            qualname=qualname,
            line=node.lineno,
            end_line=node.end_lineno or node.lineno,
            decorators=decorators,
            bases=tuple(ast.unparse(base) for base in node.bases),
            dataclass=bool(dataclass_decorators),
            frozen=frozen,
            namedtuple=self.inherits(node, resolved_bases, _NAMED_TUPLE_FACTORIES, self.namedtuples),
            typeddict=self.inherits(node, resolved_bases, _TYPED_DICT, self.typeddicts),
            enum=self.inherits(node, resolved_bases, _ENUM, self.enums),
            type_params=type_params,
            members=_ClassMembers(self, node).members(),
            keywords=tuple(keyword.arg or "**" for keyword in node.keywords),
            plain_params=self.plain_params(node, type_params),
        )

    def plain_params(self, node: ast.ClassDef, type_params: tuple[str, ...]) -> tuple[str, ...]:
        if node.type_params:
            return tuple(
                param.name
                for param in node.type_params
                if isinstance(param, ast.TypeVar) and param.bound is None and param.default_value is None
            )
        return tuple(name for name in type_params if name in self.plain_type_vars)

    def type_params(self, node: ast.ClassDef, resolved_bases: list[str | None]) -> tuple[str, ...]:
        if node.type_params:
            return tuple(
                param.name
                for param in node.type_params
                if isinstance(param, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple))
            )
        for base, resolved in zip(node.bases, resolved_bases, strict=True):
            if isinstance(base, ast.Subscript) and resolved in _PROTOCOL | _GENERIC:
                return tuple(_subscript_names(base.slice))
        found: dict[str, None] = {}
        for base in node.bases:
            for sub in ast.walk(base):
                if isinstance(sub, ast.Name) and sub.id in self.type_vars:
                    found[sub.id] = None
        return tuple(found)


def _subscript_names(node: ast.expr) -> Iterator[str]:
    """``T``, ``(T, *Ts)``, ``Unpack[Ts]`` -> the names."""
    for written in node.elts if isinstance(node, ast.Tuple) else [node]:
        element = written
        if isinstance(written, ast.Starred):
            element = written.value
        elif isinstance(written, ast.Subscript):
            element = written.slice
        if isinstance(element, ast.Name):
            yield element.id


def _has_yield(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    stack: list[ast.AST] = list(node.body)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return False


def _params(args: ast.arguments, binding: Binding) -> tuple[Param, ...]:
    positional = [*args.posonlyargs, *args.args]
    defaults = len(positional) - len(args.defaults)
    out: list[Param] = []
    # PEP 484's `__x` positional-only convention, which a receiver does not interrupt.
    legacy = not args.posonlyargs
    for index, arg in enumerate(positional):
        if index < len(args.posonlyargs):
            kind: ParamKind = "positional_only"
        elif legacy and index == 0 and binding != "staticmethod":
            kind = "positional_or_keyword"
        elif legacy and arg.arg.startswith("__") and not arg.arg.endswith("__"):
            kind = "positional_only"
        else:
            legacy = False
            kind = "positional_or_keyword"
        out.append(Param(arg.arg, kind, index >= defaults, _text(arg.annotation)))
    if args.vararg is not None:
        out.append(
            Param(args.vararg.arg, "var_positional", has_default=False, annotation=_text(args.vararg.annotation))
        )
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        out.append(Param(arg.arg, "keyword_only", default is not None, _text(arg.annotation)))
    if args.kwarg is not None:
        out.append(Param(args.kwarg.arg, "var_keyword", has_default=False, annotation=_text(args.kwarg.annotation)))
    return tuple(out)


def _function(
    module: _Module, node: ast.FunctionDef | ast.AsyncFunctionDef, binding: Binding, overloads: int
) -> Function:
    return Function(
        binding=binding,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        has_yield=_has_yield(node),
        params=_params(node.args, binding),
        returns=_text(node.returns),
        decorators=module.decorators(node.decorator_list),
        overloads=overloads,
    )


def _literal(value: ast.expr) -> str | None:
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.USub, ast.UAdd)):
        value = value.operand
    if isinstance(value, ast.JoinedStr):
        return "str"
    if not isinstance(value, ast.Constant):
        return None
    if value.value is None:
        return "None"
    return next((name for kind, name in _LITERAL_CLASSES if isinstance(value.value, kind)), None)


def _infer(value: ast.expr | None, params: dict[str, ast.arg]) -> Inferred | None:
    if value is None:
        return None
    if (literal := _literal(value)) is not None:
        return Inferred("literal", literal)
    if isinstance(value, ast.Name) and value.id in params:
        return Inferred("parameter", _text(params[value.id].annotation))
    if isinstance(value, ast.Call) and (callee := _dotted(value.func)) is not None:
        return Inferred("call", callee)
    if (name := _dotted(value)) is not None:
        return Inferred("name", name)
    return Inferred("other", None)


class _ClassMembers:
    """The members of one class, from the same walk as ``py_index`` (class-scope statements through their
    control flow, then what methods assign on their first parameter).
    """

    def __init__(self, module: _Module, node: ast.ClassDef) -> None:
        self.module = module
        self.node = node
        self.bindings: dict[str, list[ast.stmt]] = {}
        self.inferred: dict[str, list[Inferred]] = {}
        self.instance_annotations: dict[str, ast.expr] = {}
        self.instance_lines: dict[str, int] = {}

    def members(self) -> dict[str, Member]:
        for statement in _scope_statements(self.node.body):
            for name in self.bound_by(statement):
                self.bindings.setdefault(name, []).append(statement)
        instance = _instance_attributes(self.node, self.module.loops)
        self.read_instance_stores(set(instance))
        out: dict[str, Member] = {}
        for name, statements in self.bindings.items():
            out[name] = self.member(name, statements)
        for name in sorted(instance, key=lambda name: self.instance_lines.get(name, self.node.lineno)):
            if name not in out:
                out[name] = Member(
                    "attribute",
                    self.instance_lines.get(name, self.node.lineno),
                    attribute=self.attribute(name, [], instance=True),
                )
        return out

    @staticmethod
    def bound_by(statement: ast.stmt) -> Iterator[str]:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield statement.name
        elif isinstance(statement, ast.Assign):
            for target in statement.targets:
                yield from (name.id for name in target_names(target))
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            yield statement.target.id
        elif isinstance(statement, ast.TypeAlias) and isinstance(statement.name, ast.Name):
            yield statement.name.id
        elif isinstance(statement, (ast.For, ast.AsyncFor)):
            yield from (name.id for name in target_names(statement.target))

    def member(self, name: str, statements: list[ast.stmt]) -> Member:
        last = statements[-1]
        if isinstance(last, ast.ClassDef):
            return Member("class", last.lineno)
        if isinstance(last, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs = [s for s in statements if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
            return self.function_member(name, defs)
        if (
            isinstance(last, ast.Assign)
            and isinstance(last.value, ast.Call)
            and self.module.resolve(last.value.func) in _PROPERTY
        ):
            call = last.value
            settable = len(call.args) >= 2 or any(kw.arg == "fset" for kw in call.keywords)
            return Member("property", last.lineno, property=Property(None, settable, cached=False, decorators=()))
        return Member("attribute", last.lineno, attribute=self.attribute(name, statements, instance=False))

    def function_member(self, name: str, defs: list[ast.FunctionDef | ast.AsyncFunctionDef]) -> Member:
        """The last ``def`` decides: a property getter or accessor (with the run of them it ends) is a property,
        anything else a method, with the ``@overload``s since the last property ``def``.
        """
        resolved = {id(d): [self.module.resolve(raw) for raw in d.decorator_list] for d in defs}

        def getter(d: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
            return bool(set(resolved[id(d)]) & (_PROPERTY | _CACHED_PROPERTY))

        def accessor(d: ast.FunctionDef | ast.AsyncFunctionDef, kind: str | None = None) -> bool:
            return any(
                (found := _accessor_of(raw, name)) is not None and kind in (None, found) for raw in d.decorator_list
            )

        start = len(defs)
        while start > 0 and (getter(defs[start - 1]) or accessor(defs[start - 1])):
            start -= 1
        chain = defs[start:]
        if chain:
            get = next((d for d in reversed(chain) if getter(d)), None)
            first = get or chain[0]
            return Member(
                "property",
                first.lineno,
                property=Property(
                    returns=_text(get.returns) if get is not None else None,
                    settable=any(accessor(d, "setter") for d in chain),
                    cached=get is not None and bool(set(resolved[id(get)]) & _CACHED_PROPERTY),
                    decorators=self.module.decorators(first.decorator_list),
                ),
            )
        last_property = max((i for i, d in enumerate(defs) if getter(d) or accessor(d)), default=-1)
        defs = defs[last_property + 1 :]
        overloads = [d for d in defs if set(resolved[id(d)]) & _OVERLOAD]
        implementation = next((d for d in reversed(defs) if d not in overloads), defs[-1])
        decorators = set(resolved[id(implementation)])
        if decorators & _STATICMETHOD or name in _IMPLICIT_STATICMETHODS:
            binding: Binding = "staticmethod"
        elif decorators & _CLASSMETHOD or name in _IMPLICIT_CLASSMETHODS:
            binding = "classmethod"
        else:
            binding = "instance"
        return Member(
            "method", implementation.lineno, function=_function(self.module, implementation, binding, len(overloads))
        )

    def attribute(self, name: str, statements: list[ast.stmt], *, instance: bool) -> Attribute:
        annotation: ast.expr | None = None
        inferred: list[Inferred] = []
        for statement in statements:
            if isinstance(statement, ast.AnnAssign):
                annotation = statement.annotation
                if (found := _infer(statement.value, {})) is not None:
                    inferred.append(found)
            elif isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in statement.targets
            ):
                inferred.append(_infer(statement.value, {}) or Inferred("other", None))
            else:
                inferred.append(Inferred("other", None))
        if annotation is None:
            annotation = self.instance_annotations.get(name)
        inferred.extend(self.inferred.get(name, ()))
        classvar = final = False
        inner: ast.expr | None = annotation
        if annotation is not None:
            parsed = _unquoted(annotation)
            qualifier = self.module.resolve(parsed)
            classvar, final = qualifier in _CLASSVAR, qualifier in _FINAL
            if classvar or final:
                inner = parsed.slice if isinstance(parsed, ast.Subscript) else None
        return Attribute(_text(inner), classvar, final, tuple(inferred), instance)

    def read_instance_stores(self, names: set[str]) -> None:
        """What each method assigns on its first parameter, for the names ``py_index`` found there.
        A store other than ``receiver.x = v`` or ``receiver.x: T = v`` infers nothing (``other``).
        """
        for method in self.node.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            positional = [*method.args.posonlyargs, *method.args.args]
            if not positional:
                continue
            receiver = positional[0].arg
            params = {
                arg.arg: arg
                for arg in [*positional[1:], *method.args.kwonlyargs, method.args.vararg, method.args.kwarg]
                if arg is not None
            }
            plain: set[int] = set()
            for node in ast.walk(method):
                targets: list[ast.expr] = []
                value: ast.expr | None = None
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, ast.AnnAssign):
                    targets.append(node.target)
                    value = node.value
                for target in targets:
                    name = _receiver_attribute(target, receiver)
                    if name is None or name not in names:
                        continue
                    plain.add(id(target))
                    self.instance_lines.setdefault(name, target.lineno)
                    if isinstance(node, ast.AnnAssign):
                        self.instance_annotations.setdefault(name, node.annotation)
                    found = _infer(value, params)
                    if found is not None:
                        self.inferred.setdefault(name, []).append(found)
            for node in ast.walk(method):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, ast.Store)
                    and id(node) not in plain
                    and (name := _receiver_attribute(node, receiver)) in names
                    and name is not None
                ):
                    self.instance_lines.setdefault(name, node.lineno)
                    self.inferred.setdefault(name, []).append(Inferred("other", None))


def _unquoted(annotation: ast.expr) -> ast.expr:
    """A string annotation (``"ClassVar[int]"``) as the expression it holds; any other as it is."""
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            return ast.parse(annotation.value.strip(), mode="eval").body
        except SyntaxError:
            return annotation
    return annotation


def _receiver_attribute(node: ast.expr, receiver: str) -> str | None:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == receiver:
        return node.attr
    return None


def _accessor_of(decorator: ast.expr, name: str) -> str | None:
    """``@name.setter`` or ``@Base.name.setter`` -> ``setter`` (also ``getter``, ``deleter``)."""
    if not isinstance(decorator, ast.Attribute) or decorator.attr not in ("setter", "getter", "deleter"):
        return None
    owner = _dotted(decorator.value)
    if owner is not None and (owner == name or owner.endswith(f".{name}")):
        return decorator.attr
    return None
