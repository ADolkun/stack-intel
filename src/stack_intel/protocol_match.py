#!/usr/bin/env python3
"""Which classes implement a Protocol, as ty decides it, and which Protocols a class implements.

Python language servers resolve a call on a variable typed as a ``typing.Protocol`` to the
Protocol's method, not to the implementing class's method, so a references or callers query on
the concrete method misses the production calls. ``symbol_resolve`` uses this module to name the
Protocol methods to query instead, and the Protocol answers list a Protocol's implementers.

An implementer is a class the pinned ty accepts for ``p: P[Any, ...] = c``. A class is
``explicit`` when its lineage names the Protocol, ``structural`` when every member of the
Protocol is compatible (kind, call shape and types, ``py_types``), a near miss (``mismatch`` or
``partial``) when ty rejects it, and ``undecided``, with a reason for each member that could not
be decided, whenever neither can be proven. A class sharing too few of the Protocol's member
names is ``unlisted``. No answer here claims what ty would not decide.

Class rows (``ClassRec``) come from the symbol index; member shapes (``py_members``) are read
through a ``Shapes`` source, only for the classes a question touches.
"""

from __future__ import annotations

import ast
import builtins
import math
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from stack_intel import py_types
from stack_intel.code_paths import is_test_path
from stack_intel.problems import Problem
from stack_intel.py_members import Attribute, ClassShape, Decorator, Function, Member, Param, Property
from stack_intel.py_types import (
    ANY,
    NONE,
    UNKNOWN,
    Answer,
    External,
    InRepo,
    Nominal,
    NotFound,
    Opaque,
    Resolution,
    Term,
    render,
)

TYPING_MODULES = frozenset({"typing", "typing_extensions"})
# How many re-exports a name is followed through to where it is defined.
_REEXPORT_HOPS = 4


@dataclass(frozen=True)
class MemberRec:
    """``instance`` marks an attribute only methods assign on ``self``, which the class body never binds."""

    line: int
    kind: str
    instance: bool = False


@dataclass(frozen=True)
class BaseRef:
    """A base class as written, with what the file's own names and imports say it is.

    ``id`` is the ``module:qualname`` it names (None when the file's names do not
    say). ``module`` is the module it was imported from, ``external`` marks a name no
    import or definition in the file explains (a builtin such as ``Exception``).
    """

    name: str
    id: str | None = None
    module: str | None = None
    external: bool = False


@dataclass(frozen=True)
class ClassRec:
    """One class as the symbol index sees it.

    ``members`` are the names its body defines (methods, annotated or assigned
    class attributes, nested classes) plus attributes its methods assign on ``self``.
    ``local`` marks a class defined inside a function: its name cannot be reached from
    other code, so it is never found as a base. ``protocol`` is set by ``ClassTable``, the
    one place that decides it: a base that leads to ``typing.Protocol`` or
    ``typing_extensions.Protocol``, also through in-repo re-exports.
    """

    name: str
    qualname: str
    file: str
    module: str
    line: int
    end_line: int
    bases: tuple[BaseRef, ...]
    local: bool = False
    protocol: bool = False
    members: dict[str, MemberRec] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"{self.module}:{self.qualname}"

    @property
    def key(self) -> tuple[str, int]:
        """Tells two classes apart where ``id`` cannot: a function-local class and a module-level one share it."""
        return (self.file, self.line)


@dataclass(frozen=True)
class ProtocolMatch:
    """A Protocol a class matches; ``line`` is the Protocol's same-name method."""

    name: str
    id: str
    file: str
    line: int


# What every class gets from ``object``: a Protocol declaring one of these (``__init__``,
# ``__eq__``) asks nothing of the class. Any other dunder (``__enter__``, ``__iter__``) is
# required, as ``runtime_checkable`` requires it. The rest are not members to ty either.
_NOT_MEMBERS = frozenset(dir(object)) | {"__slots__", "__match_args__", "__class_getitem__", "__annotations__"}
# Bases every class may have without leaving the repository: they define no member a Protocol asks for.
_ROOTS = frozenset(
    {
        "builtins.object",
        "typing.Protocol",
        "typing_extensions.Protocol",
        "typing.Generic",
        "typing_extensions.Generic",
        "abc.ABC",
    }
)


@dataclass(frozen=True)
class ModuleNames:
    """What one module binds, to follow a name to where it is defined: ``from m import a as b``
    is ``imported`` ``b -> "m:a"`` (``m`` absolute), ``import a.b as m`` is ``modules`` ``m -> "a.b"``,
    ``stars`` are the modules it star-imports, the last first, and ``defined`` holds the kind of each
    name its own module-level statements bind (``ambiguous`` for a class or function bound twice,
    ``import`` for an import that names no module). ``file`` is the module's path."""

    imported: dict[str, str]
    stars: tuple[str, ...]
    modules: dict[str, str] = field(default_factory=dict)
    defined: dict[str, str] = field(default_factory=dict)
    file: str = ""


@dataclass(frozen=True)
class Outside:
    """A base the repository does not define, as its import names it. ``stdlib`` is one of the standard
    library or a builtin, which ty always resolves; a ``library`` one ty resolves only where the library
    is installed; an ``unresolved`` one it does not resolve (an in-repo module without that name, a name
    no import binds). ty accepts a class with a base it cannot resolve whatever its members."""

    name: str
    kind: Literal["stdlib", "library", "unresolved"]


@dataclass(frozen=True)
class Ancestry:
    """A class and its bases in method resolution order (C3), with each base outside the repository
    in its place. ``consistent`` is False when the bases have no such order or inherit from each other.
    ``guessed`` names a base of the lineage found only by its unique short name (``ClassTable.bases``)."""

    order: tuple[ClassRec | Outside, ...]
    consistent: bool
    guessed: str | None = None

    @property
    def classes(self) -> list[ClassRec]:
        return [node for node in self.order if isinstance(node, ClassRec)]

    @property
    def outside(self) -> list[Outside]:
        return [node for node in self.order if isinstance(node, Outside)]

    @property
    def unresolved(self) -> str | None:
        """A base of the lineage ty does not resolve, if any."""
        if self.guessed is not None:
            return self.guessed
        return next((node.name for node in self.outside if node.kind == "unresolved"), None)

    @property
    def doubt(self) -> str | None:
        """Why ty may accept the class whatever its members say, if it may."""
        if not self.consistent:
            return "its bases have no consistent order"
        if (unresolved := self.unresolved) is not None:
            return f"base {unresolved} did not resolve, and ty accepts a class with an unknown base"
        library = next((node.name for node in self.outside if node.kind == "library"), None)
        if library is not None:
            return f"base {library} is outside the repository, and where ty cannot resolve it, it accepts the class"
        return None

    @property
    def external(self) -> Outside | None:
        """The first base ty may resolve outside the repository, which may define any member."""
        return next((node for node in self.outside if node.kind != "unresolved"), None)


@dataclass(frozen=True)
class _Repo:
    module: str
    name: str


@dataclass(frozen=True)
class _Away:
    dotted: str


@dataclass(frozen=True)
class _Unbound:
    pass


@dataclass(frozen=True)
class _Unknown:
    reason: str


_Found = _Repo | _Away | _Unbound | _Unknown


