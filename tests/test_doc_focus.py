"""The focused doc report (``get_doc_report(docs, lines=...)``): of each doc the links and the references on
the given lines, each as the full report resolves it, over the real analyzers.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from doc_forms_repo import AGENT, FORMS, SETTINGS, TABLE, make_corpus, report
from fact_cache_repo import Checkout

from stack_intel import analysis_runtime, cli, doc_refs

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    return make_corpus(tmp_path, monkeypatch)


def _line(line: int) -> list[range]:
    return [range(line, line + 1)]


def _held(entry: Any, lines: list[range]) -> Any:
    """``entry`` with the references a focused report holds of it: the links, and what sits on ``lines``."""
    held = tuple(ref for ref in entry.references if ref.kind == "link" or any(ref.line in span for span in lines))
    return dataclasses.replace(entry, references=held)


def _docs(full: Any, lines: dict[str, list[range]]) -> dict[str, Any]:
    """The entries a report focused on ``lines`` holds. An agent JSON file is a doc of a report only
    when the report holds a reference of it.
    """
    held = {doc: _held(full.docs[doc], spans) for doc, spans in lines.items()}
    return {doc: entry for doc, entry in held.items() if entry.references or not doc.endswith(".json")}


def _line_count(corpus: Checkout, doc: str) -> int:
    return len((corpus.root / doc).read_text(encoding="utf-8").splitlines())


DOCS = [FORMS, AGENT, SETTINGS, TABLE, "docs/a.md", "docs/b.md", "docs/notes.md", "docs/README.md"]


def test_the_corpus_holds_every_form_a_line_can_hold(corpus: Checkout) -> None:
    full = report(corpus)
    assert set(full.docs) >= set(DOCS)
    forms = {(ref.kind, ref.status) for entry in full.docs.values() for ref in entry.references}
    assert forms >= {
        ("link", "ok"),
        ("link", "missing"),
        ("link", "anchor_missing"),
        ("path", "ok"),
        ("path", "missing"),
        ("path", "ignored"),
        ("path", "skipped"),
        ("path", "historical"),
        ("symbol", "ok"),
        ("symbol", "missing"),
        ("symbol", "unresolved"),
        ("symbol", "historical"),
        ("route", "ok"),
        ("route", "missing"),
        ("route", "weak_param"),
        ("route", "skipped"),
        ("route", "historical"),
        ("file_claim", "wrong_file"),
        ("file_claim", "not_checked"),
        ("command", "ok"),
        ("command", "missing"),
        ("command", "not_checked"),
        ("region", "stale"),
        ("region", "invalid_region"),
    }
    by_text = {ref.text: ref for ref in full.docs[FORMS].references}
    assert str(by_text["ItemStore.purge()"].fix).startswith("removed in ")
    assert str(by_text["gone_function"].fix).startswith("git shows a definition of gone_function removed in ")
    assert str(by_text["old_function"].detail).startswith("git shows a definition of old_function removed in ")
    assert by_text["node made.js"].detail == "an earlier command of the doc may create it"
    assert len(full.config_findings) == 1


@pytest.mark.parametrize("doc", DOCS)
def test_each_line_of_a_doc_gets_the_links_and_what_the_full_report_gives_that_line(corpus: Checkout, doc: str) -> None:
    """Every line by itself, in a process of its own that loads only what the line needs."""
    full = report(corpus, hints=False)
    for line in range(1, _line_count(corpus, doc) + 1):
        focused = report(corpus, [doc], hints=False, lines={doc: _line(line)})
        assert focused.docs == _docs(full, {doc: _line(line)}), f"{doc}:{line}"
        assert focused.lines == {held: tuple(_line(line)) for held in focused.docs}
        assert focused.config_findings == ()


@pytest.mark.parametrize("doc", [FORMS, AGENT])
def test_a_focused_report_with_hints_gives_each_line_the_full_reports_hints(corpus: Checkout, doc: str) -> None:
    full = report(corpus)
    named = sorted({ref.line for ref in full.docs[doc].references if ref.kind == "symbol"})
    assert named
    for line in named:
        focused = report(corpus, [doc], lines={doc: _line(line)})
        assert focused.docs == _docs(full, {doc: _line(line)}), f"{doc}:{line}"


def test_several_docs_are_each_focused_on_their_own_lines_and_a_doc_without_lines_keeps_its_links(
    corpus: Checkout,
) -> None:
    full = report(corpus, hints=False)
    lines = {FORMS: [range(3, 8), range(24, 26)], AGENT: _line(5), "docs/unknown.md": _line(1)}
    focused = report(corpus, [FORMS, AGENT, "docs/a.md", "docs/notes.md"], hints=False, lines=lines)
    assert focused.docs == _docs(full, {FORMS: lines[FORMS], AGENT: lines[AGENT], "docs/a.md": [], "docs/notes.md": []})
    assert [ref.kind for ref in focused.docs["docs/a.md"].references] == ["link"]
    assert focused.only == frozenset({FORMS, AGENT, "docs/a.md", "docs/notes.md"})


def test_every_line_of_a_doc_is_the_scoped_report_less_its_unused_ignore_entries(corpus: Checkout) -> None:
    scoped = report(corpus, [FORMS], hints=False)
    assert [finding.text for finding in scoped.config_findings] == ["never_named"]
    focused = report(corpus, [FORMS], hints=False, lines={FORMS: [range(1, _line_count(corpus, FORMS) + 1)]})
    assert focused.docs == scoped.docs
    assert focused.config_findings == ()
    assert any(ref.status == "ignored" for ref in focused.docs[FORMS].references)


def test_lines_without_the_docs_they_focus_are_refused(corpus: Checkout) -> None:
    with corpus.process(store=False) as runtime, pytest.raises(ValueError, match="lines needs the docs"):
        runtime.get_doc_report(lines={FORMS: _line(3)})


def test_a_generated_routes_region_on_a_focused_line_is_compared_with_the_routes(corpus: Checkout) -> None:
    """Up to date, where a region generated from no routes would be stale."""
    assert cli.main(["doc-sync", "--repo-root", str(corpus.root), TABLE]) == 0
    full = report(corpus, hints=False)
    assert ("region", "ok") in {(ref.kind, ref.status) for ref in full.docs[TABLE].references}
    focused = report(corpus, [TABLE], hints=False, lines={TABLE: _line(3)})
    assert focused.docs == _docs(full, {TABLE: _line(3)})
    assert [ref.kind for ref in focused.docs[TABLE].references] == ["region"]
    assert focused.region_bodies == {key: body for key, body in full.region_bodies.items() if key[0] == TABLE}


def test_a_fence_line_is_read_with_the_lines_before_it_whatever_lines_are_focused(corpus: Checkout) -> None:
    """``./run.sh`` follows a ``cd``, so it is not looked for from the repository root, where one exists."""
    full = report(corpus, hints=False)
    assert not [ref for ref in full.docs[FORMS].references if ref.line == 20]
    assert report(corpus, [FORMS], hints=False, lines={FORMS: _line(20)}).docs[FORMS].references == tuple(
        ref for ref in full.docs[FORMS].references if ref.kind == "link"
    )


# (doc, line, what the line holds, routes loaded, symbols loaded)
LOADS = [
    (FORMS, 1, "a heading", False, False),
    (FORMS, 3, "symbol spans", False, True),
    (FORMS, 4, "call spans", False, True),
    (FORMS, 6, "route spans, with a method and bare", True, False),
    (FORMS, 7, "routes in prose", True, False),
    (FORMS, 10, "a route on a fence line", True, False),
    (FORMS, 16, "a command on a fence line", False, False),
    (FORMS, 24, "a file claim that can fail", False, True),
    (FORMS, 27, "paths", False, False),
    (FORMS, 33, "commands", False, False),
    (FORMS, 35, "links", False, False),
    (FORMS, 37, "a routes region", True, False),
    (FORMS, 40, "a commands region", False, False),
    (FORMS, 43, "a marker problem", False, False),
    (FORMS, 47, "a history section's symbol and route", True, True),
    (AGENT, 3, "a slash command and an agent name of an agent file", True, True),
    (AGENT, 4, "a path and a route", True, False),
    (SETTINGS, 5, "an allowed command", False, False),
    ("docs/a.md", 9, "a file claim that cannot fail, beside symbol spans", False, True),
    ("docs/notes.md", 4, "a link and a path", False, False),
]


@pytest.mark.parametrize(("doc", "line", "holds", "routes", "symbols"), LOADS, ids=str)
def test_a_line_loads_the_routes_and_the_symbols_only_when_a_reference_on_it_reads_them(
    corpus: Checkout, doc: str, line: int, holds: str, routes: bool, symbols: bool
) -> None:
    full = report(corpus, hints=False)
    assert full.routes
    assert full.symbols
    focused = report(corpus, [doc], hints=False, lines={doc: _line(line)})
    assert (bool(focused.routes), bool(focused.symbols)) == (routes, symbols), holds
    assert focused.docs == _docs(full, {doc: _line(line)})


def test_a_line_without_a_symbol_or_a_route_builds_neither_universe(corpus: Checkout) -> None:
    with corpus.process(store=False) as runtime:
        counts = corpus.counted(lambda: runtime.get_doc_report([FORMS], hints=False, lines={FORMS: _line(27)}))
    assert (counts.python_indexes, counts.code_words, counts.backend_models, counts.di_builds) == (0, 0, 0, 0)
    with corpus.process(store=False) as runtime:
        counts = corpus.counted(lambda: runtime.get_doc_report([FORMS], hints=False))
    assert counts.python_indexes > 0


NO_ROUTES = doc_refs.Loaded(routes=False, symbols=True)


def _reads_routes(ref: Any) -> bool:
    return ref.kind == "route" or (ref.kind == "region" and ref.text.startswith("routes "))


def test_a_report_without_symbols_reads_no_symbol_table_or_words_and_resolves_everything_else(corpus: Checkout) -> None:
    wanted = doc_refs.Loaded(routes=True, symbols=False)
    full = report(corpus, hints=False)
    docs = sorted(full.docs)
    assert any(ref.kind == "symbol" for entry in full.docs.values() for ref in entry.references)
    with corpus.process(store=False) as runtime:
        counts = corpus.counted(lambda: runtime.get_doc_report(docs, hints=False, wanted=wanted))
        without = runtime.get_doc_report(docs, hints=False, wanted=wanted).report
    assert counts.python_indexes == 0
    assert not without.symbols
    for doc, entry in full.docs.items():
        kept = tuple(r for r in entry.references if r.kind not in ("symbol", "file_claim"))
        assert without.docs[doc].references == kept, doc


def test_a_report_without_route_references_builds_no_backend_model_and_resolves_everything_else(
    corpus: Checkout,
) -> None:
    full = report(corpus, hints=False)
    docs = sorted(full.docs)
    assert {doc for doc, entry in full.docs.items() if any(map(_reads_routes, entry.references))} >= {FORMS, AGENT}
    with corpus.process(store=False) as runtime:
        counts = corpus.counted(lambda: runtime.get_doc_report(docs, hints=False, wanted=NO_ROUTES))
        without = runtime.get_doc_report(docs, hints=False, wanted=NO_ROUTES).report
    assert (counts.backend_models, counts.di_builds) == (0, 0)
    assert not without.routes
    for doc, entry in full.docs.items():
        assert without.docs[doc].references == tuple(r for r in entry.references if not _reads_routes(r)), doc


def test_a_whole_report_without_route_references_is_refused(corpus: Checkout) -> None:
    with (
        corpus.process(store=False) as runtime,
        pytest.raises(ValueError, match="needs the docs it leaves references out of"),
    ):
        runtime.get_doc_report(wanted=NO_ROUTES)


# (doc, line, the table the report must refuse to do without, None when the line reads neither)
READS = [
    (FORMS, 3, "symbols"),
    (FORMS, 4, "symbols"),
    (FORMS, 6, "routes"),
    (FORMS, 7, "routes"),
    (FORMS, 10, "routes"),
    (FORMS, 12, "routes"),
    (FORMS, 24, "symbols"),
    (FORMS, 37, "routes"),
    (AGENT, 4, "routes"),
    (AGENT, 5, "routes"),
    (FORMS, 16, None),
    (FORMS, 27, None),
    (FORMS, 33, None),
    (FORMS, 35, None),
    (FORMS, 40, None),
    (FORMS, 43, None),
    (AGENT, 3, None),
    (SETTINGS, 5, None),
]


@pytest.mark.parametrize(("doc", "line", "table"), READS, ids=str)
def test_a_reference_that_reads_a_table_the_report_was_not_given_fails_the_report(
    corpus: Checkout, monkeypatch: pytest.MonkeyPatch, doc: str, line: int, table: str | None
) -> None:
    """``needs`` wrongly says nothing is read: the report must not answer from an empty table."""
    full = report(corpus, hints=False)
    monkeypatch.setattr(doc_refs.DocIndex, "needs", lambda *args, **kwargs: doc_refs.Loaded(False, False))
    with corpus.process(store=False) as runtime:
        if table is None:
            focused = runtime.get_doc_report([doc], hints=False, lines={doc: _line(line)}).report
            assert focused.docs == _docs(full, {doc: _line(line)})
            return
        with pytest.raises(analysis_runtime.AnalysisFailed) as raised:
            runtime.get_doc_report([doc], hints=False, lines={doc: _line(line)})
    assert f"{doc}:{line} reads the {table}, which were not loaded for this report" in raised.value.message


@pytest.mark.parametrize(
    ("loaded", "line", "table"),
    [
        (doc_refs.Loaded(True, False), 6, None),
        (doc_refs.Loaded(True, False), 3, "symbols"),
        (doc_refs.Loaded(False, True), 3, None),
        (doc_refs.Loaded(False, True), 6, "routes"),
        (doc_refs.Loaded(True, False), 47, "symbols"),
        (doc_refs.Loaded(False, True), 47, "routes"),
    ],
    ids=str,
)
def test_each_table_is_asked_for_by_the_references_that_read_it(
    corpus: Checkout, monkeypatch: pytest.MonkeyPatch, loaded: doc_refs.Loaded, line: int, table: str | None
) -> None:
    monkeypatch.setattr(doc_refs.DocIndex, "needs", lambda *args, **kwargs: loaded)
    with corpus.process(store=False) as runtime:
        if table is None:
            runtime.get_doc_report([FORMS], hints=False, lines={FORMS: _line(line)})
            return
        with pytest.raises(analysis_runtime.AnalysisFailed, match=f"{FORMS}:{line} reads the {table}"):
            runtime.get_doc_report([FORMS], hints=False, lines={FORMS: _line(line)})


def test_a_whole_doc_report_refuses_the_same_way(corpus: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doc_refs.DocIndex, "needs", lambda *args, **kwargs: doc_refs.Loaded(False, False))
    with corpus.process(store=False) as runtime:
        with pytest.raises(analysis_runtime.AnalysisFailed, match="which were not loaded for this report"):
            runtime.get_doc_report([FORMS])
        assert runtime.get_doc_report(["docs/notes.md"]).report.docs["docs/notes.md"].references
