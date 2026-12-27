"""Tests for py_sources: loading a backend package with per-step diagnostics,
module naming, the per-file parse cache, import resolution and ModuleScope.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from ast import Module
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Never, Unpack

import pytest
from typing_extensions import TypedDict

from stack_intel import code_paths, problems, py_escapes, py_sources
from stack_intel.backend_model import Binding, PyModule
from stack_intel.module_changes import ChangesElsewhere
from stack_intel.py_sources import ModuleScope, PySources, module_name_for, resolve_relative, static_names


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


class SourcesOptions(TypedDict, total=False, closed=True):
    clock: Callable[[], int]


def load(tmp_path: Path, files: dict[str, str], package: str = "pkg", **kwargs: Unpack[SourcesOptions]) -> PySources:
    write_tree(tmp_path, files)
    return PySources(tmp_path, package, tmp_path, **kwargs).load()


def module_of(sources: PySources, name: str) -> PyModule:
    mod = sources.module(name)
    assert mod is not None, name
    return mod


def assigned_value(sources: PySources, name: str) -> ast.expr:
    """The value of the first statement of ``name``, which must be an assignment."""
    stmt = module_of(sources, name).tree.body[0]
    assert isinstance(stmt, ast.Assign)
    return stmt.value


def constant(node: ast.expr) -> object:
    assert isinstance(node, ast.Constant)
    return node.value


def scope_of(tmp_path: Path, source: str) -> ModuleScope:
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": source})
    return sources.scope("pkg.m")


def stmt_at(scope: ModuleScope, line: int) -> tuple[int, ast.AST]:
    """(top-level index, a Name node on ``line``) for a use written on that line."""
    for node in ast.walk(scope.module.tree):
        if isinstance(node, ast.Name) and node.lineno == line and isinstance(node.ctx, ast.Load):
            index = scope.index_of(node)
            assert index is not None
            return index, node
    raise AssertionError(f"no Name load on line {line}")


def values(bindings: Sequence[Binding]) -> list[str]:
    return [ast.unparse(b.value) if b.value is not None else b.kind for b in bindings]


def test_module_names_follow_the_import_system(tmp_path: Path) -> None:
    assert module_name_for(tmp_path / "pkg" / "__init__.py", tmp_path) == "pkg"
    assert module_name_for(tmp_path / "pkg" / "api" / "routes.py", tmp_path) == "pkg.api.routes"
    assert module_name_for(tmp_path / "pkg" / "bad-name.py", tmp_path) is None
    assert module_name_for(Path("/elsewhere/x.py"), tmp_path) is None


@pytest.mark.parametrize(
    ("module", "is_package", "level", "target", "expected"),
    [
        ("pkg.api.routes", False, 0, "fastapi", "fastapi"),
        ("pkg.api.routes", False, 1, None, "pkg.api"),
        ("pkg.api.routes", False, 1, "deps", "pkg.api.deps"),
        ("pkg.api.routes", False, 2, "core", "pkg.core"),
        ("pkg.api", True, 1, "routes", "pkg.api.routes"),
        ("pkg.api", True, 2, None, "pkg"),
        ("pkg.m", False, 3, None, None),
    ],
)
def test_relative_imports_resolve_against_the_package(
    module: str, is_package: bool, level: int, target: str | None, expected: str | None
) -> None:
    assert resolve_relative(module, is_package=is_package, level=level, target=target) == expected


def test_load_names_every_module_and_counts_files(tmp_path: Path) -> None:
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/main.py": "app = 1\n",
            "pkg/api/__init__.py": "",
            "pkg/api/routes/a.py": "x = 1\n",
            "pkg/.hidden/skip.py": "x = 1\n",
            "pkg/__pycache__/skip.py": "x = 1\n",
            "other/ignored.py": "x = 1\n",
        },
    )
    assert sorted(sources.modules) == ["pkg", "pkg.api", "pkg.api.routes.a", "pkg.main"]
    assert sources.files_scanned == 4
    assert not any(p.is_diagnostic for p in sources.problems)
    assert module_of(sources, "pkg").is_package
    assert not module_of(sources, "pkg.main").is_package
    assert module_of(sources, "pkg.api.routes.a").rel == "pkg/api/routes/a.py"
    # `pkg.api.routes` has no __init__.py but is still a (namespace) package.
    assert sources.has_module("pkg.api.routes")
    assert not sources.has_module("pkg.nope")


def _kinds(sources: PySources) -> list[tuple[str, str | None, str | None]]:
    return [(p.kind, p.step, p.file) for p in sources.problems]


def test_parse_failure_names_the_file_and_step_and_keeps_the_others(tmp_path: Path) -> None:
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/bad.py": "def (:\n", "pkg/good.py": "x = 1\n"})
    assert _kinds(sources) == [("parse_failed", "parse file", "pkg/bad.py")]
    assert "pkg/bad.py: could not parse file (SyntaxError" in sources.problems[0].message
    assert sources.problems[0].line == 1
    assert "pkg.bad" not in sources.modules
    assert "pkg.good" in sources.modules
    assert any(p.is_diagnostic for p in sources.problems)


def test_decode_failure_is_its_own_step(tmp_path: Path) -> None:
    write_tree(tmp_path, {"pkg/__init__.py": ""})
    (tmp_path / "pkg" / "latin.py").write_bytes(b"# -*- coding: no-such-codec -*-\nx = 1\n")
    (tmp_path / "pkg" / "utf8.py").write_bytes(b"x = '\xff'\n")
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    assert sorted(_kinds(sources)) == [
        ("decode_failed", "decode file", "pkg/latin.py"),
        ("decode_failed", "decode file", "pkg/utf8.py"),
    ]


def test_source_encoding_follows_pep_263_and_the_bom(tmp_path: Path) -> None:
    write_tree(tmp_path, {"pkg/__init__.py": ""})
    (tmp_path / "pkg" / "latin.py").write_bytes(b"# -*- coding: latin-1 -*-\nNAME = '\xe9'\n")
    (tmp_path / "pkg" / "bom.py").write_bytes(b"\xef\xbb\xbfNAME = 'b'\n")
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    assert not any(p.is_diagnostic for p in sources.problems)
    assert constant(assigned_value(sources, "pkg.latin")) == "\u00e9"
    assert "pkg.bom" in sources.modules


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX permissions")
def test_read_and_list_failures_are_named(tmp_path: Path) -> None:
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/secret.py": "x = 1\n", "pkg/locked/a.py": "x = 1\n"})
    (tmp_path / "pkg" / "secret.py").chmod(0)
    (tmp_path / "pkg" / "locked").chmod(0)
    try:
        sources = PySources(tmp_path, "pkg", tmp_path).load()
    finally:
        (tmp_path / "pkg" / "secret.py").chmod(0o644)
        (tmp_path / "pkg" / "locked").chmod(0o755)
    assert sorted(_kinds(sources)) == [
        ("list_failed", "list directory", "pkg/locked"),
        ("read_failed", "read file", "pkg/secret.py"),
    ]
    assert any(p.is_diagnostic for p in sources.problems)


def test_missing_package_root_is_a_list_failure(tmp_path: Path) -> None:
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    assert _kinds(sources) == [("list_failed", "list directory", "pkg")]
    assert sources.modules == {}


def test_any_other_per_file_error_is_analysis_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "x = 1\n", "pkg/b.py": "y = 2\n"})
    real_parse = ast.parse

    def flaky_parse(
        source: str, filename: str | bytes | os.PathLike[str] = "<unknown>", *args: Never, **kwargs: Never
    ) -> Module:
        if str(filename).endswith("a.py"):
            raise RuntimeError("boom")
        return real_parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(py_sources.ast, "parse", flaky_parse)
    sources = PySources(tmp_path, "pkg", tmp_path).load()
    assert _kinds(sources) == [("analysis_failed", "analyze module", "pkg/a.py")]
    assert sources.problems[0].message == "pkg/a.py: could not analyze module (RuntimeError: boom)"
    assert "pkg.b" in sources.modules


def test_a_file_over_the_parse_limit_is_a_route_gap_and_a_syntax_error_a_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "X = 1\n" * 100
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(big) - 1)
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/big_pb2.py": big, "pkg/broken.py": "def (:\n"})
    assert [(p.kind, p.is_diagnostic, p.file) for p in sources.problems] == [
        ("oversized_code_file", False, "pkg/big_pb2.py"),
        ("parse_failed", True, "pkg/broken.py"),
    ]
    assert problems.may_hide_routes(sources.problems[0].as_dict())
    assert "pkg.big_pb2" not in sources.modules


def test_deep_nesting_is_a_parse_failure_not_a_crash(tmp_path: Path) -> None:
    deep = "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n"
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/deep.py": deep})
    assert [p.kind for p in sources.problems] == ["parse_failed"]
    assert sources.problems[0].step == "parse file"


def test_reload_reuses_unchanged_modules_and_reparses_edits(tmp_path: Path) -> None:
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "x = 1\n", "pkg/b.py": "y = 1\n"})
    sources = PySources(tmp_path, "pkg", tmp_path, clock=lambda: 10**20).load()
    first_a, first_b = sources.module("pkg.a"), sources.module("pkg.b")
    assert sources.changed == {"pkg", "pkg.a", "pkg.b"}
    sources.load()
    assert sources.changed == frozenset()
    assert sources.module("pkg.a") is first_a
    (tmp_path / "pkg" / "a.py").write_text("x = 22\n", encoding="utf-8")
    sources.load()
    assert sources.changed == {"pkg.a"}
    assert sources.module("pkg.a") is not first_a
    assert sources.module("pkg.b") is first_b
    (tmp_path / "pkg" / "b.py").unlink()
    sources.load()
    assert "pkg.b" not in sources.modules


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_racy_stamp_is_checked_by_content(tmp_path: Path) -> None:
    """A same-stamp edit inside the window is caught by content. ctime follows
    mtime here, as for two writes in one ctime tick: with the kernel's ctime
    the rewrite would change the stamp and never reach the content check.
    """
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "x = 1\n"})
    path = tmp_path / "pkg" / "a.py"
    st = path.stat()
    # The clock says the file was written just now, so its stamp alone is not trusted.
    sources = PySources(tmp_path, "pkg", tmp_path, clock=lambda: st.st_mtime_ns).load()
    first = sources.module("pkg.a")
    path.write_text("x = 2\n", encoding="utf-8")  # same size
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert path.stat().st_size == st.st_size
    sources.load()
    assert sources.module("pkg.a") is not first
    assert constant(assigned_value(sources, "pkg.a")) == 2


def _edit_in_place(path: Path, text: str) -> None:
    """Rewrite ``path`` with same-size content, keeping its whole stamp when
    ``ctime_follows_mtime`` is active.
    """
    st = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert path.stat().st_size == st.st_size


def _edit_after_first_read(monkeypatch: pytest.MonkeyPatch, path: Path, text: str) -> None:
    """Make the first read of ``path`` return its old bytes and then change the
    file, as an edit landing between the read and the cache insertion would.
    """
    real = code_paths.read_file_bytes
    pending = [True]

    def read(target: Path) -> bytes:
        data = real(target)
        if pending and target == path:
            pending.clear()
            _edit_in_place(path, text)
        return data

    monkeypatch.setattr(code_paths, "read_file_bytes", read)


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_an_edit_between_the_read_and_the_cache_is_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The digest kept for a racy file is of the bytes parsed, so an edit right
    after the read makes the next load parse the file again. ctime follows
    mtime, so the edit keeps the stamp and only the digest can show it.
    """
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "x = 1\n"})
    path = tmp_path / "pkg" / "a.py"
    st = path.stat()
    _edit_after_first_read(monkeypatch, path, "x = 2\n")
    sources = PySources(tmp_path, "pkg", tmp_path, clock=lambda: st.st_mtime_ns).load()
    assert constant(assigned_value(sources, "pkg.a")) == 1
    sources.load()
    assert constant(assigned_value(sources, "pkg.a")) == 2


