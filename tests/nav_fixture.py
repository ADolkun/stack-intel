"""A small Python package with one file per navigation case, written into a git repository.

``total_price`` (a module function), ``Basket`` (a class), ``Basket.total`` (a method) and
``PricingError`` are the names asked about. ``SITES`` lists, per name, where each kind of site
is, as ``file: lines``; the golden tests compare whole answers against it.
"""

from __future__ import annotations

import json
import subprocess
import sys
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
    ".stack-intel/config.toml": "[docs]\n",
}


def build(root: Path) -> Path:
    """Write the package under ``root`` and make it a git work tree."""
    for rel, text in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def fake_engine(directory: Path, **spec: Any) -> list[str]:
    """The command of a ``fake_lsp.py`` server with ``spec``, written under ``directory``."""
    path = directory / f"fake-lsp-{len(list(directory.glob('fake-lsp-*.json')))}.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return [sys.executable, str(Path(__file__).with_name("fake_lsp.py")), str(path)]
