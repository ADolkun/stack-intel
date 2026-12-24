import importlib.util
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, Never, Protocol

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit-verdicts.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_verdicts", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


audit = _load()


class RepoResult(Protocol):
    """The script's ``RepoResult``, which is loaded by path and cannot be imported."""

    error: str | None


def _ref(doc: str, line: int, kind: str, text: str, status: str, broken: bool = False) -> list[bool | int | str]:
    return [doc, line, kind, text, status, broken]


def _finding(file: str, line: int, kind: str, text: str, status: str) -> dict[str, object]:
    return {"file": file, "line": line, "kind": kind, "text": text, "status": status}


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("", None),
        ("   ", None),
        ("# a comment", None),
        ("https://github.com/o/r", ("https://github.com/o/r", None)),
        ("https://github.com/o/r  abc123  # pinned", ("https://github.com/o/r", "abc123")),
        ("/srv/mirror.git\tdeadbeef", ("/srv/mirror.git", "deadbeef")),
        ("git@github.com:o/r.git", ("git@github.com:o/r.git", None)),
    ],
)
def test_corpus_line(line: str, expected: tuple[str, str | None] | None) -> None:
    assert audit.parse_corpus_line(line) == expected


def test_corpus_line_with_three_fields_is_an_error() -> None:
    with pytest.raises(ValueError, match="3 fields"):
        audit.parse_corpus_line("https://github.com/o/r abc extra")


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("https://github.com/owner/repo", "owner-repo"),
        ("https://github.com/owner/repo.git/", "owner-repo"),
        ("git@github.com:owner/repo.git", "owner-repo"),
        ("/srv/cache/mirror.git", "cache-mirror"),
    ],
)
def test_entry_name(source: str, name: str) -> None:
    assert audit.entry_name(source) == name


def test_corpus_reports_the_line_of_an_error_and_a_shared_clone_directory() -> None:
    entries = audit.parse_corpus("# c\nhttps://github.com/o/r abc\n\n/x/y.git\n", "corpus.txt")
    assert [(e.source, e.commit, e.name) for e in entries] == [
        ("https://github.com/o/r", "abc", "o-r"),
        ("/x/y.git", None, "x-y"),
    ]
    with pytest.raises(audit.AuditError, match=r"corpus.txt:2: .*3 fields"):
        audit.parse_corpus("ok\na b c\n", "corpus.txt")
    with pytest.raises(audit.AuditError, match=r"corpus\.txt:2: .*share the clone directory o-r"):
        audit.parse_corpus("https://github.com/o/r\nhttps://gitlab.com/o/r.git\n", "corpus.txt")


def test_a_finding_no_reference_accounts_for_is_a_row_of_its_own() -> None:
    rows = audit.verdict_rows(
        [_ref("README.md", 3, "link", "./a.md", "missing", True), _ref("README.md", 4, "path", "src", "ok")],
        [
            _finding("README.md", 3, "link", "./a.md", "missing"),
            _finding("docs/old.md", 1, "orphan", "docs/old.md", "orphaned"),
        ],
    )
    assert rows == {
        ("README.md", 3, "link", "./a.md", 0): audit.Verdict("missing", True),
        ("README.md", 4, "path", "src", 0): audit.Verdict("ok", False),
        ("docs/old.md", 1, "orphan", "docs/old.md", 0): audit.Verdict("orphaned", True),
    }


def test_repeated_references_are_told_apart_by_occurrence() -> None:
    rows = audit.verdict_rows([_ref("a.md", 1, "path", "x", "ok"), _ref("a.md", 1, "path", "x", "ok")], [])
    assert set(rows) == {("a.md", 1, "path", "x", 0), ("a.md", 1, "path", "x", 1)}


def test_what_counts_as_toward_a_finding() -> None:
    ok, missing, ambiguous = (
        audit.Verdict("ok", False),
        audit.Verdict("missing", True),
        audit.Verdict("ambiguous", True),
    )
    not_checked = audit.Verdict("not_checked", False)
    key = ("a.md", 1, "path", "x", 0)
    assert audit.Change(key, ok, missing).toward_finding
    assert audit.Change(key, not_checked, missing).toward_finding
    assert audit.Change(key, audit.ABSENT_VERDICT, missing).toward_finding
    assert not audit.Change(key, missing, ambiguous).toward_finding
    assert not audit.Change(key, missing, ok).toward_finding
    assert not audit.Change(key, ok, not_checked).toward_finding


def test_what_counts_as_becoming_not_checked() -> None:
    key = ("a.md", 1, "path", "x", 0)
    not_checked = audit.Verdict("not_checked", False)
    assert audit.Change(key, audit.Verdict("ok", False), not_checked).became_not_checked
    assert audit.Change(key, audit.Verdict("missing", True), not_checked).became_not_checked
    assert not audit.Change(key, audit.ABSENT_VERDICT, not_checked).became_not_checked