def test_a_same_size_rewrite_with_its_mtime_restored_after_the_window_is_reparsed(
    tmp_path: Path, rewrite_keeping_mtime: Callable[[Path, str], None]
) -> None:
    """A module loaded once it is past the racy window is trusted by stamp
    alone; the stamp's ctime still catches a rewrite that sets mtime back
    with the same size, as a backend route edited in place would be.
    """
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/routes.py": '@router.get("/old")\ndef f(): pass\n'})
    path = tmp_path / "pkg" / "routes.py"
    clock = {"now": 0}

    def settle() -> None:
        st = path.stat()
        clock["now"] = max(st.st_mtime_ns, st.st_ctime_ns) + 3 * code_paths.RACY_WINDOW_NS

    settle()
    sources = PySources(tmp_path, "pkg", tmp_path, clock=lambda: clock["now"]).load()
    sources.load()
    assert sources.changed == frozenset()
    rewrite_keeping_mtime(path, '@router.get("/new")\ndef f(): pass\n')
    settle()
    sources.load()
    assert sources.changed == {"pkg.routes"}
    handler = module_of(sources, "pkg.routes").tree.body[0]
    assert isinstance(handler, ast.FunctionDef)
    decorator = handler.decorator_list[0]
    assert isinstance(decorator, ast.Call)
    assert constant(decorator.args[0]) == "/new"


