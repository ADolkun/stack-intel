"""Python annotations as type terms, and whether one is assignable to another, as ty decides it.

Every comparison answers yes, no or undecided. Undecided is the answer whenever the
rules cannot prove either: a name that does not resolve, a generic this module does
not model, a class whose bases leave the repository. A yes that rests on a missing
annotation, ``Any`` or a Protocol's type parameter is marked ``gradual``.

Pure: names resolve through a ``Resolver`` the caller writes from a file's imports, and
what a comparison needs to know about in-repo classes comes from a ``World``.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Protocol


@dataclass(frozen=True)
class Unknown:
    """No annotation."""


@dataclass(frozen=True)
class AnyTerm:
    pass


@dataclass(frozen=True)
class NoneTerm:
    pass


@dataclass(frozen=True)
class SelfTerm:
    pass


@dataclass(frozen=True)
class Nominal:
    """A class. ``name`` is a ``BUILTINS`` key (``origin="builtin"``), an in-repo
    ``module:qualname`` (``"repo"``) or a dotted name from outside the repository
    (``"external"``). ``args`` is None when the class is not subscripted.
    """

    name: str
    origin: Literal["builtin", "repo", "external"]
    args: tuple[Term, ...] | None = None


@dataclass(frozen=True)
class FixedTuple:
    items: tuple[Term, ...]


@dataclass(frozen=True)
class LiteralValue:
    """One value of a ``Literal``; ``Literal[a, b]`` is the union of two of these."""

    base: Literal["str", "bytes", "int", "bool"]
    value: str | bytes | int | bool


@dataclass(frozen=True)
class Union:
    members: frozenset[Term]


@dataclass(frozen=True)
class TypeParam:
    """A type variable. One of the Protocol's own type parameters (``scope="protocol"``)
    compares as ``Any``, since an implementer is one assignable to ``P[Any, ...]``.
    """

    name: str
    scope: Literal["protocol", "method"]


@dataclass(frozen=True)
class Opaque:
    """A type compared only for identity: ``Callable[...]``, an in-repo alias, ``TypedDict``
    or ``NewType``, and the special forms this module does not model.
    """

    kind: Literal["callable", "alias", "typeddict", "newtype", "special", "literal"]
    name: str
    args: tuple[Term, ...] | None = None


@dataclass(frozen=True)
class Unresolved:
    """A name or expression the resolver could not place, with why. Two of them are never
    the same type, even when spelled alike: the same name can mean two things in two files.
    """

    text: str
    reason: str = field(compare=False)


Term = (
    Unknown
    | AnyTerm
    | NoneTerm
    | SelfTerm
    | Nominal
    | FixedTuple
    | LiteralValue
    | Union
    | TypeParam
    | Opaque
    | Unresolved
)

UNKNOWN = Unknown()
ANY = AnyTerm()
NONE = NoneTerm()
SELF = SelfTerm()


@dataclass(frozen=True)
class InRepo:
    id: str
    kind: Literal["class", "alias", "typeddict", "newtype", "typevar", "other"]


@dataclass(frozen=True)
class External:
    """A fully qualified name outside the repository; a name the file neither binds nor
    imports is ``builtins.<name>``.
    """

    name: str


@dataclass(frozen=True)
class NotFound:
    reason: str


Resolution = InRepo | External | NotFound
# Takes a name as the annotation spells it (``Req``, ``t.Optional``) and resolves it in the
# module's scope: its definitions and imports, with ``NotFound`` for a name bound only through
# ``import *``. Names of the enclosing class's body never reach it: ``parse`` takes them as
# ``class_members``, since a method's annotations look in the class body first.
Resolver = Callable[[str], Resolution]


@dataclass(frozen=True)
class Builtin:
    """A row of the builtin table. ``variance`` has one letter per type argument: ``c``
    covariant, ``-`` contravariant, ``i`` invariant, ``u`` compared only for identity.
    ``supers`` are the direct supertypes, each argument an index into this class's own
    arguments or a fixed term. ``needs`` is None for a nominal class; for a typeshed
    Protocol, the members a class needs to satisfy it.
    """

    variance: str = ""
    supers: tuple[tuple[str, tuple[int | Term, ...]], ...] = ()
    needs: frozenset[str] | None = None
    defaults: tuple[Term, ...] = ()


def _needs(*names: str) -> frozenset[str]:
    return frozenset(names)


_STR = Nominal("str", "builtin")
_INT = Nominal("int", "builtin")

BUILTINS: Mapping[str, Builtin] = {
    "object": Builtin(),
    "bool": Builtin(supers=(("int", ()),)),
    # The numeric promotions: an annotation ``float`` accepts an ``int``.
    "int": Builtin(supers=(("float", ()),)),
    "float": Builtin(supers=(("complex", ()),)),
    "complex": Builtin(),
    "str": Builtin(supers=(("Sequence", (_STR,)),)),
    "bytes": Builtin(supers=(("Sequence", (_INT,)),)),
    "list": Builtin("i", (("MutableSequence", (0,)),)),
    "tuple": Builtin("c", (("Sequence", (0,)),)),
    "dict": Builtin("ii", (("MutableMapping", (0, 1)), ("Reversible", (0,)))),
    "set": Builtin("i", (("MutableSet", (0,)),)),
    "frozenset": Builtin("c", (("AbstractSet", (0,)),)),
    "type": Builtin("c"),
    "MutableSequence": Builtin("i", (("Sequence", (0,)),)),
    "Sequence": Builtin("c", (("Reversible", (0,)), ("Collection", (0,)))),
    "MutableMapping": Builtin("ii", (("Mapping", (0, 1)),)),
    "Mapping": Builtin("ic", (("Collection", (0,)),)),
    "MutableSet": Builtin("i", (("AbstractSet", (0,)),)),
    "AbstractSet": Builtin("c", (("Collection", (0,)),)),
    "Collection": Builtin(
        "c", (("Iterable", (0,)), ("Container", (0,)), ("Sized", ())), _needs("__len__", "__iter__", "__contains__")
    ),
    "Reversible": Builtin("c", (("Iterable", (0,)),), _needs("__iter__", "__reversed__")),
    "Iterable": Builtin("c", needs=_needs("__iter__")),
    # ty takes Container as contravariant against itself, and any class with
    # ``__contains__(self, x: object)`` as every Container[X]: only identity is safe.
    "Container": Builtin("u", needs=_needs("__contains__")),
    "Sized": Builtin(needs=_needs("__len__")),
    # Every class gets ``__hash__`` from object, and typeshed sets it to None on some.
    "Hashable": Builtin(needs=frozenset()),
    "Iterator": Builtin("c", (("Iterable", (0,)),), _needs("__iter__", "__next__")),
    "Generator": Builtin(
        "c-c", (("Iterator", (0,)),), _needs("__iter__", "__next__", "send", "throw", "close"), (NONE, NONE)
    ),
    "AsyncIterable": Builtin("c", needs=_needs("__aiter__")),
    "AsyncIterator": Builtin("c", (("AsyncIterable", (0,)),), _needs("__aiter__", "__anext__")),
    "AsyncGenerator": Builtin(
        "c-", (("AsyncIterator", (0,)),), _needs("__aiter__", "__anext__", "asend", "athrow", "aclose"), (NONE,)
    ),
    "Awaitable": Builtin("c", needs=_needs("__await__")),
    "Coroutine": Builtin("c-c", (("Awaitable", (2,)),)),
    "CoroutineType": Builtin("c-c", (("Coroutine", (0, 1, 2)),)),
}

_ABC_NAMES = (
    "Sequence",
    "MutableSequence",
    "Mapping",
    "MutableMapping",
    "MutableSet",
    "Collection",
    "Container",
    "Sized",
    "Hashable",
    "Iterable",
    "Iterator",
    "Reversible",
    "Generator",
    "AsyncIterable",
    "AsyncIterator",
    "AsyncGenerator",
    "Awaitable",
    "Coroutine",
)
_TYPING_ALIASES = {
    "List": "list",
    "Dict": "dict",
    "Set": "set",
    "FrozenSet": "frozenset",
    "Tuple": "tuple",
    "Type": "type",
    "Text": "str",
    "AbstractSet": "AbstractSet",
    **{name: name for name in _ABC_NAMES},
}
_CANONICAL: dict[str, str] = {
    **{f"builtins.{name}": name for name in ("object", "bool", "int", "float", "complex", "str", "bytes")},
    **{f"builtins.{name}": name for name in ("list", "tuple", "dict", "set", "frozenset", "type")},
    **{
        f"{module}.{alias}": name
        for module in ("typing", "typing_extensions")
        for alias, name in _TYPING_ALIASES.items()
    },
    **{f"collections.abc.{name}": name for name in _ABC_NAMES},
    "collections.abc.Set": "AbstractSet",
    "types.CoroutineType": "CoroutineType",
}
_SPECIAL_FORMS = (
    "Any",
    "Optional",
    "Union",
    "Annotated",
    "Literal",
    "Self",
    "ClassVar",
    "Final",
    "Required",
    "NotRequired",
    "ReadOnly",
    "Callable",
    "Never",
    "NoReturn",
    "LiteralString",
    "TypeGuard",
    "TypeIs",
    "Concatenate",
    "Unpack",
    "TypeAlias",
    "AnyStr",
)
_SPECIAL: dict[str, str] = {
    **{f"{module}.{name}": name for module in ("typing", "typing_extensions") for name in _SPECIAL_FORMS},
    "collections.abc.Callable": "Callable",
}
_QUALIFIERS = frozenset({"ClassVar", "Final", "Required", "NotRequired", "ReadOnly"})


def union(*terms: Term) -> Term:
    members: set[Term] = set()
    for term in terms:
        members |= term.members if isinstance(term, Union) else {term}
    if len(members) == 1:
        return next(iter(members))
    return Union(frozenset(members))


def parse(
    annotation: str | None,
    resolve: Resolver,
    *,
    protocol_params: Iterable[str] = (),
    class_params: Mapping[str, str | None] | None = None,
    method_params: Iterable[str] = (),
    class_members: Iterable[str] = (),
) -> Term:
    """The term an annotation's source text denotes; ``Unknown`` for no annotation.

    Names as the file spells them: ``protocol_params`` are the type parameters of the
    Protocol the annotation belongs to, each compared as ``Any``. ``class_params`` are those
    of a class checked against a Protocol, each with the source text of its default or None:
    the class is checked as written bare, so a parameter takes its default, and one without
    a default is unresolved. ``method_params`` are the PEP 695 parameters of the function
    itself. ``class_members`` are the names the enclosing class's own body binds; an
    annotation naming one is unresolved, since this module does not read class bodies.
    """
    if annotation is None:
        return UNKNOWN
    return _Parser(
        resolve,
        frozenset(protocol_params),
        dict(class_params or {}),
        frozenset(method_params),
        frozenset(class_members),
    ).text(annotation)


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (head := _dotted(node.value)) is not None:
        return f"{head}.{node.attr}"
    return None


class _Parser:
    def __init__(
        self,
        resolve: Resolver,
        protocol_params: frozenset[str],
        class_params: dict[str, str | None],
        method_params: frozenset[str],
        class_members: frozenset[str],
    ) -> None:
        self.resolve = resolve
        self.protocol_params = protocol_params
        self.class_params = class_params
        self.method_params = method_params
        self.class_members = class_members

    def text(self, source: str) -> Term:
        try:
            node = ast.parse(source.strip(), mode="eval").body
        except SyntaxError:
            return Unresolved(source, "the annotation does not parse")
        return self.term(node)

    def term(self, node: ast.expr) -> Term:
        if isinstance(node, ast.Constant):
            if node.value is None:
                return NONE
            if isinstance(node.value, str):
                return self.text(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return union(self.term(node.left), self.term(node.right))
        elif isinstance(node, ast.Subscript):
            if (name := _dotted(node.value)) is not None:
                elements = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
                return self.named(name, elements, node)
        elif (name := _dotted(node)) is not None:
            return self.named(name, None, node)
        return Unresolved(ast.unparse(node), "not a type the matcher reads")

    def named(self, name: str, elements: list[ast.expr] | None, node: ast.expr) -> Term:
        if name in self.method_params:
            return TypeParam(name, "method")
        if (head := name.split(".", 1)[0]) in self.class_members:
            return Unresolved(name, f"the class body defines {head}")
        if name in self.class_params:
            default = self.class_params[name]
            if default is None:
                return Unresolved(name, f"type parameter {name} has no default, so a bare class leaves it open")
            return _Parser(self.resolve, frozenset(), {}, frozenset(), frozenset()).text(default)
        if name in self.protocol_params:
            return TypeParam(name, "protocol")
        match self.resolve(name):
            case NotFound(reason):
                return Unresolved(name, reason)
            case InRepo(class_id, "class"):
                return Nominal(class_id, "repo", self.args(elements))
            case InRepo(var_id, "typevar"):
                return TypeParam(var_id, "method")
            case InRepo(alias_id, "alias" | "typeddict" | "newtype" as kind):
                return Opaque(kind, alias_id, self.args(elements))
            case InRepo():
                return Unresolved(name, f"{name} is not a class")
            case External(full) if (form := _SPECIAL.get(full)) is not None:
                return self.special(form, elements, node)
            case External(full) if (canonical := _CANONICAL.get(full)) is not None:
                if canonical == "tuple" and elements is not None:
                    return self.fixed_or_homogeneous(elements)
                return Nominal(canonical, "builtin", self.args(elements))
            case External(full):
                return Nominal(full, "external", self.args(elements))

    def args(self, elements: list[ast.expr] | None) -> tuple[Term, ...] | None:
        return None if elements is None else tuple(self.term(e) for e in elements)

    def fixed_or_homogeneous(self, elements: list[ast.expr]) -> Term:
        if len(elements) == 2 and isinstance(elements[1], ast.Constant) and elements[1].value is Ellipsis:
            return Nominal("tuple", "builtin", (self.term(elements[0]),))
        return FixedTuple(tuple(self.term(e) for e in elements))

    def special(self, form: str, elements: list[ast.expr] | None, node: ast.expr) -> Term:
        text = ast.unparse(node)
        if form == "Any":
            return ANY
        if form == "Self":
            return SELF
        if form in ("Never", "NoReturn"):
            return Opaque("special", "Never")
        if form == "Callable":
            return self.callable(elements)
        if elements is None:
            if form in _QUALIFIERS:
                return Unresolved(text, f"bare {form}: the type comes from the assigned value")
            if form in ("Optional", "Union", "Annotated", "Literal"):
                return Unresolved(text, f"bare {form} is not a type")
            return Opaque("special", form)
        if form in _QUALIFIERS or form == "Annotated":
            return self.term(elements[0])
        if form == "Optional":
            return union(self.term(elements[0]), NONE)
        if form == "Union":
            return union(*(self.term(e) for e in elements))
        if form == "Literal":
            return union(*(self.literal(e) for e in elements))
        return Opaque("special", form, self.args(elements))

    def callable(self, elements: list[ast.expr] | None) -> Term:
        if elements is None:
            return Opaque("callable", "Callable")
        if len(elements) == 2 and isinstance(elements[0], ast.List):
            params: Term = FixedTuple(tuple(self.term(e) for e in elements[0].elts))
            return Opaque("callable", "Callable", (params, self.term(elements[1])))
        if len(elements) == 2 and isinstance(elements[0], ast.Constant) and elements[0].value is Ellipsis:
            return Opaque("callable", "Callable", (Opaque("special", "..."), self.term(elements[1])))
        return Opaque("callable", "Callable", self.args(elements))

    def literal(self, node: ast.expr) -> Term:
        value: object = None
        if isinstance(node, ast.Constant):
            value = node.value
        elif (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, ast.USub)
            and isinstance(node.operand, ast.Constant)
            and type(node.operand.value) is int
        ):
            value = -node.operand.value
        elif isinstance(node, ast.Subscript) and isinstance(term := self.term(node), (LiteralValue, Union)):
            return term
        elif isinstance(node, ast.Attribute) and (owner := _dotted(node.value)) is not None:
            return self.enum_member(owner, node.attr, node.value)
        else:
            return Opaque("literal", ast.unparse(node))
        match value:
            case None:
                return NONE
            case bool():
                return LiteralValue("bool", value)
            case int():
                return LiteralValue("int", value)
            case str():
                return LiteralValue("str", value)
            case bytes():
                return LiteralValue("bytes", value)
        return Opaque("literal", ast.unparse(node))

    def enum_member(self, owner: str, member: str, node: ast.expr) -> Term:
        match self.named(owner, None, node):
            case Nominal(name, "repo" | "external"):
                return Opaque("literal", f"{name}.{member}")
            case Unresolved(_, reason):
                return Unresolved(f"{owner}.{member}", reason)
        return Unresolved(f"{owner}.{member}", f"{owner} is not an enum class")


def render(term: Term) -> str:
    match term:
        case Unknown():
            return "Unknown"
        case AnyTerm():
            return "Any"
        case NoneTerm():
            return "None"
        case SelfTerm():
            return "Self"
        case Nominal(name, origin, args):
            short = name.rsplit(":", 1)[-1] if origin == "repo" else name.removeprefix("builtins.")
            if args is None:
                return short
            if name == "tuple" and origin == "builtin":
                return f"tuple[{render(args[0])}, ...]"
            return f"{short}[{', '.join(render(a) for a in args)}]"
        case FixedTuple(items):
            return f"tuple[{', '.join(render(i) for i in items) or '()'}]"
        case LiteralValue(_, value):
            return f"Literal[{value!r}]"
        case Union(members):
            literals = sorted((m for m in members if isinstance(m, LiteralValue)), key=lambda m: repr(m.value))
            others = sorted(render(m) for m in members if not isinstance(m, (LiteralValue, NoneTerm)))
            parts = [f"Literal[{', '.join(repr(m.value) for m in literals)}]"] if literals else []
            return " | ".join([*parts, *others, *(["None"] if NONE in members else [])])
        case TypeParam(name, _):
            return name.rsplit(":", 1)[-1]
        case Opaque("callable", name, (FixedTuple(params), result)):
            return f"{name}[[{', '.join(render(p) for p in params)}], {render(result)}]"
        case Opaque(_, name, args):
            short = name.rsplit(":", 1)[-1]
            return short if args is None else f"{short}[{', '.join(render(a) for a in args)}]"
        case Unresolved(text, _):
            return text


class Answer(Enum):
    YES = "yes"
    NO = "no"
    UNDECIDED = "undecided"


@dataclass(frozen=True)
class Verdict:
    """``gradual`` marks a yes that rests on a missing annotation, ``Any`` or a Protocol's type
    parameter. ``sub`` and ``sup`` are the innermost pair of terms that decided a no or
    left the answer undecided, and ``reason`` says why it is undecided.
    """

    answer: Answer
    gradual: bool = False
    sub: Term | None = None
    sup: Term | None = None
    reason: str = ""


YES = Verdict(Answer.YES)
GRADUAL = Verdict(Answer.YES, gradual=True)


def _no(sub: Term, sup: Term) -> Verdict:
    return Verdict(Answer.NO, sub=sub, sup=sup)


def _undecided(sub: Term, sup: Term, reason: str) -> Verdict:
    return Verdict(Answer.UNDECIDED, sub=sub, sup=sup, reason=reason)


def _all(verdicts: Iterable[Verdict]) -> Verdict:
    """Yes when every verdict is; no as soon as one is."""
    undecided: Verdict | None = None
    gradual = False
    for verdict in verdicts:
        if verdict.answer is Answer.NO:
            return verdict
        if verdict.answer is Answer.UNDECIDED:
            undecided = undecided or verdict
        gradual = gradual or verdict.gradual
    if undecided is not None:
        return undecided
    return GRADUAL if gradual else YES


@dataclass(frozen=True)
class Lineage:
    """``ids``: the class and its in-repo ancestors, nearest first. ``complete``: every
    base resolved to an in-repo class or to ``object``, ``Generic``, ``Protocol`` or ``ABC``.
    """

    ids: tuple[str, ...]
    complete: bool


class World(Protocol):
    """What a comparison needs to know about the repository's classes."""

    def lineage(self, class_id: str) -> Lineage | None:
        """None when ``class_id`` is not an in-repo class."""
        ...

    def is_protocol(self, class_id: str) -> bool: ...

    def implements(self, class_id: str, protocol_id: str) -> Verdict:
        """Whether the class is assignable to ``Protocol[Any, ...]``; a cycle is undecided."""
        ...

    def member_names(self, class_id: str) -> frozenset[str]:
        """Every name the class's in-repo lineage defines."""
        ...


