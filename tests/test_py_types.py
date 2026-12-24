"""Type terms: parsing annotations and the three-valued ``assignable`` and ``equivalent``.

Every case below names the rule it pins. The decided ones (yes or no) are also run
through the pinned ty, which must agree; an undecided case asserts nothing about ty
unless it records what ty says (``ty_says``), to pin a case where a guess would be wrong.
"""

from __future__ import annotations

import re
import subprocess
import typing
from dataclasses import dataclass
from pathlib import Path

import pytest
import ty

from stack_intel import nav_python
from stack_intel.py_types import (
    ANY,
    NONE,
    UNKNOWN,
    Answer,
    External,
    FixedTuple,
    InRepo,
    Lineage,
    LiteralValue,
    Nominal,
    NotFound,
    Opaque,
    Resolution,
    Term,
    TypeParam,
    Unresolved,
    Verdict,
    assignable,
    equivalent,
    parse,
    render,
    union,
)

PRELUDE = """\
from __future__ import annotations
import collections.abc as cabc
import types
import typing as t
from enum import Enum
from typing import *
import ext
from missing_base import Base
from starmod import *
T = TypeVar("T")
Alias = list[int]
UserId = NewType("UserId", int)
def helper() -> None: ...
def _unknown(y) -> None: ...
class TD(TypedDict):
    a: int
class Ext(Base): ...
class Other: ...
class Item: ...
class Meta(type): ...
class WithMeta(metaclass=Meta): ...
class A: ...
class B(A): ...
class C(B): ...
class Ev: ...
class Iter:
    def __iter__(self) -> Iterator[int]:
        raise NotImplementedError
class Named(Protocol):
    name: str
class HasName:
    name: str = ""
class G[T]: ...
class H(G[int]): ...
class Color(Enum):
    RED = 1
"""

_CLASSES = ("A", "B", "C", "Ev", "Iter", "Named", "HasName", "G", "H", "Color", "Ext", "Other", "Item", "Meta")
_CLASSES += ("WithMeta",)
_OTHER_KINDS: dict[str, typing.Literal["alias", "typeddict", "newtype", "typevar", "other"]] = {
    "Alias": "alias",
    "TD": "typeddict",
    "UserId": "newtype",
    "T": "typevar",
    "helper": "other",
}
_PREFIXES = {"t": "typing", "cabc": "collections.abc", "types": "types", "ext": "ext"}


def resolve(name: str) -> Resolution:
    head, _, rest = name.partition(".")
    if rest:
        return External(f"{_PREFIXES[head]}.{rest}")
    if name in _CLASSES:
        return InRepo(f"m:{name}", "class")
    if name in _OTHER_KINDS:
        return InRepo(f"m:{name}", _OTHER_KINDS[name])
    if name == "Star":
        return NotFound("the file binds it only through import *")
    if name in typing.__all__:
        return External(f"typing.{name}")
    return External(f"builtins.{name}")


@dataclass
class FakeWorld:
    lineages: dict[str, Lineage]
    protocols: frozenset[str]
    members: dict[str, frozenset[str]]
    verdicts: dict[tuple[str, str], Verdict]

    def lineage(self, class_id: str) -> Lineage | None:
        return self.lineages.get(class_id)

    def is_protocol(self, class_id: str) -> bool:
        return class_id in self.protocols

    def implements(self, class_id: str, protocol_id: str) -> Verdict:
        return self.verdicts.get((class_id, protocol_id), Verdict(Answer.UNDECIDED, reason="cycle"))

    def member_names(self, class_id: str) -> frozenset[str]:
        return self.members.get(class_id, frozenset())


def _known(*ids: str) -> Lineage:
    return Lineage(tuple(f"m:{i}" for i in ids), complete=True)


WORLD = FakeWorld(
    lineages={
        "m:A": _known("A"),
        "m:B": _known("B", "A"),
        "m:C": _known("C", "B", "A"),
        "m:Ev": _known("Ev"),
        "m:Iter": _known("Iter"),
        "m:Named": _known("Named"),
        "m:HasName": _known("HasName"),
        "m:G": _known("G"),
        "m:H": _known("H", "G"),
        "m:Color": Lineage(("m:Color",), complete=False),
        "m:Ext": Lineage(("m:Ext",), complete=False),
        "m:Other": _known("Other"),
        "m:Item": _known("Item"),
        "m:Meta": Lineage(("m:Meta",), complete=False),
        "m:WithMeta": Lineage(("m:WithMeta",), complete=False),
    },
    protocols=frozenset({"m:Named"}),
    members={"m:Iter": frozenset({"__iter__"}), "m:HasName": frozenset({"name"}), "m:Named": frozenset({"name"})},
    verdicts={
        ("m:HasName", "m:Named"): Verdict(Answer.YES),
        ("m:A", "m:Named"): Verdict(Answer.NO),
    },
)