class ClassTable:
    """Every class of the index, with the lookups the Protocol questions need: by id, by member name,
    by base (the classes that inherit from one), and each class's method resolution order.

    ``modules`` holds each in-repo module's names, by module name, so a base or an annotation is
    followed through re-exports (``from .compat import Protocol``) to what it names.
    """

    def __init__(self, records: Iterable[ClassRec], modules: Mapping[str, ModuleNames] | None = None) -> None:
        self._modules = modules or {}
        found = list(records)
        self._class_ids = {rec.id for rec in found if not rec.local}
        self.records = [replace(rec, protocol=self._names_protocol(rec)) for rec in found]
        self._by_name: dict[str, list[ClassRec]] = {}
        self._by_id: dict[str, ClassRec] = {}
        self._by_file: dict[str, list[ClassRec]] = {}
        self._roots = {rec.module.split(".")[0] for rec in self.records} | {m.split(".")[0] for m in self._modules}
        self.protocols_by_method: dict[str, list[ClassRec]] = {}
        self.by_member: dict[str, list[ClassRec]] = {}
        for rec in self.records:
            if not rec.local:
                self._by_name.setdefault(rec.name, []).append(rec)
                self._by_id.setdefault(rec.id, rec)
            self._by_file.setdefault(rec.file, []).append(rec)
            for name, member in rec.members.items():
                self.by_member.setdefault(name, []).append(rec)
                if rec.protocol and member.kind == "method":
                    self.protocols_by_method.setdefault(name, []).append(rec)
        self._bases: dict[tuple[str, int], list[ClassRec | Outside]] = {}
        self._guesses: dict[tuple[str, int], str] = {}
        self._ancestry: dict[tuple[str, int], Ancestry] = {}
        self._building: set[tuple[str, int]] = set()
        self._subclasses: dict[tuple[str, int], list[ClassRec]] = {}
        for rec in self.records:
            for base in self.bases(rec):
                if isinstance(base, ClassRec):
                    self._subclasses.setdefault(base.key, []).append(rec)

    def _names_protocol(self, rec: ClassRec) -> bool:
        for ref in rec.bases:
            if ref.id is not None:
                module, _, name = ref.id.partition(":")
                if self._leads_to_protocol(module, name, _REEXPORT_HOPS):
                    return True
            elif "." not in ref.name and (names := self._modules.get(rec.module)) is not None:
                if any(self._leads_to_protocol(star, ref.name, _REEXPORT_HOPS) for star in names.stars):
                    return True
        return False

    def _leads_to_protocol(self, module: str, name: str, hops: int) -> bool:
        if module in TYPING_MODULES:
            return name == "Protocol"
        names = self._modules.get(module)
        if hops == 0 or names is None or f"{module}:{name}" in self._class_ids:
            return False
        target = names.imported.get(name)
        if target is not None:
            source, _, attr = target.partition(":")
            return self._leads_to_protocol(source, attr, hops - 1)
        return any(self._leads_to_protocol(star, name, hops - 1) for star in names.stars)

    def _follow(self, module: str, dotted: str, hops: int = _REEXPORT_HOPS) -> _Found:
        """Where the name ``dotted``, as ``module`` spells it, is defined."""
        names = self._modules.get(module)
        if names is None:
            if module.split(".")[0] in self._roots:
                return _Unknown(f"{module} is not a module of the repository")
            return _Away(f"{module}.{dotted}")
        if f"{module}:{dotted}" in self._class_ids:
            return _Repo(module, dotted)
        if hops == 0:
            return _Unknown(f"{dotted} is re-exported more than {_REEXPORT_HOPS} times")
        head, _, rest = dotted.partition(".")
        bindings = (head in names.defined) + (head in names.imported) + (head in names.modules)
        if bindings > 1:
            return _Unknown(f"{module} binds {head} more than once")
        if head in names.defined:
            kind = names.defined[head]
            if kind in ("ambiguous", "import"):
                return _Unknown(
                    f"{module} binds {head} more than once"
                    if kind == "ambiguous"
                    else f"{head}: its import is not followed"
                )
            return _Repo(module, dotted) if not rest else _Unknown(f"{dotted} is not a class of the repository")
        target = names.imported.get(head)
        if target is not None:
            source, _, attr = target.partition(":")
            submodule = f"{source}.{attr}"
            if submodule in self._modules:
                return self._follow(submodule, rest, hops - 1) if rest else _Unknown(f"{head} is a module")
            return self._follow(source, f"{attr}.{rest}" if rest else attr, hops - 1)
        imported_module = names.modules.get(head)
        if imported_module is not None:
            if not rest:
                return _Unknown(f"{head} is a module")
            parts = rest.split(".")
            while len(parts) > 1 and f"{imported_module}.{parts[0]}" in self._modules:
                imported_module = f"{imported_module}.{parts.pop(0)}"
            return self._follow(imported_module, ".".join(parts), hops - 1)
        for star in names.stars:
            if star not in self._modules:
                return _Unknown(f"{head} may come from `from {star} import *`")
            found = self._follow(star, dotted, hops - 1)
            if not isinstance(found, _Unbound):
                return found
        return _Unbound()

    def resolve_name(self, module: str, dotted: str) -> Resolution:
        """``dotted`` as module-level code of ``module`` spells it, for ``py_types.parse``."""
        match self._follow(module, dotted):
            case _Repo(source, name):
                class_id = f"{source}:{name}"
                if class_id in self._by_id:
                    return InRepo(class_id, "class")
                kind = self._modules[source].defined.get(name.split(".")[0])
                return InRepo(class_id, "alias" if kind == "type_alias" else "other")
            case _Away(full):
                return External(full)
            case _Unknown(reason):
                return NotFound(reason)
        head = dotted.split(".")[0]
        if hasattr(builtins, head):
            return External(f"builtins.{dotted}")
        return NotFound(f"{module} does not bind {head}")

    def definition_kind(self, module: str, name: str) -> str | None:
        """The kind of the module-level binding ``name`` of an in-repo ``module`` (a ``PySymbol`` kind)."""
        names = self._modules.get(module)
        return None if names is None else names.defined.get(name)

    def module_file(self, module: str) -> str | None:
        names = self._modules.get(module)
        return names.file if names is not None and names.file else None

    def by_id(self, class_id: str) -> ClassRec | None:
        return self._by_id.get(class_id)

    def owner_of(self, file: str, line: int) -> ClassRec | None:
        """The innermost class whose body holds ``line``. A container name cannot tell
        two classes of one name apart (a function-local class, or the two arms of an
        ``if TYPE_CHECKING``), their line ranges can."""
        inside = [rec for rec in self._by_file.get(file, ()) if rec.line < line <= rec.end_line]
        return max(inside, key=lambda rec: rec.line, default=None)

    def _unique(self, name: str) -> ClassRec | None:
        candidates = self._by_name.get(name.rsplit(".", 1)[-1], ())
        return candidates[0] if len(candidates) == 1 else None

    def _base(self, rec: ClassRec, ref: BaseRef) -> ClassRec | Outside | None:
        """What a base of ``rec`` is: an in-repo class, a class outside the repository, or None for a root
        (``object``, ``Protocol``, ``Generic``, ``ABC``). A base the file's names cannot place (a
        package's re-export the package does not make) is the one class of that name, when there is
        exactly one; ty does not resolve it, which ``bases`` records."""
        found: _Found
        if ref.id is not None:
            module, _, name = ref.id.partition(":")
            found = self._follow(module, name)
        elif ref.external:
            if ref.name == "object":
                return None
            found = self._follow(rec.module, ref.name) if rec.module in self._modules else _Unbound()
            if isinstance(found, _Unbound) and hasattr(builtins, ref.name.split(".")[0]):
                found = _Away(f"builtins.{ref.name}")
        else:
            found = _Unknown(f"{ref.name} is not imported")
        match found:
            case _Repo(module, name) if (cls := self._by_id.get(f"{module}:{name}")) is not None:
                return cls
            case _Away(full):
                if full in _ROOTS:
                    return None
                stdlib = full.startswith("builtins.") or full.split(".")[0] in sys.stdlib_module_names
                return Outside(full, "stdlib" if stdlib else "library")
        return Outside(ref.name, "unresolved")

    def bases(self, rec: ClassRec) -> list[ClassRec | Outside]:
        """``rec``'s bases in order, roots left out. A base found only by its unique short name is that
        class, and ``_guesses`` records it: its members count, and so does ty's doubt."""
        held = self._bases.get(rec.key)
        if held is None:
            found: list[ClassRec | Outside] = []
            for ref in rec.bases:
                base = self._base(rec, ref)
                if (
                    isinstance(base, Outside)
                    and base.kind == "unresolved"
                    and (guess := self._unique(ref.name)) is not None
                ):
                    self._guesses.setdefault(rec.key, ref.name)
                    base = guess
                if base is not None:
                    found.append(base)
            held = self._bases[rec.key] = found
        return held

    def ancestry(self, rec: ClassRec) -> Ancestry:
        held = self._ancestry.get(rec.key)
        if held is not None:
            return held
        if rec.key in self._building:
            return Ancestry((rec,), False)
        self._building.add(rec.key)
        try:
            bases = self.bases(rec)
            sequences: list[list[ClassRec | Outside]] = []
            consistent = True
            guessed = self._guesses.get(rec.key)
            for base in bases:
                if isinstance(base, ClassRec):
                    inherited = self.ancestry(base)
                    consistent = consistent and inherited.consistent
                    guessed = guessed or inherited.guessed
                    sequences.append(list(inherited.order))
                else:
                    sequences.append([base])
            sequences.append(list(bases))
            merged = _c3(sequences)
            if merged is None:
                consistent = False
                merged = _first_seen(node for sequence in sequences for node in sequence)
            if any(isinstance(node, ClassRec) and node.key == rec.key for node in merged):
                consistent = False
                merged = [node for node in merged if not (isinstance(node, ClassRec) and node.key == rec.key)]
            held = Ancestry((rec, *merged), consistent, guessed)
        finally:
            self._building.discard(rec.key)
        self._ancestry[rec.key] = held
        return held

    def lineage(self, rec: ClassRec) -> list[ClassRec]:
        """``rec`` and the in-repo classes it inherits from, in method resolution order."""
        return self.ancestry(rec).classes

    def subclasses(self, rec: ClassRec) -> list[ClassRec]:
        """Every class that inherits from ``rec``, directly or not."""
        out: list[ClassRec] = []
        seen = {rec.key}
        pending = [rec]
        while pending:
            for sub in self._subclasses.get(pending.pop().key, ()):
                if sub.key not in seen:
                    seen.add(sub.key)
                    out.append(sub)
                    pending.append(sub)
        return out

    def member_names(self, rec: ClassRec) -> set[str]:
        """What ``rec``'s lineage defines; a Protocol's attributes assigned on ``self`` are no members of it."""
        return {
            name
            for cls in self.lineage(rec)
            for name, member in cls.members.items()
            if not (cls.protocol and member.instance)
        }