def test_compare_counts_transitions_including_rows_one_side_lacks() -> None:
    base = audit.verdict_rows(
        [
            _ref("a.md", 1, "path", "x", "ok"),
            _ref("a.md", 2, "path", "y", "ok"),
            _ref("a.md", 3, "symbol", "z", "missing", True),
            _ref("a.md", 4, "command", "make a", "ok"),
            _ref("a.md", 5, "command", "make b", "ok"),
        ],
        [_finding("a.md", 3, "symbol", "z", "missing")],
    )
    head = audit.verdict_rows(
        [
            _ref("a.md", 1, "path", "x", "ok"),
            _ref("a.md", 2, "path", "y", "missing", True),
            _ref("a.md", 3, "symbol", "z", "ok"),
            _ref("a.md", 4, "command", "make a", "not_checked"),
            _ref("a.md", 5, "command", "make b", "not_checked"),
            _ref("a.md", 6, "link", "#new", "ok"),
        ],
        [_finding("a.md", 2, "path", "y", "missing")],
    )
    changes = audit.compare(base, head)
    assert audit.transitions(changes) == {
        ("ok", "missing"): 1,
        ("missing", "ok"): 1,
        ("ok", "not_checked"): 2,
        ("absent", "ok"): 1,
    }
    assert [c.key[3] for c in changes if c.toward_finding] == ["y"]
    assert sum(c.became_not_checked for c in changes) == 2
    assert audit.compare(base, base) == []


def _run(
    exit_code: int = 0,
    complete: bool = True,
    diagnostics: list[dict[str, Any]] | tuple[()] = (),
    counts: dict[str, dict[str, int]] | None = None,
) -> dict[str, object]:
    return {
        "exit": exit_code,
        "complete": complete,
        "diagnostics": list(diagnostics),
        "reference_counts": counts if counts is not None else {"path": {"ok": 1}},
    }


ENTRY = audit.CorpusEntry("https://github.com/o/r", "abc", "o-r")
SIDES = [audit.Side("base", "main", Path(), sha="1"), audit.Side("head", "topic", Path(), sha="2")]
SAME = {("a.md", 1, "path", "x", 0): audit.Verdict("ok", False)}


def test_report_exit_status_and_listing() -> None:
    worse = {("a.md", 1, "path", "x", 0): audit.Verdict("missing", True)}
    runs = {"base": _run(), "head": _run()}

    clean = audit.RepoResult(ENTRY, "abc", runs=runs, verdicts={"base": SAME, "head": SAME})
    payload, text, status = audit.report([clean], SIDES, 1.0)
    assert status == 0
    assert payload["reference_count"] == 1
    assert payload["transitions"] == []
    assert payload["incomplete_runs"] == []
    assert "incomplete runs" not in text

    broken = audit.RepoResult(ENTRY, "abc", runs=runs, verdicts={"base": SAME, "head": worse})
    payload, text, status = audit.report([broken], SIDES, 1.0)
    assert status == 1
    assert payload["toward_finding"] == 1
    assert "o-r@abc  a.md:1  path  x  ok -> missing" in text

    failed = audit.RepoResult(ENTRY, error="clone failed")
    assert audit.report([failed], SIDES, 1.0)[2] == 2


def test_an_incomplete_head_run_is_toward_a_finding() -> None:
    diagnostic = {"kind": "parse_error", "file": "docs/a.md", "line": 3, "message": "could not decode"}
    runs = {"base": _run(0), "head": _run(2, complete=False, diagnostics=[diagnostic])}
    result = audit.RepoResult(ENTRY, "abc", runs=runs, verdicts={"base": SAME, "head": SAME})
    payload, text, status = audit.report([result], SIDES, 1.0)
    assert status == 1
    assert payload["toward_finding"] == 0
    assert payload["runs_toward_finding"] == ["o-r"]
    assert payload["incomplete_runs"] == [{"name": "o-r", "side": "head", "exit": 2, "diagnostics": [diagnostic]}]
    assert "toward a finding: 1\n  o-r@abc  doc-check exited 0 -> 2, head incomplete\n" in text
    assert "    docs/a.md:3: could not decode" in text
    assert "incomplete runs:\n  o-r@abc head: doc-check exited 2\n" in text


def test_an_incomplete_run_on_both_sides_is_listed_but_not_toward_a_finding() -> None:
    runs = {"base": _run(2, complete=False), "head": _run(2, complete=False)}
    result = audit.RepoResult(ENTRY, "abc", runs=runs, verdicts={"base": SAME, "head": SAME})
    payload, _, status = audit.report([result], SIDES, 1.0)
    assert status == 0
    assert [(r["side"], r["exit"]) for r in payload["incomplete_runs"]] == [("base", 2), ("head", 2)]


