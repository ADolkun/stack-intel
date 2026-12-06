"""`symbol_refs` for Python against the locked ty: what is proven, what is listed as not proven, and
that every engine failure gives the not-proven answer.

``STACK_INTEL_TY_CANARY=1`` (the weekly job on the newest ty) makes the installed version the tested
one for these tests; the product has no such switch.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import statistics
import subprocess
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

from stack_intel import cli, lsp_session, nav, nav_python, presenters, queries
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


@pytest.fixture
def ask(repo: Path) -> Callable[..., nav.NavAnswer]:
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])

    def answer(name: str, view: nav.View = "references", **arguments: Any) -> nav.NavAnswer:
        arguments = {"at": None, "file_hint": None, "side": "both", **arguments}
        return runtime.symbol_refs(name, view=view, **arguments)

    return answer


def real_engine() -> list[str]:
    return nav_python.engine_command()


def use_fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, upstream: bool = True, **spec: Any) -> None:
    """Put a ``fake_lsp.py`` in front of the real ty, or in its place."""
    if upstream:
        spec["upstream"] = real_engine()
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


def children() -> list[int]:
    listed = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
    return sorted(int(pid) for pid in listed)


# ── What is proven, case by case ─────────────────────────────────────────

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
    assert answer.status == "proven" and answer.engine == f"ty {nav_python.TESTED_TY}"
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
    # `either.py` calls it on a value that is a Basket or a Ledger: the engine lists the site for both.
    assert lines(answer.sites) == {("shop/typed.py", 5), ("shop/classes.py", 14), ("shop/either.py", 5)}
    assert residual(answer, "not_proven", "unknown_receiver") == {("tests/test_basket.py", 2)}
    assert residual(answer, "other_definition", "another_definition") == {("shop/pricing.py", 20), ("shop/typed.py", 9)}
    assert nav.counts_add_up(answer) and answer.identifier_sites == 7


def test_a_site_that_may_be_this_or_another_definition_is_not_proven_by_a_definition_lookup(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the union site left out of the references, its definitions are both methods."""
    drop = {"drop": {"suffix": "shop/either.py", "line": 4}}
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": drop})
    answer = ask("Basket.total")
    assert ("shop/either.py", 5) not in lines(answer.sites) and answer.engine_added == 0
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
    assert answer.residuals == () and nav.counts_add_up(answer)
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
        ("twice", "shop/reexport_use.py"): (5,),
        ("starred", "shop/star_use.py"): (5,),
    }
    assert answer.not_calls == 4  # the four imports
    assert "5 callers, 5 call sites" in text_of(answer)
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
        "total_price shop/shadow.py:2 (2)\n"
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
    assert "not proven" not in text and "not checked" not in text and "other definitions" not in text


# ── Which definition ─────────────────────────────────────────────────────