@dataclass(frozen=True)
class Case:
    """A pair compared as ``assignable(sub, sup)``.

    A case with a context is a method of a class ``_K`` against the same method of a Protocol
    ``_P``: at ``position="return"`` ``sub`` is ``_K``'s return and ``sup`` the Protocol's, at
    ``"param"`` ``sub`` is the Protocol's parameter and ``sup`` ``_K``'s. ``protocol_params``
    belong to ``_P``; ``class_params`` (with their defaults), ``class_members`` and
    ``class_body`` to ``_K``. With ``self_id`` the class is the prelude's ``B``.
    """

    rule: str
    sub: str | None
    sup: str | None
    expect: str  # yes, gradual (a yes that rests on Unknown or Any), no, undecided
    self_id: str | None = None
    position: typing.Literal["return", "param"] = "return"
    protocol_params: tuple[str, ...] = ()
    class_params: tuple[tuple[str, str | None], ...] = ()
    class_members: tuple[str, ...] = ()
    class_body: tuple[str, ...] = ()
    ty_says: str | None = None
    # Diagnostics ty reports off the probe line, besides the prelude's missing imports; any
    # other means ty did not read the case as written.
    ty_flags: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.rule}: {self.sub} <: {self.sup} -> {self.expect}"

    @property
    def in_class(self) -> bool:
        return bool(self.self_id or self.protocol_params or self.class_params or self.class_members)

    @property
    def ty_checked(self) -> bool:
        return self.expect != "undecided" or self.ty_says is not None

    def terms(self) -> tuple[Term, Term]:
        def protocol_side(text: str | None) -> Term:
            return parse(text, resolve, protocol_params=self.protocol_params)

        def class_side(text: str | None) -> Term:
            return parse(text, resolve, class_params=dict(self.class_params), class_members=self.class_members)

        if self.position == "return":
            return class_side(self.sub), protocol_side(self.sup)
        return protocol_side(self.sub), class_side(self.sup)

    def module(self) -> tuple[str, int]:
        """A module for ty, and the line ty reports a rejection on."""
        lines: list[str] = [*PRELUDE.splitlines()]
        if not self.in_class:
            lines.append(f"def _probe(x: {self.sub}) -> None:" if self.sub else "def _probe(x) -> None:")
            lines.append(f"    y: {self.sup} = x" if self.sup else "    _unknown(x)")
            return "\n".join(lines) + "\n", len(lines)
        if self.position == "return":
            protocol_sig, class_sig = f"(self) -> {self.sup}", f"(self) -> {self.sub}"
        else:
            protocol_sig, class_sig = f"(self, x: {self.sub}) -> None", f"(self, x: {self.sup}) -> None"
        params = f"[{', '.join(self.protocol_params)}]" if self.protocol_params else ""
        own = ", ".join(name if default is None else f"{name} = {default}" for name, default in self.class_params)
        method = [f"    def m{class_sig}:", "        raise NotImplementedError"]
        if self.self_id is not None:
            lines[lines.index("class B(A): ...")] = "\n".join(["class B(A):", *method])
            checked = "B"
        else:
            lines += [f"class _K{f'[{own}]' if own else ''}:", *(f"    {line}" for line in self.class_body), *method]
            checked = "_K"
        lines += [f"class _P{params}(Protocol):", f"    def m{protocol_sig}: ..."]
        any_args = f"[{', '.join('Any' for _ in self.protocol_params)}]" if self.protocol_params else ""
        lines += [f"def _probe(c: {checked}) -> None:", f"    p: _P{any_args} = c"]
        text = "\n".join(lines) + "\n"
        return text, text.count("\n")