def _node_key(node: ClassRec | Outside) -> tuple[str, str | int]:
    return node.key if isinstance(node, ClassRec) else ("", node.name)


def _first_seen(nodes: Iterable[ClassRec | Outside]) -> list[ClassRec | Outside]:
    seen: set[tuple[str, str | int]] = set()
    out: list[ClassRec | Outside] = []
    for node in nodes:
        if _node_key(node) not in seen:
            seen.add(_node_key(node))
            out.append(node)
    return out


def _c3(sequences: list[list[ClassRec | Outside]]) -> list[ClassRec | Outside] | None:
    pending = [list(sequence) for sequence in sequences if sequence]
    out: list[ClassRec | Outside] = []
    while pending:
        for sequence in pending:
            head = _node_key(sequence[0])
            if not any(head in map(_node_key, other[1:]) for other in pending):
                break
        else:
            return None
        chosen = sequence[0]
        out.append(chosen)
        pending = [rest for s in pending if (rest := [n for n in s if _node_key(n) != _node_key(chosen)])]
    return out


Outcome = Literal["ok", "ok-gradual", "missing", "mismatch", "undecided"]
MatchKind = Literal["explicit", "extending", "structural", "mismatch", "partial", "undecided", "unlisted"]
Confidence = Literal["high", "low"]


@dataclass(frozen=True)
class MemberCheck:
    """One member of the Protocol looked up in the class. ``line`` is where the class's lineage defines
    it, or the Protocol's line for it when it is not defined; ``owner`` is the class that defines it."""

    member: str
    line: int
    outcome: Outcome
    reason: str = ""
    file: str = ""
    owner: str = ""


@dataclass(frozen=True)
class ProtocolVerdict:
    """A class against a Protocol. ``via`` is the in-repo Protocol through which an ``explicit`` class
    names it; ``confidence`` is set for ``structural`` only; ``defined`` counts the Protocol's members the
    class's lineage defines, which decides the listing threshold."""

    cls: ClassRec
    protocol: ClassRec
    match: MatchKind
    checks: tuple[MemberCheck, ...] = ()
    confidence: Confidence | None = None
    via: ClassRec | None = None
    defined: int = 0
    reason: str = ""

    @property
    def missing(self) -> list[MemberCheck]:
        return [check for check in self.checks if check.outcome == "missing"]

    @property
    def mismatches(self) -> list[MemberCheck]:
        return [check for check in self.checks if check.outcome == "mismatch"]

    @property
    def undecided(self) -> list[MemberCheck]:
        return [check for check in self.checks if check.outcome == "undecided"]

    @property
    def failed(self) -> list[MemberCheck]:
        return [check for check in self.checks if check.outcome not in ("ok", "ok-gradual")]


@dataclass(frozen=True)
class ProtocolMember:
    """A member of a Protocol: ``owner`` is the Protocol class of its lineage that declares it."""

    name: str
    owner: ClassRec
    member: Member


@dataclass(frozen=True)
class ProtocolSpec:
    """A Protocol's members, nearest declaration first. ``open`` says why the members may be more than
    these (a base outside the repository), in which case no class is proven structural."""

    rec: ClassRec
    members: tuple[ProtocolMember, ...]
    params: dict[tuple[str, int], tuple[str, ...]]
    open: str = ""
    unreadable: str = ""


