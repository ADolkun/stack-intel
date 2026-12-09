import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit-verdicts.py"


def _load():
    spec = importlib.util.spec_from_file_location("audit_verdicts", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


audit = _load()


def _ref(doc, line, kind, text, status, broken=False):
    return [doc, line, kind, text, status, broken]


def _finding(file, line, kind, text, status):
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
def test_corpus_line(line, expected):
    assert audit.parse_corpus_line(line) == expected


def test_corpus_line_with_three_fields_is_an_error():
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
def test_entry_name(source, name):
    assert audit.entry_name(source) == name


def test_corpus_reports_the_line_of_an_error_and_a_shared_clone_directory():
    entries = audit.parse_corpus("# c\nhttps://github.com/o/r abc\n\n/x/y.git\n", "corpus.txt")
    assert [(e.source, e.commit, e.name) for e in entries] == [
        ("https://github.com/o/r", "abc", "o-r"),
        ("/x/y.git", None, "x-y"),
    ]
    with pytest.raises(audit.AuditError, match=r"corpus.txt:2: .*3 fields"):
        audit.parse_corpus("ok\na b c\n", "corpus.txt")
    with pytest.raises(audit.AuditError, match="corpus.txt:2: .*share the clone directory o-r"):
        audit.parse_corpus("https://github.com/o/r\nhttps://gitlab.com/o/r.git\n", "corpus.txt")


def test_a_finding_no_reference_accounts_for_is_a_row_of_its_own():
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


def test_repeated_references_are_told_apart_by_occurrence():
    rows = audit.verdict_rows([_ref("a.md", 1, "path", "x", "ok"), _ref("a.md", 1, "path", "x", "ok")], [])
    assert set(rows) == {("a.md", 1, "path", "x", 0), ("a.md", 1, "path", "x", 1)}


def test_what_counts_as_toward_a_finding():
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


def test_what_counts_as_becoming_not_checked():
    key = ("a.md", 1, "path", "x", 0)
    not_checked = audit.Verdict("not_checked", False)
    assert audit.Change(key, audit.Verdict("ok", False), not_checked).became_not_checked
    assert audit.Change(key, audit.Verdict("missing", True), not_checked).became_not_checked
    assert not audit.Change(key, audit.ABSENT_VERDICT, not_checked).became_not_checked


def test_compare_counts_transitions_including_rows_one_side_lacks():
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


def test_report_exit_status_and_listing():
    entry = audit.CorpusEntry("https://github.com/o/r", "abc", "o-r")
    sides = [audit.Side("base", "main", Path("."), sha="1"), audit.Side("head", "topic", Path("."), sha="2")]
    same = {("a.md", 1, "path", "x", 0): audit.Verdict("ok", False)}
    worse = {("a.md", 1, "path", "x", 0): audit.Verdict("missing", True)}

    clean = audit.RepoResult(entry, "abc", verdicts={"base": same, "head": same})
    payload, text, status = audit.report([clean], sides, 1.0)
    assert status == 0 and payload["reference_count"] == 1 and payload["transitions"] == []

    broken = audit.RepoResult(entry, "abc", verdicts={"base": same, "head": worse})
    payload, text, status = audit.report([broken], sides, 1.0)
    assert status == 1
    assert payload["toward_finding"] == 1
    assert "o-r@abc  a.md:1  path  x  ok -> missing" in text

    failed = audit.RepoResult(entry, error="clone failed")
    assert audit.report([failed], sides, 1.0)[2] == 2
