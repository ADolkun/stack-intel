"""Identifier values, case-style placeholders and the dotted member fallback
(``doc_rules``, ``SymbolResolver``); and names the prose describes, or the
module qualifies, that resolve nowhere and never fail on that alone.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from test_doc_refs import build, refs

from stack_intel.doc_report import Reference
from stack_intel.doc_rules import is_camel_case, is_id_like


@pytest.mark.parametrize(
    ("part", "id_like"),
    [
        ("ABCD00112233445566", True),
        ("c0ffee12", True),
        ("0123456789abcdef0123456789abcdef", True),
        ("AB2024", True),
        ("InlineChartPanel", False),
        ("deadbeefcafe", False),
        ("AB136", False),
        ("QRSTfe12ab34cd5678", True),
        ("ISO8601Parser", False),
        ("Rfc3339Date", False),
        ("Base64Encoder", False),
        ("sha256", False),
        ("Base64Codec", False),
    ],
)
def test_an_identifier_value_is_a_hex_run_with_a_digit_or_four_digits_without_a_camel_case_word(
    part: str, id_like: bool
) -> None:
    assert is_id_like(part) == id_like


def test_an_identifier_value_is_not_camel_case_but_a_component_name_stays_one() -> None:
    assert not is_camel_case("ABCD00112233445566")
    assert is_camel_case("InlineChartPanel")


PKG = {
    "pkg/__init__.py": "from pkg.ids import classify\n",
    "pkg/ids.py": "def classify(ref):\n    return ref\n\n\nfor _name in ('a',):\n    LOOPED = _name\n",
    "pkg/sub/__init__.py": "",
    "pkg/sub/deep.py": "x = 1\n",
    "pkg/lazy.py": "def __getattr__(name):\n    return name\n",
    "pkg/writes.py": "globals()['made'] = 1\n",
    "pkg/state.py": "def setup():\n    global CLIENT\n    CLIENT = object()\n",
}


def _symbols(tmp_path: Path, markdown: str, **kw: Any) -> list[Reference]:
    return refs(build(tmp_path, {"docs/a.md": markdown, **kw.pop("docs", {}), **PKG}, **kw), kind="symbol")


def _status(tmp_path: Path, markdown: str, **kw: Any) -> dict[str, tuple[str, str | None]]:
    return {ref.text: (ref.status, ref.detail) for ref in _symbols(tmp_path, markdown, **kw)}


SYMBOLS = [
    {
        "name": "require_admin",
        "kind": "method",
        "container": "TeamContext",
        "file": "backend/app.py",
        "line": 41,
        "scope": "class",
    },
    {"name": "TeamContext", "kind": "class", "container": None, "file": "backend/app.py", "line": 40},
    {"name": "unit_count", "kind": "variable", "container": "Order", "file": "backend/app.py", "line": 50},
    {"name": "Order", "kind": "class", "container": None, "file": "backend/app.py", "line": 49},
    {
        "name": "segments",
        "kind": "variable",
        "container": "One",
        "file": "backend/app.py",
        "line": 60,
        "scope": "class",
    },
    {
        "name": "segments",
        "kind": "variable",
        "container": "Two",
        "file": "backend/app.py",
        "line": 70,
        "scope": "class",
    },
    {"name": "Status", "kind": "class", "container": None, "file": "backend/app.py", "line": 80},
]


def test_a_member_of_a_lower_case_value_resolves_through_the_index(tmp_path: Path) -> None:
    for row in SYMBOLS:
        row.setdefault("scope", "class" if row["container"] else "module")
    found = _status(
        tmp_path,
        "Call `ctx.require_admin()`, read `order.unit_count`, `doc.segments`, `ctx.unknown_call()` "
        "and `Status.require_admin`.\n",
        symbols=SYMBOLS,
    )
    assert found["ctx.require_admin()"] == ("ok", "a method require_admin is defined in backend/app.py:41")
    assert found["order.unit_count"] == ("ok", "a variable unit_count is defined in backend/app.py:50")
    assert found["doc.segments"][0] == "unresolved"
    assert found["ctx.unknown_call()"][0] == "unresolved"
    assert found["Status.require_admin"][0] != "ok"


STALE_MEMBERS = [
    {"name": "LineItem", "kind": "class", "container": "Order", "file": "backend/app.py", "line": 90, "scope": "class"},
    {
        "name": "ArrowLeft",
        "kind": "property",
        "container": "icons",
        "file": "web/icons.ts",
        "line": 3,
        "scope": "object",
    },
    {
        "name": "GetUser",
        "kind": "method",
        "container": "Service",
        "file": "backend/app.py",
        "line": 95,
        "scope": "class",
    },
]


def test_a_camel_case_or_jsx_member_of_a_value_is_left_to_the_tiers(tmp_path: Path) -> None:
    found = _status(
        tmp_path,
        "Read `oldorder.LineItem`, render `<oldicons.ArrowLeft />` and call `oldsvc.GetUser()`.\n",
        symbols=STALE_MEMBERS,
    )
    assert {text: status for text, (status, _) in found.items()} == {
        "oldorder.LineItem": "missing",
        "<oldicons.ArrowLeft />": "missing",
        "oldsvc.GetUser()": "missing",
    }


def test_an_identifier_value_is_skipped_and_a_component_name_is_still_a_symbol(tmp_path: Path) -> None:
    found = _status(
        tmp_path,
        "Preset `ABCD00112233445566`, preset `QRSTfe12ab34cd5678`, build `c0ffee12`, chart `InlineChartPanel`, "
        "parsers `ISO8601Parser`, `Rfc3339Date()` and `Base64Encoder`.\n",
    )
    for value in ("ABCD00112233445566", "QRSTfe12ab34cd5678", "c0ffee12"):
        assert found[value] == ("skipped", "looks like an identifier value")
    for name in ("InlineChartPanel", "ISO8601Parser", "Rfc3339Date()", "Base64Encoder"):
        assert found[name][0] == "missing"
    defined = _status(
        tmp_path / "defined",
        "Chart `InlineChartPanel`.\n",
        symbols=[{"name": "InlineChartPanel", "kind": "class", "container": None, "file": "backend/app.py"}],
    )
    assert defined["InlineChartPanel"][0] == "ok"


def test_a_declared_function_that_resolves_nowhere_is_not_failed_by_the_noun(tmp_path: Path) -> None:
    found = _status(tmp_path, "The `compute_totals` function sums the rows. Call `other_thing` first.\n")
    assert found["compute_totals"][0] == "unresolved"
    assert found["other_thing"][0] == "unresolved"


@pytest.mark.parametrize(
    "markdown",
    [
        "Set the `UPPER_SNAKE_CASE` environment variables.\n",
        "Register `DOMPurify's` hook: DOMPurify's `afterSanitize` hook runs last.\n",
        "Flask's `Config.DEBUG` setting turns on the debugger.\n",
        "Flask's `debug_mode` function turns on the debugger.\n",
        (
            "# Guide\n\n## Upstream\n\n```sh\ncurl https://api.example.com/v1/items\n```\n\n"
            "The `remote_compute` function runs there.\n"
        ),
        "The [vendor repo](https://github.com/vendor/tool): `vendor_helper` function does it.\n",
        "Name it in `PascalCase`, or `UPPER_SNAKE_CASE` for a constant.\n",
    ],
)
def test_the_prose_around_a_name_never_fails_it(tmp_path: Path, markdown: str) -> None:
    assert all(ref.status != "missing" for ref in _symbols(tmp_path, markdown))


def test_a_declared_function_in_an_agent_file_keeps_the_agent_file_rule(tmp_path: Path) -> None:
    config = replace(doc_config(), agent_files=frozenset({"AGENTS.md"}))
    report = build(tmp_path, {"AGENTS.md": "Call the `compute_totals` function first.\n", **PKG}, cfg=config)
    assert {ref.text: ref.status for ref in refs(report, "AGENTS.md", "symbol")} == {"compute_totals": "unresolved"}


REVIEWED = {
    "app/__init__.py": "from flask import Flask\n\napp = Flask(__name__)\n",
    "app/config.py": "class Config:\n    DEBUG = False\n",
    "app/db.py": "engine = None\n",
    "app/logger.py": "import logging\n\nlog = logging.getLogger('x')\n",
    "mods/__init__.py": "",
    "mods/alias.py": "type UserId = int\n",
    "mods/matched.py": (
        "import sys\n\nmatch sys.platform:\n    case 'win32':\n        def helper():\n            return 1\n"
    ),
    "mods/walrus.py": "import os\n\nif (HOME_DIR := os.environ.get('HOME')):\n    pass\n",
    "mods/comp.py": "DATA = [last := n for n in range(3)]\n",
    "mods/local.py": "locals()['made'] = 1\n",
    "mods/sysalias.py": "import sys as _sys\n\n_sys.modules[__name__].made = 1\n",
    "mods/fromsys.py": "from sys import modules\n\nsetattr(modules[__name__], 'made', 1)\n",
    "mods/builtin_exec.py": "import builtins\n\nbuiltins.exec('made = 1')\n",
    "mods/lazy_attach.py": (
        "import lazy_loader as lazy\n\n__getattr__, __dir__, __all__ = lazy.attach(__name__, submodules=['a'])\n"
    ),
    "mods/patched.py": "X = 1\n",
    "mods/patcher.py": "import mods.patched as target\n\ntarget.injected = 1\nsetattr(target, 'also_injected', 2)\n",
    "mods/fast.pyx": "def compute():\n    return 1\n",
    "mods/_native.c": "/* an extension module */\n",
    "mods/exc.py": (
        "try:\n    import ujson as json_impl\nexcept ImportError as import_error:\n    import json as json_impl\n"
    ),
}


@pytest.mark.parametrize(
    "text",
    [
        "app.config.from_prefixed_env",
        "app.config.from_envvar()",
        "app.db.session",
        "app.logger.warning",
        "mods.alias.UserId",
        "mods.matched.helper",
        "mods.walrus.HOME_DIR",
        "mods.comp.last",
        "mods.local.made",
        "mods.sysalias.made",
        "mods.fromsys.made",
        "mods.builtin_exec.made",
        "mods.lazy_attach.a",
        "mods.patched.injected",
        "mods.patched.also_injected",
        "mods.fast",
        "mods._native",
        "mods.exc.json_impl",
        "mods.exc.import_error",
        "mods.speedups",
        "pkg.ids.parse_ref",
        "mods.alias.__doc__",
        "mods.alias.__name__",
        "mods.alias.__file__",
        "mods.alias.__dict__",
        "mods.__path__",
        "mods.__version__",
    ],
)
def test_a_module_qualified_name_bound_in_ways_the_check_does_not_follow_never_fails(tmp_path: Path, text: str) -> None:
    found = {
        ref.text: ref.status
        for ref in refs(build(tmp_path, {"docs/a.md": f"See `{text}`.\n", **REVIEWED}), kind="symbol")
    }
    assert found[text] != "missing"
