"""`symbol_refs` for Python against the locked ty: what is proven, what is listed as not proven, and
that every engine failure gives the not-proven answer.

``STACK_INTEL_TY_CANARY=1`` (the weekly job on the newest ty) makes the installed version the tested
one for these tests; the product has no such switch.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import nav_fixture
import pytest
from fixture_repo import hermetic_git
from mcp.types import CallToolResult
from nav_fixture import fake_engine

from stack_intel import cli, code_paths, lsp_session, nav, nav_python, presenters, queries, tool_answers
from stack_intel import server as mcp_server
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the engine session uses POSIX process groups")

REPO_ROOT = Path(__file__).resolve().parent.parent
CANARY_ENV = "STACK_INTEL_TY_CANARY"

Sites = set[tuple[str, int]]


@pytest.fixture(autouse=True)
def tested_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get(CANARY_ENV) == "1":
        monkeypatch.setattr(nav_python, "TESTED_TY", nav_python.installed_version())


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    return nav_fixture.build(tmp_path / "repo").resolve()


def asker(root: Path) -> Callable[..., nav.NavAnswer]:
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])

    def answer(name: str, view: nav.View = "references", **arguments: Any) -> nav.NavAnswer:
        arguments = {"at": None, "file_hint": None, "side": "both", **arguments}
        return runtime.symbol_refs(name, view=view, **arguments)

    return answer


@pytest.fixture
def ask(repo: Path) -> Callable[..., nav.NavAnswer]:
    return asker(repo)


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Path]:
    """Builds the repository of one group of ``nav_fixture.CASES``."""
    hermetic_git(monkeypatch, tmp_path / "home")
    return lambda group: nav_fixture.build(tmp_path / group, nav_fixture.CASES[group]).resolve()


def real_engine() -> list[str]:
    return nav_python.engine_command()


def use_fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, upstream: bool = True, **spec: Any) -> None:
    """Put a ``fake_lsp.py`` in front of the real ty, or in its place."""
    if upstream:
        spec["upstream"] = real_engine()
    else:
        spec.setdefault("version", f"{nav_python.TESTED_TY} (fake)")
    command = fake_engine(tmp_path, **spec)
    monkeypatch.setattr(nav_python, "engine_command", lambda: command)


def lines(sites: tuple[nav.Site, ...]) -> Sites:
    return {(site.file, site.line) for site in sites}


def residual(answer: nav.NavAnswer, status: str, reason: str) -> Sites:
    return {
        (site.file, site.line) for r in answer.residuals if (r.status, r.reason) == (status, reason) for site in r.sites
    }


def text_of(answer: nav.NavAnswer, limit: int | None = nav.DEFAULT_FILES, budget: int | None = None) -> str:
    return presenters.navigation(queries.symbol_refs(answer, limit=limit), budget=budget).text


def location(file: Path, line: int, character: int, length: int = 1) -> dict[str, Any]:
    """An LSP ``Location`` of ``length`` characters; ``line`` and ``character`` are 0-based."""
    end = {"line": line, "character": character + length}
    return {"uri": file.as_uri(), "range": {"start": {"line": line, "character": character}, "end": end}}


def children() -> list[int]:
    listed = subprocess.run(
        ["pgrep", "-P", str(os.getpid())], capture_output=True, text=True, check=False
    ).stdout.split()
    return sorted(int(pid) for pid in listed)


TOTAL_PRICE_PROVEN: Sites = {
    ("shop/__init__.py", 1),  # the re-export
    ("shop/alias_use.py", 1),  # the import under another name
    ("shop/local_import.py", 2),  # the import inside a function
    ("shop/local_import.py", 4),
    ("shop/pricing.py", 16),
    ("shop/reexport_use.py", 1),
    ("shop/reexport_use.py", 5),
    ("shop/star_use.py", 5),  # reached through a star import
}


def test_a_module_function_through_imports_of_every_kind(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total_price")
    assert answer.status == "proven"
    assert answer.engine == f"ty {nav_python.TESTED_TY}"
    assert answer.target is not None
    assert (answer.target.file, answer.target.line, answer.target.column) == ("shop/pricing.py", 5, 5)
    assert answer.target.header.startswith("def total_price(items: list[int]) -> int")
    assert lines(answer.sites) == TOTAL_PRICE_PROVEN
    assert len(answer.sites) == 9  # `reexport_use.py` line 5 holds two
    assert {site.role for site in answer.sites if site.line in (1, 2)} == {"imports"}
    assert nav.counts_add_up(answer)


def test_what_cannot_be_resolved_is_listed_and_never_proven(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total_price")
    # An attribute of an untyped value.
    assert residual(answer, "not_proven", "unknown_receiver") == {("shop/dynamic.py", 9)}
    # getattr with the name in a string, `__all__`, and mock.patch.object.
    assert residual(answer, "not_proven", "string") == {
        ("shop/dynamic.py", 5),
        ("shop/__init__.py", 3),
        ("tests/test_patch.py", 8),
    }
    assert answer.comments == 1
    assert residual(answer, "not_checked", "syntax_error") == {("shop/broken.py", 1), ("shop/broken.py", 4)}
    assert not lines(answer.sites) & {("shop/dynamic.py", 9), ("shop/dynamic.py", 5), ("shop/broken.py", 4)}


def test_a_name_shadowed_in_a_nested_scope_and_a_method_of_the_same_name_are_other_definitions(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("total_price")
    assert residual(answer, "other_definition", "another_definition") == {
        ("shop/shadow.py", 2),
        ("shop/shadow.py", 5),
        ("shop/report.py", 2),
        ("shop/report.py", 7),
    }
    (others,) = [r for r in answer.residuals if r.status == "other_definition"]
    assert dict(others.owners) == {"Report.total_price shop/report.py:2": 2, "total_price shop/shadow.py:2": 2}
    assert not {site.file for site in answer.sites} & {"shop/shadow.py", "shop/report.py"}


def test_a_method_on_a_typed_receiver_an_untyped_fixture_and_another_class(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("Basket.total")
    assert lines(answer.sites) == {("shop/typed.py", 5), ("shop/classes.py", 14)}
    assert residual(answer, "not_proven", "unknown_receiver") == {("tests/test_basket.py", 2)}
    assert residual(answer, "other_definition", "possible_override") == {("shop/pricing.py", 20), ("shop/typed.py", 9)}
    assert nav.counts_add_up(answer)
    assert answer.identifier_sites == 7


def test_a_receiver_of_two_classes_is_a_reference_of_both_methods_and_proven_for_neither(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    """`either.py` calls it on a value that is a Basket or a Ledger, and the engine lists the site
    as a reference of each method.
    """
    for name in ("Basket.total", "Ledger.total"):
        answer = ask(name)
        assert ("shop/either.py", 5) not in lines(answer.sites)
        assert residual(answer, "not_proven", "several_definitions") == {("shop/either.py", 5)}
        assert "not proven: 1 site that may be this or another definition" in text_of(answer)


def test_a_class_as_constructor_annotation_isinstance_argument_and_quoted_annotation(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("Basket")
    assert lines(answer.sites) == {
        ("shop/classes.py", 1),
        ("shop/classes.py", 4),  # annotation
        ("shop/classes.py", 5),  # constructor
        ("shop/classes.py", 9),  # isinstance
        ("shop/classes.py", 12),
        ("shop/typed.py", 1),
        ("shop/typed.py", 4),
        ("shop/either.py", 1),
        ("shop/either.py", 4),
        ("shop/quoted.py", 1),
        ("shop/quoted.py", 4),
        ("tests/conftest.py", 3),
        ("tests/conftest.py", 8),
    }
    quoted = [site for site in answer.sites if site.in_string]
    assert [(site.file, site.line) for site in quoted] == [("shop/quoted.py", 4)] * 2
    assert answer.residuals == ()
    assert nav.counts_add_up(answer)
    assert {site.role for site in answer.sites if site.file == "tests/conftest.py"} == {"imports", "tests"}


def test_a_class_in_an_except_clause(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("PricingError")
    assert lines(answer.sites) == {("shop/pricing.py", 7), ("shop/classes.py", 1), ("shop/classes.py", 15)}
    assert answer.residuals == ()


def test_callers_name_each_caller_and_a_call_through_another_name(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total_price", "callers")
    callers = {(caller.name, caller.file): caller.lines for caller in answer.callers}
    assert callers == {
        ("cheapest", "shop/alias_use.py"): (5,),  # calls it as `price_of`
        ("later", "shop/local_import.py"): (4,),
        ("total", "shop/pricing.py"): (16,),
        ("twice", "shop/reexport_use.py"): (5, 5),
        ("starred", "shop/star_use.py"): (5,),
    }
    assert answer.not_calls == 4  # the four imports
    assert "5 callers, 6 call sites" in text_of(answer)
    # The broken file's caller is the engine's guess from a file that does not parse.
    assert "unfinished" not in text_of(answer)


def test_the_text_of_an_answer(ask: Callable[..., nav.NavAnswer]) -> None:
    assert text_of(ask("total_price"), budget=nav.TEXT_BUDGET["references"]) == (
        "total_price  shop/pricing.py:5\n"
        "  def total_price(items: list[int]) -> int:\n"
        f"9 references in 6 files (whole project, from disk; ty {nav_python.TESTED_TY})\n"
        "  other code: 5 sites, 4 files\n"
        "  imports: 4 sites, 4 files\n"
        "  files:\n"
        "    shop/reexport_use.py: 1,5,5\n"
        "    shop/local_import.py: 2,4\n"
        "    shop/__init__.py: 1\n"
        "    shop/alias_use.py: 1\n"
        "    shop/pricing.py: 16\n"
        "    shop/star_use.py: 5\n"
        "not proven: 1 site where the receiver has no known type:\n"
        "    shop/dynamic.py: 9\n"
        "other definitions: 4 sites of another `total_price`: Report.total_price shop/report.py:2 (2), "
        "total_price shop/shadow.py:2 (2):\n"
        "    shop/report.py: 2,7\n"
        "    shop/shadow.py: 2,5\n"
        "not proven: 3 strings mention `total_price` (rename by hand):\n"
        "    shop/__init__.py: 3\n"
        "    shop/dynamic.py: 5\n"
        "    tests/test_patch.py: 8\n"
        "not checked: 2 sites in 1 file with a syntax error:\n"
        "    shop/broken.py: 1,4\n"
        "1 comment mentions it"
    )


def test_an_answer_with_nothing_unproven_has_no_such_line(ask: Callable[..., nav.NavAnswer]) -> None:
    text = text_of(ask("PricingError"))
    assert "not proven" not in text
    assert "not checked" not in text
    assert "other definitions" not in text


def test_a_module_of_the_same_name_is_never_a_site_of_the_variable(case: Callable[[str], Path]) -> None:
    """The engine answers a module with an empty range at the top of its file, which is where the
    variable is written.
    """
    answer = asker(case("module"))("version")
    assert lines(answer.sites) == {("pkg/by_name.py", 1), ("pkg/by_name.py", 3)}
    (others,) = [r for r in answer.residuals if r.status == "other_definition"]
    assert lines(others.sites) == {("pkg/by_module.py", 1), ("pkg/by_module.py", 2), ("pkg/by_name.py", 1)}
    assert dict(others.owners) == {"the module pkg/version.py": 3}
    assert nav.counts_add_up(answer)


@pytest.mark.parametrize("line", [1, 8])
def test_a_use_after_a_redefinition_is_proven_for_neither_definition(case: Callable[[str], Path], line: int) -> None:
    answer = asker(case("redefined"))("twice", at=f"lib/redef.py:{line}")
    assert answer.status == "proven"
    assert answer.sites == ()
    assert residual(answer, "not_proven", "several_definitions") == {("lib/redef.py", 5), ("lib/redef.py", 12)}
    assert residual(answer, "other_definition", "another_definition") == {("lib/redef.py", 9 - line)}


def test_a_name_imported_or_defined_or_starred_twice_is_not_proven(case: Callable[[str], Path]) -> None:
    ask = asker(case("redefined"))
    fallback = ask("loads")
    assert fallback.sites == ()
    assert residual(fallback, "not_proven", "several_definitions") == {("lib/fallback.py", 7)}
    helper = ask("helper", at="lib/a.py:1")
    # The plain import is this definition alone; after a second definition or a second star import it is not.
    assert lines(helper.sites) == {("lib/plain.py", 1), ("lib/plain.py", 3), ("lib/shadow.py", 1)}
    assert residual(helper, "not_proven", "several_definitions") == {
        ("lib/shadow.py", 3),
        ("lib/shadow.py", 10),
        ("lib/star.py", 4),
    }
    assert nav.counts_add_up(helper)


def test_an_overloaded_function_is_one_definition_and_its_calls_are_proven(case: Callable[[str], Path]) -> None:
    ask = asker(case("groups"))
    # The overloads and the implementation are not three candidates to choose from.
    answer = ask("convert", file_hint="overloads")
    assert answer.status == "proven"
    assert answer.target is not None
    assert answer.target.line == 6
    assert lines(answer.sites) >= {("lib/overloads.py", 8), ("lib/overloads.py", 9), ("lib/overloads.py", 13)}
    assert ("lib/local.py", 1) in lines(answer.sites)
    # In `local.py` a function of the same name follows the import: its uses are of either.
    assert residual(answer, "not_proven", "several_definitions") == {("lib/local.py", 3), ("lib/local.py", 10)}
    assert residual(answer, "other_definition", "another_definition") == {("lib/local.py", 6)}
    assert nav.counts_add_up(answer)
    assert ask("convert", at="lib/overloads.py:13").target == answer.target
    assert lines(ask("convert", at="lib/overloads.py:9").sites) >= {("lib/overloads.py", 6), ("lib/overloads.py", 13)}


def test_a_property_read_and_a_setter_write_are_proven(case: Callable[[str], Path]) -> None:
    answer = asker(case("groups"))("Gauge.level")
    assert answer.status == "proven"
    assert answer.target is not None
    assert answer.target.line == 3
    assert lines(answer.sites) == {
        ("lib/gauge.py", 6),  # `@level.setter`
        ("lib/gauge.py", 7),
        ("lib/gauge.py", 12),  # the write
        ("lib/gauge.py", 13),  # the read
    }
    assert answer.residuals == ()


def test_two_plain_functions_of_one_name_are_not_a_group(case: Callable[[str], Path]) -> None:
    answer = asker(case("redefined"))("twice")
    assert answer.status == "ambiguous"
    assert len(answer.candidates) == 2


@pytest.mark.parametrize("name", ["twice", "thrice", "once", "again"])
def test_a_decorator_named_overload_that_is_not_typings_groups_nothing(case: Callable[[str], Path], name: str) -> None:
    answer = asker(case("lookalikes"))(name)
    assert answer.status == "ambiguous"
    assert len(answer.candidates) == 2


@pytest.mark.parametrize("star", ["from lib.fake import *", "from .fake import *"])
def test_a_star_import_from_another_module_may_rebind_overload(star: str) -> None:
    assert nav_python._overload_names(ast.parse("from typing import overload\n")) == ({"overload"}, set())
    assert nav_python._overload_names(ast.parse(f"from typing import overload\n{star}\n")) == (set(), set())
    assert nav_python._overload_names(ast.parse("import typing as t\nfrom typing import *\n")) == (set(), {"t"})


def test_typings_overload_under_another_name_groups(case: Callable[[str], Path]) -> None:
    answer = asker(case("lookalikes"))("conv")
    assert answer.status == "proven", answer.detail
    assert lines(answer.sites) == {("lib/alias.py", line) for line in (8, 9, 13)}
    assert answer.residuals == ()


def test_a_pyw_file_a_shebang_script_and_a_ligature_spelling_are_sites(case: Callable[[str], Path]) -> None:
    result = queries.symbol_refs(asker(case("spellings"))("find"), limit=None)
    answer = result.answer
    assert answer.status == "proven", answer.detail
    assert lines(answer.sites) == {
        *((file, line) for file in ("pkg/gui.pyw", "pkg/ligature.py") for line in (1, 2)),
        *((file, line) for file in ("bin/tool", "bin/runner") for line in (2, 3)),
    }
    # A shell script and a file of prose without an extension are not Python.
    assert answer.residuals == ()
    assert answer.identifier_sites == 9
    assert result.analysis["complete"] is True


def test_a_script_a_pyw_file_and_a_stub_that_do_not_parse_are_not_checked(case: Callable[[str], Path]) -> None:
    result = queries.symbol_refs(asker(case("unparsed"))("helper", at="pkg/core.py:1"), limit=None)
    answer = result.answer
    assert answer.status == "proven", answer.detail
    assert answer.sites == ()
    assert residual(answer, "not_checked", "syntax_error") == {
        ("pkg/gui.pyw", 1),
        ("pkg/gui.pyw", 2),
        ("pkg/core.pyi", 1),
        ("pkg/core.pyi", 2),
        ("bin/old", 2),
        ("bin/old", 3),
    }
    assert nav.counts_add_up(answer)
    assert result.analysis["complete"] is False


def test_a_reference_in_a_script_is_an_unproven_caller_and_never_a_reference_that_is_no_call(
    case: Callable[[str], Path],
) -> None:
    result = queries.symbol_refs(asker(case("spellings"))("find", "callers"), limit=None)
    answer = result.answer
    assert {(caller.file, caller.lines) for caller in answer.callers} == {
        ("pkg/gui.pyw", (2,)),
        ("pkg/ligature.py", (2,)),
    }
    in_scripts = {(file, line) for file in ("bin/tool", "bin/runner") for line in (2, 3)}
    assert residual(answer, "not_proven", "calls_unread") == in_scripts
    assert not in_scripts & lines(answer.sites)
    assert answer.not_calls == 2  # the imports of the two files the engine reads
    assert nav.counts_add_up(answer)
    assert result.analysis["complete"] is False
    assert "4 sites in 2 files the engine's call hierarchy does not read" in presenters.navigation(result).text


def test_a_failure_lists_the_engines_sites_beside_the_spelled_ones(
    case: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = case("spellings")
    extra = location(root / "pkg/__init__.py", 0, 0, 4)
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": {"append": extra}})
    answer = asker(root)("find")
    assert (answer.status, answer.cause) == ("not_proven", "engine_inconsistent")
    listed = residual(answer, "not_proven", "engine")
    assert ("pkg/__init__.py", 1) in listed
    assert {("pkg/gui.pyw", 2), ("bin/tool", 3), ("pkg/core.py", 1)} <= listed
    assert answer.identifier_sites == 10
    assert nav.counts_add_up(answer)


def test_a_stub_beside_its_module_is_listed_and_its_callers_are_found(case: Callable[[str], Path]) -> None:
    ask = asker(case("stubs"))
    answer = ask("stubbed")
    assert lines(answer.sites) == {("lib/stubbed.pyi", 1), ("lib/use_stub.py", 1), ("lib/use_stub.py", 5)}
    assert residual(answer, "not_checked", "notebook") == {("notes/explore.ipynb", 1)}
    assert "not checked: 3 sites in 1 file that are notebooks" in text_of(answer)
    callers = ask("stubbed", "callers")
    assert [(c.name, c.file, c.lines) for c in callers.callers] == [("caller", "lib/use_stub.py", (5,))]
    assert callers.not_calls == 2


def test_a_stub_that_only_uses_the_name_is_a_reference(
    case: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ask = asker(case("stubs"))
    answer = ask("Gadget")
    assert answer.status == "proven", answer.detail
    assert lines(answer.sites) == {("lib/stubbed.pyi", 3), ("lib/native.pyi", 1), ("lib/native.pyi", 3)}
    use_fake(monkeypatch, tmp_path, version="9.9.0")
    assert residual(ask("Gadget"), "not_proven", "engine") >= {("lib/native.pyi", 3), ("lib/stubbed.pyi", 3)}


def test_a_notebook_alone_is_not_zero_references(case: Callable[[str], Path]) -> None:
    root = case("stubs")
    (root / "lib" / "use_stub.py").unlink()
    (root / "lib" / "stubbed.pyi").unlink()
    result = queries.symbol_refs(asker(root)("stubbed"), limit=nav.DEFAULT_FILES)
    assert result.answer.sites == ()
    assert result.analysis["complete"] is False
    assert "    notes/explore.ipynb: 1,1,1" in presenters.navigation(result).text


def test_same_named_methods_of_other_classes_are_possible_overrides_and_listed(case: Callable[[str], Path]) -> None:
    answer = asker(case("classes"))("Base.step")
    assert lines(answer.sites) == {("app/shapes.py", 19)}
    assert len(answer.sites) == 1
    assert residual(answer, "other_definition", "possible_override") == {
        ("app/shapes.py", 10),  # the override
        ("app/shapes.py", 15),  # a Protocol the class satisfies
        ("app/shapes.py", 19),
    }
    assert text_of(answer).endswith(
        "possible overrides: 4 sites of `step` in other classes (renaming one breaks an override): "
        "Child.step app/shapes.py:10 (2), Runner.step app/shapes.py:15 (2):\n"
        "    app/shapes.py: 10,15,19,19"
    )


def test_file_hint_is_applied_before_the_module_level_preference(case: Callable[[str], Path]) -> None:
    ask = asker(case("classes"))
    assert ask("process").target == ask("process", file_hint="helpers").target
    hinted = ask("process", file_hint="service.py")
    assert hinted.status == "proven"
    assert hinted.target is not None
    assert (hinted.target.name, hinted.target.file, hinted.target.line) == ("Service.process", "app/service.py", 2)


def test_the_answer_is_headed_by_the_definition_at_names(case: Callable[[str], Path]) -> None:
    answer = asker(case("classes"))("Base.step", at="app/shapes.py:10")
    assert answer.target is not None
    assert answer.target.name == "Child.step"
    assert text_of(answer).startswith("Child.step  app/shapes.py:10\n")
    # A use picks its definition, and the answer is headed by that definition's own name.
    by_use = asker(case("classes"))("step", at="app/service.py:7")
    assert by_use.status == "not_found"
    by_use = asker(case("classes"))("Service.process", at="tests/test_service.py:1")
    assert by_use.target is not None
    assert by_use.target.name == "process"


def test_each_unresolved_site_has_its_own_reason(case: Callable[[str], Path]) -> None:
    answer = asker(case("classes"))("process", file_hint="helpers")
    assert residual(answer, "not_proven", "unknown_receiver") == {("tests/test_service.py", 5)}
    # A capture of a `case` has no receiver.
    assert residual(answer, "not_proven", "unresolved") == {("tests/test_service.py", 10)}
    assert "not proven: 1 site the engine names no definition for" in text_of(answer)


@pytest.mark.os_dependent
def test_a_byte_order_mark_old_line_ends_and_a_form_feed_do_not_move_a_site(case: Callable[[str], Path]) -> None:
    root = case("text")
    (root / "pkg" / "linked.py").symlink_to("../outside/real.py")
    answer = asker(root)("widget")
    assert answer.status == "proven", answer.detail
    assert [(s.file, s.line, s.column) for s in answer.sites] == [
        ("outside/real.py", 1, 22),
        ("outside/real.py", 2, 1),
        ("pkg/astral.py", 1, 22),
        ("pkg/astral.py", 2, 10),
        ("pkg/bom.py", 1, 22),
        ("pkg/bom.py", 1, 30),
        ("pkg/crlf.py", 1, 22),
        ("pkg/crlf.py", 3, 1),
        ("pkg/form_feed.py", 1, 22),
        ("pkg/form_feed.py", 3, 1),
        ("pkg/old_mac.py", 1, 22),
        ("pkg/old_mac.py", 2, 1),
    ]
    assert residual(answer, "not_checked", "encoding") == {
        ("pkg/latin.py", 2),
        ("pkg/latin.py", 3),
        ("pkg/bad_utf8.py", 1),
        ("pkg/bad_utf8.py", 3),
    }
    assert residual(answer, "not_checked", "symlink") == {("pkg/linked.py", 1), ("pkg/linked.py", 2)}
    text = text_of(answer, limit=None)
    assert "not checked: 4 sites in 2 files not in UTF-8" in text
    assert "not checked: 2 sites in 1 file that are symbolic links" in text
    assert "no known type" not in text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_file_that_cannot_be_read_is_listed_as_not_checked(repo: Path, ask: Callable[..., nav.NavAnswer]) -> None:
    (repo / "shop" / "star_use.py").chmod(0)
    result = queries.symbol_refs(ask("PricingError"), limit=nav.DEFAULT_FILES)
    assert result.answer.status == "proven"
    assert result.answer.unread == ("shop/star_use.py",)
    assert result.analysis["complete"] is False
    assert "not checked: 1 file could not be read: shop/star_use.py" in presenters.navigation(result).text


def test_complete_is_true_only_when_every_site_is_a_proven_reference(ask: Callable[..., nav.NavAnswer]) -> None:
    assert queries.symbol_refs(ask("PricingError"), limit=None).analysis["complete"] is True
    assert queries.symbol_refs(ask("total_price"), limit=None).analysis["complete"] is False
    # A string that mentions the name is a place a rename would miss.
    assert ask("Basket").residuals == ()
    assert queries.symbol_refs(ask("no_such_name"), limit=None).analysis["complete"] is True


def test_a_name_with_several_definitions_is_ambiguous_until_narrowed(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total")
    assert answer.status == "ambiguous"
    assert answer.sites == ()
    assert [(c.container, c.file, c.line) for c in answer.candidates] == [
        ("Basket", "shop/pricing.py", 15),
        ("Ledger", "shop/pricing.py", 20),
    ]
    assert all(c.header.startswith("def total(self) -> int") for c in answer.candidates)
    assert "has 2 definitions" in text_of(answer)
    assert lines(ask("total", at="shop/pricing.py:20").sites) == {("shop/typed.py", 9)}
    assert lines(ask("Ledger.total").sites) == {("shop/typed.py", 9)}


def test_at_on_a_use_picks_the_definition_that_use_means(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total", at="shop/typed.py:9")
    assert answer.target is not None
    assert (answer.target.file, answer.target.line) == ("shop/pricing.py", 20)
    shadowed = ask("total_price", at="shop/shadow.py:5")
    assert shadowed.target is not None
    assert (shadowed.target.file, shadowed.target.line) == ("shop/shadow.py", 2)
    assert lines(shadowed.sites) == {("shop/shadow.py", 5)}
    assert ask("total_price", at="shop/typed.py:1").status == "not_found"


def test_a_plain_name_means_the_module_level_definition_and_file_hint_narrows(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    # `total_price` is also a method and a nested function; neither makes the plain name ambiguous.
    assert ask("total_price").status == "proven"
    assert ask("total", file_hint="nowhere").status == "not_found"
    assert ask("Report.total_price").target is not None


def test_an_unknown_name_is_not_found(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("no_such_name")
    assert answer.status == "not_found"
    assert answer.requests == 0
    assert text_of(answer) == "No definition of 'no_such_name' found."


def test_a_name_only_a_file_that_does_not_parse_spells_is_not_found_but_not_checked(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    note = "shop/broken.py could not be parsed, so whether it defines `unfinished` is not known"
    answer = ask("unfinished")
    assert (answer.status, answer.unchecked) == ("not_found", (note,))
    assert not queries.NavResult(answer, None).analysis["complete"]
    assert text_of(answer) == f"No definition of 'unfinished' found.\nnot checked: {note}"
    assert ask("no_such_name").unchecked == ()


def test_at_on_a_file_that_does_not_parse_says_why_it_cannot_answer(ask: Callable[..., nav.NavAnswer]) -> None:
    note = "shop/broken.py could not be parsed, so whether it defines `unfinished` is not known"
    on_line = ask("unfinished", at="shop/broken.py:3")
    assert (on_line.status, on_line.unchecked) == ("not_found", (note,))
    assert text_of(on_line) == f"`unfinished` on shop/broken.py:3 is not checked\nnot checked: {note}"
    # The file's words are all read, so a line that does not spell the name is known not to.
    elsewhere = ask("unfinished", at="shop/broken.py:1")
    assert (elsewhere.detail, elsewhere.unchecked) == ("`unfinished` is not written on shop/broken.py:1", ())


def test_limit_counts_files_and_null_lists_every_site(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total_price")
    one = text_of(answer, limit=1)
    assert "    shop/reexport_use.py: 1,5,5\n    … 5 more files, 6 sites (limit=null lists all)" in one
    assert "shop/local_import.py" not in one
    assert "more file" not in text_of(answer, limit=None)
    payload = presenters.navigation(queries.symbol_refs(answer, limit=1)).payload
    assert {site["file"] for site in payload["sites"]} == {"shop/reexport_use.py"}
    assert (payload["reference_count"], payload["file_count"], payload["omitted_files"]) == (9, 6, 5)


def test_a_name_used_everywhere_fits_the_default_budgets(repo: Path, ask: Callable[..., nav.NavAnswer]) -> None:
    for number in range(60):
        uses = "\n".join(f"    total_price([{line}])" for line in range(40))
        untyped = "\n".join(f"    value.total_price({line})" for line in range(5))
        (repo / "shop" / f"bulk_{number:02}.py").write_text(
            (
                f"from shop.pricing import total_price\n\n\ndef many(value):\n{uses}\n{untyped}\n"
                '    return "total_price"\n'
            ),
            encoding="utf-8",
        )
    answer = ask("total_price")
    assert len(answer.sites) == 9 + 60 * 41
    assert nav.counts_add_up(answer)
    references = text_of(answer, budget=nav.TEXT_BUDGET["references"])
    assert len(references) <= nav.TEXT_BUDGET["references"]
    assert "more files" in references
    assert "not proven: 301 sites" in references
    callers = text_of(ask("total_price", "callers"), budget=nav.TEXT_BUDGET["callers"])
    assert len(callers) <= nav.TEXT_BUDGET["callers"]
    assert "more callers" in callers
    everything = text_of(answer, limit=None)
    assert everything.count("shop/bulk_") >= 60 * 3


@pytest.mark.budget
def test_a_call_with_a_warm_index_and_a_cold_engine_meets_the_time_budget(ask: Callable[..., nav.NavAnswer]) -> None:
    ask("total_price")
    seconds = []
    for _ in range(20):
        start = time.perf_counter()
        assert ask("total_price").status == "proven"
        seconds.append(time.perf_counter() - start)
    seconds.sort()
    print(f"\np50 {statistics.median(seconds):.2f}s, p95 {seconds[18]:.2f}s")
    assert statistics.median(seconds) <= 0.5
    assert seconds[18] <= 1.5


def test_sites_past_the_cap_are_not_checked(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nav_python, "MAX_RESIDUAL", 3)
    answer = ask("total_price")
    # Fourteen identifiers of files that parse are asked, the nine the engine lists first: three are
    # asked and proven, and the rest are counted as unasked, listed or not.
    assert len(answer.sites) == 3
    assert len(answer.residuals[-1].sites) == 11
    assert answer.requests == 1 + 3
    assert nav.counts_add_up(answer)
    assert "not checked: 11 more sites (name too common; pass at=)" in text_of(answer)


ALL_SPELLED = 17  # identifiers that spell `total_price`, the definition included


def assert_not_proven(answer: nav.NavAnswer, cause: str, listed: int = ALL_SPELLED) -> None:
    assert (answer.status, answer.cause) == ("not_proven", cause)
    assert answer.sites == ()
    assert answer.callers == ()
    assert residual(answer, "not_proven", "engine") >= TOTAL_PRICE_PROVEN | {("shop/pricing.py", 5)}
    assert sum(len(r.sites) for r in answer.residuals if r.reason == "engine") == listed == answer.identifier_sites
    assert nav.counts_add_up(answer)
    text = text_of(answer)
    assert text.startswith(f"not proven: {cause}: ")
    assert " Fix: " in text.splitlines()[0]
    assert f"{listed} sites spell `total_price` in " in text
    assert "; none is proven:" in text
    assert "Traceback" not in text
    assert "references in" not in text
    payload = presenters.navigation(queries.symbol_refs(answer, limit=None)).payload
    assert (payload["status"], payload["cause"], payload["sites"]) == ("not_proven", cause, [])
    assert queries.symbol_refs(answer, limit=None).analysis["complete"] is False


def test_a_missing_engine_binary(ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch) -> None:
    import ty

    def missing() -> str:
        raise FileNotFoundError("no ty binary")

    monkeypatch.setattr(ty, "find_ty_bin", missing)
    answer = ask("total_price")
    assert_not_proven(answer, "engine_unavailable")
    assert "uv sync" in answer.fix
    assert answer.requests == 0


def test_a_ty_on_path_never_answers(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A repository's own ty, or any other on PATH, is not the tested one."""
    marker = tmp_path / "ran"
    stray = tmp_path / "bin" / "ty"
    stray.parent.mkdir()
    stray.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
    stray.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stray.parent}{os.pathsep}{os.environ['PATH']}")
    assert Path(nav_python.engine_command()[0]) != stray
    assert ask("PricingError").status == "proven"
    assert not marker.exists()