def test_scope_is_rebuilt_only_for_a_reparsed_module(tmp_path: Path) -> None:
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "x = 1\n"})
    sources = PySources(tmp_path, "pkg", tmp_path, clock=lambda: 10**20).load()
    scope = sources.scope("pkg.a")
    sources.load()
    assert sources.scope("pkg.a") is scope
    (tmp_path / "pkg" / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    sources.load()
    assert sources.scope("pkg.a") is not scope


def test_a_use_sees_only_the_bindings_before_it(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        P = "/a"
        use1 = P
        P = "/b"
        use2 = P
        """,
    )
    at, node = stmt_at(scope, 2)
    assert values(scope.reaching("P", at, node)) == ["'/a'"]
    at, node = stmt_at(scope, 4)
    assert values(scope.reaching("P", at, node)) == ["'/b'"]
    assert values(scope.reaching("P", None)) == ["'/b'"]


def test_a_binding_in_the_same_statement_is_not_yet_visible(tmp_path: Path) -> None:
    scope = scope_of(tmp_path, "P = '/a'\nP = P + '/b'\n")
    at, node = stmt_at(scope, 2)
    assert values(scope.reaching("P", at, node)) == ["'/a'"]


def test_branch_bindings_may_or_may_not_replace_earlier_ones(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        import os
        P = "/base"
        if os.environ.get("X"):
            P = "/x"
            inside = P
        else:
            P = "/y"
        after = P
        """,
    )
    at, node = stmt_at(scope, 5)
    assert values(scope.reaching("P", at, node)) == ["'/x'"]
    at, node = stmt_at(scope, 8)
    assert values(scope.reaching("P", at, node)) == ["'/y'", "'/x'", "'/base'"]
    assert all(b.conditional for b in scope.reaching("P", at, node)[:2])


def test_try_body_and_with_body_run_while_handlers_may(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        try:
            from fastapi import APIRouter
        except ImportError:
            APIRouter = None
        with open("x") as fh:
            NAME = "n"
        use = APIRouter, NAME
        """,
    )
    at, node = stmt_at(scope, 7)
    assert [b.kind for b in scope.reaching("APIRouter", at, node)] == ["assign", "from_import"]
    assert [b.kind for b in scope.reaching("NAME", at, node)] == ["assign"]
    assert [b.kind for b in scope.reaching("fh", at, node)] == ["with"]


def test_function_and_class_bodies_bind_no_module_names(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        def f():
            router = 1
        class C:
            router = 2
        """,
    )
    assert "router" not in scope.bindings
    assert [b.kind for b in scope.bindings["f"]] == ["def"]
    assert [b.kind for b in scope.bindings["C"]] == ["class"]


def test_loop_targets_walrus_match_and_except_names(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        for item in [1]:
            pass
        if (w := "/w"):
            pass
        match w:
            case str() as captured:
                pass
        try:
            pass
        except Exception as err:
            pass
        lazy = lambda: (z := 1)
        """,
    )
    assert scope.bindings["item"][0].kind == "for"
    assert scope.bindings["item"][0].conditional
    assert scope.bindings["w"][0].kind == "walrus"
    assert values(scope.bindings["w"][:1]) == ["'/w'"]
    assert scope.bindings["captured"][0].kind == "match"
    assert scope.bindings["err"][0].kind == "except"
    assert "z" not in scope.bindings


def test_imports_record_the_absolute_source(tmp_path: Path) -> None:
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/api/__init__.py": "",
            "pkg/api/m.py": """
                import os.path
                import pkg.api as api_pkg
                from . import sibling
                from ..core import settings as cfg
                from .barrel import *
                """,
        },
    )
    scope = sources.scope("pkg.api.m")
    assert scope.bindings["os"][0].imported_from == "os"
    assert scope.bindings["api_pkg"][0].imported_from == "pkg.api"
    sibling = scope.bindings["sibling"][0]
    assert (sibling.kind, sibling.imported_from, sibling.imported_name) == ("from_import", "pkg.api", "sibling")
    assert (scope.bindings["cfg"][0].imported_from, scope.bindings["cfg"][0].imported_name) == ("pkg.core", "settings")
    assert [(b.kind, b.imported_from) for b in scope.star_imports] == [("star_import", "pkg.api.barrel")]


def test_star_imports_after_the_last_certain_binding_reach(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        X = 1
        from os import *
        use = X
        X = 2
        from sys import *
        """,
    )
    at, node = stmt_at(scope, 3)
    assert [b.kind for b in scope.reaching("X", at, node)] == ["star_import", "assign"]
    assert [(b.kind, b.imported_from) for b in scope.reaching("X", None)] == [("star_import", "sys"), ("assign", None)]


def test_exports_use_a_literal_all_or_public_names(tmp_path: Path) -> None:
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/a.py": "__all__ = ['router']\nrouter = 1\nother = 2\n",
            "pkg/b.py": "router = 1\n_private = 2\nfrom os import path\n",
            "pkg/c.py": "__all__ = NAMES\n",
            "pkg/d.py": "from pkg.a import *\nown = 1\n",
        },
    )
    assert sources.scope("pkg.a").exports() == ("router",)
    assert sources.scope("pkg.b").exports() == ("path", "router")
    assert sources.scope("pkg.c").exports() is None
    # A star import's names are re-exported too, so they cannot be listed here.
    assert sources.scope("pkg.d").exports() is None


