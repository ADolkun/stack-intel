"""A small Python package with one file per navigation case, written into a git repository.

``total_price`` (a module function), ``Basket`` (a class), ``Basket.total`` (a method) and
``PricingError`` are the names asked about. ``SITES`` lists, per name, where each kind of site
is, as ``file: lines``; the golden tests compare whole answers against it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

FILES: dict[str, str] = {
    "shop/__init__.py": """\
from shop.pricing import total_price

__all__ = ["total_price"]
""",
    "shop/pricing.py": """\
class PricingError(Exception):
    pass


def total_price(items: list[int]) -> int:
    if not items:
        raise PricingError("nothing to price")
    return sum(items)


class Basket:
    def __init__(self) -> None:
        self.items: list[int] = []

    def total(self) -> int:
        return total_price(self.items)


class Ledger:
    def total(self) -> int:
        return 0
""",
    # An import under another name.
    "shop/alias_use.py": """\
from shop.pricing import total_price as price_of


def cheapest() -> int:
    return price_of([1])
""",
    # A re-export through the package's __init__.
    "shop/reexport_use.py": """\
from shop import total_price


def twice() -> int:
    return total_price([1]) + total_price([2])
""",
    # An import inside a function.
    "shop/local_import.py": """\
def later() -> int:
    from shop.pricing import total_price

    return total_price([3])
""",
    "shop/star_use.py": """\
from shop.pricing import *


def starred() -> int:
    return total_price([4])
""",
    # A nested scope binds the same name to something else.
    "shop/shadow.py": """\
def outer() -> int:
    def total_price(items: list[int]) -> int:
        return -1

    return total_price([5])
""",
    # A method of the same name as the module function.
    "shop/report.py": """\
class Report:
    def total_price(self) -> int:
        return 7


def summary(report: Report) -> int:
    return report.total_price()
""",
    # Nothing here can be resolved without running it.
    "shop/dynamic.py": """\
from shop import pricing


def by_name() -> int:
    return getattr(pricing, "total_price")([6])


def by_attribute(module) -> int:
    return module.total_price([7])
""",
    # A method on a typed receiver, and the same-named method of another class.
    "shop/typed.py": """\
from shop.pricing import Basket, Ledger


def checkout(basket: Basket) -> int:
    return basket.total()


def audit(ledger: Ledger) -> int:
    return ledger.total()
""",
    # A receiver that is one of two classes with the method.
    "shop/either.py": """\
from shop.pricing import Basket, Ledger


def either(holder: Basket | Ledger) -> int:
    return holder.total()
""",
    # A class as constructor, annotation, isinstance argument and except clause.
    "shop/classes.py": """\
from shop.pricing import Basket, PricingError


def build() -> Basket:
    return Basket()


def is_basket(value: object) -> bool:
    return isinstance(value, Basket)


def safe_total(basket: Basket) -> int:
    try:
        return basket.total()
    except PricingError:
        return 0
""",
    "shop/broken.py": """\
from shop.pricing import total_price