def assignable(sub: Term, sup: Term, world: World, self_id: str | None = None) -> Verdict:
    """Whether a value of ``sub`` is assignable to ``sup``. ``self_id`` is the class that
    ``Self`` stands for on either side: the class checked against a Protocol.
    """
    return _Rules(world).assignable(_bind_self(sub, self_id), _bind_self(sup, self_id))


def equivalent(a: Term, b: Term, world: World, self_id: str | None = None) -> Verdict:
    """Whether ``a`` and ``b`` are one type, as a settable attribute or an invariant
    type argument needs: each assignable to the other.
    """
    return _Rules(world).equivalent(_bind_self(a, self_id), _bind_self(b, self_id))


def _bind_self(term: Term, self_id: str | None) -> Term:
    if self_id is None:
        return term
    match term:
        case SelfTerm():
            return Nominal(self_id, "repo")
        case Nominal(name, origin, args) if args is not None:
            return Nominal(name, origin, tuple(_bind_self(a, self_id) for a in args))
        case FixedTuple(items):
            return FixedTuple(tuple(_bind_self(i, self_id) for i in items))
        case Union(members):
            return union(*(_bind_self(m, self_id) for m in members))
        case Opaque(kind, name, args) if args is not None:
            return Opaque(kind, name, tuple(_bind_self(a, self_id) for a in args))
    return term