@pytest.mark.parametrize(
    "source",
    [
        "import os\nif os.environ.get('X'):\n    __all__ = ['router']\nelse:\n    __all__ = []\n",
        "__all__ = ['router']\n__all__ = []\n",
        "__all__ = []\n__all__ += ['router']\n",
        "__all__ = []\n__all__.append('router')\n",
        "__all__ = []\n__all__.extend(['router'])\n",
        "__all__ = []\ndef add():\n    __all__.append('router')\n",
        "try:\n    __all__ = []\nexcept ImportError:\n    __all__ = ['router']\n",
    ],
)
def test_exports_are_unknown_unless_all_is_one_unconditional_literal(tmp_path: Path, source: str) -> None:
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "router = 1\n" + source})
    assert sources.scope("pkg.a").exports() is None


def test_exports_accept_an_annotated_literal_all(tmp_path: Path) -> None:
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "__all__: list[str] = ['router']\nrouter = 1\n"})
    assert sources.scope("pkg.a").exports() == ("router",)


def test_index_of_finds_the_top_level_statement(tmp_path: Path) -> None:
    scope = scope_of(tmp_path, "a = 1\n\nif a:\n    b = (\n        a\n    )\n")
    branch = scope.module.tree.body[1]
    assert isinstance(branch, ast.If)
    assignment = branch.body[0]
    assert isinstance(assignment, ast.Assign)
    inner = assignment.value
    assert scope.index_of(inner) == 1
    assert scope.index_of(scope.module.tree.body[0]) == 0


def test_a_decorator_belongs_to_its_decorated_statement(tmp_path: Path) -> None:
    """A decorated ``def`` starts at its first decorator, so a use inside the
    decorator sits in that statement and sees only earlier bindings.
    """
    scope = scope_of(
        tmp_path,
        """
        P = "/a"
        @route(P)
        def handler(): ...
        P = "/b"
        """,
    )
    at, node = stmt_at(scope, 2)
    assert at == 1
    assert values(scope.reaching("P", at, node)) == ["'/a'"]


def test_type_checking_and_main_blocks_bind_nothing_at_import(tmp_path: Path) -> None:
    """``if TYPE_CHECKING:`` and ``if __name__ == "__main__":`` bodies never run
    when the module is imported; their ``else`` always does.
    """
    scope = scope_of(
        tmp_path,
        """
        from typing import TYPE_CHECKING
        import typing as t
        if TYPE_CHECKING:
            from pkg.a import Alias
        else:
            Alias = 1
        if not t.TYPE_CHECKING:
            Other = 2
        if __name__ == "__main__":
            Main = 3
        use = Alias, Other
        """,
    )
    index, node = stmt_at(scope, 11)
    assert [(b.kind, b.conditional) for b in scope.reaching("Alias", index, node)] == [("assign", False)]
    assert [(b.kind, b.conditional) for b in scope.reaching("Other", index, node)] == [("assign", False)]
    assert scope.reaching("Main", None) == []
    assert all(target != "pkg.a" for run in scope.import_targets() for target in run.modules)


_GUARDED = """
from typing import TYPE_CHECKING
{other}
if TYPE_CHECKING:
    from pkg.a import Alias
else:
    Alias = 1
"""


@pytest.mark.parametrize(
    "other",
    [
        "def f(TYPE_CHECKING): ...",
        "def f():\n    TYPE_CHECKING = True",
        "def f():\n    def g():\n        from x import TYPE_CHECKING",
        "class C:\n    TYPE_CHECKING = True",
        "hook = lambda TYPE_CHECKING: 1",
        "names = [TYPE_CHECKING for TYPE_CHECKING in ()]",
        "def f():\n    global TYPE_CHECKING\n    return TYPE_CHECKING",
    ],
)
def test_a_name_bound_only_in_another_scope_does_not_rebind_the_flag(tmp_path: Path, other: str) -> None:
    scope = scope_of(tmp_path, _GUARDED.format(other=other))
    assert [b.kind for b in scope.reaching("Alias", None)] == ["assign"]


@pytest.mark.parametrize(
    "other",
    [
        "TYPE_CHECKING = True",
        "for TYPE_CHECKING in (): pass",
        "flags = [(TYPE_CHECKING := 1) for _ in ()]",
        "def f():\n    global TYPE_CHECKING\n    TYPE_CHECKING = True",
        "class C:\n    def f(self):\n        global TYPE_CHECKING\n        TYPE_CHECKING = True",
        "def f():\n    global TYPE_CHECKING\n    def g():\n        pass\n    def TYPE_CHECKING(): ...",
        "@decorate(TYPE_CHECKING := True)\ndef f(): ...",
    ],
)
def test_a_module_rebinding_of_the_flag_makes_the_block_run(tmp_path: Path, other: str) -> None:
    scope = scope_of(tmp_path, _GUARDED.format(other=other))
    assert sorted(b.kind for b in scope.reaching("Alias", None)) == ["assign", "from_import"]


def test_inside_a_function_a_local_flag_name_is_not_the_flag() -> None:
    tree = ast.parse("from typing import TYPE_CHECKING\ndef f(TYPE_CHECKING): ...\n")
    test = ast.Name("TYPE_CHECKING", ast.Load())
    assert static_names(tree).truth(test) is False
    assert static_names(tree, nested=True).truth(test) is None


