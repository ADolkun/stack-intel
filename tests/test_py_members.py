"""Member shapes (``py_members``) and how the symbol index keeps them (``SymbolIndex.class_shape``)."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest
from fixture_repo import git_init

from stack_intel import fact_store, py_members, symbol_resolve, ts_bridge, ts_facts
from stack_intel.fact_store import CodeIdentity, FactStore
from stack_intel.problems import Problem
from stack_intel.protocol_match import ClassRec
from stack_intel.py_members import Attribute, ClassShape, Decorator, Function, Inferred, Member, Param, Property

pytestmark = pytest.mark.usefixtures("module_git")

LAYOUT = symbol_resolve.SymbolLayout("backend", None, ())


def shapes(source: str) -> dict[str, ClassShape]:
    return {shape.qualname: shape for shape in py_members.file_shapes(ast.parse(source), source).classes}


def members(source: str, cls: str = "C") -> dict[str, Member]:
    return shapes(source)[cls].members


def function(source: str, name: str, cls: str = "C") -> Function:
    found = members(source, cls)[name].function
    assert found is not None
    return found


def attribute(source: str, name: str, cls: str = "C") -> Attribute:
    found = members(source, cls)[name].attribute
    assert found is not None
    return found


def test_every_member_kind_and_binding() -> None:
    source = (
        "import functools\n"
        "from typing import ClassVar, Final\n"
        "class C:\n"
        "    plain: int\n"
        "    counter: ClassVar[int] = 0\n"
        "    LIMIT: Final = 3\n"
        "    def method(self): ...\n"
        "    @classmethod\n"
        "    def make(cls): ...\n"
        "    @staticmethod\n"
        "    def util(x): ...\n"
        "    def __new__(cls): ...\n"
        "    def __init_subclass__(cls): ...\n"
        "    @property\n"
        "    def read_only(self) -> str: ...\n"
        "    @property\n"
        "    def settable(self) -> int: ...\n"
        "    @settable.setter\n"
        "    def settable(self, value: int) -> None: ...\n"
        "    @functools.cached_property\n"
        "    def cached(self) -> bytes: ...\n"
        "    old = property(lambda self: 1, lambda self, v: None)\n"
        "    class Nested: ...\n"
    )
    found = members(source)
    assert {name: member.kind for name, member in found.items()} == {
        "plain": "attribute",
        "counter": "attribute",
        "LIMIT": "attribute",
        "method": "method",
        "make": "method",
        "util": "method",
        "__new__": "method",
        "__init_subclass__": "method",
        "read_only": "property",
        "settable": "property",
        "cached": "property",
        "old": "property",
        "Nested": "class",
    }
    bindings = {name: m.function.binding for name, m in found.items() if m.function is not None}
    assert bindings == {
        "method": "instance",
        "make": "classmethod",
        "util": "staticmethod",
        "__new__": "staticmethod",
        "__init_subclass__": "classmethod",
    }
    assert found["read_only"].property == Property(
        "str", settable=False, cached=False, decorators=(Decorator("property", "builtins.property"),)
    )
    assert found["settable"].property == Property(
        "int", settable=True, cached=False, decorators=(Decorator("property", "builtins.property"),)
    )
    assert (found["settable"].line, found["settable"].kind) == (17, "property"), "the getter's def line"
    cached = (Decorator("functools.cached_property", "functools.cached_property"),)
    assert found["cached"].property == Property("bytes", settable=False, cached=True, decorators=cached)
    assert found["old"].property == Property(None, settable=True, cached=False, decorators=())
    assert attribute(source, "plain") == Attribute("int", False, False, (), False)
    assert attribute(source, "counter") == Attribute("int", True, False, (Inferred("literal", "int"),), False)
    assert attribute(source, "LIMIT") == Attribute(None, False, True, (Inferred("literal", "int"),), False)


def test_overloads_describe_the_implementation_and_count() -> None:
    source = (
        "import typing as t\n"
        "class C:\n"
        "    @t.overload\n"
        "    def get(self, key: int) -> int: ...\n"
        "    @t.overload\n"
        "    def get(self, key: str) -> str: ...\n"
        "    def get(self, key): ...\n"
        "class OnlyOverloads:\n"
        "    @t.overload\n"
        "    def get(self, key: int) -> int: ...\n"
        "    @t.overload\n"
        "    def get(self, key: str) -> str: ...\n"
    )
    implemented = function(source, "get")
    assert (implemented.overloads, implemented.returns, implemented.decorators) == (2, None, ())
    stub = function(source, "get", "OnlyOverloads")
    assert (stub.overloads, stub.returns) == (2, "str")


def test_parameter_kinds_defaults_and_annotations() -> None:
    source = "class C:\n    def m(self, a, /, b: int = 1, *rest: str, c, d: 'Fwd' = None, **extra) -> list[int]: ...\n"
    found = function(source, "m")
    assert found.params == (
        Param("self", "positional_only", False, None),
        Param("a", "positional_only", False, None),
        Param("b", "positional_or_keyword", True, "int"),
        Param("rest", "var_positional", False, "str"),
        Param("c", "keyword_only", False, None),
        Param("d", "keyword_only", True, "'Fwd'"),
        Param("extra", "var_keyword", False, None),
    )
    assert found.returns == "list[int]"


@pytest.mark.parametrize(
    ("header", "kinds"),
    [
        (
            "def m(self, __a, __b, c)",
            ["positional_or_keyword", "positional_only", "positional_only", "positional_or_keyword"],
        ),
        ("def m(self, a, __b)", ["positional_or_keyword", "positional_or_keyword", "positional_or_keyword"]),
        ("def m(self, __dunder__)", ["positional_or_keyword", "positional_or_keyword"]),
        ("def m(self, __a, /, __b)", ["positional_only", "positional_only", "positional_or_keyword"]),
        ("@staticmethod\n    def m(__a, b)", ["positional_only", "positional_or_keyword"]),
        ("@classmethod\n    def m(cls, __a)", ["positional_or_keyword", "positional_only"]),
    ],
)
def test_legacy_double_underscore_parameters_are_positional_only(header: str, kinds: list[str]) -> None:
    found = function(f"class C:\n    {header}: ...\n", "m")
    assert [param.kind for param in found.params] == kinds


def test_async_and_generator_flags() -> None:
    source = (
        "class C:\n"
        "    def sync(self): return 1\n"
        "    async def coroutine(self): return 1\n"
        "    def generator(self):\n"
        "        yield 1\n"
        "    def delegates(self):\n"
        "        yield from range(3)\n"
        "    async def async_generator(self):\n"
        "        yield 1\n"
        "    async def nested_yield(self):\n"
        "        def inner():\n"
        "            yield 1\n"
        "        return inner\n"
    )
    flags = {
        name: (m.function.is_async, m.function.has_yield, m.function.generator, m.function.async_generator)
        for name, m in members(source).items()
        if m.function is not None
    }
    assert flags == {
        "sync": (False, False, False, False),
        "coroutine": (True, False, False, False),
        "generator": (False, True, True, False),
        "delegates": (False, True, True, False),
        "async_generator": (True, True, False, True),
        "nested_yield": (True, False, False, False),
    }


def test_decorators_resolve_through_the_modules_imports() -> None:
    source = (
        "import abc as a\n"
        "import os.path\n"
        "from functools import cached_property as cp, wraps\n"
        "from .deco import traced\n"
        "from . import hooks\n"
        "def local(f): return f\n"
        "@a.ABC.register\n"
        "class C:\n"
        "    @a.abstractmethod\n"
        "    def m(self): ...\n"
        "    @cp\n"
        "    def c(self) -> int: ...\n"
        "    @wraps(print)\n"
        "    @traced(level=1)\n"
        "    @hooks.on\n"
        "    @local\n"
        "    @os.path.join\n"
        "    @staticmethod\n"
        "    def s(): ...\n"
    )
    shape = shapes(source)["C"]
    assert shape.decorators == (Decorator("a.ABC.register", "abc.ABC.register"),)
    assert function(source, "m").decorators == (Decorator("a.abstractmethod", "abc.abstractmethod"),)
    assert shape.members["c"].property == Property(
        "int", settable=False, cached=True, decorators=(Decorator("cp", "functools.cached_property"),)
    )
    assert [(d.text, d.resolved) for d in function(source, "s").decorators] == [
        ("wraps(print)", "functools.wraps"),
        ("traced(level=1)", ".deco.traced"),
        ("hooks.on", ".hooks.on"),
        ("local", None),
        ("os.path.join", "os.path.join"),
        ("staticmethod", "builtins.staticmethod"),
    ]
    assert function(source, "s").binding == "staticmethod"


def test_a_module_that_rebinds_a_builtin_does_not_get_the_builtin() -> None:
    source = "def staticmethod(f): return f\nclass C:\n    @staticmethod\n    def m(self): ...\n"
    found = function(source, "m")
    assert (found.binding, found.decorators) == ("instance", (Decorator("staticmethod", None),))


def test_frozen_dataclass_and_named_tuple() -> None:
    source = (
        "import dataclasses\n"
        "from dataclasses import dataclass\n"
        "from collections import namedtuple\n"
        "from typing import NamedTuple\n"
        "@dataclass(frozen=True, slots=True)\n"
        "class Frozen:\n"
        "    x: int = 0\n"
        "@dataclasses.dataclass\n"
        "class Plain:\n"
        "    x: int = 0\n"
        "@dataclass(frozen=False)\n"
        "class Thawed: ...\n"
        "class Row(NamedTuple):\n"
        "    a: int\n"
        "class Old(namedtuple('Old', 'a b')): ...\n"
        "class Neither: ...\n"
    )
    found = {name: (s.dataclass, s.frozen, s.namedtuple) for name, s in shapes(source).items()}
    assert found == {
        "Frozen": (True, True, False),
        "Plain": (True, False, False),
        "Thawed": (True, False, False),
        "Row": (False, False, True),
        "Old": (False, False, True),
        "Neither": (False, False, False),
    }


def test_attribute_inference() -> None:
    source = (
        "class Thing: ...\n"
        "class C:\n"
        "    level = 3\n"
        "    label: str | None = None\n"
        "    def __init__(self, name: str, raw, *items: int, flag=False):\n"
        "        self.name = name\n"
        "        self.raw = raw\n"
        "        self.level = -1.5\n"
        "        self.thing = Thing()\n"
        "        self.alias = Thing\n"
        "        self.count: int = len(items)\n"
        "        self.data = b'x'\n"
        "        self.text = f'{name}'\n"
        "        self.pair = (1, 2)\n"
        "        self.left, self.right = 1, 2\n"
        "        self.total = 0\n"
        "        self.total += 1\n"
        "        self.flag = flag\n"
    )
    found = members(source)
    assert attribute(source, "level") == Attribute(
        None, False, False, (Inferred("literal", "int"), Inferred("literal", "float")), False
    )
    assert attribute(source, "label") == Attribute("str | None", False, False, (Inferred("literal", "None"),), False)
    inferred = {
        name: m.attribute.inferred for name, m in found.items() if m.attribute is not None and m.attribute.instance
    }
    assert inferred == {
        "name": (Inferred("parameter", "str"),),
        "raw": (Inferred("parameter", None),),
        "thing": (Inferred("call", "Thing"),),
        "alias": (Inferred("name", "Thing"),),
        "count": (Inferred("call", "len"),),
        "data": (Inferred("literal", "bytes"),),
        "text": (Inferred("literal", "str"),),
        "pair": (Inferred("other", None),),
        "left": (Inferred("other", None),),
        "right": (Inferred("other", None),),
        "total": (Inferred("literal", "int"), Inferred("other", None)),
        "flag": (Inferred("parameter", None),),
    }
    assert found["count"].attribute is not None
    assert found["count"].attribute.annotation == "int"
    assert found["name"].line == 6


@pytest.mark.parametrize(
    ("source", "params"),
    [
        ("from typing import Protocol, TypeVar\nT = TypeVar('T')\nclass C(Protocol[T]): ...\n", ("T",)),
        (
            "import typing\nK = typing.TypeVar('K')\nV = typing.TypeVar('V')\nclass C(typing.Generic[K, V]): ...\n",
            ("K", "V"),
        ),
        ("class C[T, *Ts, **P]: ...\n", ("T", "Ts", "P")),
        ("from typing import TypeVar\nT = TypeVar('T')\nclass C(dict[str, T]): ...\n", ("T",)),
        ("from typing import Protocol\nclass C(Protocol): ...\n", ()),
        ("from lib import T\nclass C(list[T]): ...\n", ()),
    ],
)
def test_type_parameters(source: str, params: tuple[str, ...]) -> None:
    assert shapes(source)["C"].type_params == params


def test_typed_dicts_and_enums_are_flagged_from_their_bases() -> None:
    source = (
        "import enum as e\n"
        "import typing_extensions as te\n"
        "from enum import IntEnum, StrEnum, Flag\n"
        "from typing import TypedDict\n"
        "class Row(TypedDict):\n"
        "    name: str\n"
        "class Wider(Row, total=False):\n"
        "    extra: int\n"
        "class Ext(te.TypedDict): ...\n"
        "class Color(e.Enum):\n"
        "    RED = 1\n"
        "class Level(IntEnum): ...\n"
        "class Name(StrEnum): ...\n"
        "class Bits(Flag): ...\n"
        "class Shade(Color): ...\n"
        "class Plain: ...\n"
    )
    found = {name: (s.typeddict, s.enum) for name, s in shapes(source).items()}
    assert found == {
        "Row": (True, False),
        "Wider": (True, False),
        "Ext": (True, False),
        "Color": (False, True),
        "Level": (False, True),
        "Name": (False, True),
        "Bits": (False, True),
        "Shade": (False, True),
        "Plain": (False, False),
    }


def test_star_imports_resolve_the_names_this_module_reads() -> None:
    source = (
        "from typing import *\n"
        "from dataclasses import *\n"
        "from mylib import *\n"
        "@dataclass(frozen=True)\n"
        "class C:\n"
        "    limit: ClassVar[int] = 1\n"
        "    @overload\n"
        "    def m(self, x: int) -> int: ...\n"
        "    def m(self, x): ...\n"
        "    @helper\n"
        "    def h(self): ...\n"
    )
    shape = shapes(source)["C"]
    assert (shape.dataclass, shape.frozen) == (True, True)
    assert attribute(source, "limit").classvar is True
    assert function(source, "m").overloads == 1
    assert function(source, "h").decorators == (Decorator("helper", None),)


def test_a_setter_through_the_base_class_is_a_property() -> None:
    source = (
        "class C(Base):\n"
        "    @Base.value.setter\n"
        "    def value(self, v: int) -> None: ...\n"
        "    @pkg.Base.other.getter\n"
        "    def other(self) -> int: ...\n"
    )
    found = members(source)
    assert found["value"].property == Property(
        None, settable=True, cached=False, decorators=(Decorator("Base.value.setter", None),)
    )
    assert found["other"].kind == "property"


def test_the_last_def_decides_between_property_and_method() -> None:
    source = (
        "from typing import overload\n"
        "class C:\n"
        "    @property\n"
        "    def y(self) -> int: ...\n"
        "    def y(self, z): ...\n"
        "    def p(self): ...\n"
        "    @property\n"
        "    def p(self) -> str: ...\n"
        "    @p.setter\n"
        "    def p(self, v): ...\n"
        "    @overload\n"
        "    def q(self) -> int: ...\n"
        "    @property\n"
        "    def q(self) -> int: ...\n"
        "    @overload\n"
        "    def q(self, a: int) -> int: ...\n"
        "    def q(self, a=0): ...\n"
    )
    found = members(source)
    assert (found["y"].kind, found["y"].line) == ("method", 5)
    assert found["p"].property is not None
    assert (found["p"].property.returns, found["p"].property.settable) == (
        "str",
        True,
    )
    q = function(source, "q")
    assert (q.overloads, [p.name for p in q.params]) == (1, ["self", "a"])


def test_a_property_stacked_on_another_decorator_keeps_it() -> None:
    source = "class C:\n    @classmethod\n    @property\n    def kind(cls) -> str: ...\n"
    found = members(source)["kind"].property
    assert found is not None
    assert [d.resolved for d in found.decorators] == ["builtins.classmethod", "builtins.property"]


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        ('"ClassVar[int]"', ("int", True, False)),
        ("'t.Final[str]'", ("str", False, True)),
        ('"Final"', (None, False, True)),
        ('"Optional[int]"', ("'Optional[int]'", False, False)),
        ('"not valid ["', ("'not valid ['", False, False)),
    ],
)
def test_string_annotations_are_read_for_their_qualifier(annotation: str, expected: tuple) -> None:
    source = f"import typing as t\nfrom typing import ClassVar, Final\nclass C:\n    a: {annotation} = 1\n"
    found = attribute(source, "a")
    assert (found.annotation, found.classvar, found.final) == expected


def test_nested_and_function_local_classes_get_shapes() -> None:
    source = (
        "class Outer:\n"
        "    if True:\n"
        "        class Inner:\n"
        "            def m(self): ...\n"
        "def factory():\n"
        "    class Local:\n"
        "        class Deeper: ...\n"
        "    return Local\n"
    )
    assert list(shapes(source)) == ["Outer", "Outer.Inner", "Local", "Local.Deeper"]


def test_the_fact_store_round_trips_every_shape() -> None:
    source = Path(py_members.__file__).read_text(encoding="utf-8")
    found = py_members.file_shapes(ast.parse(source), source)
    assert fact_store.decoder(py_members.FileShapes)(fact_store.encoder(py_members.FileShapes)(found)) == found


# ── The symbol index ─────────────────────────────────────────────────────

MIXED = (
    "import asyncio\n"
    "import typing as t\n"
    "from typing import TYPE_CHECKING, ClassVar\n"
    "\n"
    "\n"
    "class Base:\n"
    "    x: int = 0\n"
    "    y = z = 1\n"
    "    (p, [q, *r]) = 1, [2, 3]\n"
    "    type Alias = int\n"
    "    for loop_var in range(2):\n"
    "        LOOPED = loop_var\n"
    "    if TYPE_CHECKING:\n"
    "        def guarded(self): ...\n"
    "    else:\n"
    "        try:\n"
    "            import json\n"
    "        except ImportError:\n"
    "            json = None\n"
    "    match 1:\n"
    "        case 1:\n"
    "            def matched(self): ...\n"
    "    flag: ClassVar[bool]\n"
    "\n"
    "    def __init__(self, a):\n"
    "        self.a = a\n"
    "        self.b: int = 2\n"
    "        self.c, (self.d, *self.e) = 1, (2, 3)\n"
    "        for self.f in range(2):\n"
    "            pass\n"
    "        with open('x') as self.g:\n"
    "            pass\n"
    "        self.h += 1\n"
    "        [0 for self.i in range(2)]\n"
    "\n"
    "        def helper():\n"
    "            self.j = 1\n"
    "\n"
    "    @classmethod\n"
    "    def make(cls):\n"
    "        cls.registry = {}\n"
    "\n"
    "    @property\n"
    "    def prop(self): ...\n"
    "\n"
    "    @prop.setter\n"
    "    def prop(self, value):\n"
    "        self.k = value\n"
    "\n"
    "    class Inner:\n"
    "        def __init__(self):\n"
    "            self.inner_only = 1\n"
    "\n"
    "\n"
    "class Echo(asyncio.Protocol):\n"
    "    def data_received(self, data): ...\n"
    "\n"
    "\n"
    "class Listener(t.Protocol):\n"
    "    name: str\n"
    "\n"
    "    def __init__(self):\n"
    "        self.cache = {}\n"
    "\n"
    "    def data_received(self, data): ...\n"
    "\n"
    "\n"
    "def factory():\n"
    "    class Local(Base):\n"
    "        def __post_init__(self):\n"
    "            self.late = 1\n"
    "\n"
    "    return Local\n"
)


def store_at(path: Path) -> FactStore:
    return FactStore(path, identity=CodeIdentity("code", {}), imported={}, python="py")


def index_of(root: Path, files: dict[str, str], store: FactStore | None = None) -> symbol_resolve.SymbolIndex:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    return symbol_resolve.SymbolIndex(git_init(root), ts_facts.FactsCache(root, no_toolchain), LAYOUT, store=store)


def no_toolchain() -> ts_bridge.Toolchain:
    raise AssertionError("the layout has no frontend")


def class_records(index: symbol_resolve.SymbolIndex, problems: list[Problem]) -> list[ClassRec]:
    return index._class_table(index._python_files(problems)).records


def test_shapes_hold_exactly_the_names_class_records_hold(tmp_path: Path) -> None:
    index = index_of(tmp_path, {"backend/pkg/mixed.py": MIXED})
    problems: list[Problem] = []
    records = class_records(index, problems)
    assert [rec.qualname for rec in records] == ["Base", "Base.Inner", "Echo", "Listener", "Local"]
    for rec in records:
        shape = index.class_shape(rec, problems)
        assert shape is not None
        assert (shape.qualname, shape.line) == (rec.qualname, rec.line)
        assert set(shape.members) == set(rec.members), rec.qualname
    assert problems == []
    base = next(rec for rec in records if rec.qualname == "Base")
    assert {"a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "registry", "LOOPED", "Alias"} <= set(base.members)


def test_an_asyncio_protocol_subclass_is_no_protocol(tmp_path: Path) -> None:
    index = index_of(tmp_path, {"backend/pkg/mixed.py": MIXED})
    problems: list[Problem] = []
    protocols = {rec.qualname: rec.protocol for rec in class_records(index, problems)}
    assert protocols == {"Base": False, "Base.Inner": False, "Echo": False, "Listener": True, "Local": False}
    echo = [c for c in index.resolve("data_received", side="backend").candidates if c.container == "Echo"]
    assert [(c.protocol_method, [m.name for m in c.protocols]) for c in echo] == [(False, [])]


PROTOCOL_PATHS = {
    "backend/pkg/__init__.py": "",
    "backend/pkg/compat.py": "from typing_extensions import Protocol\n",
    "backend/pkg/hop.py": "from .compat import Protocol as Proto\n",
    "backend/pkg/starred.py": "from typing import *\n",
    "backend/pkg/aio.py": "from asyncio import *\n",
    "backend/pkg/own.py": "class Protocol: ...\n",
    "backend/pkg/classes.py": (
        "from typing import *\n"
        "import asyncio\n"
        "import typing as t\n"
        "from . import compat\n"
        "from .compat import Protocol as Reexported\n"
        "from .hop import Proto\n"
        "from .starred import Protocol as ViaStar\n"
        "from .aio import Protocol as AioViaStar\n"
        "from .own import Protocol as Own\n"
        "\n"
        "class Direct(t.Protocol): ...\n"
        "class Starred(Protocol): ...\n"
        "class OneHop(Reexported): ...\n"
        "class ModuleHop(compat.Protocol): ...\n"
        "class TwoHops(Proto): ...\n"
        "class StarHop(ViaStar): ...\n"
        "class Echo(asyncio.Protocol): ...\n"
        "class AioStar(AioViaStar): ...\n"
        "class InRepo(Own): ...\n"
        "class Sub(Direct): ...\n"
    ),
}


def test_a_protocol_is_recognised_through_imports_and_re_exports(tmp_path: Path) -> None:
    index = index_of(tmp_path, PROTOCOL_PATHS)
    protocols = {rec.qualname: rec.protocol for rec in class_records(index, []) if rec.file.endswith("classes.py")}
    assert protocols == {
        "Direct": True,
        "Starred": True,
        "OneHop": True,
        "ModuleHop": True,
        "TwoHops": True,
        "StarHop": True,
        "Echo": False,
        "AioStar": False,
        "InRepo": False,
        "Sub": False,
    }


def test_a_protocols_self_attributes_are_not_members_it_asks_for(tmp_path: Path) -> None:
    source = MIXED + "\n\nclass Sink:\n    name = 'x'\n\n    def data_received(self, data): ...\n"
    index = index_of(tmp_path, {"backend/pkg/mixed.py": source})
    sink = [c for c in index.resolve("data_received", side="backend").candidates if c.container == "Sink"]
    assert [[m.name for m in c.protocols] for c in sink] == [["Listener"]], "`cache` is assigned on self only"


def test_shapes_are_kept_in_the_fact_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = store_at(tmp_path / "facts.sqlite")
    built: list[str] = []
    real = symbol_resolve.file_shapes

    def counting(tree: ast.Module, text: str) -> py_members.FileShapes:
        built.append(text)
        return real(tree, text)

    monkeypatch.setattr(symbol_resolve, "file_shapes", counting)
    problems: list[Problem] = []
    first = index_of(tmp_path / "repo", {"backend/pkg/mixed.py": MIXED}, store)
    records = class_records(first, problems)
    cold = [first.class_shape(rec, problems) for rec in records]
    assert len(built) == 1, "one build per file, not per class"
    store.flush()
    second = symbol_resolve.SymbolIndex(tmp_path / "repo", first.facts, LAYOUT, store=store)
    warm = [second.class_shape(rec, problems) for rec in class_records(second, problems)]
    assert (warm, len(built), problems) == (cold, 1, [])


def test_a_file_changed_while_read_gives_no_shapes(tmp_path: Path) -> None:
    index = index_of(tmp_path, {"backend/pkg/mod.py": "class A:\n    def m(self): ...\n"})
    problems: list[Problem] = []
    (rec,) = class_records(index, problems)
    (tmp_path / "backend/pkg/mod.py").write_text("\n\nclass A:\n    def m(self): ...\n", encoding="utf-8")
    assert index.class_shape(rec, problems) is None
    assert [(p.kind, p.step, p.file) for p in problems] == [
        ("analysis_failed", "read member shapes", "backend/pkg/mod.py")
    ]
    assert "run the query again" in (problems[0].message or "")
    (moved,) = class_records(index, problems := [])
    shape = index.class_shape(moved, problems)
    assert (shape is not None and shape.line, problems) == (3, [])


def test_bytes_other_than_the_indexed_ones_give_no_shapes(tmp_path: Path) -> None:
    store = store_at(tmp_path / "facts.sqlite")
    index = index_of(tmp_path / "repo", {"backend/pkg/mod.py": "class A:\n    def m(self): return 1\n"}, store)
    problems: list[Problem] = []
    (rec,) = class_records(index, problems)
    (tmp_path / "repo/backend/pkg/mod.py").write_text("class A:\n    def m(self): yield 1\n", encoding="utf-8")
    assert index.class_shape(rec, problems) is None
    assert [p.step for p in problems] == ["read member shapes"]


def test_an_edit_that_keeps_classes_and_names_gives_no_shapes_without_a_store(tmp_path: Path) -> None:
    index = index_of(tmp_path, {"backend/pkg/mod.py": "class A:\n    def m(self, x): ...\n"})
    problems: list[Problem] = []
    (rec,) = class_records(index, problems)
    (tmp_path / "backend/pkg/mod.py").write_text("class A:\n    def m(self, x: int): ...\n", encoding="utf-8")
    assert index.class_shape(rec, problems) is None
    assert [p.step for p in problems] == ["read member shapes"]


def test_a_module_renamed_after_the_walk_still_gets_shapes(tmp_path: Path) -> None:
    index = index_of(tmp_path, {"tools/pkg/mod.py": "class A:\n    def m(self): ...\n"})
    problems: list[Problem] = []
    (rec,) = class_records(index, problems)
    (tmp_path / "tools/pkg/__init__.py").write_text("", encoding="utf-8")
    renamed = {entry.module for _, entry in index._python_files(problems)}
    assert (rec.module, renamed) == ("mod", {"pkg", "pkg.mod"}), "the walk reset the file's class records"
    shape = index.class_shape(rec, problems)
    assert (shape is not None and shape.qualname, problems) == ("A", [])


def test_a_renamed_member_is_a_change_too(tmp_path: Path) -> None:
    index = index_of(tmp_path, {"backend/pkg/mod.py": "class A:\n    def m(self): ...\n"})
    problems: list[Problem] = []
    (rec,) = class_records(index, problems)
    (tmp_path / "backend/pkg/mod.py").write_text("class A:\n    def n(self): ...\n", encoding="utf-8")
    assert index.class_shape(rec, problems) is None
    assert [p.kind for p in problems] == ["analysis_failed"]