def _identical(a: Term, b: Term) -> bool:
    return a == b and not _unresolved_in(a)


def _unresolved_in(term: Term) -> bool:
    match term:
        case Unresolved():
            return True
        case Nominal(_, _, args) | Opaque(_, _, args) if args is not None:
            return any(_unresolved_in(a) for a in args)
        case FixedTuple(items):
            return any(_unresolved_in(i) for i in items)
        case Union(members):
            return any(_unresolved_in(m) for m in members)
    return False


def _ordered(members: frozenset[Term]) -> list[Term]:
    return sorted(members, key=render)


def _identity_only(term: Term) -> bool:
    return isinstance(term, (Opaque, Unresolved, SelfTerm)) or (isinstance(term, TypeParam) and term.scope == "method")


def _builtin(term: Term) -> Builtin | None:
    if isinstance(term, Nominal) and term.origin == "builtin":
        return BUILTINS[term.name]
    return None


def _filled(name: str, args: tuple[Term, ...] | None) -> tuple[Term, ...] | None:
    """A builtin's type arguments with defaults filled in; None when their count is wrong."""
    row = BUILTINS[name]
    arity = len(row.variance)
    if args is None:
        # A bare ``type`` is ``type[object]``; every other bare generic takes Unknown arguments.
        return (Nominal("object", "builtin"),) if name == "type" else (UNKNOWN,) * arity
    missing = arity - len(args)
    if missing == 0:
        return args
    if 0 < missing <= len(row.defaults) and args:
        return args + row.defaults[len(row.defaults) - missing :]
    return None