def test_import_targets_list_every_module_a_statement_runs(tmp_path: Path) -> None:
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/sub/__init__.py": "",
            "pkg/sub/m.py": """
                import os.path
                from . import sibling, other as o
                from ..api.routes import router
                from ....too_far import x
                def later():
                    import pkg.never
                if os.environ.get("X"):
                    import json
                """,
        },
    )
    assert runs(sources.scope("pkg.sub.m")) == [
        (0, ("os", "os.path"), False, 1, None, None),
        (1, ("pkg", "pkg.sub", "pkg.sub.sibling", "pkg.sub.other"), False, 2, None, None),
        (2, ("pkg", "pkg.api", "pkg.api.routes", "pkg.api.routes.router"), False, 3, None, None),
        (5, ("json",), True, 8, None, None),
    ]


class ImportOptions(TypedDict, total=False, closed=True):
    lazy_modules: bool


def runs(
    scope: ModuleScope, **kwargs: Unpack[ImportOptions]
) -> list[tuple[int | None, tuple[str, ...], bool, int, str | None, int | None]]:
    """``import_targets`` as ``(index, modules, conditional, line, lazy, use_line)``."""
    return [(r.index, r.modules, r.conditional, r.line, r.lazy, r.use_line) for r in scope.import_targets(**kwargs)]


def mark_lazy(tree: ast.Module, lines: set[int]) -> None:
    """Mark the imports on ``lines`` lazy, as Python 3.15 parses ``lazy import`` (PEP 810)."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.lineno in lines:
            vars(node)["is_lazy"] = 1


def lazy_scope(tmp_path: Path, source: str, lazy_lines: set[int]) -> ModuleScope:
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": source})
    mark_lazy(module_of(sources, "pkg.m").tree, lazy_lines)
    return sources.scope("pkg.m")


def test_a_lazy_import_runs_its_modules_at_the_first_use_of_the_name_it_binds(tmp_path: Path) -> None:
    """``import a.b`` runs ``a`` at the first use of ``a`` and ``a.b`` at the first use of
    ``a.b``, through any import of ``a``; ``from p import x`` runs ``p`` and ``p.x`` at the
    first use of ``x``. Uses in function and lambda bodies may run later or never.
    """
    scope = lazy_scope(
        tmp_path,
        """
        import os
        import pkg.unused
        from pkg import api, other as o
        import pkg.sub.deep
        def later():
            return pkg.sub.deep, o
        router = api.router
        if os.environ.get("X"):
            flag = pkg.sub.flag
        hook = lambda: pkg.sub.deep
        """,
        {2, 3, 4},
    )
    assert runs(scope) == [
        (0, ("os",), False, 1, None, None),
        (6, ("pkg",), True, 2, "keyword", 9),
        (None, ("pkg.unused",), True, 2, "keyword", None),
        (5, ("pkg", "pkg.api"), False, 3, "keyword", 7),
        (None, ("pkg", "pkg.other"), True, 3, "keyword", None),
        (6, ("pkg",), True, 4, "keyword", 9),
        (6, ("pkg.sub",), True, 4, "keyword", 9),
        (None, ("pkg.sub.deep",), True, 4, "keyword", None),
    ]


def test_a_lazy_import_used_before_it_or_through_another_name_does_not_run(tmp_path: Path) -> None:
    scope = lazy_scope(
        tmp_path,
        """
        api = 1
        print(api)
        from pkg import api
        api = 2
        print(api)
        """,
        {3},
    )
    assert runs(scope) == [(None, ("pkg", "pkg.api"), True, 3, "keyword", None)]


def test_lazy_modules_make_the_imports_of_the_modules_they_name_lazy(tmp_path: Path) -> None:
    """A from-import is lazy when its module is listed (relative ones by their
    absolute name), ``import a.b`` when ``a.b`` is (not when only ``a`` is); not
    in a ``try`` body or an ``except`` handler, and not before ``__lazy_modules__``
    is bound. Python 3.15 checked each of these.
    """
    scope = scope_of(
        tmp_path,
        """
        import pkg.early
        __lazy_modules__ = ["pkg.listed", "pkg"]
        import pkg.listed
        from . import sibling
        import pkg.other
        try:
            from pkg import tried
        except ImportError:
            from pkg import handled
        else:
            from pkg import otherwise
        print(sibling)
        """,
    )
    assert runs(scope) == [
        (0, ("pkg", "pkg.early"), False, 1, None, None),
        (None, ("pkg",), True, 3, "listed", None),
        (None, ("pkg.listed",), True, 3, "listed", None),
        (6, ("pkg", "pkg.sibling"), False, 4, "listed", 12),
        (4, ("pkg", "pkg.other"), False, 5, None, None),
        (5, ("pkg", "pkg.tried"), False, 7, None, None),
        (5, ("pkg", "pkg.handled"), True, 9, None, None),
        (None, ("pkg", "pkg.otherwise"), True, 11, "listed", None),
    ]


@pytest.mark.parametrize(
    "binding",
    [
        "__lazy_modules__ = NAMES",
        "__lazy_modules__ = ['pkg.a', NAME]",
        "if os.environ.get('X'):\n    __lazy_modules__ = ['pkg.b']",
        "__lazy_modules__ = ['pkg.b']\n__lazy_modules__.append('pkg.a')",
        "from pkg.config import __lazy_modules__",
    ],
)
def test_a_lazy_modules_the_analysis_cannot_read_makes_every_import_after_it_unknown(
    tmp_path: Path, binding: str
) -> None:
    scope = scope_of(tmp_path, "import os\nNAME = NAMES = 'pkg.a'\n" + binding + "\nimport pkg.a\n")
    assert [(run.modules, run.lazy) for run in scope.import_targets() if run.lazy] == [
        (("pkg",), "unknown"),
        (("pkg.a",), "unknown"),
    ]


def test_class_bodies_and_match_patterns_read_a_lazy_import_at_import(tmp_path: Path) -> None:
    """A class body runs at import, in its own scope; the first case's value
    pattern is always evaluated, a later one only maybe.
    """
    scope = lazy_scope(
        tmp_path,
        """
        from pkg import a, b, c, d
        class C:
            b = 1
            x = a
            y = b
            def f(self):
                return c
        match 1:
            case c.X:
                pass
            case d.Y:
                pass
        """,
        {1},
    )
    assert [(run.modules[-1], run.index, run.conditional) for run in scope.import_targets()] == [
        ("pkg.a", 1, False),
        ("pkg.b", None, True),
        ("pkg.c", 2, False),
        ("pkg.d", 2, True),
    ]


@pytest.mark.parametrize(
    ("body", "index", "conditional"),
    [
        ("    x = a\n    a = 1\n", 1, False),
        ("    a = 1\n    x = a\n", None, True),
        ("    if X:\n        a = 1\n    x = a\n", 1, True),
    ],
    ids=["read-before-binding", "read-after-binding", "binding-in-a-branch"],
)
def test_a_class_binding_hides_the_module_name_only_after_it(
    tmp_path: Path, body: str, index: int | None, conditional: bool
) -> None:
    scope = lazy_scope(tmp_path, "from pkg import a\nclass C:\n" + body, {1})
    (run,) = scope.import_targets()
    assert (run.index, run.conditional) == (index, conditional)


def test_a_lazy_name_a_function_may_rebind_through_global_only_maybe_runs_it(tmp_path: Path) -> None:
    scope = lazy_scope(tmp_path, "from pkg import a\ndef f():\n    global a\n    a = 1\nf()\na\n", {1})
    assert runs(scope) == [(3, ("pkg", "pkg.a"), True, 1, "keyword", 6)]


def test_the_last_binding_of_a_name_a_lazy_import_binds_twice_is_the_one_read(tmp_path: Path) -> None:
    scope = lazy_scope(tmp_path, "from pkg import a, a\na\n", {1})
    assert [(run.index, run.conditional) for run in scope.import_targets()] == [(1, False), (1, False)]


def test_a_lazy_read_inside_a_statement_runs_the_import_at_its_own_position(tmp_path: Path) -> None:
    scope = lazy_scope(tmp_path, "from pkg import a\nwith open('f'):\n    print(1)\n    a.x\n", {1})
    (run,) = scope.import_targets()
    assert (run.index, run.pos, run.binds, run.source, run.names) == (1, (4, 4), "a", "pkg", ("a",))


def test_lazy_modules_are_ignored_when_the_interpreter_ignores_them(tmp_path: Path) -> None:
    scope = scope_of(tmp_path, "__lazy_modules__ = ['pkg.a']\nimport pkg.a\n")
    assert runs(scope, lazy_modules=False) == [(1, ("pkg", "pkg.a"), False, 2, None, None)]


def test_attribute_reads_list_the_modules_an_import_binding_may_hold(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        import os
        import pkg.routers
        from . import api as A
        from .api import router
        if os.environ.get("X"):
            pkg.routers.users
        A.admin.router
        router.prefix
        def later():
            return A.late
        """,
    )
    assert [(r.index, r.conditional, r.modules, r.attrs) for r in scope.attribute_reads()] == [
        (4, False, ("os",), ("environ", "get")),
        (4, True, ("pkg",), ("routers", "users")),
        (5, False, ("pkg.api",), ("admin", "router")),
        (6, False, ("pkg.api.router",), ("prefix",)),
    ]