CASES = [
    # 1. Unknown or Any on either side.
    Case("1 unknown", None, "int", "gradual"),
    Case("1 any", "Any", "int", "gradual"),
    Case("1 any", "list[int]", "Any", "gradual"),
    Case("1 any beats unresolved", "Star", "Any", "gradual"),
    Case("1 any inside does not rescue", "list[Any]", "str", "no"),
    Case("1 any inside", "list[Any]", "int", "no"),
    Case("1 unknown vs unresolved", "Star", None, "gradual"),
    # 2. Type parameters and the terms compared only for identity.
    Case("2 protocol type parameter", "U", "int", "gradual", position="param", protocol_params=("U",)),
    Case("2 protocol type parameter", "str", "U", "gradual", protocol_params=("U",)),
    Case(
        "2 protocol type parameter does not rescue the outside",
        "list[U]",
        "str",
        "no",
        position="param",
        protocol_params=("U",),
    ),
    Case("2 class type parameter takes its default", "U", "str", "no", class_params=(("U", "int"),)),
    Case("2 class type parameter takes its default", "U", "int", "yes", class_params=(("U", "int"),)),
    Case("2 class type parameter without a default", "U", "str", "undecided", class_params=(("U", None),)),
    Case("2 method typevar", "T", "T", "yes"),
    Case("2 method typevar", "T", "int", "undecided"),
    Case("2 callable", "Callable[[int], int]", "Callable[[int], int]", "yes"),
    Case("2 callable", "Callable[[int], int]", "Callable[[int], object]", "undecided"),
    Case("2 callable is an object", "Callable[[int], int]", "object", "yes"),
    Case("2 callable is not None", "Callable[[int], int]", "None", "undecided"),
    Case("2 alias", "Alias", "Alias", "yes"),
    Case("2 alias", "Alias", "int", "undecided"),
    Case("2 typeddict", "TD", "Mapping[str, object]", "undecided"),
    Case("2 newtype", "UserId", "int", "undecided"),
    Case("2 newtype", "UserId", "UserId", "yes"),
    Case("2 special form", "LiteralString", "str", "undecided"),
    Case("2 never", "Never", "int", "undecided"),
    Case("2 not a class", "helper", "int", "undecided"),
    Case("2 enum member", "Literal[Color.RED]", "Literal[Color.RED]", "yes"),
    Case("2 enum member", "Literal[Star.RED]", "Literal[Star.RED]", "undecided"),
    # Names the class body binds shadow the module's in a method's annotations.
    Case(
        "class body",
        "Item",
        "Item",
        "undecided",
        class_members=("Item",),
        class_body=("class Item: ...",),
        ty_says="no",
    ),
    Case(
        "class body",
        "list[int]",
        "str",
        "undecided",
        class_members=("list",),
        class_body=("def list(self) -> None: ...",),
        ty_flags=("invalid-type-form",),
        ty_says="yes",
    ),
    Case("class body, dotted", "Item.X", "int", "undecided", class_members=("Item",)),
    # 3. Identical after normalization.
    Case("3 optional is a union", "Optional[int]", "int | None", "yes"),
    Case("3 union order", "int | str", "Union[str, int]", "yes"),
    Case("3 typing alias", "t.List[int]", "list[int]", "yes"),
    Case("3 typing and collections.abc", "cabc.Sequence[int]", "t.Sequence[int]", "yes"),
    Case("3 typing.AbstractSet and collections.abc.Set", "cabc.Set[int]", "t.AbstractSet[int]", "yes"),
    Case("3 annotated", "Annotated[int, 'meta']", "int", "yes"),
    Case("3 string annotation", "'list[A]'", "list['A']", "yes"),
    Case("3 typing.Set is set, not the ABC", "cabc.Set[int]", "t.Set[int]", "no"),
    Case("3 external", "ext.Thing", "ext.Thing", "yes"),
    Case("3 two external names", "ext.Thing", "ext.Other", "undecided"),
    # 4. object.
    Case("4 object", "A", "object", "yes"),
    Case("4 object", "None", "object", "yes"),
    Case("4 object", "ext.Thing", "object", "yes"),
    Case("4 object is not int", "object", "int", "no"),
    Case("4 object is not a protocol of its own", "object", "Hashable", "undecided"),
    Case("4 object against outside", "object", "ext.Thing", "undecided"),
    # 5. Unions.
    Case("5 sub union", "int | bool", "float", "yes"),
    Case("5 sub union", "str | None", "str", "no"),
    Case("5 sub union", "int | ext.Thing", "int", "undecided"),
    Case("5 sub union, a no wins", "ext.Thing | bytes", "int", "no"),
    Case("5 sup union", "int", "str | int", "yes"),
    Case("5 sup union", "bytes", "str | int", "no"),
    Case("5 sup union", "ext.Thing", "str | int", "undecided"),
    Case("5 sup union of literals", "Literal['x'] | None", "str | None", "yes"),
    Case("5 bool is True or False", "bool", "Literal[True, False]", "yes"),
    Case("5 float accepts int", "float", "int | float", "yes"),
    # 6. Self, bound to the class checked.
    Case("6 self", "B", "Self", "yes", self_id="m:B"),
    Case("6 self", "C", "Self", "yes", self_id="m:B"),
    Case("6 self", "Self", "Self", "yes", self_id="m:B"),
    Case("6 self", "A", "Self", "no", self_id="m:B"),
    Case("6 self", "int", "Self", "no", self_id="m:B"),
    Case("6 self", "Ext", "Self", "undecided", self_id="m:B"),
    Case("6 self in a parameter", "Self", "A", "yes", self_id="m:B"),
    Case("6 self in a parameter", "Self", "C", "no", self_id="m:B"),
    Case("6 self unbound", "Self", "A", "undecided"),
    # 7. Literals.
    Case("7 literal to its base", "Literal['x']", "str", "yes"),
    Case("7 literal to a supertype of its base", "Literal['x']", "Sequence[str]", "yes"),
    Case("7 literal int to float", "Literal[1]", "float", "yes"),
    Case("7 negative literal", "Literal[-1]", "int", "yes"),
    Case("7 wider literal", "Literal['x']", "Literal['x', 'y']", "yes"),
    Case("7 narrower literal", "Literal['x', 'y']", "Literal['x']", "no"),
    Case("7 literal to another base", "Literal['x']", "int", "no"),
    Case("7 true is not one", "Literal[True]", "Literal[1]", "no"),
    Case("7 non-literal", "str", "Literal['x']", "no"),
    Case("7 non-literal", "None", "Literal['x']", "no"),
    Case("7 outside may be a literal alias", "ext.Mode", "Literal['x']", "undecided"),
    Case("7 enum member", "Literal[Color.RED]", "Color", "undecided"),
    # 8. In-repo classes.
    Case("8 repo subclass", "B", "A", "yes"),
    Case("8 repo base", "A", "B", "no"),
    Case("8 repo unrelated", "A", "Ev", "no"),
    Case("8 repo base outside the repository", "Ext", "A", "undecided"),
    Case("8 repo generic base, unsubscripted", "H", "G", "yes"),
    Case("8 repo generic base, subscripted", "H", "G[int]", "undecided"),
    Case("8 repo protocol, implements", "HasName", "Named", "yes"),
    Case("8 repo protocol, does not", "A", "Named", "no"),
    Case("8 repo protocol, not known", "Other", "Named", "undecided"),
    Case("8 repo against builtin", "A", "int", "no"),
    Case("8 repo against builtin, base outside", "Ext", "int", "undecided"),
    Case("8 repo against typeshed protocol, lacking", "A", "Iterable[int]", "no"),
    Case("8 repo against typeshed protocol, has it", "Iter", "Iterable[int]", "undecided"),
    Case("8 repo against typeshed protocol, base outside", "Ext", "Iterable[int]", "undecided"),
    Case("8 repo against hashable", "A", "Hashable", "undecided"),
    Case("8 repo against outside, may be a protocol", "Other", "ext.PathLike", "undecided"),
    # 8. Builtin and collections.abc classes.
    Case("8 builtin closure", "list[int]", "Sequence[int]", "yes"),
    Case("8 builtin closure", "dict[str, int]", "Mapping[str, object]", "yes"),
    Case("8 builtin closure", "dict[str, int]", "Reversible[str]", "yes"),
    Case("8 builtin closure", "str", "Sequence[str]", "yes"),
    Case("8 builtin closure", "str", "Iterable[int]", "no"),
    Case("8 builtin closure", "bytes", "Sequence[int]", "yes"),
    Case("8 builtin closure", "frozenset[int]", "AbstractSet[float]", "yes"),
    Case("8 builtin closure", "types.CoroutineType[Any, Any, int]", "Awaitable[float]", "yes"),
    Case("8 builtin closure", "Coroutine[Any, Any, int]", "Awaitable[str]", "no"),
    Case("8 builtin closure", "Generator[int]", "Iterator[int]", "yes"),
    Case("8 builtin closure", "AsyncGenerator[int]", "AsyncIterator[int]", "yes"),
    Case("8 builtin outside closure", "list[Ev]", "AsyncIterator[Ev]", "no"),
    Case("8 builtin outside closure", "set[int]", "frozenset[int]", "no"),
    Case("8 builtin outside closure", "Sequence[int]", "list[int]", "no"),
    Case("8 builtin outside closure", "Iterable[int]", "Iterator[int]", "no"),
    Case("8 builtin outside closure", "Awaitable[int]", "Coroutine[Any, Any, int]", "no"),
    Case("8 builtin outside closure", "int", "Sized", "no"),
    Case("8 builtin against hashable", "int", "Hashable", "undecided"),
    Case("8 builtin type against a protocol", "type[A]", "Iterable[int]", "undecided"),
    Case("8 promotion", "bool", "complex", "yes"),
    Case("8 promotion", "int", "float", "yes"),
    Case("8 promotion", "float", "int", "no"),
    Case("8 builtin against repo class", "int", "A", "no"),
    Case("8 builtin against repo protocol", "int", "Named", "undecided"),
    Case("8 builtin against outside", "int", "ext.Thing", "undecided"),
    Case("8 builtin not in the table", "bytearray", "bytes", "undecided"),
    Case("8 type", "type[B]", "type[A]", "yes"),
    Case("8 bare type is type[object]", "type", "type[A]", "no"),
    Case("8 bare type is type[object]", "t.Type", "type[A]", "no"),
    Case("8 bare type is type[object]", "list[type]", "list[type[A]]", "no"),
    Case("8 bare type is type[object]", "type", "type[B] | None", "no"),
    Case("8 bare type is type[object]", "type[A]", "type", "yes"),
    Case("8 bare tuple", "tuple", "tuple[int, ...]", "gradual"),
    Case("8 type against a metaclass", "type[WithMeta]", "Meta", "undecided", ty_says="yes"),
    Case("8 type against a repo class", "type[A]", "A", "undecided"),
    Case("8 type", "type[A]", "type[B]", "no"),
    # 8. Arguments.
    Case("8 covariant", "Sequence[int]", "Sequence[float]", "yes"),
    Case("8 covariant", "Sequence[float]", "Sequence[int]", "no"),
    Case("8 covariant", "Sequence[ext.Thing]", "Sequence[int]", "undecided"),
    Case("8 invariant", "list[int]", "list[float]", "no"),
    Case("8 invariant", "list[float]", "list[int | float]", "yes"),
    Case("8 invariant", "list[int]", "list[int]", "yes"),
    Case("8 invariant", "list[Any]", "list[int]", "gradual"),
    Case("8 invariant", "list[A]", "list[ext.Thing]", "undecided"),
    Case("8 invariant", "list[B]", "list[Ext]", "no"),
    Case("8 unsubscripted", "list", "list[int]", "gradual"),
    Case("8 mapping value covariant", "Mapping[str, int]", "Mapping[str, float]", "yes"),
    Case("8 mapping key invariant", "Mapping[str, int]", "Mapping[object, int]", "no"),
    Case("8 generator send contravariant", "Generator[int, object, None]", "Generator[int, int, None]", "yes"),
    Case("8 generator send contravariant", "Generator[int, None, None]", "Generator[int, int, None]", "no"),
    Case("8 generator return covariant", "Generator[int, None, bool]", "Generator[int, None, int]", "yes"),
    Case("8 coroutine send contravariant", "Coroutine[Any, int, int]", "Coroutine[Any, object, int]", "no"),
    Case("8 container", "Container[int]", "Container[object]", "undecided"),
    Case("8 container", "list[int]", "Container[int]", "yes"),
    Case("8 fixed tuple", "tuple[int, str]", "tuple[int, str]", "yes"),
    Case("8 fixed tuple", "tuple[int, str]", "Sequence[int | str]", "undecided"),
    Case("8 fixed tuple", "tuple[int, str]", "None", "no"),
    Case("8 homogeneous tuple", "tuple[int, ...]", "Sequence[float]", "yes"),
    Case("8 homogeneous tuple", "t.Tuple[int, ...]", "tuple[int, ...]", "yes"),
    Case("8 wrong number of arguments", "list[int, str]", "list[int]", "undecided"),
    Case("8 outside", "ext.Thing", "A", "undecided"),
    # 9. None.
    Case("9 none", "None", "int", "no"),
    Case("9 none", "None", "A", "no"),
    Case("9 none", "A", "None", "no"),
    Case("9 none", "list[int]", "None", "no"),
    Case("9 none against a protocol", "None", "Named", "undecided"),
    Case("9 none against a typeshed protocol", "None", "Sized", "undecided"),
    Case("9 none against outside", "None", "ext.Thing", "undecided"),
    # Names the resolver cannot place.
    Case("unresolved", "Star", "int", "undecided"),
    Case("unresolved", "int", "Star", "undecided"),
    Case("unresolved is never identical", "Star", "Star", "undecided"),
    Case("unresolved is never identical", "list[Star]", "list[Star]", "undecided"),
    Case("bare final", "Final", "int", "undecided"),
]