@dataclass
class Implementers:
    """Every class listed against one Protocol, each list in its answer order."""

    protocol: ClassRec
    spec: ProtocolSpec
    implementers: list[ProtocolVerdict]
    extending: list[ProtocolVerdict]
    undecided: list[ProtocolVerdict]
    near_misses: list[ProtocolVerdict]


def listing_threshold(members: int) -> int:
    """How many of a Protocol's members a class must define to be listed when it is no implementer."""
    return 1 if members <= 1 else max(2, math.ceil(members / 2))


class Shapes(Protocol):
    """Where member shapes come from: ``symbol_resolve.SymbolIndex``."""

    def class_shape(self, rec: ClassRec, problems: list[Problem]) -> ClassShape | None: ...

    def module_function(self, file: str, name: str, problems: list[Problem]) -> Function | None: ...


# Decorators that leave a method's signature as written.
_PLAIN_DECORATORS = frozenset(
    {
        "builtins.staticmethod",
        "builtins.classmethod",
        "abc.abstractmethod",
        "abc.abstractstaticmethod",
        "abc.abstractclassmethod",
        "typing.override",
        "typing_extensions.override",
        "typing.final",
        "typing_extensions.final",
        "typing.overload",
        "typing_extensions.overload",
        "warnings.deprecated",
        "typing_extensions.deprecated",
    }
)
_PROPERTY_DECORATORS = _PLAIN_DECORATORS - {
    "builtins.staticmethod",
    "builtins.classmethod",
    "abc.abstractstaticmethod",
    "abc.abstractclassmethod",
} | {"builtins.property", "abc.abstractproperty", "functools.cached_property"}
# Class decorators that do not change whether an attribute is settable.
_PLAIN_CLASS_DECORATORS = frozenset(
    {"typing.final", "typing_extensions.final", "typing.runtime_checkable", "typing_extensions.runtime_checkable"}
)
_DATACLASS = frozenset({"dataclasses.dataclass"})
_POSITIONAL = ("positional_only", "positional_or_keyword")
_FILE_CHANGED = "file changed while read; run the query again"


def _unknown_decorator(decorators: Iterable[Decorator], allowed: frozenset[str]) -> Decorator | None:
    return next((d for d in decorators if d.resolved not in allowed), None)


@dataclass(frozen=True)
class _Part:
    """One comparison inside a member check: its answer, and the text a no or undecided reports."""

    verdict: py_types.Verdict
    text: str


def _check_from(name: str, line: int, parts: list[_Part], where: tuple[str, str]) -> MemberCheck:
    gradual = False
    undecided: _Part | None = None
    for part in parts:
        if part.verdict.answer is Answer.NO:
            return MemberCheck(name, line, "mismatch", part.text, *where)
        if part.verdict.answer is Answer.UNDECIDED:
            undecided = undecided or part
        gradual = gradual or part.verdict.gradual
    if undecided is not None:
        reason = undecided.verdict.reason
        return MemberCheck(name, line, "undecided", f"{undecided.text}: {reason}" if reason else undecided.text, *where)
    return MemberCheck(name, line, "ok-gradual" if gradual else "ok", "", *where)


_NO = py_types.Verdict(Answer.NO)


def _undecided(reason: str = "") -> py_types.Verdict:
    return py_types.Verdict(Answer.UNDECIDED, reason=reason)


class _Side:
    """How one side's annotations become terms: the module they resolve in, the type parameters
    and the names of the class body that holds them."""

    def __init__(
        self,
        resolve: py_types.Resolver,
        *,
        protocol_params: Iterable[str] = (),
        class_params: Iterable[str] = (),
        class_members: Iterable[str] = (),
    ) -> None:
        self.resolve = resolve
        self.protocol_params = tuple(protocol_params)
        self.class_params: dict[str, str | None] = dict.fromkeys(class_params)
        self.class_members = tuple(class_members)

    def term(self, annotation: str | None) -> Term:
        return py_types.parse(
            annotation,
            self.resolve,
            protocol_params=self.protocol_params,
            class_params=self.class_params,
            class_members=self.class_members,
        )


def _coroutine(result: Term) -> Term:
    return Nominal("CoroutineType", "builtin", (ANY, ANY, result))


def _is_coroutine(function: Function) -> bool:
    return function.is_async and not function.has_yield


def _bound(function: Function) -> tuple[Param, ...] | None:
    """The parameters a call through an instance passes: without ``self`` or ``cls``. None when the
    first parameter cannot take the receiver."""
    if function.binding == "staticmethod":
        return function.params
    if not function.params or function.params[0].kind not in _POSITIONAL:
        return None
    return function.params[1:]


def _names(params: Iterable[Param]) -> str:
    return ", ".join(param.name for param in params)


