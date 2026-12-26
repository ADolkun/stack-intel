"""Tests for py_values.ValueEvaluator: name resolution across modules, barrels and
star imports, and evaluation of strings, sequences and mappings.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path
from typing import Unpack

import pytest
from typing_extensions import TypedDict

from stack_intel.backend_model import Def, External, Located, ModuleRef, Unknown, Value
from stack_intel.module_changes import ImportCycles
from stack_intel.py_sources import PySources
from stack_intel.py_values import ESCAPED_REASON, IMPORT_CYCLE_REASON, ValueEvaluator


class EvaluatorOptions(TypedDict, total=False, closed=True):
    max_depth: int


def evaluator(tmp_path: Path, files: dict[str, str], **kwargs: Unpack[EvaluatorOptions]) -> ValueEvaluator:
    for rel, source in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    assert not any(p.is_diagnostic for p in sources.problems), sources.problems
    return ValueEvaluator(sources, **kwargs)


def kwarg(ev: ValueEvaluator, module: str, line: int, name: str) -> Located:
    """The ``name=`` keyword value of the call on ``line``, located at its statement."""
    mod = ev.sources.module(module)
    assert mod is not None
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Call) and node.lineno == line:
            for keyword in node.keywords:
                if keyword.arg == name:
                    return Located(module, keyword.value, ev.sources.scope(module).index_of(node))
    raise AssertionError(f"{module}:{line}: no call with {name}=")


def expr(ev: ValueEvaluator, module: str, source: str, at: int | None = None) -> Located:
    """Parse ``source`` as an expression used in ``module`` (at module end by default)."""
    return Located(module, ast.parse(source, mode="eval").body, at)


def reason(result: object) -> str:
    assert isinstance(result, Unknown), result
    return result.reason


def texts(locs: Unknown | tuple[Located, ...]) -> list[str]:
    assert not isinstance(locs, Unknown)
    return [ast.unparse(loc.node) for loc in locs]


BASE = {
    "pkg/__init__.py": "",
    "pkg/deps.py": """
        def verify_key(): ...
        def audit(): ...
        """,
}


def test_names_resolve_through_imports_aliases_and_barrels(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/api/__init__.py": "from .routes import router as api_router\n",
            "pkg/api/routes.py": "from fastapi import APIRouter\nrouter = APIRouter()\npublic = router\n",
            "pkg/main.py": """
                import fastapi
                from pkg.api import api_router
                from pkg import api
                import pkg.api.routes as routes_mod
                from pkg.api.routes import public
                """,
        },
    )
    [target] = ev.resolve_name("pkg.main", "api_router", None)
    assert isinstance(target, Value)
    assert target.loc.module == "pkg.api.routes"
    assert ast.unparse(target.loc.node) == "APIRouter()"
    assert ev.resolve_name("pkg.main", "api", None) == [ModuleRef("pkg.api")]
    assert ev.resolve_name("pkg.main", "routes_mod", None) == [ModuleRef("pkg.api.routes")]
    assert ev.resolve_name("pkg.main", "fastapi", None) == [External("fastapi")]
    # `public = router` is an alias: resolve_expr follows it to the call.
    [alias] = ev.resolve_expr(expr(ev, "pkg.main", "public"))
    assert isinstance(alias, Value)
    assert ast.unparse(alias.loc.node) == "APIRouter()"
    [via_module] = ev.resolve_expr(expr(ev, "pkg.main", "routes_mod.router"))
    assert via_module == alias
    [via_package] = ev.resolve_expr(expr(ev, "pkg.main", "api.routes.router"))
    assert via_package == alias
    assert ev.resolve_expr(expr(ev, "pkg.main", "fastapi.Depends")) == [External("fastapi.Depends")]


def test_from_package_import_submodule(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/routes/__init__.py": "from . import one\n",
            "pkg/routes/one.py": "router = 1\n",
            "pkg/routes/two.py": "router = 2\n",
            "pkg/main.py": "from pkg.routes import one, two\n",
        },
    )
    assert ev.resolve_name("pkg.routes", "one", None) == [ModuleRef("pkg.routes.one")]
    assert ev.resolve_name("pkg.main", "two", None) == [ModuleRef("pkg.routes.two")]
    [value] = ev.resolve_expr(expr(ev, "pkg.main", "one.router"))
    assert isinstance(value, Value)
    assert ast.unparse(value.loc.node) == "1"


def test_star_imports_follow_all_or_public_names(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/a.py": "__all__ = ['router']\nrouter = 'a'\nhidden = 'h'\n",
            "pkg/b.py": "other = 'b'\n_private = 'p'\n",
            "pkg/barrel.py": "from .a import *\nfrom .b import *\n",
        },
    )
    assert ev.string(expr(ev, "pkg.barrel", "router")) == "a"
    assert ev.string(expr(ev, "pkg.barrel", "other")) == "b"
    assert ev.resolve_name("pkg.barrel", "hidden", None) == [Unknown("unbound", "hidden")]
    assert ev.resolve_name("pkg.barrel", "_private", None) == [Unknown("unbound", "_private")]


def test_a_star_import_keeps_a_name_another_module_adds_to_all(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/a.py": "__all__ = []\nrouter = 'a'\n",
            "pkg/grow.py": "import pkg.a\npkg.a.__all__.append('router')\n",
            "pkg/barrel.py": "import pkg.grow\nfrom .a import *\n",
        },
    )
    assert ev.string(expr(ev, "pkg.barrel", "router")) == "a"


@pytest.mark.parametrize(("init", "count"), [("X = 1\n", 2), ('X = 1\n__all__ = ["X"]\n', 1)], ids=["no-all", "all"])
def test_a_star_import_of_a_package_without_all_may_bind_a_submodule(tmp_path: Path, init: str, count: int) -> None:
    """Python sets an imported submodule as an attribute of its package, and ``*`` without
    ``__all__`` binds every public attribute: ``deps`` may now be ``pkg.ns.deps``.
    """
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/legacy/__init__.py": "",
            "pkg/legacy/deps.py": "def check(): ...\n",
            "pkg/ns/__init__.py": init,
            "pkg/ns/deps.py": "def check(): ...\n",
            "pkg/main.py": "from pkg.legacy import deps\nimport pkg.ns.deps\nfrom pkg.ns import *\n",
        },
    )
    found = ev.resolve_name("pkg.main", "deps", None)
    assert ModuleRef("pkg.legacy.deps") in found
    assert len(found) == count
    if count == 2:
        assert ModuleRef("pkg.ns.deps") in found


def test_builtins_unbound_and_missing_names(tmp_path: Path) -> None:
    ev = evaluator(tmp_path, {**BASE, "pkg/m.py": "from pkg.deps import nope\nfrom os.path import join\n"})
    assert ev.resolve_name("pkg.m", "dict", None) == [External("builtins.dict")]
    assert ev.resolve_name("pkg.m", "missing", None) == [Unknown("unbound", "missing")]
    assert ev.resolve_name("pkg.m", "nope", None) == [Unknown("missing name", "pkg.deps.nope")]
    assert ev.resolve_name("pkg.m", "join", None) == [External("os.path.join")]


def test_defs_classes_members_instances_and_lambdas(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/svc.py": """
                class Base:
                    def inherited(self): ...
                class Svc(Base):
                    @staticmethod
                    def static_dep(): ...
                    def get_items(self): ...
                svc = Svc()
                checker = lambda: 1
                """,
        },
    )
    [svc_class] = ev.resolve_name("pkg.svc", "Svc", None)
    assert isinstance(svc_class, Def)
    assert svc_class.qualname == "Svc"
    [static] = ev.resolve_expr(expr(ev, "pkg.svc", "Svc.static_dep"))
    assert isinstance(static, Def)
    assert static.qualname == "Svc.static_dep"
    [bound] = ev.resolve_expr(expr(ev, "pkg.svc", "svc.get_items"))
    assert isinstance(bound, Def)
    assert bound.qualname == "Svc.get_items"
    [inherited] = ev.resolve_expr(expr(ev, "pkg.svc", "Svc.inherited"))
    assert isinstance(inherited, Def)
    assert inherited.qualname == "Base.inherited"
    [lam] = ev.resolve_expr(expr(ev, "pkg.svc", "checker"))
    assert isinstance(lam, Def)
    assert lam.qualname == "<lambda>@L8"


def test_a_use_resolves_to_the_binding_live_at_its_position(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": """
                from fastapi import APIRouter
                PREFIX = "/old"
                router = APIRouter(prefix=PREFIX)
                PREFIX = "/new"
                late = APIRouter(prefix=PREFIX)
                """,
        },
    )
    assert ev.string(kwarg(ev, "pkg.m", 3, "prefix")) == "/old"
    assert ev.string(kwarg(ev, "pkg.m", 5, "prefix")) == "/new"
    assert ev.string(expr(ev, "pkg.m", "PREFIX")) == "/new"


def test_conditional_bindings_with_different_values_are_ambiguous(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": """
                import os
                if os.environ.get("BETA"):
                    P = "/beta"
                else:
                    P = "/stable"
                if os.environ.get("X"):
                    Q = "/same"
                else:
                    Q = "/same"
                """,
        },
    )
    assert len(ev.resolve_name("pkg.m", "P", None)) == 2
    assert reason(ev.string(expr(ev, "pkg.m", "P"))) == "ambiguous"
    assert ev.string(expr(ev, "pkg.m", "Q")) == "/same"


def test_cycles_and_depth_give_unknown(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/a.py": "from pkg.b import X\n",
            "pkg/b.py": "from pkg.a import X\n",
            "pkg/chain.py": "A0 = '/end'\n" + "".join(f"A{i} = A{i - 1}\n" for i in range(1, 40)),
        },
        max_depth=8,
    )
    assert ev.resolve_name("pkg.a", "X", None) == [Unknown("cycle", "X")]
    assert ev.string(expr(ev, "pkg.chain", "A3")) == "/end"
    result = ev.string(expr(ev, "pkg.chain", "A39"))
    assert isinstance(result, Unknown)
    assert result.reason == "depth"


def test_a_type_alias_is_its_own_value_locally_and_across_imports(tmp_path: Path) -> None:
    """A PEP 695 alias name holds a TypeAliasType at runtime, so resolution stops
    at the ``type`` statement instead of following the aliased expression; an
    alias of an alias stays two separate aliases even when it is imported.
    """
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/types.py": """
                PREFIX = "/p"
                type Inner = PREFIX
                type Outer = Inner
                """,
            "pkg/main.py": "from pkg.types import Outer, Inner\nAlias = Outer\n",
        },
    )
    for module, name, alias in (
        ("pkg.types", "Outer", "Outer"),
        ("pkg.main", "Outer", "Outer"),
        ("pkg.main", "Inner", "Inner"),
        ("pkg.main", "Alias", "Outer"),
    ):
        [target] = ev.resolve_expr(expr(ev, module, name))
        assert isinstance(target, Value), (module, name)
        assert target.loc.module == "pkg.types", (module, name)
        assert isinstance(target.loc.node, ast.TypeAlias), (module, name)
        assert target.loc.node.name.id == alias, (module, name)
    # The aliased value is never read as the alias's own value.
    assert isinstance(ev.string(expr(ev, "pkg.main", "Inner")), Unknown)


def test_strings_from_constants_fstrings_and_concatenation(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/paths.py": "API = '/api'\nfrom typing import Final\nVERSION: Final = 'v9'\n",
            "pkg/m.py": """
                from pkg.paths import API, VERSION
                from pkg import paths
                _PREFIX = "/a"
                COUNT = 3
                """,
        },
    )
    assert ev.string(expr(ev, "pkg.m", "_PREFIX")) == "/a"
    assert ev.string(expr(ev, "pkg.m", "API + '/x'")) == "/api/x"
    assert ev.string(expr(ev, "pkg.m", "f'{API}/{VERSION}'")) == "/api/v9"
    assert ev.string(expr(ev, "pkg.m", "paths.API")) == "/api"
    assert ev.string(expr(ev, "pkg.m", "'/x' + '/y'")) == "/x/y"
    assert reason(ev.string(expr(ev, "pkg.m", "f'{API!r}'"))) == "formatted value"
    assert reason(ev.string(expr(ev, "pkg.m", "COUNT"))) == "not a string"
    assert reason(ev.string(expr(ev, "pkg.m", "get_path()"))) == "not a string"
    assert reason(ev.string(expr(ev, "pkg.m", "UNDEFINED"))) == "unbound"


def test_sequences_from_literals_names_concatenation_and_starred(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": """
                from fastapi import Depends
                from pkg.deps import verify_key, audit
                COMMON = [Depends(verify_key)]
                BASE = (Depends(audit),)
                MORE = COMMON + [Depends(audit)]
                """,
        },
    )
    assert texts(ev.sequence(expr(ev, "pkg.m", "COMMON"))) == ["Depends(verify_key)"]
    assert texts(ev.sequence(expr(ev, "pkg.m", "MORE"))) == ["Depends(verify_key)", "Depends(audit)"]
    assert texts(ev.sequence(expr(ev, "pkg.m", "[*BASE, *COMMON, Depends(x)]"))) == [
        "Depends(audit)",
        "Depends(verify_key)",
        "Depends(x)",
    ]
    elements = ev.sequence(expr(ev, "pkg.m", "COMMON"))
    assert not isinstance(elements, Unknown)
    [element] = elements
    # Elements keep where they were written, so their names resolve there.
    assert element.module == "pkg.m"
    assert element.at == 2
    assert reason(ev.sequence(expr(ev, "pkg.m", "make()"))) == "not a sequence"


def test_mappings_for_kwargs(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": """
                from fastapi import Depends
                from pkg.deps import verify_key
                MOUNT = dict(prefix="/kw", dependencies=[Depends(verify_key)])
                EXTRA = {**dict(prefix="/kw"), "tags": ["t"]}
                SHARED = dict(prefix="/kw")
                COPY = {**SHARED}
                """,
        },
    )
    mount = ev.mapping(expr(ev, "pkg.m", "MOUNT"))
    assert not isinstance(mount, Unknown)
    assert sorted(mount) == ["dependencies", "prefix"]
    assert ev.string(mount["prefix"]) == "/kw"
    assert texts(ev.sequence(mount["dependencies"])) == ["Depends(verify_key)"]
    extra = ev.mapping(expr(ev, "pkg.m", "EXTRA"))
    assert not isinstance(extra, Unknown)
    assert sorted(extra) == ["prefix", "tags"]
    # A copy shares the values, so a change through COPY may change SHARED's.
    assert reason(ev.mapping(expr(ev, "pkg.m", "SHARED"))) == ESCAPED_REASON
    assert reason(ev.mapping(expr(ev, "pkg.m", "{KEY: 1}"))) == "non-string key"
    assert reason(ev.mapping(expr(ev, "pkg.m", "build()"))) == "not a mapping"


@pytest.mark.parametrize("source", ["[1, 2]", "'/x'"])
def test_other_expressions_resolve_to_their_own_value(tmp_path: Path, source: str) -> None:
    ev = evaluator(tmp_path, {**BASE})
    loc = expr(ev, "pkg.deps", source)
    assert ev.resolve_expr(loc) == [Value(loc)]


def test_a_value_changed_in_place_has_no_value(tmp_path: Path) -> None:
    """``X.append(...)``, ``X[k] = v`` or ``X.attr = v`` before a use, inside a
    function, or from another module, leaves the evaluator without a value; a
    change after the use does not.
    """
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": """
                from fastapi import Depends
                from pkg.deps import verify_key, audit
                COMMON = [Depends(verify_key)]
                COMMON.append(Depends(audit))
                OPTS = {"prefix": "/a"}
                OPTS["prefix"] = "/b"
                LATER = "/later"
                use = LATER
                LATER_LIST = ["/x"]
                def grow():
                    LATER_LIST.append("/y")
                PREFIX = "/p"
                """,
            "pkg/other.py": "from pkg.m import PREFIX\nimport pkg.m\npkg.m.LATER = '/z'\n",
        },
    )
    assert ev.sequence(expr(ev, "pkg.m", "COMMON")) == Unknown("changed in place", "COMMON")
    assert ev.mapping(expr(ev, "pkg.m", "OPTS")) == Unknown("changed in place", "OPTS")
    assert ev.sequence(expr(ev, "pkg.m", "LATER_LIST")) == Unknown("changed in place", "LATER_LIST")
    assert ev.string(expr(ev, "pkg.m", "LATER")) == Unknown(
        "changed in place by another module (pkg/other.py:3)", "pkg.m.LATER"
    )
    assert ev.string(expr(ev, "pkg.m", "PREFIX")) == "/p"
    # Name resolution itself is unchanged: routers and dependencies still resolve.
    assert [type(t).__name__ for t in ev.resolve_name("pkg.m", "COMMON", None)] == ["Value"]


REBOUND = {
    **BASE,
    "pkg/m.py": 'PREFIX = "/p"\nOTHER = "/o"\n\n\ndef helper(): ...\n',
    "pkg/other.py": 'PREFIX = "/q"\n\n\ndef helper(): ...\n',
    "pkg/api/__init__.py": "from pkg import m as c\n",
    "pkg/routes.py": "from pkg.m import PREFIX\n",
}


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (
            'import pkg.m\nvars(pkg.m)["PREFIX"] = "/x"\n',
            "handed on by another module (pkg/patch.py:2)",
        ),
        ('import pkg.other\nvars(pkg.other)["PREFIX"] = "/x"\n', None),
        (
            'import sys\nsys.modules["pkg.m"].PREFIX = "/x"\n',
            "looked up by name by another module (pkg/patch.py:2)",
        ),
        ('import sys\nsys.modules["pkg.m"].OTHER = "/x"\n', None),
        (
            'import pkg.m\n\ndef setup(mod):\n    mod.PREFIX = "/x"\n\nsetup(pkg.m)\n',
            "handed on by another module (pkg/patch.py:6)",
        ),
        ('import pkg.other\n\ndef setup(mod):\n    mod.PREFIX = "/x"\n\nsetup(pkg.other)\n', None),
        (
            'from pkg import m as alias\nalias.PREFIX = "/x"\n',
            "changed in place by another module (pkg/patch.py:2)",
        ),
        (
            'import pkg.m as alias\nalias.PREFIX = "/x"\n',
            "changed in place by another module (pkg/patch.py:2)",
        ),
        (
            'import pkg.api\npkg.api.c.PREFIX = "/x"\n',
            "changed in place by another module (pkg/patch.py:2)",
        ),
        ('from pkg import m as alias\nalias.OTHER = "/x"\n', None),
        ('import pkg.m\nsetattr(pkg.m, "PREFIX", "/x")\n', "changed in place by another module (pkg/patch.py:2)"),
        ('import pkg.other\nsetattr(pkg.other, "PREFIX", "/x")\n', None),
        (
            'import importlib\nimportlib.import_module("pkg.m").PREFIX = "/x"\n',
            "looked up by name by another module (pkg/patch.py:2)",
        ),
        ('import importlib\nimportlib.import_module("pkg.m").OTHER = "/x"\n', None),
        ("import pkg.m\ndel pkg.m.PREFIX\n", "changed in place by another module (pkg/patch.py:2)"),
        ("import pkg.m\ndel pkg.m.OTHER\n", None),
        ('import pkg.m\npkg.m.PREFIX += "/x"\n', "changed in place by another module (pkg/patch.py:2)"),
        ('import pkg.m\npkg.m.OTHER += "/x"\n', None),
        (
            'def setup():\n    import pkg.m\n    pkg.m.PREFIX = "/x"\n',
            "changed in place by another module (pkg/patch.py:3)",
        ),
        (
            'def setup():\n    from pkg import m as q\n    q.PREFIX = "/x"\n',
            "changed in place by another module (pkg/patch.py:3)",
        ),
        (
            "def setup():\n    import pkg.m\n    register(pkg.m)\n",
            "handed on by another module (pkg/patch.py:3)",
        ),
        ('def setup():\n    import pkg.other\n    pkg.other.PREFIX = "/x"\n', None),
        ('def setup():\n    from pkg import m as q\n    q.OTHER = "/x"\n', None),
        ('import pkg.m\npkg.m.__dict__["PREFIX"] = "/x"\n', "changed in place by another module (pkg/patch.py:2)"),
        ('import pkg.m\npkg.m.__dict__.update(PREFIX="/x")\n', "changed in place by another module (pkg/patch.py:2)"),
        ("import pkg.m\nregister(pkg.m.__dict__)\n", "handed on by another module (pkg/patch.py:2)"),
        ('import pkg.other\npkg.other.__dict__["PREFIX"] = "/x"\n', None),
        (
            'from pkg.m import helper\nhelper.__globals__["PREFIX"] = "/x"\n',
            "changed in place by another module (pkg/patch.py:2)",
        ),
        ('from pkg.m import helper\nhelper.__globals__["OTHER"] = "/x"\n', None),
    ],
    ids=[
        "vars",
        "vars_of_another_module",
        "sys_modules",
        "sys_modules_another_name",
        "module_passed_to_a_function",
        "another_module_passed_to_a_function",
        "from_import_under_another_name",
        "import_under_another_name",
        "package_reexport",
        "alias_another_name",
        "setattr",
        "setattr_on_another_module",
        "import_module",
        "import_module_another_name",
        "del",
        "del_another_name",
        "augmented_assign",
        "augmented_assign_another_name",
        "function_local_import",
        "function_local_from_import",
        "function_local_import_handed_on",
        "function_local_import_of_another_module",
        "function_local_import_another_name",
        "dunder_dict_item",
        "dunder_dict_update",
        "dunder_dict_handed_on",
        "dunder_dict_of_another_module",
        "function_globals",
        "function_globals_another_name",
    ],
)
def test_a_constant_rebound_out_of_sight_has_no_value(tmp_path: Path, patch: str, reason: str | None) -> None:
    ev = evaluator(tmp_path, {**REBOUND, "pkg/patch.py": patch})
    found = ev.string(expr(ev, "pkg.routes", "PREFIX"))
    if reason is None:
        assert found == "/p"
    else:
        assert isinstance(found, Unknown)
        assert found.reason == reason


PATCH = 'import pkg.m\npkg.m.PREFIX = "/x"\n'
E2E = {"pkg/e2e/__init__.py": "", "pkg/e2e/patch.py": PATCH}


@pytest.mark.parametrize(
    ("files", "proven"),
    [
        ({"pkg/patch_test.py": PATCH}, True),
        (E2E, True),
        ({"pkg/patch_test.py": PATCH, "pkg/helpers_test.py": "from . import patch_test\n"}, True),
        ({"pkg/patch_test.py": PATCH, "pkg/app.py": "import pkg.patch_test\n"}, False),
        ({**E2E, "pkg/app.py": "def start():\n    from pkg.e2e import patch\n"}, False),
        (
            {
                "pkg/patch_test.py": PATCH,
                "pkg/helpers_test.py": "from . import patch_test\n",
                "pkg/app.py": "from .helpers_test import x\n",
            },
            False,
        ),
    ],
    ids=["unimported", "unimported_directory", "imported_by_tests", "imported", "imported_lazily", "through_a_test"],
)
def test_a_test_file_changes_a_constant_only_when_the_app_imports_it(
    tmp_path: Path, files: dict[str, str], proven: bool
) -> None:
    ev = evaluator(tmp_path, {**REBOUND, **files})
    assert (ev.string(expr(ev, "pkg.routes", "PREFIX")) == "/p") == proven


def test_a_test_file_reads_what_it_changed(tmp_path: Path) -> None:
    ev = evaluator(tmp_path, {**REBOUND, "pkg/patch_test.py": PATCH + "URL = pkg.m.PREFIX\n"})
    assert ev.string(expr(ev, "pkg.routes", "PREFIX")) == "/p"
    assert isinstance(ev.string(expr(ev, "pkg.patch_test", "URL")), Unknown)
    assert ev.string(expr(ev, "pkg.routes", "PREFIX")) == "/p"


@pytest.mark.parametrize(
    ("patch", "changed"),
    [
        ('from pkg.barrel import KW\nKW["name"] = "y"\n', True),
        ('from pkg.barrel import OTHER\nOTHER["name"] = "y"\n', False),
    ],
    ids=["the_container", "another_container"],
)
def test_a_container_changed_through_a_star_reexport_has_no_value(tmp_path: Path, patch: str, changed: bool) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": 'KW = {"name": "x"}\n',
            "pkg/n.py": 'OTHER = {"name": "x"}\n',
            "pkg/barrel.py": "from pkg.m import *\nfrom pkg.n import *\n",
            "pkg/patch.py": patch,
        },
    )
    found = ev.mapping(expr(ev, "pkg.m", "KW"))
    if changed:
        assert found == Unknown("changed in place by another module (pkg/patch.py:2)", "pkg.m.KW")
    else:
        assert not isinstance(found, Unknown)


A_REBINDS = 'PREFIX = "/one"\nimport pkg.b\nPREFIX = "/two"\n'
FROM_A = "from pkg.a import PREFIX\nuse = PREFIX\n"


@pytest.mark.parametrize(
    ("files", "reader", "cycle"),
    [
        ({"a": A_REBINDS, "b": FROM_A}, "pkg.b", True),
        ({"a": A_REBINDS, "b": "import pkg.a\nuse = pkg.a.PREFIX\n"}, "pkg.b", True),
        ({"a": A_REBINDS, "b": "from pkg.a import *\nuse = PREFIX\n"}, "pkg.b", True),
        (
            {"a": 'PREFIX = "/one"\n\ndef load():\n    import pkg.b\n\nload()\nPREFIX = "/two"\n', "b": FROM_A},
            "pkg.b",
            True,
        ),
        ({"a": 'PREFIX = "/one"\nimport pkg.c\nPREFIX = "/two"\n', "b": FROM_A}, "pkg.b", False),
        ({"a": 'import pkg.b\nPREFIX = "/two"\n', "b": FROM_A}, "pkg.b", False),
        (
            {"base": 'PREFIX = "/one"\n', "a": 'from pkg.base import *\nimport pkg.b\nPREFIX = "/two"\n', "b": FROM_A},
            "pkg.b",
            True,
        ),
        (
            {"base": 'PREFIX = "/one"\n', "a": 'from pkg.base import *\nimport pkg.c\nPREFIX = "/two"\n', "b": FROM_A},
            "pkg.b",
            False,
        ),
        (
            {"a": A_REBINDS, "b": "import pkg.a\n\nclass Cfg:\n    P = pkg.a.PREFIX\n\nuse = Cfg.P\n"},
            "pkg.b",
            True,
        ),
        (
            {
                "a": A_REBINDS.replace("pkg.b", "pkg.c"),
                "b": "import pkg.a\n\nclass Cfg:\n    P = pkg.a.PREFIX\n\nuse = Cfg.P\n",
            },
            "pkg.b",
            False,
        ),
        (
            {
                "a": 'PREFIX = "/one"\nimport importlib\nimportlib.import_module("pkg.b")\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            True,
        ),
        (
            {
                "a": 'PREFIX = "/one"\nimport importlib\nimportlib.import_module(".b", "pkg")\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            True,
        ),
        (
            {"a": 'PREFIX = "/one"\n__import__("pkg.b")\nPREFIX = "/two"\n', "b": FROM_A},
            "pkg.b",
            True,
        ),
        (
            {
                "a": 'PREFIX = "/one"\nimport importlib\nimportlib.import_module(NAME)\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            False,
        ),
        (
            {
                "a": (
                    'from typing import TYPE_CHECKING\nPREFIX = "/one"\nif TYPE_CHECKING:\n    import pkg.b\n'
                    'PREFIX = "/two"\n'
                ),
                "b": FROM_A,
            },
            "pkg.b",
            False,
        ),
        ({"a": 'PREFIX = "/one"\nimport pkg.c\nPREFIX = "/two"\n', "c": "import pkg.b\n", "b": FROM_A}, "pkg.b", True),
        (
            {"a": 'PREFIX = "/one"\nimport pkg.c\nPREFIX = "/two"\n', "c": "import pkg.b\n", "b": FROM_A, "d": FROM_A},
            "pkg.d",
            False,
        ),
        (
            {
                "base": '__all__ = ["OTHER"]\nOTHER = "/o"\nPREFIX = "/one"\n',
                "a": 'from pkg.base import *\nimport pkg.b\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            False,
        ),
        (
            {
                "base": '__all__ = ["PREFIX"]\nPREFIX = "/one"\n',
                "a": 'from pkg.base import *\nimport pkg.b\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            True,
        ),
        (
            {
                "base/__init__": 'OTHER = "/o"\n',
                "base/PREFIX": "",
                "a": 'from pkg.base import *\nimport pkg.b\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            True,
        ),
        (
            {
                "base/__init__": '__all__ = ["OTHER"]\nOTHER = "/o"\n',
                "base/PREFIX": "",
                "a": 'from pkg.base import *\nimport pkg.b\nPREFIX = "/two"\n',
                "b": FROM_A,
            },
            "pkg.b",
            False,
        ),
    ],
    ids=[
        "from_import",
        "module_attribute",
        "star_import_reader",
        "import_in_a_function",
        "no_cycle",
        "bound_once",
        "star_import_before_the_binding",
        "star_import_before_the_binding_no_cycle",
        "class_body",
        "class_body_no_cycle",
        "import_module_literal",
        "import_module_relative",
        "dunder_import_literal",
        "import_module_computed",
        "type_checking_import",
        "three_module_cycle",
        "tail_outside_the_cycle",
        "star_whose_exports_lack_the_name",
        "star_whose_exports_hold_the_name",
        "star_of_a_package_with_a_submodule_of_the_name",
        "star_of_a_package_whose_all_lacks_the_submodule",
    ],
)
def test_a_name_rebound_around_an_import_cycle_has_no_value(
    tmp_path: Path, files: dict[str, str], reader: str, cycle: bool
) -> None:
    modules = {"c": "", **files}
    ev = evaluator(tmp_path, {**BASE, **{f"pkg/{name}.py": text for name, text in modules.items()}})
    found = ev.string(expr(ev, reader, "use"))
    assert found == (Unknown(IMPORT_CYCLE_REASON, "pkg.a.PREFIX") if cycle else "/two")


@pytest.mark.parametrize(
    ("init", "read", "expected"),
    [
        ("from .main import app\n", "from pkg.config import PREFIX\n", "/api"),
        ('PREFIX = "/one"\nfrom .main import app\nPREFIX = "/two"\n', "from pkg import PREFIX\n", None),
    ],
    ids=["parent_package_above_both", "cycle_through_the_package"],
)
def test_a_package_above_the_importer_is_no_cycle_edge(
    tmp_path: Path, init: str, read: str, expected: str | None
) -> None:
    ev = evaluator(
        tmp_path,
        {
            "pkg/__init__.py": init,
            "pkg/defaults.py": 'PREFIX = "/d"\n',
            "pkg/config.py": 'from .defaults import *\nPREFIX = "/api"\n',
            "pkg/main.py": read + "app = PREFIX\n",
        },
    )
    found = ev.string(expr(ev, "pkg.main", "app"))
    assert found == (expected if expected is not None else Unknown(IMPORT_CYCLE_REASON, "pkg.PREFIX"))


def test_cycle_queries_of_one_load_reuse_the_finished_walk() -> None:
    edges = {"a": ["b"], "b": ["a"], "c": ["d"], "d": ["c", "a"], "e": ["a"]}
    asked: list[str] = []

    def edges_of(module: str) -> list[str]:
        asked.append(module)
        return edges[module]

    cycles = ImportCycles(edges_of)
    assert cycles.same("b", "a")
    assert cycles.same("d", "c")
    assert not cycles.same("d", "a")
    assert not cycles.same("e", "a")
    assert sorted(asked) == ["a", "b", "c", "d", "e"]


def test_an_instance_attribute_set_at_runtime_has_no_value(tmp_path: Path) -> None:
    ev = evaluator(
        tmp_path,
        {
            **BASE,
            "pkg/m.py": """
                from dataclasses import dataclass
                from pydantic_settings import BaseSettings
                class Cfg:
                    prefix = "/default"
                    other = "/other"
                    def __init__(self, prefix=None):
                        if prefix:
                            self.prefix = prefix
                @dataclass
                class Data:
                    prefix: str = "/data"
                class Settings(BaseSettings):
                    prefix: str = "/settings"
                class Plain:
                    prefix = "/plain"
                cfg = Cfg("/custom")
                data = Data("/given")
                settings = Settings()
                plain = Plain()
                """,
        },
    )
    assert reason(ev.string(expr(ev, "pkg.m", "cfg.prefix"))) == "instance attribute prefix set by Cfg.__init__()"
    assert ev.string(expr(ev, "pkg.m", "cfg.other")) == "/other"
    assert reason(ev.string(expr(ev, "pkg.m", "data.prefix"))) == "instance attribute of decorated class Data"
    assert "outside the package" in reason(ev.string(expr(ev, "pkg.m", "settings.prefix")))
    assert ev.string(expr(ev, "pkg.m", "plain.prefix")) == "/plain"
    assert ev.string(expr(ev, "pkg.m", "Cfg.prefix")) == "/default"


def test_local_names_come_from_the_lookup_never_the_module(tmp_path: Path) -> None:
    """Code in a function body passes a lookup: a local name is what it gives,
    never the module name it hides.
    """
    ev = evaluator(tmp_path, {**BASE, "pkg/m.py": "PATH = '/module'\nITEMS = ['/m']\n"})
    given = Located("pkg.m", ast.Constant("/local"), None)

    def lookup(name: str) -> Unknown | tuple[Located, None] | None:
        if name == "PATH":
            return given, None
        if name == "unknown":
            return Unknown("local variable of make()", name)
        return None

    assert ev.string(expr(ev, "pkg.m", "PATH"), lookup) == "/local"
    assert ev.string(expr(ev, "pkg.m", "PATH + '/x'"), lookup) == "/local/x"
    assert ev.string(expr(ev, "pkg.m", "PATH")) == "/module"
    assert ev.string(expr(ev, "pkg.m", "f'{unknown}/x'"), lookup) == Unknown("local variable of make()", "unknown")
    assert reason(ev.string(expr(ev, "pkg.m", "PATH.upper"), lookup)) == "attribute of local name PATH"
    items = ev.mapping_items(expr(ev, "pkg.m", "{'prefix': PATH}"), lookup)
    assert not isinstance(items, Unknown)
    assert items["prefix"][1] is lookup


def test_booleans_and_sequence_builtins(tmp_path: Path) -> None:
    ev = evaluator(tmp_path, {**BASE, "pkg/m.py": "FLAG = False\nGUARDS = ('a', 'b')\nflag_list = [FLAG]\n"})
    assert ev.boolean(expr(ev, "pkg.m", "FLAG")) is False
    assert ev.boolean(expr(ev, "pkg.m", "not FLAG")) is True
    assert reason(ev.boolean(expr(ev, "pkg.m", "flag_list[0]"))) == "not a constant bool"
    assert texts(ev.sequence(expr(ev, "pkg.m", "list(GUARDS)"))) == ["'a'", "'b'"]
    assert texts(ev.sequence(expr(ev, "pkg.m", "tuple(GUARDS) + ('c',)"))) == ["'a'", "'b'", "'c'"]
    assert reason(ev.sequence(expr(ev, "pkg.m", "sorted(GUARDS)"))) == "not a sequence"


DECORATORS = """
    import functools
    from functools import wraps
    import external_lib
    def plain(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            return fn(*a, **k)
        return wrapper
    def bare(fn):
        def wrapper(*a, **k):
            return fn(*a, **k)
        return wrapper
    def register(fn):
        return fn
    def options(fn=None, *, extra=None):
        def decorator(f):
            if extra:
                @wraps(f)
                def a(*args): return f(*args)
                return a
            else:
                @wraps(f)
                def b(*args): return f(*args)
                return b
        if fn is not None:
            return decorator(fn)
        return decorator
    def factory(level):
        def decorator(fn):
            def wrapper(): return fn()
            return wrapper
        return decorator
    class Logged:
        def __init__(self, fn): self.fn = fn
    def updated(fn):
        def wrapper(*a, **k):
            return fn(*a, **k)
        functools.update_wrapper(wrapper, fn)
        return wrapper
    class Updated:
        def __init__(self, fn):
            self.fn = fn
            functools.update_wrapper(self, fn)
    """


@pytest.mark.parametrize(
    ("decorator", "reason"),
    [
        ("plain", None),
        ("register", None),
        ("options", None),
        ("options(extra=1)", None),
        ("external_lib.cached", None),
        ("bare", "bare() returns wrapper without functools.wraps"),
        ("factory(1)", "factory.<locals>.decorator() returns wrapper without functools.wraps"),
        ("Logged", "Logged is a class, whose instance wraps the function"),
        ("updated", None),
        ("Updated", None),
    ],
)
def test_a_decorator_keeps_the_signature_only_through_functools_wraps(
    tmp_path: Path, decorator: str, reason: str | None
) -> None:
    """A package decorator hands FastAPI the function itself, or a wrapper with
    ``functools.wraps`` (whose signature FastAPI follows); anything else is a
    wrapper FastAPI reads instead. Decorators from outside the package are
    assumed to keep the signature.
    """
    from stack_intel.py_values import opaque_decorator

    ev = evaluator(tmp_path, {**BASE, "pkg/d.py": DECORATORS})
    assert opaque_decorator(ev, "pkg.d", ast.parse(decorator, mode="eval").body, None) == reason