def _supertypes(name: str, args: tuple[Term, ...]) -> Iterator[tuple[str, tuple[Term, ...]]]:
    """The builtin and its table supertypes, each with its type arguments."""
    pending = [(name, args)]
    seen: set[str] = set()
    while pending:
        current, current_args = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        yield current, current_args
        for parent, sources in BUILTINS[current].supers:
            pending.append((parent, tuple(current_args[s] if isinstance(s, int) else s for s in sources)))


class _Rules:
    def __init__(self, world: World) -> None:
        self.world = world

    def equivalent(self, a: Term, b: Term) -> Verdict:
        if _identical(a, b):
            return YES
        forward = self.assignable(a, b)
        if forward.answer is Answer.NO:
            return forward
        backward = self.assignable(b, a)
        if backward.answer is Answer.NO:
            return backward
        return _all((forward, backward))

    def assignable(self, sub: Term, sup: Term) -> Verdict:
        if isinstance(sub, (Unknown, AnyTerm)) or isinstance(sup, (Unknown, AnyTerm)):
            return GRADUAL
        if any(isinstance(t, TypeParam) and t.scope == "protocol" for t in (sub, sup)):
            return GRADUAL
        if _identical(sub, sup):
            return YES
        if isinstance(sup, Nominal) and sup.name == "object" and sup.origin == "builtin":
            return YES
        if isinstance(sub, Union):
            return _all(self.assignable(member, sup) for member in _ordered(sub.members))
        if isinstance(sup, Union):
            return self.into_union(sub, sup)
        for term in (sub, sup):
            if isinstance(term, Unresolved):
                return _undecided(sub, sup, f"{term.text}: {term.reason}")
            if _identity_only(term):
                return _undecided(sub, sup, f"{render(term)} is compared only when identical")
        if isinstance(sub, LiteralValue):
            if isinstance(sup, LiteralValue):
                return _no(sub, sup)
            return self.assignable(Nominal(sub.base, "builtin"), sup)
        if isinstance(sup, LiteralValue):
            if isinstance(sub, Nominal) and sub.origin == "external":
                return _undecided(sub, sup, f"{render(sub)} is outside the repository")
            return _no(sub, sup)
        if isinstance(sub, FixedTuple) or isinstance(sup, FixedTuple):
            if isinstance(sub, NoneTerm) or isinstance(sup, NoneTerm):
                return _no(sub, sup)
            return _undecided(sub, sup, "a fixed-length tuple is compared only when identical")
        assert isinstance(sub, (Nominal, NoneTerm))
        assert isinstance(sup, (Nominal, NoneTerm))
        if isinstance(sub, NoneTerm) or isinstance(sup, NoneTerm):
            return self.none(sub, sup)
        if sub.origin == "external" or sup.origin == "external":
            outside = sub if sub.origin == "external" else sup
            return _undecided(sub, sup, f"{render(outside)} is outside the repository")
        if sub.origin == "repo":
            return self.from_repo(sub, sup)
        return self.from_builtin(sub, sup)

    def into_union(self, sub: Term, sup: Union) -> Verdict:
        if (
            sub == Nominal("bool", "builtin")
            and {LiteralValue("bool", value=True), LiteralValue("bool", value=False)} <= sup.members
        ):
            return YES
        found: Verdict | None = None
        undecided: Verdict | None = None
        for member in _ordered(sup.members):
            verdict = self.assignable(sub, member)
            if verdict.answer is Answer.YES:
                if not verdict.gradual:
                    return verdict
                found = found or verdict
            elif verdict.answer is Answer.UNDECIDED:
                undecided = undecided or verdict
        return found or undecided or _no(sub, sup)

    def none(self, sub: Nominal | NoneTerm, sup: Nominal | NoneTerm) -> Verdict:
        other = sup if isinstance(sub, NoneTerm) else sub
        assert isinstance(other, Nominal)
        if other.origin == "external":
            return _undecided(sub, sup, f"{render(other)} is outside the repository")
        if isinstance(sub, NoneTerm):
            row = _builtin(sup)
            if (row is not None and row.needs is not None) or (
                other.origin == "repo" and self.world.is_protocol(other.name)
            ):
                return _undecided(sub, sup, f"None is not checked against the protocol {render(sup)}")
        return _no(sub, sup)

    def from_repo(self, sub: Nominal, sup: Nominal) -> Verdict:
        lineage = self.world.lineage(sub.name)
        if lineage is None:
            return _undecided(sub, sup, f"{render(sub)} is not a class of the repository")
        if sup.origin == "repo":
            if sup.name in lineage.ids:
                if sup.args is None:
                    return YES
                return _undecided(sub, sup, f"{render(sub)} inherits a generic base; its arguments are not compared")
            if self.world.is_protocol(sup.name):
                verdict = self.world.implements(sub.name, sup.name)
                if verdict.answer is Answer.NO:
                    return _no(sub, sup)
                if verdict.answer is Answer.YES and sup.args is not None:
                    return _undecided(sub, sup, f"the arguments of {render(sup)} are not compared")
                return verdict
        else:
            needs = BUILTINS[sup.name].needs
            if needs is not None:
                lacking = sorted(needs - self.world.member_names(sub.name))
                if lineage.complete and lacking:
                    return _no(sub, sup)
                return _undecided(sub, sup, f"{render(sub)} is not checked against the protocol {render(sup)}")
        if lineage.complete:
            return _no(sub, sup)
        return _undecided(sub, sup, f"{render(sub)} has a base outside the repository")

    def from_builtin(self, sub: Nominal, sup: Nominal) -> Verdict:
        if sup.origin == "repo":
            if self.world.is_protocol(sup.name):
                return _undecided(sub, sup, f"{render(sub)} is not checked against the protocol {render(sup)}")
            if sub.name == "type":
                return _undecided(sub, sup, f"a class may be an instance of {render(sup)} as its metaclass")
            return _no(sub, sup)
        sub_args = _filled(sub.name, sub.args)
        sup_args = _filled(sup.name, sup.args)
        if sub_args is None or sup_args is None:
            wrong = sub if sub_args is None else sup
            return _undecided(sub, sup, f"{render(wrong)} has a number of type arguments the table does not know")
        for name, args in _supertypes(sub.name, sub_args):
            if name == sup.name:
                return self.arguments(sup.name, args, sup_args, sub, sup)
        sup_row = BUILTINS[sup.name]
        if sup_row.needs is not None and (sub.name == "type" or not sup_row.needs):
            return _undecided(sub, sup, f"{render(sub)} is not checked against the protocol {render(sup)}")
        return _no(sub, sup)

    def arguments(
        self, name: str, sub_args: tuple[Term, ...], sup_args: tuple[Term, ...], sub: Term, sup: Term
    ) -> Verdict:
        def each() -> Iterator[Verdict]:
            for variance, a, b in zip(BUILTINS[name].variance, sub_args, sup_args, strict=True):
                if variance == "c":
                    yield self.assignable(a, b)
                elif variance == "-":
                    yield self.assignable(b, a)
                elif variance == "i":
                    yield self.equivalent(a, b)
                elif _identical(a, b) or isinstance(a, (Unknown, AnyTerm)) or isinstance(b, (Unknown, AnyTerm)):
                    yield YES if _identical(a, b) else GRADUAL
                else:
                    yield _undecided(sub, sup, f"the arguments of {name} are compared only when identical")

        return _all(each())