def test_became_not_checked_is_a_share_of_the_kinds_it_touched() -> None:
    base = {("a.md", n, "command", f"make {n}", 0): audit.Verdict("ok", False) for n in range(3)}
    head = {**base, ("a.md", 0, "command", "make 0", 0): audit.Verdict("not_checked", False)}
    counts = {"command": {"ok": 2, "not_checked": 2}, "link": {"ok": 10}}
    runs = {"base": _run(), "head": _run(counts=counts)}
    result = audit.RepoResult(ENTRY, "abc", runs=runs, verdicts={"base": base, "head": head})
    payload, text, status = audit.report([result], SIDES, 1.0)
    assert status == 0
    assert payload["reference_counts"] == {"command": 4, "link": 10}
    assert payload["became_not_checked_of"] == {"kinds": ["command"], "references": 4}
    assert "  command: 4\n  link: 10\n" in text
    assert "became not_checked: 1, 25.0% of the 4 command references (head)" in text


def test_the_report_and_doc_check_must_agree_on_broken_references() -> None:
    refs = [_ref("a.md", 1, "link", "./x.md", "missing", True), _ref("a.md", 2, "path", "y", "ok")]
    finding = _finding("a.md", 1, "link", "./x.md", "missing")
    orphan = _finding("docs/old.md", 1, "orphan", "docs/old.md", "orphaned")
    assert audit.verdict_mismatch(refs, [finding, orphan]) is None
    assert (
        audit.verdict_mismatch(refs, [orphan])
        == "1 broken references doc-check did not report, first a.md:1:link:./x.md"
    )
    unexplained = _finding("a.md", 2, "path", "y", "missing")
    assert audit.verdict_mismatch(refs, [finding, unexplained]) == (
        "1 doc-check findings no broken reference accounts for, first a.md:2:path:y"
    )


def test_a_crash_checking_a_repository_is_its_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def crash(entry: object, repos_dir: Path) -> Never:
        raise KeyError("boom")

    monkeypatch.setattr(audit, "prepare_clone", crash)
    result = audit.audit_repo(ENTRY, SIDES, tmp_path, tmp_path / "config.toml")
    assert result.error is not None
    assert "KeyError: 'boom'" in result.error
    assert audit.report([result], SIDES, 1.0)[2] == 2


def test_a_crash_of_the_audit_exits_2_with_the_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def crash(*args: object) -> Never:
        raise RuntimeError("boom")

    corpus = tmp_path / "corpus.txt"
    corpus.write_text("https://github.com/o/r\n")
    monkeypatch.setattr(audit, "prepare_side", crash)
    assert audit.main(["--base", "a", "--head", "b", "--corpus", str(corpus), "--work", str(tmp_path / "w")]) == 2
    err = capsys.readouterr().err
    assert "Traceback" in err
    assert "RuntimeError: boom" in err


def _clone_with_a_dirty_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    clone = tmp_path / "clone"
    clone.mkdir()
    for args in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@t"]):
        subprocess.run(["git", "-C", str(clone), *args], check=True)
    (clone / ".gitignore").write_text("cache/\n")
    (clone / "a.md").write_text("committed\n")
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(clone), "commit", "-q", "-m", "init"], check=True)
    # As a checkout of `A.md` and `a.md` leaves it on a case-insensitive file system.
    (clone / "a.md").write_text("the other file's text\n")
    return clone


def _clean_run(side: object, clone: Path, config: Path, cache: Path) -> dict[str, object]:
    return {"exit": 0, "check": {"complete": True, "findings": []}, "references": [], "stderr": "", "seconds": 0}


def _audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run_side: Callable[..., object]) -> RepoResult:
    clone = _clone_with_a_dirty_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(audit, "prepare_clone", lambda entry, repos_dir: (clone, "abc"))
    monkeypatch.setattr(audit, "run_side", run_side)
    return audit.audit_repo(ENTRY, SIDES, tmp_path, tmp_path / "config.toml")


@pytest.mark.os_dependent
def test_a_checkout_that_differs_from_its_commit_before_the_runs_is_not_a_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert _audit(monkeypatch, tmp_path, _clean_run).error is None


@pytest.mark.parametrize(
    ("rel", "text"),
    [("a.md", "rewritten\n"), (".gitignore", "other/\n"), ("new.txt", "x\n"), ("cache/x", "x\n")],
    ids=["already-modified", "tracked", "untracked", "ignored"],
)
def test_any_file_a_run_writes_in_the_clone_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rel: str, text: str
) -> None:
    def writes(side: object, clone: Path, config: Path, cache: Path) -> dict[str, object]:
        (clone / rel).parent.mkdir(exist_ok=True)
        (clone / rel).write_text(text)
        return _clean_run(side, clone, config, cache)

    assert _audit(monkeypatch, tmp_path, writes).error == f"the check changed files of the clone: {rel}"
