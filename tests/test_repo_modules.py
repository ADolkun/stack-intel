"""``repo_modules.RepoModules``: module constants followed across the import roots of a monorepo."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest
from fixture_repo import Clock, git_init, write

from stack_intel import code_paths, repo_modules, symbol_resolve, ts_facts
from stack_intel.backend_model import Located, Unknown
from stack_intel.py_values import ValueEvaluator

pytestmark = pytest.mark.usefixtures("module_git")

LAYOUT = symbol_resolve.SymbolLayout(None, None, ())
BILLING = "services/billing/src/billing"
API = "services/api/src/api"


def _repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        write(root / rel, textwrap.dedent(text).lstrip("\n"))
    return git_init(root)


def _modules(root: Path, clock: Clock | None = None) -> repo_modules.RepoModules:
    def no_toolchain() -> ts_facts.Toolchain:
        raise AssertionError("no TypeScript here")

    clock = clock or Clock()
    index = symbol_resolve.SymbolIndex(root, ts_facts.FactsCache(root, no_toolchain), LAYOUT, clock=clock)
    return repo_modules.RepoModules(index, clock=clock).load()


def _string(modules: repo_modules.RepoModules, module: str, source: str) -> str | Unknown:
    return ValueEvaluator(modules).string(Located(module, ast.parse(source, mode="eval").body, None))


def _monorepo(tmp_path: Path, routes: str, **extra: str) -> Path:
    return _repo(
        tmp_path,
        {
            f"{BILLING}/__init__.py": "from .consts import PREFIX as BILLING_PREFIX\n",
            f"{BILLING}/consts.py": 'PREFIX = "/billing"\nVERSION = "v2"\n',
            f"{API}/__init__.py": "",
            f"{API}/routes.py": routes,
            **extra,
        },
    )


@pytest.mark.parametrize(
    ("routes", "expr"),
    [
        ("from billing.consts import PREFIX\n", "PREFIX"),
        ("import billing.consts\n", "billing.consts.PREFIX + '/' + billing.consts.VERSION"),
        ("from billing import BILLING_PREFIX\n", "BILLING_PREFIX"),
        ("from billing.consts import *\n", "PREFIX"),
        ("from billing import *\n", "BILLING_PREFIX"),
        ("from . import other\n", "other.PATH"),
    ],
    ids=["cross_root_import", "module_attribute", "init_reexport", "star_import", "star_reexport", "relative"],
)
def test_constant_resolves_across_import_roots(tmp_path: Path, routes: str, expr: str) -> None:
    root = _monorepo(tmp_path, routes, **{f"{API}/other.py": "from billing.consts import PREFIX as PATH\n"})
    modules = _modules(root)
    expected = "/billing/v2" if "VERSION" in expr else "/billing"
    assert _string(modules, "api.routes", expr) == expected
    assert not modules.problems


@pytest.mark.parametrize(
    "patch",
    [
        'import billing.consts\nbilling.consts.PREFIX = "/other"\n',
        'from billing import consts\nconsts.PREFIX = "/other"\n',
        'import billing.consts as c\n\ndef setup():\n    setattr(c, "PREFIX", "/other")\n',
    ],
    ids=["module_attribute", "from_import", "setattr_in_function"],
)
def test_constant_rebound_from_another_module_is_unknown(tmp_path: Path, patch: str) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n", **{"tools/patch_prefix.py": patch})
    found = _string(_modules(root), "api.routes", "PREFIX")
    assert isinstance(found, Unknown)
    assert found.reason == "changed in place by another module"
    assert found.text == "billing.consts.PREFIX"


def test_module_that_does_not_spell_the_name_is_never_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _monorepo(
        tmp_path,
        "from billing.consts import PREFIX\n",
        **{
            f"{API}/unrelated.py": 'import billing.consts\nbilling.consts.VERSION = "v3"\n',
            "services/web/src/web/__init__.py": "NAME = 'web'\n",
        },
    )
    modules = _modules(root)
    parsed: list[str] = []
    parse = code_paths.parse_python

    def counting(source: str, filename: str = "<unknown>") -> ast.Module:
        parsed.append(filename)
        return parse(source, filename)

    monkeypatch.setattr(code_paths, "parse_python", counting)
    assert _string(modules, "api.routes", "PREFIX") == "/billing"
    assert sorted(set(parsed)) == [f"{API}/routes.py", f"{BILLING}/__init__.py", f"{BILLING}/consts.py"]


def test_module_name_two_files_share_is_not_read(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "a/src/shared/__init__.py": "",
            "a/src/shared/names.py": 'PREFIX = "/a"\n',
            "b/src/shared/__init__.py": "",
            "b/src/shared/names.py": 'PREFIX = "/b"\n',
            "app/src/app/__init__.py": "from shared.names import PREFIX\n",
        },
    )
    found = _string(_modules(root), "app", "PREFIX")
    assert isinstance(found, Unknown)
    assert found.reason.startswith("a module name 2 files share (a/src/shared/names.py, b/src/shared/names.py)")


def test_change_from_a_module_whose_name_two_files_share_is_seen(tmp_path: Path) -> None:
    root = _monorepo(
        tmp_path,
        "from billing.consts import PREFIX\n",
        **{
            "x/tests/conftest.py": 'import billing.consts\nbilling.consts.PREFIX = "/x"\n',
            "y/tests/conftest.py": "",
        },
    )
    found = _string(_modules(root), "api.routes", "PREFIX")
    assert isinstance(found, Unknown) and found.reason == "changed in place by another module"


def test_edited_module_is_read_again_and_others_are_kept(tmp_path: Path) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n")
    modules = _modules(root)
    assert _string(modules, "api.routes", "PREFIX") == "/billing"
    routes = modules.module("api.routes")
    write(root / BILLING / "consts.py", 'PREFIX = "/invoices"\n', mtime=2000)
    modules.load()
    assert _string(modules, "api.routes", "PREFIX") == "/invoices"
    assert modules.module("api.routes") is routes


def test_racy_file_is_checked_by_content(tmp_path: Path) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n")
    clock = Clock(1000 * 1_000_000_000)
    modules = _modules(root, clock)
    assert _string(modules, "api.routes", "PREFIX") == "/billing"
    write(root / BILLING / "consts.py", 'PREFIX = "/xxxxxxx"\n')
    modules.load()
    assert _string(modules, "api.routes", "PREFIX") == "/xxxxxxx"


def test_python_words_include_racy_files(tmp_path: Path) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n", **{"loose-script.py": "X = 1\n"})
    index = symbol_resolve.SymbolIndex(
        root, ts_facts.FactsCache(root, lambda: pytest.fail("no TypeScript")), LAYOUT, clock=Clock(1000 * 1_000_000_000)
    )
    found = {entry.source.rel: entry for entry in index.python_words([])}
    assert found[f"{BILLING}/consts.py"].module == "billing.consts"
    words = found[f"{BILLING}/consts.py"].words
    assert words is not None and "PREFIX" in words.words
    assert found["loose-script.py"].module is None