def test_a_name_with_several_definitions_is_ambiguous_until_narrowed(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total")
    assert answer.status == "ambiguous" and answer.sites == ()
    assert [(c.container, c.file, c.line) for c in answer.candidates] == [
        ("Basket", "shop/pricing.py", 15),
        ("Ledger", "shop/pricing.py", 20),
    ]
    assert all(c.header.startswith("def total(self) -> int") for c in answer.candidates)
    assert "has 2 definitions" in text_of(answer)
    assert lines(ask("total", at="shop/pricing.py:20").sites) == {("shop/typed.py", 9), ("shop/either.py", 5)}
    assert lines(ask("Ledger.total").sites) == {("shop/typed.py", 9), ("shop/either.py", 5)}


def test_at_on_a_use_picks_the_definition_that_use_means(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("total", at="shop/typed.py:9")
    assert answer.target is not None and (answer.target.file, answer.target.line) == ("shop/pricing.py", 20)
    shadowed = ask("total_price", at="shop/shadow.py:5")
    assert shadowed.target is not None and (shadowed.target.file, shadowed.target.line) == ("shop/shadow.py", 2)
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
    assert answer.status == "not_found" and answer.requests == 0
    assert text_of(answer) == "No Python definition of 'no_such_name' found."


# ── Limits and budgets ───────────────────────────────────────────────────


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
            f'from shop.pricing import total_price\n\n\ndef many(value):\n{uses}\n{untyped}\n    return "total_price"\n',
            encoding="utf-8",
        )
    answer = ask("total_price")
    assert len(answer.sites) == 9 + 60 * 41 and nav.counts_add_up(answer)
    references = text_of(answer, budget=nav.TEXT_BUDGET["references"])
    assert len(references) <= nav.TEXT_BUDGET["references"]
    assert "more files" in references and "not proven: 301 sites" in references
    callers = text_of(ask("total_price", "callers"), budget=nav.TEXT_BUDGET["callers"])
    assert len(callers) <= nav.TEXT_BUDGET["callers"] and "more callers" in callers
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
    assert statistics.median(seconds) <= 0.5 and seconds[18] <= 1.5


def test_sites_past_the_cap_are_not_checked(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nav_python, "MAX_RESIDUAL", 3)
    answer = ask("total_price")
    # Five identifiers of files that parse are in no reference: three are asked, two are counted as unasked.
    assert len(residual(answer, "not_checked", "too_common")) == 2
    assert answer.requests == 1 + 3 and nav.counts_add_up(answer)
    assert "not checked: 2 more sites (name too common; pass at=)" in text_of(answer)


# ── Every engine failure is "not proven" ─────────────────────────────────

ALL_SPELLED = 17  # identifiers that spell `total_price`, the definition included


def assert_not_proven(answer: nav.NavAnswer, cause: str) -> None:
    assert (answer.status, answer.cause) == ("not_proven", cause)
    assert answer.sites == () and answer.callers == ()
    assert residual(answer, "not_proven", "engine") >= TOTAL_PRICE_PROVEN | {("shop/pricing.py", 5)}
    assert sum(len(r.sites) for r in answer.residuals if r.reason == "engine") == ALL_SPELLED == answer.identifier_sites
    assert nav.counts_add_up(answer)
    text = text_of(answer)
    assert text.startswith(f"not proven: {cause}: ") and " Fix: " in text.splitlines()[0]
    assert f"{ALL_SPELLED} sites spell `total_price` in 10 files; none is proven:" in text
    assert "Traceback" not in text and "references in" not in text
    payload = presenters.navigation(queries.symbol_refs(answer, limit=None)).payload
    assert (payload["status"], payload["cause"], payload["sites"]) == ("not_proven", cause, [])
    assert queries.symbol_refs(answer, limit=None).analysis["complete"] is None


def test_a_missing_engine_binary(ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch) -> None:
    import ty

    def missing() -> str:
        raise FileNotFoundError("no ty binary")

    monkeypatch.setattr(ty, "find_ty_bin", missing)
    answer = ask("total_price")
    assert_not_proven(answer, "engine_unavailable")
    assert "uv sync" in answer.fix and answer.requests == 0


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
    assert ask("PricingError").status == "proven" and not marker.exists()


def test_an_engine_of_another_version(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, version="9.9.0 (abc 2027-01-01)")
    answer = ask("total_price")
    assert_not_proven(answer, "engine_version")
    assert "ty 9.9.0 answered" in answer.detail and nav_python.TESTED_TY in answer.detail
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


def test_an_engine_that_never_answers_is_stopped_at_the_deadline(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": "hang"})
    monkeypatch.setattr(nav_python, "DEADLINE_S", 0.6)
    before = children()
    answer = ask("total_price")
    assert_not_proven(answer, "engine_timeout")
    assert "stopped after 0.6 s" in answer.detail and "at=" in answer.fix
    assert children() == before


@pytest.mark.parametrize("fault", ["die", "garbage", "error", "unknown_id"])
def test_an_engine_that_dies_or_answers_what_is_not_an_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    """``die`` kills the real ty while its references are awaited."""
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": fault})
    before = children()
    assert_not_proven(ask("total_price"), "engine_failed")
    assert children() == before


@pytest.mark.parametrize("reply", [{"sites": []}, [{"uri": 5}], [{"uri": "file:///x.py", "range": {"start": {}}}], "x"])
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
    start = {"line": line, "character": character}
    extra = {"uri": (repo / file).as_uri(), "range": {"start": start, "end": start}}
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": {"append": extra}})
    answer = ask("total_price")
    assert_not_proven(answer, "engine_inconsistent")
    assert "do not add up" in answer.detail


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


# ── The residual's own engine replies ────────────────────────────────────


def test_an_error_reply_for_a_residual_site_is_not_checked_and_never_no_definition(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_fake(monkeypatch, tmp_path, actions={"textDocument/definition": "error"})
    answer = ask("total_price")
    assert answer.status == "proven" and lines(answer.sites) == TOTAL_PRICE_PROVEN
    assert residual(answer, "not_checked", "engine_error") == {
        ("shop/dynamic.py", 9),
        ("shop/shadow.py", 2),
        ("shop/shadow.py", 5),
        ("shop/report.py", 2),
        ("shop/report.py", 7),
    }
    assert residual(answer, "not_proven", "unknown_receiver") == set()
    assert "not checked: 5 sites the engine answered with an error" in text_of(answer)


def test_a_reference_the_engine_left_out_is_found_by_its_definition_and_counted(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drop = {"drop": {"suffix": "shop/star_use.py", "line": 4}}
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": drop})
    answer = ask("total_price")
    assert answer.status == "proven" and lines(answer.sites) == TOTAL_PRICE_PROVEN
    assert answer.engine_added == 1
    assert "engine disagreed: 1 site added from definition lookups" in text_of(answer)


def test_engine_sites_in_files_git_does_not_list_are_counted_and_not_listed(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    shutil.copytree(repo / "shop", repo / "build" / "shop")
    start = {"line": 4, "character": 11}
    copy = {"uri": (repo / "build/shop/star_use.py").as_uri(), "range": {"start": start, "end": start}}
    use_fake(monkeypatch, tmp_path, actions={"textDocument/references": {"append": copy}})
    answer = ask("total_price")
    assert answer.status == "proven" and lines(answer.sites) == TOTAL_PRICE_PROVEN
    assert answer.unlisted == 1 and answer.identifier_sites == ALL_SPELLED
    assert not any(site.file.startswith("build/") for r in answer.residuals for site in r.sites)
    assert "1 more site in files git does not list" in text_of(answer)


def test_utf_16_columns_are_converted_both_ways(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = (tmp_path / "wide").resolve()
    root.mkdir()
    (root / "wide.py").write_text('x = "𝒳"; target = 1\nprint("𝒳", target)\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    uri = (root / "wide.py").as_uri()

    def location(line: int, character: int) -> dict[str, Any]:
        start = {"line": line, "character": character}
        return {"uri": uri, "range": {"start": start, "end": start}}

    # In UTF-16 the astral character is two units, so both sites are one further right than in code points.
    references = {"expect": {"line": 0, "character": 10}, "result": [location(0, 10), location(1, 12)]}
    use_fake(monkeypatch, tmp_path, upstream=False, encoding="utf-16", actions={"textDocument/references": references})
    candidate = nav.Candidate("wide.py", 1, "variable", "module", None, "target = 1")
    answer = nav_python.navigate(root, "target", [candidate], {"wide.py"})
    assert answer.status == "proven", answer.detail
    assert [(site.line, site.column) for site in answer.sites] == [(2, 12)]
    assert answer.target is not None and answer.target.column == 10


# ── Lifecycle, freshness and cost ────────────────────────────────────────


def test_an_edit_on_disk_changes_the_next_answer(repo: Path, ask: Callable[..., nav.NavAnswer]) -> None:
    assert len(ask("total_price").sites) == 9
    with (repo / "shop" / "star_use.py").open("a", encoding="utf-8") as stream:
        stream.write("\n\ndef again() -> int:\n    return total_price([9])\n")
    answer = ask("total_price")
    assert len(answer.sites) == 10 and ("shop/star_use.py", 9) in lines(answer.sites)


def test_the_real_engine_leaves_no_process_behind(ask: Callable[..., nav.NavAnswer]) -> None:
    before = children()
    assert ask("total_price").status == "proven"
    assert ask("Basket.total", "callers").status == "proven"
    assert children() == before


def test_one_engine_process_per_call_and_two_requests_plus_one_per_residual_site(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[lsp_session.LspSession] = []
    real = lsp_session.LspSession

    def counted(*args: Any, **kwargs: Any) -> lsp_session.LspSession:
        started.append(real(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(nav_python, "LspSession", counted)
    answer = ask("total_price")
    asked = answer.residual_count("not_proven") + answer.residual_count("other_definition")
    assert len(started) == 1 and asked == 5
    assert answer.requests == 1 + asked <= 2 + asked
    callers = ask("Basket.total", "callers")
    assert len(started) == 2
    # references, prepareCallHierarchy and incomingCalls, then one per residual site.
    assert callers.requests == 3 + 3
    # The definition of the use, the references, then one per residual site.
    assert ask("total", at="shop/typed.py:9").requests == 2 + 4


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


# ── The tool and the command ─────────────────────────────────────────────


@pytest.fixture
def served(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(mcp_server, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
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
    assert isinstance(result, CallToolResult) and result.structured_content is None
    assert [content.type for content in result.content] == ["text"]


def test_the_tool_answers_in_text_and_json_and_refuses_a_malformed_at(served: Path) -> None:
    text = mcp_server.symbol_refs("total_price")
    assert text.startswith("total_price  shop/pricing.py:5\n") and "9 references in 6 files" in text
    payload = json.loads(mcp_server.symbol_refs("Basket.total", view="callers", output_format="json"))
    assert payload["status"] == "proven" and payload["caller_count"] == 3 and payload["complete"] is True
    assert payload["counts"]["identifier_sites"] == sum(
        payload["counts"][key] for key in ("proven", "other_definition", "not_proven", "not_checked")
    )
    everything = json.loads(mcp_server.symbol_refs("total_price", limit=None, output_format="json"))
    assert len(everything["sites"]) == 9 and everything["omitted_files"] == 0
    refused = json.loads(mcp_server.symbol_refs("total_price", at="shop/pricing.py", output_format="json"))
    assert (refused["error"], refused["argument"]) == ("invalid_argument", "at")


def test_the_command_exits_0_for_an_answer_1_without_one_and_2_for_a_usage_error(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refs(*arguments: str) -> tuple[int, str]:
        code = cli.main(["refs", "--repo-root", str(repo), *arguments])
        return code, capsys.readouterr().out

    code, out = refs("total_price")
    assert code == 0 and out.startswith("total_price  shop/pricing.py:5\n")
    code, out = refs("Basket.total", "--callers", "--json")
    assert code == 0 and json.loads(out)["caller_count"] == 3
    code, out = refs("total_price", "--limit", "all", "--at", "shop/reexport_use.py:5")
    assert code == 0 and "more file" not in out and "9 references" in out
    assert refs("total")[0] == 1
    assert refs("no_such_name")[0] == 1
    assert refs("total_price", "--at", "nowhere")[0] == 2
    use_fake(monkeypatch, tmp_path, version="9.9.0")
    code, out = refs("total_price")
    assert code == 0 and re.match(r"not proven: engine_version: ", out)