class Matcher:
    """The verdicts of one question. Member shapes are read through ``shapes`` as the question needs them;
    a shape that cannot be read is a problem in ``problems`` and an undecided member."""

    def __init__(self, table: ClassTable, shapes: Shapes, problems: list[Problem]) -> None:
        self.table = table
        self.shapes = shapes
        self.problems = problems
        self._shape: dict[tuple[str, int], ClassShape | None] = {}
        self._specs: dict[tuple[str, int], ProtocolSpec] = {}
        self._verdicts: dict[tuple[tuple[str, int], tuple[str, int]], ProtocolVerdict] = {}
        self._resolvers: dict[str, py_types.Resolver] = {}
        self._checking: set[tuple[tuple[str, int], tuple[str, int]]] = set()
        self.world = _World(self)

    def shape(self, rec: ClassRec) -> ClassShape | None:
        if rec.key not in self._shape:
            self._shape[rec.key] = self.shapes.class_shape(rec, self.problems)
        return self._shape[rec.key]

    def resolver(self, rec: ClassRec) -> py_types.Resolver:
        if rec.local:
            return lambda name: NotFound(f"{rec.name} is defined in a function, whose names are not read")
        return self._module_resolver(rec.module)

    def _module_resolver(self, module: str) -> py_types.Resolver:
        held = self._resolvers.get(module)
        if held is None:
            table = self.table

            def held(name: str) -> Resolution:
                return table.resolve_name(module, name)

            self._resolvers[module] = held
        return held

    def spec(self, protocol: ClassRec) -> ProtocolSpec:
        held = self._specs.get(protocol.key)
        if held is not None:
            return held
        ancestry = self.table.ancestry(protocol)
        members: dict[str, ProtocolMember] = {}
        params: dict[tuple[str, int], tuple[str, ...]] = {}
        open_reason = unreadable = ""
        if (outside := next(iter(ancestry.outside), None)) is not None:
            open_reason = f"the protocol extends {outside.name}, outside the repository"
        elif ancestry.guessed is not None:
            open_reason = f"the protocol extends {ancestry.guessed}, which did not resolve"
        elif not ancestry.consistent:
            open_reason = "the protocol's bases have no consistent order"
        any_params = True
        for owner in ancestry.classes:
            if not owner.protocol:
                open_reason = open_reason or f"the protocol inherits {owner.name}, which is no Protocol"
                continue
            shape = self.shape(owner)
            if shape is None:
                unreadable = _FILE_CHANGED
                continue
            any_params = any_params and _bases_pass_params(shape)
            params[owner.key] = shape.type_params if owner.key == protocol.key or any_params else ()
            for name, member in shape.members.items():
                if name in _NOT_MEMBERS or name in members:
                    continue
                if member.kind == "attribute" and member.attribute is not None and member.attribute.instance:
                    continue
                members[name] = ProtocolMember(name, owner, member)
        if not any_params:
            # A generic Protocol base bound to other arguments: its own type parameters are not ``Any``.
            params = {key: value if key == protocol.key else () for key, value in params.items()}
        held = ProtocolSpec(protocol, tuple(members.values()), params, open_reason, unreadable)
        self._specs[protocol.key] = held
        return held

    def protocol_side(self, spec: ProtocolSpec, member: ProtocolMember) -> _Side:
        shape = self.shape(member.owner)
        return _Side(
            self.resolver(member.owner),
            protocol_params=spec.params.get(member.owner.key, ()),
            class_members=shape.members if shape is not None else (),
        )

    def class_side(self, owner: ClassRec, shape: ClassShape) -> _Side:
        return _Side(self.resolver(owner), class_params=shape.type_params, class_members=shape.members)

    def verdict(self, cls: ClassRec, protocol: ClassRec) -> ProtocolVerdict:
        """``cls`` against ``protocol``, with the listing threshold applied (``unlisted``)."""
        found = self.raw_verdict(cls, protocol)
        if found.match in ("mismatch", "partial", "undecided") and found.defined < listing_threshold(
            len(self.spec(protocol).members)
        ):
            return replace(found, match="unlisted")
        return found

    def raw_verdict(self, cls: ClassRec, protocol: ClassRec) -> ProtocolVerdict:
        """``cls`` against ``protocol`` before the listing threshold."""
        pair = (cls.key, protocol.key)
        held = self._verdicts.get(pair)
        if held is not None:
            return held
        self._checking.add(pair)
        try:
            held = self._decide(cls, protocol)
        finally:
            self._checking.discard(pair)
        self._verdicts[pair] = held
        return held

    def _decide(self, cls: ClassRec, protocol: ClassRec) -> ProtocolVerdict:
        lineage = self.table.lineage(cls)
        if any(node.key == protocol.key for node in lineage[1:]):
            if cls.protocol:
                return ProtocolVerdict(cls, protocol, "extending")
            return ProtocolVerdict(cls, protocol, "explicit", via=self._via(lineage, protocol))
        spec = self.spec(protocol)
        ancestry = self.table.ancestry(cls)
        checks = tuple(self._check(cls, ancestry, spec, member) for member in spec.members)
        defined = sum(1 for check in checks if check.owner)
        verdict = ProtocolVerdict(cls, protocol, "structural", checks, defined=defined)
        outcomes = {check.outcome for check in checks}
        if "mismatch" in outcomes:
            verdict = replace(verdict, match="mismatch")
        elif "missing" in outcomes:
            verdict = replace(verdict, match="partial")
        elif "undecided" in outcomes:
            verdict = replace(verdict, match="undecided")
        if verdict.match in ("mismatch", "partial") and (doubt := ancestry.doubt) is not None:
            return replace(verdict, match="undecided", reason=doubt)
        if verdict.match == "structural":
            if spec.unreadable or spec.open:
                return replace(verdict, match="undecided", reason=spec.unreadable or spec.open)
            if not ancestry.consistent:
                return replace(verdict, match="undecided", reason="its bases have no consistent order")
            proven = any(check.outcome == "ok" for check in checks) or not checks
            return replace(verdict, confidence="high" if proven else "low")
        return verdict

    def _via(self, lineage: list[ClassRec], protocol: ClassRec) -> ClassRec | None:
        """The nearest Protocol through which the class names ``protocol``; None when a class of its
        lineage names it directly."""
        direct = any(
            not cls.protocol and any(isinstance(b, ClassRec) and b.key == protocol.key for b in self.table.bases(cls))
            for cls in lineage
        )
        if direct:
            return None
        return next(
            (
                cls
                for cls in lineage[1:]
                if cls.protocol
                and cls.key != protocol.key
                and any(node.key == protocol.key for node in self.table.lineage(cls)[1:])
            ),
            None,
        )

    def _lookup(
        self, cls: ClassRec, ancestry: Ancestry, name: str
    ) -> tuple[ClassRec, ClassShape, Member] | Outside | str | None:
        """Where ``name`` is defined for ``cls``: the nearest class of its ancestry and the member's shape;
        an ``Outside`` base that comes first and may define it; a reason when a shape cannot be read;
        None when nothing defines it."""
        for node in ancestry.order:
            if isinstance(node, Outside):
                if node.kind == "unresolved":
                    continue
                return node
            held = node.members.get(name)
            if held is None or (node.protocol and held.instance):
                continue
            shape = self.shape(node)
            if shape is None:
                return _FILE_CHANGED
            member = shape.members.get(name)
            if member is None:
                return _FILE_CHANGED
            return node, shape, member
        return None

    def _check(self, cls: ClassRec, ancestry: Ancestry, spec: ProtocolSpec, wanted: ProtocolMember) -> MemberCheck:
        name = wanted.name
        found = self._lookup(cls, ancestry, name)
        if isinstance(found, str):
            return MemberCheck(name, cls.line, "undecided", found, cls.file, cls.name)
        if isinstance(found, Outside) or found is None:
            getattr_owner = self._lookup(cls, ancestry, "__getattr__")
            if isinstance(getattr_owner, tuple):
                owner = getattr_owner[0]
                return MemberCheck(
                    name,
                    getattr_owner[2].line,
                    "undecided",
                    f"may come from {owner.name}.__getattr__, which ty does not read for a Protocol and mypy does",
                    owner.file,
                    owner.name,
                )
            outside = found if isinstance(found, Outside) else ancestry.external
            if outside is not None:
                reason = f"may come from base {outside.name} outside the repository"
            elif (unresolved := ancestry.unresolved) is not None:
                reason = f"may come from base {unresolved}, which did not resolve"
            elif not ancestry.consistent:
                reason = "its class's bases have no consistent order"
            else:
                return MemberCheck(name, wanted.member.line, "missing", "not defined")
            return MemberCheck(name, wanted.member.line, "undecided", reason)
        owner, shape, member = found
        where = (owner.file, owner.name)
        protocol_side = self.protocol_side(spec, wanted)
        class_side = self.class_side(owner, shape)
        self_id = None if cls.local else cls.id
        if wanted.member.kind == "method":
            assert wanted.member.function is not None
            parts = self._method(wanted.member.function, protocol_side, owner, shape, member, class_side, self_id)
        else:
            parts = self._value(wanted, protocol_side, ancestry, owner, shape, member, class_side, self_id)
        return _check_from(name, member.line, parts, where)

    def _method(
        self,
        wanted: Function,
        protocol_side: _Side,
        owner: ClassRec,
        shape: ClassShape,
        member: Member,
        class_side: _Side,
        self_id: str | None,
    ) -> list[_Part]:
        if member.kind == "property":
            return [_Part(_NO, "property, protocol has a method")]
        if member.kind == "class":
            return [_Part(_undecided(), "nested class, protocol has a method")]
        function = member.function
        if member.kind == "attribute":
            assert member.attribute is not None
            function, class_side = self._assigned_function(owner, member.attribute)
            if function is None:
                return [
                    _Part(
                        _undecided(),
                        "attribute, not a method (ty rejects a Callable attribute, mypy and pyright accept it)",
                    )
                ]
        assert function is not None
        if (odd := _unknown_decorator(wanted.decorators, _PLAIN_DECORATORS)) is not None:
            return [_Part(_undecided(), f"the protocol's method is decorated by @{odd.text}, whose result is not read")]
        if (odd := _unknown_decorator(function.decorators, _PLAIN_DECORATORS)) is not None:
            return [_Part(_undecided(), f"decorated by @{odd.text}, whose result is not read")]
        if wanted.overloads or function.overloads:
            return [_Part(_undecided(), "overloaded")]
        if wanted.binding != "instance" and function.binding == "instance":
            return [_Part(_NO, f"instance method, protocol's is a {wanted.binding}")]
        wanted_params, params = _bound(wanted), _bound(function)
        if wanted_params is None or params is None:
            return [_Part(_undecided(), "a method without a parameter for the instance")]
        parts = _parameters(wanted_params, params, protocol_side, class_side, self.world, self_id)
        if any(part.verdict.answer is Answer.NO for part in parts):
            return parts
        return [self._result(wanted, protocol_side, function, class_side, self_id), *parts]

    def _assigned_function(self, owner: ClassRec, attribute: Attribute) -> tuple[Function | None, _Side]:
        """``name = function`` in a class body: the in-repo function it binds, with its module's names."""
        none = (None, _Side(self.resolver(owner)))
        if attribute.annotation is not None or attribute.classvar or attribute.final or len(attribute.inferred) != 1:
            return none
        (source,) = attribute.inferred
        if source.source != "name" or source.text is None:
            return none
        match self.resolver(owner)(source.text):
            case InRepo(function_id, "other"):
                module, _, name = function_id.partition(":")
                file = self.table.module_file(module)
                if file is None or self.table.definition_kind(module, name) != "function":
                    return none
                function = self.shapes.module_function(file, name, self.problems)
                return function, _Side(self._module_resolver(module))
        return none

    def _result(
        self, wanted: Function, protocol_side: _Side, function: Function, class_side: _Side, self_id: str | None
    ) -> _Part:
        expected = protocol_side.term(wanted.returns)
        given = class_side.term(function.returns)
        if _is_coroutine(wanted) and _is_coroutine(function):
            verdict = py_types.assignable(given, expected, self.world, self_id)
            return _Part(verdict, f"returns {render(given)}, protocol returns {render(expected)}")
        if _is_coroutine(wanted):
            expected = _coroutine(expected)
        if _is_coroutine(function):
            verdict = py_types.assignable(_coroutine(given), expected, self.world, self_id)
            return _Part(verdict, f"async def without yield (a coroutine), protocol returns {render(expected)}")
        verdict = py_types.assignable(given, expected, self.world, self_id)
        if _is_coroutine(wanted):
            kind = "async generator" if function.async_generator else f"sync def returning {render(given)}"
            if function.async_generator:
                return _Part(verdict, f"{kind}, protocol's is a coroutine (async def)")
            return _Part(verdict, f"{kind}, protocol's is async def")
        return _Part(verdict, f"returns {render(given)}, protocol returns {render(expected)}")

    def _value(
        self,
        wanted: ProtocolMember,
        protocol_side: _Side,
        ancestry: Ancestry,
        owner: ClassRec,
        shape: ClassShape,
        member: Member,
        class_side: _Side,
        self_id: str | None,
    ) -> list[_Part]:
        requirement, expected, why = self._requirement(wanted.member, protocol_side)
        if requirement == "undecided":
            return [_Part(_undecided(), why)]
        if shape.typeddict:
            return [_Part(_undecided(), f"{owner.name} is a TypedDict, whose keys are no attributes")]
        if shape.enum and member.kind == "attribute":
            return [_Part(_undecided(), "an enum member")]
        if member.kind == "class":
            return [_Part(_undecided(), "nested class")]
        if member.kind == "method":
            assert member.function is not None
            if (odd := _unknown_decorator(member.function.decorators, _PLAIN_DECORATORS)) is not None:
                return [_Part(_undecided(), f"decorated by @{odd.text}, whose result is not read")]
            if requirement == "classvar":
                return [_Part(_NO, "a method, protocol's is a ClassVar")]
            return [
                _Part(
                    _NO,
                    "method, protocol has a property"
                    if requirement == "read"
                    else "method, protocol's attribute is settable",
                )
            ]
        given, readonly, exact = self._given(wanted.name, ancestry, owner, shape, member, class_side)
        if isinstance(given, str):
            return [_Part(_undecided(), given)]
        shown = render(given)
        if requirement == "classvar":
            attribute = member.attribute
            if attribute is None or not attribute.classvar:
                return [_Part(_NO, "not a ClassVar, protocol's is")]
            verdict = py_types.equivalent(given, expected, self.world, self_id)
            return [
                _Part(
                    _inexact(verdict, exact),
                    f"{shown}, protocol's ClassVar is {render(expected)} (they must match exactly)",
                )
            ]
        if requirement == "read":
            verdict = py_types.assignable(given, expected, self.world, self_id)
            return [_Part(_inexact(verdict, exact), f"{shown}, protocol's property is {render(expected)}")]
        if requirement == "final":
            if py_types.equivalent(given, expected, self.world, self_id).answer is Answer.YES and given == expected:
                return [_Part(py_types.YES, "")]
            return [
                _Part(
                    _undecided(),
                    f"{shown}, protocol's is Final[{render(expected)}]: a Final member is compared only when identical",
                )
            ]
        if readonly:
            return [_Part(_NO, f"{readonly}, protocol's attribute is settable")]
        verdict = py_types.equivalent(given, expected, self.world, self_id)
        text = f"{shown}, protocol's settable attribute is {render(expected)} (attributes must match exactly)"
        if verdict.answer is Answer.YES:
            if member.kind == "property" and member.property is not None and not member.property.cached:
                return [_Part(_undecided(), "a property setter's type is not read")]
            if requirement == "settable-property":
                return [_Part(_undecided(), "the protocol's property setter type is not read")]
            if (cause := self._settability(ancestry)) is not None:
                return [_Part(_undecided(), f"settability depends on {cause}")]
        return [_Part(_inexact(verdict, exact), text)]

    def _requirement(self, wanted: Member, side: _Side) -> tuple[str, Term, str]:
        """What a non-method member of the Protocol asks for: ``read`` (a read-only property),
        ``settable``, ``settable-property``, ``classvar``, ``final``, or ``undecided`` with why."""
        if wanted.kind == "property":
            prop: Property | None = wanted.property
            assert prop is not None
            if (odd := _unknown_decorator(prop.decorators, _PROPERTY_DECORATORS)) is not None:
                return "undecided", UNKNOWN, f"the protocol's property is decorated by @{odd.text}"
            return ("settable-property" if prop.settable else "read"), side.term(prop.returns), ""
        if wanted.kind == "class":
            return "undecided", UNKNOWN, "the protocol's member is a nested class"
        attribute = wanted.attribute
        assert attribute is not None
        if attribute.annotation is None:
            return "undecided", UNKNOWN, "the protocol's attribute has no annotation"
        expected = side.term(attribute.annotation)
        if attribute.final:
            return "final", expected, ""
        if isinstance(expected, Opaque) and expected.kind == "callable":
            return "final", expected, ""
        return ("classvar" if attribute.classvar else "settable"), expected, ""

    def _given(
        self,
        name: str,
        ancestry: Ancestry,
        owner: ClassRec,
        shape: ClassShape,
        member: Member,
        side: _Side,
    ) -> tuple[Term | str, str, bool]:
        """The class's type of a non-method member (or why it is undecided), why it is read-only (empty when
        settable), and whether the type is exact (False for a ``Final`` value inferred without an annotation,
        which ty reads as its literal)."""
        if member.kind == "property":
            prop = member.property
            assert prop is not None
            if (odd := _unknown_decorator(prop.decorators, _PROPERTY_DECORATORS)) is not None:
                return f"decorated by @{odd.text}, whose result is not read", "", True
            readonly = "" if prop.settable or prop.cached else "read-only property"
            return side.term(prop.returns), readonly, True
        attribute = member.attribute
        assert attribute is not None
        readonly = ""
        if attribute.classvar:
            readonly = "ClassVar"
        elif attribute.final:
            readonly = "Final"
        elif shape.namedtuple:
            readonly = "NamedTuple field"
        elif shape.dataclass and shape.frozen and not attribute.instance:
            readonly = "frozen dataclass field"
        if attribute.annotation is not None:
            return side.term(attribute.annotation), readonly, True
        declared_elsewhere = next((c for c in ancestry.classes if c.key != owner.key and name in c.members), None)
        if declared_elsewhere is not None:
            return f"its type may be declared by {declared_elsewhere.name}", readonly, True
        if (outside := ancestry.external) is not None:
            return f"its type may be declared by base {outside.name} outside the repository", readonly, True
        pieces: list[Term] = []
        for source in attribute.inferred:
            piece = self._inferred(owner, source.source, source.text, side)
            if isinstance(piece, str):
                return piece, readonly, True
            pieces.append(piece)
        if not pieces:
            return "assigned only in ways the matcher does not read", readonly, True
        if not attribute.instance and len(set(pieces)) > 1:
            return "assigned different types in the class body and its methods", readonly, True
        return py_types.union(*pieces), readonly, not (attribute.final or attribute.classvar)

    def _inferred(self, owner: ClassRec, source: str, text: str | None, side: _Side) -> Term | str:
        if source == "literal":
            return NONE if text == "None" else Nominal(text or "object", "builtin")
        if source == "parameter":
            return side.term(text)
        if source == "call" and text is not None:
            match self.resolver(owner)(text):
                case InRepo(class_id, "class"):
                    return Nominal(class_id, "repo")
            return f"assigned the result of {text}(), which is not read"
        if source == "name":
            return f"assigned {text}, which is not read"
        return "assigned an expression the matcher does not read"

    def _settability(self, ancestry: Ancestry) -> str | None:
        """What may make an attribute read-only beyond the class's own declarations."""
        if (outside := ancestry.external) is not None:
            return f"base {outside.name}"
        for cls in ancestry.classes:
            shape = self.shape(cls)
            if shape is None:
                return f"{cls.name}, whose file {_FILE_CHANGED}"
            odd = _unknown_decorator(shape.decorators, _PLAIN_CLASS_DECORATORS | _DATACLASS)
            if odd is not None:
                return f"@{odd.text} on {cls.name}"
            if shape.keywords:
                # A metaclass or ``__init_subclass__`` can make fields read-only (``dataclass_transform``).
                return f"{', '.join(f'{k}=' for k in shape.keywords)} on {cls.name}"
        return None

    def implementers(self, protocol: ClassRec) -> Implementers:
        """Every class listed against ``protocol``: implementers (explicit and structural), Protocols
        extending it, undecided classes and near misses. Only classes defining one of its member names,
        defining ``__getattr__``, or inheriting from one of those, are read."""
        spec = self.spec(protocol)
        names = [member.name for member in spec.members]
        seeds: list[ClassRec] = [rec for name in [*names, "__getattr__"] for rec in self.table.by_member.get(name, ())]
        if not names:
            seeds = list(self.table.records)
        seeds.append(protocol)
        candidates: dict[tuple[str, int], ClassRec] = {}
        for seed in seeds:
            for rec in (seed, *self.table.subclasses(seed)):
                candidates.setdefault(rec.key, rec)
        candidates.pop(protocol.key, None)
        out = Implementers(protocol, spec, [], [], [], [])
        for rec in candidates.values():
            verdict = self.verdict(rec, protocol)
            if verdict.match == "extending":
                out.extending.append(verdict)
            elif rec.protocol or verdict.match == "unlisted":
                continue
            elif verdict.match in ("explicit", "structural"):
                out.implementers.append(verdict)
            elif verdict.match == "undecided":
                out.undecided.append(verdict)
            else:
                out.near_misses.append(verdict)
        rank = {"explicit": 0, "high": 1, "low": 2}
        out.implementers.sort(key=lambda v: (_is_test(v), rank[v.confidence or v.match], v.cls.file, v.cls.line))
        for listed in (out.extending, out.undecided):
            listed.sort(key=lambda v: (_is_test(v), v.cls.file, v.cls.line))
        out.near_misses.sort(key=lambda v: (len(v.failed), _is_test(v), v.cls.file, v.cls.line))
        return out

    def protocols_for_method(self, rec: ClassRec, method: str) -> list[ProtocolVerdict]:
        """The verdict of ``rec`` against each Protocol that declares ``method``, unlisted ones left out;
        none for a Protocol's own method. Ordered by the Protocol's file and method line."""
        if rec.protocol:
            return []
        out = [
            verdict
            for protocol in self.table.protocols_by_method.get(method, ())
            if (verdict := self.verdict(rec, protocol)).match != "unlisted"
        ]
        return sorted(out, key=lambda v: (v.protocol.file, v.protocol.members[method].line, v.protocol.id))