def unfinished(:
    return total_price([8])
""",
    "tests/conftest.py": """\
import pytest

from shop.pricing import Basket


@pytest.fixture
def basket():
    return Basket()
""",
    # The fixture gives the parameter no type, so the receiver's class is unknown.
    "tests/test_basket.py": """\
def test_an_empty_basket_is_free(basket):
    assert basket.total() == 0
""",
    "tests/test_patch.py": """\
from unittest import mock

from shop import pricing


def test_patched() -> None:
    # total_price is replaced for this test
    with mock.patch.object(pricing, "total_price") as patched:
        patched.return_value = 9
""",
    # An annotation written as a string.
    "shop/quoted.py": """\
from shop.pricing import Basket


def restock(basket: "Basket") -> "Basket":
    return basket
""",
}


CONFIG = ".stack-intel/config.toml"

# One small repository per group of cases; a test asks about the names of one group.
CASES: dict[str, dict[str, str | bytes]] = {
    # `version` is a variable, and a module of the same name.
    "module": {
        "pkg/__init__.py": "",
        "pkg/version.py": 'version = "1.0"\n',
        "pkg/by_module.py": "import pkg.version\nfrom pkg import version as module\n\nprint(module)\n",
        "pkg/by_name.py": "from pkg.version import version\n\nprint(version)\n",
    },
    # Names with more than one definition where they are used.
    "redefined": {
        "lib/__init__.py": "",
        "lib/redef.py": """\
def twice():
    return 1


first = twice()


def twice():
    return 2


second = twice()
""",
        "lib/fallback.py": """\
try:
    from json import loads
except ImportError:
    def loads(text):
        return text

loads("1")
""",
        "lib/a.py": "def helper():\n    return 'a'\n",
        "lib/b.py": "def helper():\n    return 'b'\n",
        "lib/star.py": "from lib.a import *\nfrom lib.b import *\n\nhelper()\n",
        "lib/shadow.py": """\
from lib.a import helper

before = helper()


def helper():
    return "local"


after = helper()
""",
        "lib/plain.py": "from lib.a import helper\n\nhelper()\n",
        "lib/overloads.py": """\
from typing import overload


@overload
def convert(value: int) -> int: ...
@overload
def convert(value: str) -> str: ...
def convert(value):
    return value


convert(1)
""",
    },
    # A stub beside its module, a stub that only uses a name, and a notebook.
    "stubs": {
        "lib/__init__.py": "",
        "lib/stubbed.py": "def stubbed(value):\n    return value\n\n\nclass Gadget:\n    pass\n",
        "lib/stubbed.pyi": "def stubbed(value: int) -> int: ...\n\nclass Gadget: ...\n",
        "lib/use_stub.py": "from lib.stubbed import stubbed\n\n\ndef caller() -> int:\n    return stubbed(1)\n",
        "lib/native.pyi": "from lib.stubbed import Gadget\n\ndef make() -> Gadget: ...\n",
        "notes/explore.ipynb": json.dumps(
            {
                "cells": [{"cell_type": "code", "source": ["from lib.stubbed import stubbed\n", "stubbed(2)\n"]}],
                "nbformat": 4,
            }
        ),
    },
    # Same-named methods: an override, a Protocol and its implementation, an unrelated class.
    "classes": {
        "app/__init__.py": "",
        "app/shapes.py": """\
from typing import Protocol


class Base:
    def step(self) -> int:
        return 1


class Child(Base):
    def step(self) -> int:
        return 2


class Runner(Protocol):
    def step(self) -> int: ...


def drive(base: Base, child: Child, runner: Runner) -> int:
    return base.step() + child.step() + runner.step()
""",
        "app/service.py": """\
class Service:
    def process(self, value):
        return value


def run(service: Service):
    return service.process(1)
""",
        "tests/helpers.py": "def process(value):\n    return value\n",
        "tests/test_service.py": """\
from tests.helpers import process


def test_it(service):
    assert process(1) == service.process(1)


def test_match(command):
    match command:
        case process:
            pass
""",
    },
    # One definition under several `def`s, and a function of the same name in another scope.
    "groups": {
        "lib/__init__.py": "",
        "lib/overloads.py": """\
import typing
from typing import overload


@overload
def convert(value: int) -> int: ...
@typing.overload
def convert(value: str) -> str: ...
def convert(value):
    return value


convert(1)
""",
        "lib/gauge.py": """\
class Gauge:
    @property
    def level(self) -> int:
        return 1

    @level.setter
    def level(self, value: int) -> None:
        pass


def read(gauge: Gauge) -> int:
    gauge.level = 3
    return gauge.level
""",
        "lib/local.py": """\
from lib.overloads import convert

first = convert(1)


def convert(value):
    return value


second = convert(2)
""",
    },
    # Python files that are not `*.py`, and a name written in another spelling of the same identifier.
    "spellings": {
        "pkg/__init__.py": "",
        "pkg/core.py": "def find(value=1):\n    return value\n",
        "pkg/gui.pyw": "from pkg.core import find\nfind()\n",
        "pkg/ligature.py": "from pkg.core import \ufb01nd\n\ufb01nd()\n",
        "bin/tool": "#!/usr/bin/env python3\nfrom pkg.core import find\nfind()\n",
        "bin/runner": "#!/usr/bin/env -S python3 -u\nfrom pkg.core import find\nfind()\n",
        "bin/shell": "#!/bin/sh\nfind . -name x\n",
        "NOTES": "find the notes here\n",
    },
    # Files that are not `*.py`, tokenize, and do not parse.
    "unparsed": {
        "pkg/__init__.py": "",
        "pkg/core.py": "def helper():\n    return 1\n",
        "pkg/gui.pyw": "from pkg.core import helper\nx = = helper()\n",
        "pkg/core.pyi": "def helper() -> int: ...\nx = = helper()\n",
        "bin/old": '#!/usr/bin/python2\nfrom pkg.core import helper\nprint "x", helper()\n',
    },
    # Decorators that are named `overload` and are not typing's.
    "lookalikes": {
        "lib/__init__.py": "",
        "lib/alias.py": """\
import typing as t
from typing_extensions import overload as ov


@ov
def conv(x: int) -> int: ...
@t.overload
def conv(x: str) -> str: ...
def conv(x):
    return x


conv(1)
""",
        "lib/fake.py": """\
def overload(fn):
    return fn


@overload
def twice(x):
    return 1


def twice(x):
    return 2


twice(1)
""",
        "lib/attribute.py": """\
class registry:
    @staticmethod
    def overload(fn):
        return fn


@registry.overload
def thrice(x):
    return 1


def thrice(x):
    return 2


thrice(1)
""",
        "lib/rebound.py": """\
import typing
from typing import overload

overload = typing = print


@overload
def once(x): ...
def once(x):
    return x


@typing.overload
def again(x): ...
def again(x):
    return x


once(1), again(1)
""",
    },
    # Files whose lines and columns a client and a server can count differently.
    "text": {
        "pkg/__init__.py": "",
        "pkg/core.py": "def widget(value=1):\n    return value\n",
        "pkg/bom.py": b"\xef\xbb\xbffrom pkg.core import widget; widget()\n",
        "pkg/old_mac.py": b"from pkg.core import widget\rwidget()\r",
        "pkg/crlf.py": b"from pkg.core import widget\r\n\r\nwidget()\r\n",
        "pkg/form_feed.py": b"from pkg.core import widget\n\x0c\nwidget()\n",
        "pkg/astral.py": 'from pkg.core import widget\ns = "\U0001f600"; widget()\n',
        "pkg/latin.py": b"# -*- coding: latin-1 -*-\nfrom pkg.core import widget\ns = 'caf\xe9'; widget()\n",
        "pkg/bad_utf8.py": b"from pkg.core import widget\ns = 'caf\xe9'\nwidget()\n",
        "outside/real.py": "from pkg.core import widget\nwidget()\n",
    },
}


def build(root: Path, files: Mapping[str, str | bytes] = FILES) -> Path:
    """Write ``files`` under ``root`` and make it a git work tree."""
    for rel, content in {CONFIG: "[docs]\n", **files}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def fake_engine(directory: Path, **spec: Any) -> list[str]:
    """The command of a ``fake_lsp.py`` server with ``spec``, written under ``directory``."""
    path = directory / f"fake-lsp-{len(list(directory.glob('fake-lsp-*.json')))}.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return [sys.executable, str(Path(__file__).with_name("fake_lsp.py")), str(path)]
