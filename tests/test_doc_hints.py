"""The removal hints of the doc report (``doc_fixes.FixBuilder.apply``): a report without them holds the
same references, and only the full check searches for them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from doc_forms_repo import AGENT, FORMS, FORMS_MD, TABLE, make_corpus, report
from fact_cache_repo import Checkout

from stack_intel import cli, git_history

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    return make_corpus(tmp_path, monkeypatch)


HINTED = {
    FORMS: {(3, "symbol", "gone_function"), (47, "symbol", "old_function")},
    "docs/b.md": {(5, "symbol", "gone_function")},
    TABLE: {(6, "symbol", "gone_function")},
}


def _fields(report: Any, doc: str) -> dict[tuple[int, str, str], tuple[str, str | None, str | None]]:
    return {(ref.line, ref.kind, ref.text): (ref.status, ref.detail, ref.fix) for ref in report.docs[doc].references}


@pytest.mark.parametrize("docs", [None, [FORMS], [FORMS, AGENT]], ids=str)
def test_without_hints_a_report_holds_the_same_references_less_the_hints(
    corpus: Checkout, docs: list[str] | None
) -> None:
    full = report(corpus)
    plain = report(corpus, docs, hints=False)
    assert set(plain.docs) == (set(full.docs) if docs is None else set(docs))
    for doc in plain.docs:
        with_hints, without = _fields(full, doc), _fields(plain, doc)
        differing = {key for key in with_hints if with_hints[key] != without.get(key)}
        assert set(without) == set(with_hints)
        assert differing == HINTED.get(doc, set()), doc
    forms = _fields(plain, FORMS)
    assert forms[(3, "symbol", "gone_function")] == (
        "unresolved",
        "no definition in the symbol index and no use in tracked code",
        None,
    )
    assert forms[(47, "symbol", "old_function")] == ("historical", "a history section", None)
    assert str(forms[(4, "symbol", "ItemStore.purge()")][2]).startswith("removed in ")


def test_a_check_of_named_files_prints_the_full_checks_findings_with_their_removal_fixes(corpus: Checkout) -> None:
    full = json.loads(corpus.check().out)["findings"]
    removed = [row for row in full if str(row["fix"]).startswith("removed in ")]
    assert {row["file"] for row in removed} == {FORMS, AGENT}
    for doc in (FORMS, AGENT):
        scoped = json.loads(corpus.check(doc).out)["findings"]
        assert [row for row in scoped if row["file"] == doc] == [row for row in full if row["file"] == doc]


def test_a_report_without_hints_is_neither_kept_nor_answered_from_the_kept_one(corpus: Checkout) -> None:
    with corpus.process() as runtime:
        plain = runtime.get_doc_report(hints=False).report
        full = runtime.get_doc_report().report
        assert runtime.get_doc_report().report is full
        again = runtime.get_doc_report(hints=False).report
    assert _fields(plain, FORMS)[(3, "symbol", "gone_function")][2] is None
    assert str(_fields(full, FORMS)[(3, "symbol", "gone_function")][2]).startswith("git shows a definition of ")
    assert again.docs == plain.docs


@pytest.fixture
def hint_searches(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The names of each capped removal search, which is the hint search (``FixBuilder.apply``)."""
    searches: list[set[str]] = []
    find = git_history.HistoryReader.find_removed

    def spy(self: git_history.HistoryReader, names: Any, groups: Any, *, seconds: float | None = None) -> None:
        if seconds is not None:
            searches.append(set(names))
        find(self, names, groups, seconds=seconds)

    monkeypatch.setattr(git_history.HistoryReader, "find_removed", spy)
    return searches


def test_only_the_full_check_searches_for_removal_hints(
    corpus: Checkout, hint_searches: list[set[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(corpus.root)
    assert cli.main(["doc-check", "--repo-root", root, "--files", str(corpus.root / FORMS)]) == 1
    assert cli.main(["doc-sync", "--repo-root", root, "--check", TABLE]) == 1
    corpus.write(FORMS, FORMS_MD.replace("Spans: ", "Spans: `backend/never_there.py`, "))
    capsys.readouterr()
    assert cli.main(["doc-impact", "--repo-root", root, "--fail-on-broken"]) == 1
    assert capsys.readouterr().out.startswith(f"{FORMS}:3: broken: `backend/never_there.py`")
    assert hint_searches == []
    assert cli.main(["doc-check", "--repo-root", root]) == 1
    assert hint_searches == [{"gone_function", "old_function"}]