def test_an_engine_of_another_version(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, version="9.9.0 (abc 2027-01-01)")
    answer = ask("total_price")
    assert_not_proven(answer, "engine_version")
    assert "ty 9.9.0 answered" in answer.detail
    assert nav_python.TESTED_TY in answer.detail
    assert answer.requests == 0  # nothing is asked of an engine that failed its check


def test_an_engine_without_a_needed_capability(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, drop_capability="callHierarchyProvider")
    answer = ask("total_price")
    assert_not_proven(answer, "engine_capability")
    assert "callHierarchyProvider" in answer.detail


def test_an_engine_counting_columns_in_bytes(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, encoding="utf-8")
    assert_not_proven(ask("total_price"), "engine_capability")


def test_the_deadline_is_the_one_the_docs_state() -> None:
    """docs/analysis.md, docs/tools.md and docs/install.md say 10 s."""
    assert nav_python.DEADLINE_S == 10.0


@pytest.mark.os_dependent
def test_an_engine_that_never_answers_is_stopped_at_the_deadline(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": "hang"})
    monkeypatch.setattr(nav_python, "DEADLINE_S", 0.6)
    before = children()
    answer = ask("total_price")
    assert_not_proven(answer, "engine_timeout")
    assert "stopped at the 0.6 s deadline" in answer.detail
    assert "at=" in answer.fix
    assert children() == before


@pytest.mark.os_dependent
@pytest.mark.parametrize("fault", ["die", "garbage", "error", "unknown_id"])
def test_an_engine_that_dies_or_answers_what_is_not_an_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    """``die`` kills the real ty while its references are awaited."""
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": fault})
    before = children()
    assert_not_proven(ask("total_price"), "engine_failed")
    assert children() == before


WRONG_SHAPES: list[object] = [
    {"sites": []},
    [{"uri": 5}],
    [{"uri": "file:///x.py", "range": {"start": {}}}],
    [{"uri": "file:///x.py", "range": {"start": {"line": "4", "character": 4}, "end": {"line": 4, "character": 15}}}],
    [{"uri": "file:///x.py", "range": {"start": {"line": 4, "character": 4}}}],
    "x",
]


@pytest.mark.parametrize("reply", WRONG_SHAPES)
def test_references_of_another_shape_are_not_read_as_sites(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reply: object
) -> None:
    use_fake(monkeypatch, tmp_path, upstream=False, actions={"textDocument/references": {"result": reply}})
    assert_not_proven(ask("total_price"), "engine_failed")


def test_references_without_the_definition(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drop = {"drop": {"suffix": "shop/pricing.py", "line": 4}}
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": drop})
    answer = ask("total_price")
    assert_not_proven(answer, "engine_failed")
    assert "lack its definition" in answer.detail


def test_no_references_at_all(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": {"result": None}}, upstream=False)
    assert_not_proven(ask("total_price"), "engine_failed")


@pytest.mark.parametrize(
    ("file", "line", "character"),
    [
        ("shop/typed.py", 3, 4),  # a file that does not spell the name
        ("shop/pricing.py", 5, 4),  # a line of a file that does, where it is not written
        ("shop/pricing.py", 999, 0),  # no such line
    ],
)
def test_an_engine_site_where_the_name_is_not_written_breaks_the_count(
    ask: Callable[..., nav.NavAnswer],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    file: str,
    line: int,
    character: int,
) -> None:
    use_fake(
        monkeypatch, tmp_path, actions={"textDocument/references": {"append": location(repo / file, line, character)}}
    )
    answer = ask("total_price")
    # The engine's own site is in the list too: it is never shorter than what either side saw.
    assert_not_proven(answer, "engine_inconsistent", ALL_SPELLED + 1)
    assert (file, line + 1) in residual(answer, "not_proven", "engine")
    assert "do not add up" in answer.detail
    # The same files give the same failure, so the fix does not say to run it again.
    assert "again" not in answer.fix
    assert "by hand" in answer.fix


def test_counts_that_do_not_add_up_are_refused() -> None:
    site = nav.Site("a.py", 1, 1)
    answer = nav.NavAnswer(name="x", view="references", status="proven", sites=(site,), identifier_sites=2)
    assert nav.counts_add_up(answer)
    assert not nav.counts_add_up(nav.NavAnswer(name="x", view="references", status="proven", identifier_sites=2))
    extra = nav.Residual("not_proven", "unknown_receiver", (site,))
    assert not nav.counts_add_up(
        nav.NavAnswer(
            name="x", view="references", status="proven", sites=(site,), residuals=(extra,), identifier_sites=2
        )
    )
    # A string is not an identifier and is never in the count.
    quoted = nav.Residual("not_proven", "string", (site,))
    assert nav.counts_add_up(
        nav.NavAnswer(
            name="x", view="references", status="proven", sites=(site,), residuals=(quoted,), identifier_sites=2
        )
    )


def test_an_error_reply_for_a_residual_site_is_not_checked_and_never_no_definition(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, actions={"textDocument/definition": "error"})
    answer = ask("total_price")
    # No site is proven on the reference list alone.
    assert answer.status == "proven"
    assert answer.sites == ()
    assert residual(answer, "not_checked", "engine_error") == TOTAL_PRICE_PROVEN | {
        ("shop/dynamic.py", 9),
        ("shop/shadow.py", 2),
        ("shop/shadow.py", 5),
        ("shop/report.py", 2),
        ("shop/report.py", 7),
    }
    assert residual(answer, "not_proven", "unknown_receiver") == set()
    assert "not checked: 14 sites the engine answered with an error" in text_of(answer)


def test_a_reference_the_engine_left_out_is_found_by_its_definition_and_counted(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drop = {"drop": {"suffix": "shop/star_use.py", "line": 4}}
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": drop})
    answer = ask("total_price")
    assert answer.status == "proven"
    assert lines(answer.sites) == TOTAL_PRICE_PROVEN
    assert answer.engine_added == 1
    assert "engine disagreed: 1 site added from definition lookups" in text_of(answer)


def test_engine_sites_in_files_git_does_not_list_are_counted_and_not_listed(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    shutil.copytree(repo / "shop", repo / "build" / "shop")
    copy = location(repo / "build/shop/star_use.py", 4, 11)
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": {"append": copy}})
    answer = ask("total_price")
    assert answer.status == "proven"
    assert lines(answer.sites) == TOTAL_PRICE_PROVEN
    assert answer.unlisted == 1
    assert answer.identifier_sites == ALL_SPELLED
    assert not any(site.file.startswith("build/") for r in answer.residuals for site in r.sites)
    assert "1 more site in files git does not list" in text_of(answer)


@pytest.mark.os_dependent
def test_utf_16_columns_are_converted_both_ways(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = (tmp_path / "wide").resolve()
    root.mkdir()
    (root / "wide.py").write_text('x = "𝒳"; target = 1\nprint("𝒳", target)\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    file = root / "wide.py"
    # In UTF-16 the astral character is two units, so both sites are one further right than in code points.
    references = {"expect": {"line": 0, "character": 10}, "result": [location(file, 0, 10), location(file, 1, 12)]}
    definition = {"expect": {"line": 1, "character": 12}, "result": [location(file, 0, 10)]}
    actions = {"textDocument/references": references, "textDocument/definition": definition}
    use_fake(monkeypatch, tmp_path, upstream=False, encoding="utf-16", actions=actions)
    candidate = nav.Candidate("wide.py", 1, "variable", "module", None, "target = 1")
    answer = nav_python.navigate(root, "target", [candidate], {"wide.py"})
    assert answer.status == "proven", answer.detail
    assert [(site.line, site.column) for site in answer.sites] == [(2, 12)]
    assert answer.target is not None
    assert answer.target.column == 10


def test_an_edit_on_disk_changes_the_next_answer(repo: Path, ask: Callable[..., nav.NavAnswer]) -> None:
    assert len(ask("total_price").sites) == 9
    with (repo / "shop" / "star_use.py").open("a", encoding="utf-8") as stream:
        stream.write("\n\ndef again() -> int:\n    return total_price([9])\n")
    answer = ask("total_price")
    assert len(answer.sites) == 10
    assert ("shop/star_use.py", 9) in lines(answer.sites)


@pytest.mark.os_dependent
def test_the_real_engine_leaves_no_process_behind(ask: Callable[..., nav.NavAnswer]) -> None:
    before = children()
    assert ask("total_price").status == "proven"
    assert ask("Basket.total", "callers").status == "proven"
    assert children() == before


def test_one_engine_process_per_call_and_one_request_per_identifier(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[lsp_session.LspSession] = []
    real = lsp_session.LspSession

    def counted(*args: Any, **kwargs: Any) -> lsp_session.LspSession:
        started.append(real(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(nav_python, "LspSession", counted)
    answer = ask("total_price")
    # The references, then the definition of every identifier of a file that parses but the target's own.
    asked = answer.identifier_sites - 1 - answer.residual_count("not_checked")
    assert len(started) == 1
    assert asked == 14
    assert answer.requests == 1 + asked
    callers = ask("Basket.total", "callers")
    assert len(started) == 2
    # references, prepareCallHierarchy and incomingCalls, then one per other identifier.
    assert callers.requests == 3 + 6
    # The definition of the use, the references, then one per other identifier.
    assert ask("total", at="shop/typed.py:9").requests == 2 + 6


@pytest.mark.os_dependent
def test_the_answer_does_not_depend_on_the_environment_stack_intel_was_started_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launcher sets VIRTUAL_ENV to stack-intel's own environment. Here a package of such an
    environment re-exports the repository's function, which makes the use resolve when the engine
    reads that environment.
    """
    hermetic_git(monkeypatch, tmp_path / "home")
    files = {"mod.py": "def target():\n    return 1\n", "use.py": "from extpkg import target\n\ntarget()\n"}
    root = nav_fixture.build(tmp_path / "repo", files).resolve()
    other = tmp_path / "other-venv"
    package = other / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages" / "extpkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from mod import target as target\n", encoding="utf-8")
    (other / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).parent}\n", encoding="utf-8")
    answers = []
    for value in (str(other), str(tmp_path / "no-such-venv"), None):
        for name in nav_python.ENVIRONMENT_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv("VIRTUAL_ENV", value)
        answers.append(asker(root)("target"))
    assert answers[0] == answers[1] == answers[2]
    assert answers[0].status == "proven"
    assert answers[0].sites == ()


def test_the_deadline_covers_the_scan_and_a_scan_it_stops_proves_nothing(
    repo: Path, ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("an engine was started after the deadline")

    now = [0.0]
    spells = nav_python._spells

    listing = AnalysisRuntime._repo_files

    # Listing the repository and reading a file take 100 s each, and nothing else moves the clock: other code reads it
    # too, and more on a busy machine. The listing is inside the deadline, which begins with the call.
    def list_slowly(self: AnalysisRuntime, *args: Any, **kwargs: Any) -> Any:
        now[0] += 100.0
        return listing(self, *args, **kwargs)

    def spells_slowly(data: bytes, needle: bytes, leaf: str) -> bool:
        now[0] += 100.0
        return spells(data, needle, leaf)

    monkeypatch.setattr(nav_python.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(nav_python, "_spells", spells_slowly)
    monkeypatch.setattr(AnalysisRuntime, "_repo_files", list_slowly)
    monkeypatch.setattr(nav_python, "DEADLINE_S", 350.0)
    monkeypatch.setattr(nav_python, "LspSession", refuse)
    result = queries.symbol_refs(ask("total_price"), limit=None)
    answer = result.answer
    assert (answer.status, answer.cause) == ("not_proven", "scan_timeout")
    assert f"scanned 3 of {len(nav_fixture.FILES)} files" in answer.detail
    assert "again" not in answer.fix
    assert result.analysis["complete"] is False
    assert answer.sites == ()
    # By this clock the time to list sites is over as well, and the answer says how many it left out.
    assert answer.residuals == ()
    assert "5 more sites that spell the name are not listed" in answer.detail


def test_the_deadline_is_checked_in_the_work_after_the_engines_last_reply(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_clock = time.monotonic
    real_definitions = nav_python._Engine.definitions
    late = [0.0]

    def definitions_then_the_deadline_passes(self: Any, sites: Any) -> Any:
        replies = real_definitions(self, sites)
        late[0] = 100.0
        return replies

    monkeypatch.setattr(nav_python, "TICK_EVERY", 1)
    monkeypatch.setattr(nav_python._Engine, "definitions", definitions_then_the_deadline_passes)
    monkeypatch.setattr(nav_python.time, "monotonic", lambda: real_clock() + late[0])
    result = queries.symbol_refs(ask("total_price"), limit=None)
    answer = result.answer
    assert (answer.status, answer.cause) == ("not_proven", "engine_timeout")
    assert answer.sites == ()
    assert result.analysis["complete"] is False
    assert "more sites that spell the name are not listed" in answer.detail


@pytest.mark.os_dependent
@pytest.mark.budget
def test_a_call_on_a_large_tree_ends_within_half_a_second_of_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = (tmp_path / "big").resolve()
    root.mkdir()
    body = "def target():\n    return 1\n" + "value = target() + target()\n" * 20_000
    files = [f"m{number:03}.py" for number in range(90)]
    for rel in files:
        (root / rel).write_text(body, encoding="utf-8")
    candidate = nav.Candidate(files[0], 1, "function", "module", None, "def target():")
    started = time.perf_counter()
    answer = nav_python.navigate(root, "target", [candidate], set(files), deadline_s=2.0)
    seconds = time.perf_counter() - started
    print(f"\n{seconds:.2f}s for a 2 s deadline on {len(body) * len(files) >> 20} MB")
    assert seconds <= 2.5
    assert answer.status == "not_proven"
    assert queries.symbol_refs(answer, limit=None).analysis["complete"] is False


def test_the_engine_gets_the_time_the_scan_left(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[float] = []
    real = lsp_session.LspSession

    def timed(*args: Any, **kwargs: Any) -> lsp_session.LspSession:
        given.append(kwargs["deadline_s"])
        return real(*args, **kwargs)

    real_scan = nav_python.scan

    def slow_scan(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.3)
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(nav_python, "LspSession", timed)
    monkeypatch.setattr(nav_python, "scan", slow_scan)
    assert ask("PricingError").status == "proven"
    assert 0 < given[0] <= nav_python.DEADLINE_S - 0.3


@pytest.mark.os_dependent
def test_a_call_that_waits_out_its_deadline_for_an_engine_is_busy_and_starts_none(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    held = threading.BoundedSemaphore(1)
    monkeypatch.setattr(nav_python, "_engines", held)
    # Long enough for the scan, which the deadline also covers, on a loaded runner.
    monkeypatch.setattr(nav_python, "DEADLINE_S", 2.0)
    assert held.acquire()
    before = children()
    answer = ask("total_price")
    assert_not_proven(answer, "engine_busy")
    assert answer.detail.startswith("busy: ")
    assert answer.requests == 0
    assert children() == before
    held.release()
    monkeypatch.setattr(nav_python, "DEADLINE_S", 10.0)
    assert ask("total_price").status == "proven"
    # The slot is given back after an answer and after a failure.
    assert held.acquire(blocking=False)


def test_the_status_block_names_the_engine_and_starts_no_process(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("status started a process")

    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    monkeypatch.setattr(lsp_session.subprocess, "Popen", refuse)
    block = runtime.navigation_status()
    assert block == {"engine": "ty", "installed": block["tested"], "tested": nav_python.TESTED_TY, "usable": True}
    monkeypatch.setattr(nav_python, "installed_version", lambda: None)
    assert runtime.navigation_status()["usable"] is False


def test_the_pin_and_the_tested_version_agree() -> None:
    if os.environ.get(CANARY_ENV) == "1":
        pytest.skip("the canary runs a newer ty than the pin on purpose")
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert f"ty=={nav_python.TESTED_TY}" in project["project"]["dependencies"]
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert [p["version"] for p in lock["package"] if p["name"] == "ty"] == [nav_python.TESTED_TY]
    assert nav_python.installed_version() == nav_python.TESTED_TY


@pytest.fixture
def served(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    return repo


def test_the_tool_is_registered_with_a_small_schema_and_answers_in_text_only(served: Path) -> None:
    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}
    tool = tools["symbol_refs"]
    schema = json.dumps({"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema})
    assert len(schema) <= 1500, len(schema)
    assert " ".join((tool.description or "").split()).startswith(
        "Where is this Python or TypeScript name used, who calls it, and what would renaming it touch?"
    )
    assert tool.output_schema is None
    assert tool.input_schema["properties"]["view"]["enum"] == ["references", "callers"]
    result = asyncio.run(mcp_server.mcp.call_tool("symbol_refs", {"name": "PricingError"}))
    assert isinstance(result, CallToolResult)
    assert result.structured_content is None
    assert [content.type for content in result.content] == ["text"]


def test_the_tool_answers_in_text_and_json_and_refuses_a_malformed_at(served: Path) -> None:
    text = mcp_server.symbol_refs("total_price")
    assert text.startswith("total_price  shop/pricing.py:5\n")
    assert "9 references in 6 files" in text
    payload = json.loads(mcp_server.symbol_refs("Basket.total", view="callers", output_format="json"))
    assert payload["status"] == "proven"
    assert payload["caller_count"] == 2
    assert payload["counts"]["identifier_sites"] == sum(
        payload["counts"][key] for key in ("proven", "other_definition", "not_proven", "not_checked")
    )
    everything = json.loads(mcp_server.symbol_refs("total_price", limit=None, output_format="json"))
    assert len(everything["sites"]) == 9
    assert everything["omitted_files"] == 0
    refused = json.loads(mcp_server.symbol_refs("total_price", at="shop/pricing.py", output_format="json"))
    assert (refused["error"], refused["argument"]) == ("invalid_argument", "at")


@pytest.mark.os_dependent
def test_a_place_is_found_through_a_link_above_the_repository_and_refused_outside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = nav_fixture.build(tmp_path / "repo", {"m.py": "def thing():\n    return 1\n\n\nthing()\n"}).resolve()
    (tmp_path / "link").symlink_to(root, target_is_directory=True)
    (tmp_path / "outside.py").write_text("def thing():\n    pass\n", encoding="utf-8")
    ask = asker(root)

    assert ask("thing", at=f"{tmp_path / 'link' / 'm.py'}:1").status == ask("thing", at="m.py:1").status == "proven"
    for at in ("../outside.py:1", f"{tmp_path / 'outside.py'}:1"):
        answer = ask("thing", at=at)
        assert answer.status == "not_found"
        assert answer.detail.startswith(f"`thing` on {at} is not searched: "), answer.detail
        assert "is outside the repository" in answer.detail, answer.detail


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("pkg/m.py", "pkg/m.py"),
        ("pkg/deleted.py", "pkg/deleted.py"),
        ("pkg/", "pkg"),
        (".", "."),
        ("inside/m.py", "inside/m.py"),
        ("inside/../m.py", "m.py"),
        ("../repo/pkg/m.py", "pkg/m.py"),
        ("{tmp}/link/pkg/m.py", "pkg/m.py"),
        ("{tmp}/link", "."),
        ("{tmp}/sublink/../m.py", "m.py"),
        ("{tmp}/repo/away/../m.py", None),
        ("away/../m.py", None),
        ("../m.py", None),
        ("{tmp}/m.py", None),
        ("{tmp}/repox/m.py", None),
    ],
)
def test_a_path_is_below_the_root_where_the_system_finds_it(tmp_path: Path, typed: str, found: str | None) -> None:
    tmp = tmp_path.resolve()
    (tmp / "repo" / "pkg").mkdir(parents=True)
    (tmp / "ext" / "deep").mkdir(parents=True)
    (tmp / "repo" / "inside").symlink_to(tmp / "repo" / "pkg", target_is_directory=True)
    (tmp / "repo" / "away").symlink_to(tmp / "ext" / "deep", target_is_directory=True)
    (tmp / "link").symlink_to(tmp / "repo", target_is_directory=True)
    (tmp / "sublink").symlink_to(tmp / "repo" / "pkg", target_is_directory=True)
    assert code_paths.path_in(tmp / "repo", typed.format(tmp=tmp)) == found


def test_an_at_with_a_nul_is_refused(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    refused = json.loads(mcp_server.symbol_refs("total_price", at="/a\0b/m.py:1", output_format="json"))
    assert (refused["error"], refused["argument"]) == ("invalid_argument", "at")


def test_a_name_only_a_file_over_the_parse_limit_defines_is_not_found_but_not_checked(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "def big_handler():\n    pass\n" + "X = 1\n" * 3000
    (repo / "gen").mkdir()
    (repo / "gen" / "big_pb2.py").write_text(big, encoding="utf-8")
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(big) - 1)
    limit = f"{code_paths.MAX_PARSE_SIZE // (1024 * 1024)} MiB"
    note = f"gen/big_pb2.py is over the {limit} parse limit, so whether it defines `big_handler` is not known"
    assert cli.main(["refs", "--repo-root", str(repo), "big_handler", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert (payload["status"], payload["complete"]) == ("not_found", False)
    assert note in json.dumps(payload)
    assert cli.main(["refs", "--repo-root", str(repo), "big_handler", "--at", "gen/big_pb2.py:1"]) == 1
    assert capsys.readouterr().out == f"`big_handler` on gen/big_pb2.py:1 is not checked\nnot checked: {note}\n"
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    # The note says what is not complete, so no banner repeats it.
    assert mcp_server.symbol_refs("big_handler") == f"No definition of 'big_handler' found.\nnot checked: {note}"


def test_the_command_exits_0_for_an_answer_1_without_one_and_2_for_a_usage_error(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refs(*arguments: str) -> tuple[int, str]:
        code = cli.main(["refs", "--repo-root", str(repo), *arguments])
        return code, capsys.readouterr().out

    code, out = refs("total_price")
    assert code == 0
    assert out.startswith("total_price  shop/pricing.py:5\n")
    code, out = refs("Basket.total", "--callers", "--json")
    assert code == 0
    assert json.loads(out)["caller_count"] == 2
    code, out = refs("total_price", "--limit", "all", "--at", "shop/reexport_use.py:5")
    assert code == 0, out
    assert "more file" not in out, out
    assert "9 references" in out, out
    assert refs("total")[0] == 1
    assert refs("no_such_name")[0] == 1
    assert refs("total_price", "--at", "nowhere")[0] == 2
    use_fake(monkeypatch, tmp_path, version="9.9.0")
    code, out = refs("total_price")
    assert code == 0
    assert re.match(r"not proven: engine_version: ", out)


WRAPPED = """\
import functools


@functools.cache
def cached(kind):
    return kind


@functools.singledispatch
def dispatched(kind):
    return kind


class Command:
    def __init__(self, run):
        self.run = run

    def __call__(self, *args):
        return self.run(*args)


def command(run) -> Command:
    return Command(run)


@command
def registered(kind):
    return kind


@command
def unreferenced():
    return 1


def loaded(kind):
    return kind


public = functools.cache(loaded)


def alone():
    return 1


def mentioned():
    return 1


NAMES = ["mentioned"]


class Base:
    def run(self):
        return 1


class Child(Base):
    def run(self):
        return 2


def through_base(item: Base):
    item.run()


class Entered:
    def __enter__(self):
        return self


class Matched:
    pass


def match(value):
    match value:
        case Matched():
            return 1


def use():
    cached(1)
    dispatched(1)
    registered(1)
    public(1)
"""


RENAMED = """\
from wrapped import mentioned as other
from wrapped import cached as again

TABLE = [other]
again(2)
from wrapped import public; public(2)
"""


@pytest.fixture
def wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., nav.NavAnswer]:
    hermetic_git(monkeypatch, tmp_path / "home")
    return asker(nav_fixture.build(tmp_path / "wrapped", {"wrapped.py": WRAPPED, "renamed.py": RENAMED}).resolve())


@pytest.mark.parametrize("name", ["cached", "dispatched", "registered"])
def test_a_call_through_the_object_a_decorator_returns_is_a_call(
    wrapped: Callable[..., nav.NavAnswer], name: str
) -> None:
    answer = wrapped(name, "callers")
    assert "use" in [caller.name for caller in answer.callers]
    assert answer.residuals == ()


@pytest.mark.parametrize("name", ["unreferenced", "loaded", "public", "mentioned", "Child.run", "Entered.__enter__"])
def test_a_function_that_may_be_called_elsewise_does_not_read_as_uncalled(
    wrapped: Callable[..., nav.NavAnswer], name: str
) -> None:
    answer = wrapped(name, "callers")
    assert not answer.callers
    text = text_of(answer)
    assert "no proven caller" in text
    assert "0 callers" not in text
    assert ("@command receives it" in text) == (name == "unreferenced")


@pytest.mark.parametrize("name", ["alone", "Matched"])
def test_what_nothing_can_call_reads_as_uncalled(wrapped: Callable[..., nav.NavAnswer], name: str) -> None:
    text = text_of(wrapped(name, "callers"))
    assert ("0 callers, 0 call sites" if name == "alone" else "no proven caller") in text
    assert "may be a call" not in text


def test_a_use_of_a_decorated_function_picks_it(wrapped: Callable[..., nav.NavAnswer]) -> None:
    line = WRAPPED.splitlines().index("    cached(1)") + 1
    answer = wrapped("cached", "callers", at=f"wrapped.py:{line}")
    assert answer.status == "proven"
    assert answer.callers


def test_an_import_under_another_name_is_named(wrapped: Callable[..., nav.NavAnswer]) -> None:
    assert "imported as `other`" in text_of(wrapped("mentioned", "callers"))


@pytest.mark.parametrize(
    ("source", "called"),
    [
        ("name()\n", True),
        ("module.name()\n", True),
        ("module.name\\\n    ()\n", True),
        ("(module\n .name)()\n", True),
        ('f"é {name()}"\n', True),
        ("é = 1; name()\n", True),
        ("case = name\n", False),
        ("def name(): pass\n", False),
        ("class name(Base): pass\n", False),
        ("match v:\n    case name():\n        pass\n", False),
        ("other(name)\n", False),
    ],
)
def test_a_site_is_a_call_where_the_syntax_calls_it(source: str, called: bool) -> None:
    lines = source.splitlines(keepends=True)
    found = next(
        (number, match.start()) for number, text in enumerate(lines, 1) if (match := re.search(r"\bname\b", text))
    )
    assert (found in nav_python._callee_names(lines)) == called


@pytest.mark.parametrize(
    "source",
    [
        "from m import name as other\n",
        "from m import (\n    name as other,\n)\n",
        "from m import (\n    name\n    as other,\n)\n",
        "from m import name \\\n    as other\n",
    ],
)
def test_an_import_under_another_name_is_read_in_every_layout(source: str) -> None:
    lines = source.splitlines(keepends=True)
    line, column = next((number, text.index("name")) for number, text in enumerate(lines, 1) if "name" in text)
    scanned = nav_python._FileScan(lines, import_lines={line})
    assert nav_python._other_names({"m.py": scanned}, "name", [("m.py", (line, column))]) == ("other",)


_LATIN: dict[str, str | bytes] = {
    "shop/__init__.py": "",
    "shop/latin.py": b"# -*- coding: latin-1 -*-\n# \xe9\ndef thing():\n    pass\n",
    "shop/use.py": "from shop.latin import thing\nthing()\n",
}


@pytest.mark.os_dependent
@pytest.mark.parametrize("at", [None, "shop/latin.py:3", "shop/latin.py:4", "shop/use.py:2"])
def test_a_definition_in_a_file_that_is_not_utf8_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str | None
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    answer = asker(nav_fixture.build(tmp_path / "repo", _LATIN).resolve())("thing", at=at)
    why = "shop/latin.py is not in UTF-8, or declares another encoding"
    if at == "shop/latin.py:4":
        assert (answer.status, answer.detail) == ("not_found", "`thing` is not written on shop/latin.py:4")
    elif at == "shop/use.py:2":
        assert answer.status == "not_proven"
        assert answer.detail.startswith("ty reads no definition of `thing` past the import on shop/use.py:1: ")
    else:
        assert (answer.status, answer.detail) == ("not_proven", f"{why}, so nothing in it is proven")


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("head", "proven"),
    [
        (b"# -*- coding: utf8 -*-\n", True),
        (b"# -*- coding: ascii -*-\n", True),
        (b"# -*- coding: latin-1 -*-\n", True),
        (b"# -*- coding: latin-1 -*-\n# \xc3\xa9\n", False),
    ],
    ids=["utf8", "ascii", "latin-1-of-ascii", "latin-1-of-utf-8-bytes"],
)
def test_a_file_is_proven_where_the_engine_reads_it_as_python_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: bytes, proven: bool
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    files: dict[str, str | bytes] = _LATIN | {"shop/latin.py": head + b"def thing():\n    pass\n"}
    answer = asker(nav_fixture.build(tmp_path / "repo", files).resolve())("thing")
    assert answer.status == ("proven" if proven else "not_proven")


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("latin", "at", "why"),
    [
        ("def thing():\n    pass\n\n\ndef (:\n", "shop/use.py:2", "has a syntax error"),
        ("def thing():\n    pass\n" + "# x\n" * 1_400_000, "shop/use.py:2", "is over the 5 MiB parse limit"),
    ],
    ids=["syntax-error", "over-the-parse-limit"],
)
def test_a_use_of_a_definition_in_a_file_nothing_is_proven_in_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, latin: str, at: str, why: str
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    answer = asker(nav_fixture.build(tmp_path / "repo", _LATIN | {"shop/latin.py": latin}).resolve())("thing", at=at)
    assert (answer.status, answer.detail) == ("not_proven", f"shop/latin.py {why}, so nothing in it is proven")


@pytest.mark.os_dependent
@pytest.mark.parametrize("at", ["shop/linked.py:1", "shop/use.py:2"])
def test_a_definition_behind_a_link_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    files: dict[str, str | bytes] = {
        "shop/__init__.py": "",
        "real.txt": "def thing():\n    pass\n",
        "shop/use.py": "from shop.linked import thing\nthing()\n",
    }
    root = nav_fixture.build(tmp_path / "repo", files).resolve()
    (root / "shop" / "linked.py").symlink_to("../real.txt")
    answer = asker(root)("thing", at=at)
    assert answer.status == "not_proven"
    assert answer.detail.startswith("shop/linked.py is a symbolic link")


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("at", "side", "why"),
    [
        ("page.html:1", "both", "page.html is a kind of file the engine does not read"),
        ("nb.ipynb:1", "backend", "nb.ipynb is a kind of file the engine does not read"),
        ("doc.md:1", "both", "doc.md is a kind of file the engine does not read"),
        ("Makefile:2", "both", "Makefile is a kind of file the engine does not read"),
        ("tool:2", "frontend", "only the TypeScript side is asked"),
        ("c.ts:1", "backend", "only the Python side is asked"),
        ("generated.py:1", "both", "git does not list generated.py"),
    ],
    ids=["html-without-frontend", "notebook", "markdown", "no-suffix", "a-script", "the-other-side", "ignored"],
)
def test_a_place_the_search_does_not_read_is_not_called_unwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str, side: str, why: str
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    files: dict[str, str | bytes] = _LATIN | {
        "page.html": "<script>thing()</script>\n",
        "nb.ipynb": '{"cells": [{"source": ["thing()"]}]}\n',
        "doc.md": "call thing\nnothing else\n",
        "Makefile": "run:\n\tthing\n",
        "tool": "#!/usr/bin/env python\nthing()\n",
        "c.ts": "thing();\n",
        ".gitignore": "generated.py\n",
        "generated.py": "thing()\n",
    }
    if side == "frontend":
        files[".stack-intel/config.toml"] = '[frontend]\nroot = "."\n'
    ask = asker(nav_fixture.build(tmp_path / "repo", files).resolve())
    answer = ask("thing", at=at, side=side)
    assert answer.status == "not_found"
    assert answer.detail.startswith(f"`thing` on {at} is not searched: {why}")
    assert "sites spell" not in text_of(answer)


@pytest.mark.os_dependent
def test_a_line_without_the_name_is_called_unwritten_in_any_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    ask = asker(nav_fixture.build(tmp_path / "repo", _LATIN | {"doc.md": "call thing\nno name\n"}).resolve())
    assert ask("thing", at="doc.md:2").detail == "`thing` is not written on doc.md:2"


@pytest.mark.os_dependent
@pytest.mark.parametrize("written", ["{root}/shop/latin.py", "shop/../shop/latin.py", "./shop/latin.py"])
def test_a_place_is_read_however_its_path_is_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    files: dict[str, str | bytes] = _LATIN | {"shop/latin.py": "def thing():\n    pass\n"}
    root = nav_fixture.build(tmp_path / "repo", files).resolve()
    assert asker(root)("thing", at=f"{written.format(root=root)}:1").status == "proven"