def _inexact(verdict: py_types.Verdict, exact: bool) -> py_types.Verdict:
    """A no about a type wider than the class's own (a ``Final`` literal) proves nothing."""
    if verdict.answer is Answer.NO and not exact:
        return _undecided("the value's literal type is not read")
    return verdict


def _is_test(verdict: ProtocolVerdict) -> bool:
    return is_test_path(verdict.cls.file)


def _bases_pass_params(shape: ClassShape) -> bool:
    """Each subscripted base other than ``Protocol[...]`` and ``Generic[...]`` takes only the class's own
    type parameters, so a base's type parameters are ``Any`` when the class's are."""
    for text in shape.bases:
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            return False
        if not isinstance(node, ast.Subscript):
            continue
        target = node.value
        head = target.attr if isinstance(target, ast.Attribute) else target.id if isinstance(target, ast.Name) else ""
        if head in ("Protocol", "Generic"):
            continue
        elements = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if not all(isinstance(e, ast.Name) and e.id in shape.type_params for e in elements):
            return False
    return True


def _parameters(
    wanted: tuple[Param, ...],
    params: tuple[Param, ...],
    protocol_side: _Side,
    class_side: _Side,
    world: py_types.World,
    self_id: str | None,
) -> list[_Part]:
    """Whether a callable taking ``params`` accepts every call one taking ``wanted`` accepts (the typing
    spec's callable rules, as ty applies them): a no as soon as the call shape fails, else each type
    pair compared, the protocol's type assignable to the class's."""
    wanted_positional = [p for p in wanted if p.kind in _POSITIONAL]
    positional = [p for p in params if p.kind in _POSITIONAL]
    star = next((p for p in params if p.kind == "var_positional"), None)
    double_star = next((p for p in params if p.kind == "var_keyword"), None)
    keyword_only = {p.name: p for p in params if p.kind == "keyword_only"}
    wanted_star = next((p for p in wanted if p.kind == "var_positional"), None)
    wanted_double_star = next((p for p in wanted if p.kind == "var_keyword"), None)
    # ``*args: Any, **kwargs: Any`` after the protocol's other parameters is ``...``: any further parameters do.
    open_tail = all(
        p is not None and isinstance(protocol_side.term(p.annotation), (py_types.Unknown, py_types.AnyTerm))
        for p in (wanted_star, wanted_double_star)
    )

    def arity() -> _Part:
        return _Part(
            _NO,
            f"takes {len(positional)} positional parameters ({_names(positional)}), "
            f"protocol passes {len(wanted_positional)} ({_names(wanted_positional)})",
        )

    by_keyword_only = {p.name for p in wanted if p.kind == "keyword_only"}
    required = [p for p in positional if not p.has_default and p.name not in by_keyword_only]
    if len(required) > len(wanted_positional) and wanted_star is None:
        return [arity()]
    pairs: list[tuple[Param, Param]] = []
    used: set[str] = set()
    for index, expected in enumerate(wanted_positional):
        by_keyword = expected.kind == "positional_or_keyword"
        if index < len(positional):
            given = positional[index]
            used.add(given.name)
            if by_keyword and given.kind != "positional_or_keyword":
                return [
                    _Part(_NO, f"{given.name} is positional-only, protocol's {expected.name} is callable by keyword")
                ]
            if by_keyword and given.name != expected.name:
                return [
                    _Part(
                        _NO,
                        f"parameter {index + 1} is named {given.name}, protocol's is {expected.name} (callable by keyword)",
                    )
                ]
            if expected.has_default and not given.has_default:
                return [_Part(_NO, f"{given.name} has no default, protocol's has one")]
            pairs.append((expected, given))
        elif star is not None:
            if by_keyword and double_star is None:
                return [_Part(_NO, f"{expected.name} is callable by keyword, and *{star.name} does not take it")]
            pairs.append((expected, star))
            if by_keyword and double_star is not None:
                pairs.append((expected, double_star))
        elif expected.name in keyword_only:
            return [_Part(_NO, f"{expected.name} is keyword-only, protocol passes it by position")]
        else:
            return [arity()]
    for expected in (p for p in wanted if p.kind == "keyword_only"):
        given = next((p for p in positional if p.name == expected.name and p.name not in used), None)
        given = given or keyword_only.get(expected.name)
        if given is not None:
            used.add(given.name)
            if expected.has_default and not given.has_default:
                return [_Part(_NO, f"{given.name} has no default, protocol's has one")]
            pairs.append((expected, given))
        elif double_star is not None:
            pairs.append((expected, double_star))
        else:
            return [_Part(_NO, f"takes no parameter {expected.name}, protocol passes it by keyword")]
    if open_tail:
        return [_type_part(expected, given, protocol_side, class_side, world, self_id) for expected, given in pairs]
    for given in (*positional, *keyword_only.values()):
        if given.name not in used and not given.has_default:
            if given.kind == "keyword_only":
                return [_Part(_NO, f"{given.name} is required, protocol does not pass it")]
            return [arity()]
    parts: list[_Part] = []
    if wanted_star is not None:
        if star is None:
            return [_Part(_NO, f"takes no *args, protocol passes *{wanted_star.name}")]
        if len(positional) > len(wanted_positional):
            return [
                _Part(
                    _undecided(),
                    f"*{wanted_star.name} of the protocol may fill {_names(positional[len(wanted_positional) :])}",
                )
            ]
        pairs.append((wanted_star, star))
    if wanted_double_star is not None:
        if double_star is None:
            return [_Part(_NO, f"takes no **kwargs, protocol passes **{wanted_double_star.name}")]
        if any(p.name not in used for p in (*positional, *keyword_only.values())):
            return [
                _Part(_undecided(), f"**{wanted_double_star.name} of the protocol may fill parameters it does not name")
            ]
        pairs.append((wanted_double_star, double_star))
    parts.extend(_type_part(expected, given, protocol_side, class_side, world, self_id) for expected, given in pairs)
    return parts


