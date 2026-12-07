"""An analysis that fails stops ``doc-impact`` only when a reference it checks reads the failing part:
the symbol index, or the backend model with the routes."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from doc_forms_repo import CORPUS, FORMS, FORMS_MD, make_corpus
from fact_cache_repo import Checkout, git

from stack_intel import cli, doc_impact
from stack_intel.config import load_config

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    return make_corpus(tmp_path, monkeypatch)


NOTES = "docs/notes.md"
BROKEN_PATH = "See `backend/never/there.py`."


def _staged_impact(corpus: Checkout, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    git(corpus.root, "add", "-A")
    capsys.readouterr()
    code = cli.main(["doc-impact", "--repo-root", str(corpus.root), "--staged", "--fail-on-broken"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("part", ["_doc_symbols", "_doc_di"])
def test_the_command_fails_a_commit_on_a_broken_path_though_an_analysis_its_docs_do_not_read_fails(
    corpus: Checkout, analysis_fails: Callable[..., None], capsys: pytest.CaptureFixture[str], part: str
) -> None:
    """The edited doc names no symbol and no route, and the change removes no definition."""
    analysis_fails(part)
    corpus.write(NOTES, CORPUS[NOTES] + f"\n{BROKEN_PATH}\n")
    code, out, err = _staged_impact(corpus, capsys)
    assert code == 1
    assert out.startswith(f"{NOTES}:{len(CORPUS[NOTES].splitlines()) + 2}: broken: `backend/never/there.py`")
    assert "analysis_unavailable" not in err


@pytest.mark.parametrize("part", ["_doc_symbols", "_doc_di"])
def test_the_command_says_the_analysis_failed_when_the_edited_doc_reads_it_on_any_line(
    corpus: Checkout, analysis_fails: Callable[..., None], capsys: pytest.CaptureFixture[str], part: str
) -> None:
    """The command resolves the whole doc, whose other lines name symbols and routes."""
    analysis_fails(part)
    corpus.write(FORMS, FORMS_MD.replace("Paths: ", f"{BROKEN_PATH} Paths: "))
    code, out, err = _staged_impact(corpus, capsys)
    assert (code, out) == (0, "")
    assert "doc-impact: analysis_unavailable: " in err and f"{part} failed" in err


def _focused_impact(corpus: Checkout) -> Any:
    config = load_config(corpus.root, None)
    head = doc_impact.RuntimeHead(corpus.root, None)
    return doc_impact.analyze(corpus.root, config, "base", "HEAD", head, focus=True)


def test_a_focused_analysis_reports_a_broken_path_though_what_the_other_lines_read_fails(
    corpus: Checkout, analysis_fails: Callable[..., None]
) -> None:
    analysis_fails("_doc_symbols", "_doc_di")
    corpus.write(FORMS, FORMS_MD.replace("Paths: ", f"{BROKEN_PATH} Paths: "))
    report = _focused_impact(corpus)
    assert [(impact.doc, impact.line, impact.cls, impact.text) for impact in report.impacts] == [
        (FORMS, 27, "broken", "backend/never/there.py")
    ]
    assert report.limitations == ()


@pytest.mark.parametrize(
    ("part", "written"),
    [("_doc_symbols", "`ItemStore.never()`"), ("_doc_di", "`GET /never`")],
)
def test_a_focused_analysis_is_silent_when_what_a_changed_line_reads_fails(
    corpus: Checkout, analysis_fails: Callable[..., None], part: str, written: str
) -> None:
    corpus.write(FORMS, FORMS_MD.replace("Paths: ", f"{BROKEN_PATH} And {written}. Paths: "))
    assert {impact.text for impact in _focused_impact(corpus).impacts} >= {"backend/never/there.py"}
    analysis_fails(part)
    report = _focused_impact(corpus)
    assert report.impacts == ()
    assert [note["kind"] for note in report.limitations] == ["analysis_unavailable"]
    assert f"{part} failed" in report.limitations[0]["message"]