@pytest.mark.skipif(sys.version_info < (3, 15), reason="the lazy keyword needs Python 3.15 (PEP 810)")
def test_the_lazy_keyword_is_read_from_the_parsed_source(tmp_path: Path) -> None:
    scope = scope_of(tmp_path, "lazy from pkg import api\nimport pkg.b\nrouter = api.router\n")
    assert runs(scope) == [
        (2, ("pkg", "pkg.api"), False, 1, "keyword", 3),
        (1, ("pkg", "pkg.b"), False, 2, None, None),
    ]


def test_in_place_changes_are_found_by_position_and_scope(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        A = [1]
        use_a_before = A
        A.append(2)
        B = {"k": 1}
        B["k"] = 2
        C = object()
        C.attr = 1
        D = [1]
        def grow():
            D.extend([2])
        E = [1]
        def shadow(E):
            E.append(1)
        def rebind():
            global F
            F = 2
        F = 1
        use = A, B, C, D, E, F
        """,
    )
    before, node_before = stmt_at(scope, 2)
    assert not scope.mutated("A", before, node_before)
    after, node_after = stmt_at(scope, 18)
    assert [name for name in "ABCDEF" if scope.mutated(name, after, node_after)] == ["A", "B", "C", "D", "F"]
    assert ("C", ("attr",)) in scope.mutation_receivers()


def test_a_change_through_a_second_name_or_setattr_changes_the_value(tmp_path: Path) -> None:
    scope = scope_of(
        tmp_path,
        """
        import config
        COMMON = [1]
        ALIAS = COMMON
        ALIAS.append(2)
        PATHS = config.PATHS
        PATHS.append("/x")
        OTHER = [1]
        setattr(config, "PREFIX", "/new")
        use = COMMON, ALIAS, OTHER
        """,
    )
    index, node = stmt_at(scope, 8)
    assert [name for name in ("COMMON", "ALIAS", "OTHER") if scope.mutated(name, index, node)] == ["COMMON", "ALIAS"]
    receivers = scope.mutation_receivers()
    assert ("config", ("PATHS",)) in receivers
    assert ("config", ("PREFIX",)) in receivers


@pytest.mark.parametrize(
    ("alias", "changed"),
    [
        pytest.param("def f():\n    items = COMMON\n", False, id="a function's local"),
        pytest.param("async def f():\n    items: list = COMMON\n", False, id="an async function's annotated local"),
        pytest.param("class C:\n    def f(self):\n        items = COMMON\n", False, id="a method's local"),
        pytest.param("def f():\n    if COMMON:\n        items = COMMON\n", False, id="a local in a block"),
        pytest.param("def f():\n    global items\n    items = COMMON\n", True, id="declared global"),
        pytest.param("def f():\n    class C:\n        items = COMMON\n", True, id="a class body in a function"),
        pytest.param("class C:\n    items = COMMON\n", True, id="a class body"),
        pytest.param("if COMMON:\n    items = COMMON\n", True, id="a module block"),
    ],
)
def test_only_an_alias_that_reaches_the_module_joins_a_module_name(tmp_path: Path, alias: str, changed: bool) -> None:
    scope = scope_of(tmp_path, f"COMMON = [1]\n{alias}items = [2]\nitems.append(3)\n")

    assert scope.mutated("COMMON", None) is changed


_THROUGH_A_LOCAL = {
    "local to global": "def f():\n    global _active\n    chosen = settings\n    _active = chosen\n",
    "outer local to global": (
        "def f():\n    chosen = settings\n    def g():\n        global _active\n        _active = chosen\n"
    ),
    "class body reading a local": "def f():\n    x = settings\n    class C:\n        _active = x\n",
    "nonlocal closure": (
        "def f(new=None):\n    _active = settings\n    def move():\n        nonlocal _active\n"
        "        if new:\n            _active = new\n        _active.PREFIX = '/v2'\n"
    ),
    "nonlocal with a lambda": (
        "def f():\n    _active = settings\n    def move():\n        nonlocal _active\n"
        "        return lambda: setattr(_active, 'PREFIX', '/v2')\n"
    ),
    "returned": "def get():\n    s = settings\n    return s\ns = get()\ns.PREFIX = '/v2'\n",
    "yielded": "def get():\n    s = settings\n    yield s\nfor s in get():\n    s.PREFIX = '/v2'\n",
    "returned in a tuple": "def get():\n    s = settings\n    return s, 1\ns, n = get()\ns.PREFIX = '/v2'\n",
    "an attribute returned": "def get():\n    s = settings\n    return s.db\ns = get()\ns.PREFIX = '/v2'\n",
    "an argument": (
        "def put(x):\n    global _active\n    _active = x\n"
        "def f():\n    s = settings\n    put(s)\ns = _active\ns.PREFIX = '/v2'\n"
    ),
    "its type": "def get():\n    s = settings\n    return type(s)\ns = get()\ns.PREFIX = '/v2'\n",
    "a choice": "def f():\n    global t\n    s = settings\n    t = s or None\ns = t\ns.PREFIX = '/v2'\n",
}


@pytest.mark.parametrize("body", _THROUGH_A_LOCAL.values(), ids=_THROUGH_A_LOCAL)
def test_a_change_that_reaches_the_module_through_a_local_is_found(tmp_path: Path, body: str) -> None:
    change = "" if "PREFIX" in body else "_active.PREFIX = '/v2'\n"
    scope = scope_of(tmp_path, f"settings = object()\n_active = None\n{body}{change}")

    assert scope.mutated("settings", None)


def test_a_change_through_a_returned_local_is_a_change_of_the_imported_name(tmp_path: Path) -> None:
    getter = "def get():\n    config = settings\n    return config\n"
    scope = scope_of(tmp_path, f"from pkg.conf import settings\n{getter}config = get()\nconfig.PREFIX = '/v2'\n")

    assert ("settings", ("PREFIX",)) in scope.mutation_receivers()


def test_the_mutations_and_escapes_of_a_module_read_its_tree_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = scope_of(tmp_path, "settings = object()\ndef f():\n    s = settings\n    return s\n")
    built: list[ast.AST] = []
    of = py_escapes.Names.of

    def counted(tree: ast.AST, parents: dict[int, ast.AST]) -> py_escapes.Names:
        built.append(tree)
        return of(tree, parents)

    monkeypatch.setattr(py_escapes.Names, "of", counted)
    scope.mutation_receivers()
    scope.escapes()

    assert built == [scope.module.tree]


# A walk that does not end takes the machine's memory, so each runs where it can be ended.
_RECEIVERS = """
import ast, json, os, resource, sys, threading, time
from stack_intel import py_sources

def watch():
    unit = 1 if sys.platform == "darwin" else 1024
    while resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit < 10**9:
        time.sleep(0.05)
    os._exit(9)

threading.Thread(target=watch, daemon=True).start()
print(json.dumps(py_sources._collect_mutations(ast.parse(sys.stdin.read())).receivers))
"""


def _reused(times: int) -> str:
    return "from pkg import config\n" + "".join(f"area = config.A{i}\narea.PREFIX = 'x'\n" for i in range(times))


_ALIASED = {
    "reused-name": (_reused(17), ("config", ("A16", "PREFIX"))),
    "reused-past-the-limit": (_reused(600), ("config", ())),
    "elif-ladder": (
        "import config\nif x:\n    table = config.O0\n"
        + "".join(f"elif x == {i}:\n    table = config.O{i}\n" for i in range(1, 18))
        + "table.append(1)\n",
        ("config", ("O17",)),
    ),
    "self-loop": (
        "import tree\nnode = tree.root\nnode = node.next\nnode.value = 1\n",
        ("tree", ("root", "next", "value")),
    ),
    "two-name-loop": (
        "import tree\na = tree.root\nb = a.left\na = b.right\na.value = 1\n",
        ("tree", ("root", "left", "right", "value")),
    ),
    "walk": (
        "import pkg\nm = pkg\nm = m.a\nm = m.b\nm = m.c\nm = m.d\nm.LIMIT = 6\n",
        ("pkg", ("a", "b", "c", "d", "LIMIT")),
    ),
    "multiplying": (
        "import tree\na0 = tree.root\n"
        + "".join(f"a{i} = a{i - 1}.{side}\n" for i in range(1, 25) for side in ("left", "right"))
        + "a24.value = 1\n",
        ("tree", ()),
    ),
}


@pytest.mark.parametrize(("source", "changed"), _ALIASED.values(), ids=_ALIASED)
def test_a_change_through_aliases_is_reported_in_bounded_memory(
    source: str, changed: tuple[str, tuple[str, ...]]
) -> None:
    pytest.importorskip("resource")
    done = subprocess.run(
        [sys.executable, "-c", _RECEIVERS], input=source, capture_output=True, text=True, timeout=60, check=False
    )

    assert done.returncode == 0, done.stderr
    assert changed in {(root, tuple(attrs)) for root, attrs in json.loads(done.stdout)}


@pytest.mark.parametrize("times", [3, 600])
def test_a_change_through_a_reused_second_name_is_found_from_another_module(tmp_path: Path, times: int) -> None:
    sources = load(tmp_path, {"pkg/__init__.py": "", "pkg/config.py": "A0 = object()\n", "pkg/main.py": _reused(times)})

    assert sources.changed_elsewhere("pkg.config", f"A{times - 1}")


def test_a_change_through_another_modules_second_name_is_found(tmp_path: Path) -> None:
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/guards.py": "COMMON = [1]\nEXTRA = COMMON\nOTHER = [1]\n",
            "pkg/main.py": "from pkg.guards import EXTRA\nEXTRA.extend([2])\n",
        },
    )
    assert sources.changed_elsewhere("pkg.guards", "COMMON")
    assert not sources.changed_elsewhere("pkg.guards", "OTHER")


def test_a_change_made_through_another_modules_import_is_found(tmp_path: Path) -> None:
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/guards.py": "COMMON = []\nOTHER = []\n",
            "pkg/a.py": "from pkg.guards import COMMON\nCOMMON.append(1)\n",
            "pkg/b.py": "import pkg.guards\npkg.guards.OTHER[0:0] = [1]\n",
            "pkg/c.py": "import pkg.guards as g\ng.SETTING = 1\n",
        },
    )
    assert sources.changed_elsewhere("pkg.guards", "COMMON")
    assert sources.changed_elsewhere("pkg.guards", "OTHER")
    assert sources.changed_elsewhere("pkg.guards", "SETTING")
    assert not sources.changed_elsewhere("pkg.guards", "UNTOUCHED")


def test_the_changes_of_a_module_are_read_from_its_tree_once_however_often_it_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["PREFIX", "OTHER", "THIRD", "UNTOUCHED"]
    sources = load(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/consts.py": "".join(f"{name} = '/x'\n" for name in names),
            "pkg/a.py": "from pkg import consts\nconsts.PREFIX = '/a'\nsetattr(consts, 'OTHER', '/a')\n",
            "pkg/b.py": "def f():\n    from pkg import consts\n    consts.THIRD = '/b'\n",
        },
    )

    def answers() -> list[tuple[str | None, bool]]:
        return [(sources.changed_elsewhere("pkg.consts", n), sources.escaped_elsewhere("pkg.consts", n)) for n in names]

    first = answers()
    changed = "changed in place by another module (pkg/{})"
    assert [reason for reason, _ in first] == [
        changed.format("a.py:2"),
        changed.format("a.py:2"),
        changed.format("b.py:3"),
        "handed on by another module (pkg/a.py:2)",
    ]
    walked: list[ast.Module] = []
    walk = ast.walk

    def counted(node: ast.AST) -> Iterator[ast.AST]:
        if isinstance(node, Module):
            walked.append(node)
        return walk(node)

    monkeypatch.setattr(ast, "walk", counted)
    # A load after which no file changed keeps each module, and what was read from its tree.
    sources.load()

    assert answers() == first
    assert walked == []


@pytest.mark.scaling
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("from pkg import consts\n", None),
        ("from pkg import consts\nlog(consts)\n", "handed on by another module (pkg/m0.py:2)"),
    ],
    ids=["read", "handed_on"],
)
def test_the_importers_of_a_module_are_not_gone_through_again_for_each_of_its_names(
    tmp_path: Path, body: str, reason: str | None
) -> None:
    """A module that 1,000 modules import has a name in each. Asking about 1,600 of its names costs about
    what asking about 2 does, which is indexing the files; going through the importers, or through what
    they do with it, for each name made it many times as much.
    """
    import scaling_check

    files = {"pkg/__init__.py": "", "pkg/consts.py": "".join(f"A{i} = '/x'\n" for i in range(1600))}
    files |= {f"pkg/m{i}.py": body for i in range(1000)}
    sources = load(tmp_path, files)

    def ask(names: int) -> None:
        changes = ChangesElsewhere(sources)
        for i in range(names):
            assert changes.changed_elsewhere("pkg.consts", f"A{i}") == reason

    ask(2)
    scaling_check.assert_costs_like(1600, 2, ask, max_ratio=4.0)


@pytest.mark.scaling
def test_finding_the_block_of_a_use_stays_linear_in_one_wrapped_module() -> None:
    """A module wrapped in one ``try:`` put every statement under one top-level
    index, and each use scanned all of them (2,000 uses took seconds).

    The same number of uses is timed in a short module and in one 16 times as
    long, so both sides touch about as much memory. A scan makes the long one
    about 16 times as slow.
    """
    import scaling_check

    def make(n: int) -> tuple[ModuleScope, list[tuple[str, ast.AST]]]:
        source = "try:\n" + "".join(f"    x{i} = {i}\n    y{i} = x{i}\n" for i in range(n)) + "except E:\n    pass\n"
        tree = ast.parse(source)
        uses: list[tuple[str, ast.AST]] = [
            (n.id, n) for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        ]
        mod = PyModule("pkg.m", Path("m.py"), "m.py", code_paths.FileStamp(0, 0, 0, 0), tree, source, False)
        return ModuleScope(mod, lambda level, target: target), uses[:: len(uses) // 500][:500]

    def run(made: tuple[ModuleScope, list[tuple[str, ast.AST]]]) -> None:
        scope, uses = made
        for name, node in uses:
            scope.reaching(name, 0, node)

    scaling_check.assert_costs_like(make(16000), make(1000), run, max_ratio=4.0)