def _answer(verdict: Verdict) -> str:
    if verdict.answer is Answer.YES:
        return "gradual" if verdict.gradual else "yes"
    return verdict.answer.value


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_assignable(case: Case) -> None:
    verdict = assignable(*case.terms(), WORLD, case.self_id)
    assert _answer(verdict) == case.expect, verdict
    if verdict.answer is Answer.UNDECIDED:
        assert verdict.reason


def test_cases_are_distinct() -> None:
    assert len({c.id for c in CASES}) == len(CASES)


def _ty_rejections(root: Path, files: dict[str, str]) -> dict[str, dict[int, list[str]]]:
    """The diagnostic codes ty reports, by file and line, over ``files`` written under ``root``."""
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    (root / "ty.toml").write_text("", encoding="utf-8")
    environment = {k: v for k, v in nav_python.engine_environment().items() if not k.startswith("TY_")}
    environment["XDG_CONFIG_HOME"] = str(root / "config")
    done = subprocess.run(
        [
            ty.find_ty_bin(),
            "check",
            "--output-format",
            "concise",
            "--python-version",
            "3.14",
            "--config-file",
            str(root / "ty.toml"),
            *files,
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode in (0, 1), done.stderr
    found: dict[str, dict[int, list[str]]] = {}
    for line in done.stdout.splitlines():
        if (match := re.match(r"([\w.]+):(\d+):\d+: \w+\[([\w-]+)\]", line)) is not None:
            found.setdefault(match.group(1), {}).setdefault(int(match.group(2)), []).append(match.group(3))
    return found


def test_ty_agrees_with_every_decided_case(tmp_path: Path) -> None:
    checked = [case for case in CASES if case.ty_checked]
    files = {"starmod.py": "class Star: ...\n"}
    probes: dict[str, tuple[Case, int]] = {}
    for i, case in enumerate(checked):
        text, line = case.module()
        files[f"case_{i}.py"] = text
        probes[f"case_{i}.py"] = (case, line)
    reported = _ty_rejections(tmp_path, files)
    disagreements = []
    for name, (case, line) in probes.items():
        elsewhere = {code for at, codes in reported.get(name, {}).items() if at != line for code in codes}
        assert elsewhere <= {"import-not-found", *case.ty_flags}, (case.id, elsewhere)
        codes = reported.get(name, {}).get(line, [])
        assert set(codes) <= {"invalid-assignment"}, (case.id, codes)
        says = "no" if codes else "yes"
        expected = case.ty_says or ("no" if case.expect == "no" else "yes")
        if says != expected:
            disagreements.append(case.id)
    assert not disagreements


def test_a_name_from_two_star_imports_is_not_one_type(tmp_path: Path) -> None:
    files = {
        "m1.py": "class Foo: ...\n",
        "m2.py": "class Foo: ...\n",
        "proto.py": "from typing import Protocol\nfrom m1 import *\nclass P(Protocol):\n    def m(self) -> Foo: ...\n",
        "impl.py": "from m2 import *\nclass K:\n    def m(self) -> Foo:\n        raise NotImplementedError\n",
        "probe.py": "from impl import K\nfrom proto import P\n_probe: P = K()\n",
    }
    assert _ty_rejections(tmp_path, files).get("probe.py", {}).get(3) == ["invalid-assignment"]
    star = parse("Foo", lambda name: NotFound("bound only through import *"))
    other = parse("Foo", lambda name: NotFound("bound only through import *"))
    assert assignable(star, other, WORLD).answer is Answer.UNDECIDED
    assert equivalent(star, other, WORLD).answer is Answer.UNDECIDED


def test_no_carries_the_pair_that_decided_it() -> None:
    verdict = assignable(parse("list[Ev]", resolve), parse("AsyncIterator[Ev]", resolve), WORLD)
    assert verdict.answer is Answer.NO
    assert verdict.sub is not None
    assert verdict.sup is not None
    assert (render(verdict.sub), render(verdict.sup)) == ("list[Ev]", "AsyncIterator[Ev]")
    inner = assignable(parse("str | None", resolve), parse("str", resolve), WORLD)
    assert inner.sub is not None
    assert inner.sup is not None
    assert (render(inner.sub), render(inner.sup)) == ("None", "str")


@pytest.mark.parametrize(
    ("a", "b", "expect"),
    [
        ("str", "str", "yes"),
        ("str", "Any", "gradual"),
        (None, "str", "gradual"),
        ("float", "int | float", "yes"),
        ("bool | int", "int", "yes"),
        ("Literal['x']", "str", "no"),
        ("str | None", "str", "no"),
        ("A", "B", "no"),
        ("ext.Thing", "ext.Other", "undecided"),
        ("Alias", "Alias", "yes"),
        ("Alias", "str", "undecided"),
    ],
)
def test_equivalent(a: str | None, b: str | None, expect: str) -> None:
    assert _answer(equivalent(parse(a, resolve), parse(b, resolve), WORLD)) == expect


@pytest.mark.parametrize(
    ("annotation", "term"),
    [
        (None, UNKNOWN),
        ("Any", ANY),
        ("None", NONE),
        ("'int'", Nominal("int", "builtin")),
        ("Optional['A']", union(Nominal("m:A", "repo"), NONE)),
        ("t.ClassVar[int]", Nominal("int", "builtin")),
        ("Final[str]", Nominal("str", "builtin")),
        ("tuple", Nominal("tuple", "builtin")),
        ("tuple[()]", FixedTuple(())),
        ("tuple[int, ...]", Nominal("tuple", "builtin", (Nominal("int", "builtin"),))),
        ("Literal['a', None]", union(LiteralValue("str", "a"), NONE)),
        ("Literal[Literal[1], b'x']", union(LiteralValue("int", 1), LiteralValue("bytes", b"x"))),
        ("Literal[True]", LiteralValue("bool", True)),
        ("Iterator[T]", Nominal("Iterator", "builtin", (TypeParam("m:T", "method"),))),
        ("ext.Thing[int]", Nominal("ext.Thing", "external", (Nominal("int", "builtin"),))),
        ("TD", Opaque("typeddict", "m:TD")),
        ("Star", Unresolved("Star", "")),
        ("f(x)", Unresolved("f(x)", "")),
        ("list[", Unresolved("list[", "")),
    ],
)
def test_parse(annotation: str | None, term: Term) -> None:
    assert parse(annotation, resolve) == term


def test_parse_scopes_type_parameters() -> None:
    assert parse("U", resolve, protocol_params=["U"]) == TypeParam("U", "protocol")
    assert parse("U", resolve, method_params=["U"]) == TypeParam("U", "method")
    assert parse("T", resolve, protocol_params=["T"]) == TypeParam("T", "protocol")
    assert parse("list[U]", resolve, class_params={"U": "int"}) == Nominal(
        "list", "builtin", (Nominal("int", "builtin"),)
    )
    assert parse("U", resolve, protocol_params=["U"], method_params=["U"]) == TypeParam("U", "method")
    assert isinstance(parse("U", resolve, protocol_params=["U"], class_members=["U"]), Unresolved)


def test_parse_keeps_why_a_name_is_unresolved() -> None:
    term = parse("Star", resolve)
    assert isinstance(term, Unresolved)
    assert term.reason == "the file binds it only through import *"
    bare = parse("Final", resolve)
    assert isinstance(bare, Unresolved)
    assert "assigned value" in bare.reason


@pytest.mark.parametrize(
    ("annotation", "text"),
    [
        ("list[Ev]", "list[Ev]"),
        ("Optional[Literal['b', 'a']]", "Literal['a', 'b'] | None"),
        ("Union[None, str, int]", "int | str | None"),
        ("tuple[int, ...]", "tuple[int, ...]"),
        ("tuple[()]", "tuple[()]"),
        ("Callable[[int, A], str]", "Callable[[int, A], str]"),
        ("builtins.bytearray", "bytearray"),
    ],
)
def test_render(annotation: str, text: str) -> None:
    def builtins_too(name: str) -> Resolution:
        return External(name) if name.startswith("builtins.") else resolve(name)

    assert render(parse(annotation, builtins_too)) == text