def _type_part(
    expected: Param, given: Param, protocol_side: _Side, class_side: _Side, world: py_types.World, self_id: str | None
) -> _Part:
    expected_term = protocol_side.term(expected.annotation)
    given_term = class_side.term(given.annotation)
    verdict = py_types.assignable(expected_term, given_term, world, self_id)
    return _Part(verdict, f"{given.name} takes {render(given_term)}, protocol passes {render(expected_term)}")


class _World:
    """``py_types.World`` over the class table, with the matcher's own verdicts for in-repo Protocols."""

    def __init__(self, matcher: Matcher) -> None:
        self.matcher = matcher

    def lineage(self, class_id: str) -> py_types.Lineage | None:
        rec = self.matcher.table.by_id(class_id)
        if rec is None:
            return None
        ancestry = self.matcher.table.ancestry(rec)
        return py_types.Lineage(
            tuple(cls.id for cls in ancestry.classes),
            ancestry.consistent and not ancestry.outside and ancestry.guessed is None,
        )

    def is_protocol(self, class_id: str) -> bool:
        rec = self.matcher.table.by_id(class_id)
        return rec is not None and rec.protocol

    def implements(self, class_id: str, protocol_id: str) -> py_types.Verdict:
        table = self.matcher.table
        rec, protocol = table.by_id(class_id), table.by_id(protocol_id)
        if rec is None or protocol is None:
            return _undecided(f"{class_id} or {protocol_id} is not a class of the repository")
        if (rec.key, protocol.key) in self.matcher._checking:
            return _undecided(f"whether {rec.name} implements {protocol.name} depends on itself")
        found = self.matcher.raw_verdict(rec, protocol)
        if found.match in ("explicit", "extending"):
            return py_types.YES
        if found.match == "structural":
            return py_types.GRADUAL if found.confidence == "low" else py_types.YES
        if found.match in ("mismatch", "partial"):
            return _NO
        detail = found.reason or "; ".join(f"{c.member}: {c.reason}" for c in found.undecided)
        return _undecided(f"{rec.name} against the protocol {protocol.name}: {detail}")

    def member_names(self, class_id: str) -> frozenset[str]:
        rec = self.matcher.table.by_id(class_id)
        return frozenset() if rec is None else frozenset(self.matcher.table.member_names(rec))
