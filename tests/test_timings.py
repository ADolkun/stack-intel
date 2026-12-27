"""``doc-check --timings``: the recorder (``stack_intel.timings``) and the lines the command adds to standard error."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from fixture_repo import hermetic_git
from mcp_fixtures import FakeAnalyzers, make_repo, make_runtime, write

from stack_intel import cli, doc_check, timings, ts_bridge

STALE_DOC = """\
# Docs

The handlers live in `src/alpha.py`, `src/beta.py` and `src/gamma.py`; see also `src/epsilon.py`.

`src/alpha.py` again, and `src/delta.py`, renamed twice.

Call `AlphaThin`, `BetaThings` and `GammaThing`, or `NeverDefinedName`.
"""

DOC_CHECK_SPANS = [
    "symbol index",
    "pages",
    "facts",
    "drafts",
    "words",
    "pending",
    "history roles",
    "reader paths",
    "ignores",
    "fixes",
    "renames",
    "removed definitions",
    "close names",
    "history words",
    "agent report",
]


@pytest.fixture(autouse=True)
def _recording_off() -> Iterator[None]:
    yield
    while timings._RECORDER.depth:
        timings.report(io.StringIO())


def _phases(err: str) -> dict[str, list[str]]:
    lines = err.splitlines()
    block = lines[lines.index("timings:") + 1 :]
    rows = [line.split() for line in block]
    names = [" ".join(row[: row.index("s") - 1]) for row in rows]
    assert len(names) == len(set(names)), names
    return {name: row[row.index("s") + 1 :] for name, row in zip(names, rows, strict=True)}


def test_while_disabled_a_span_records_nothing_and_a_report_prints_nothing() -> None:
    with timings.span("facts"):
        timings.count("facts", 3)
    unrecorded = io.StringIO()
    timings.report(unrecorded)
    assert unrecorded.getvalue() == ""
    timings.enable()
    err = io.StringIO()
    timings.report(err)
    assert err.getvalue().splitlines()[0] == "timings:"
    assert list(_phases(err.getvalue())) == ["total"]


def test_repeated_and_nested_spans_are_one_line_each_in_first_seen_order_and_repeats_sum() -> None:
    timings.enable()
    for _ in range(3):
        with timings.span("fixes"), timings.span("renames"):
            timings.count("renames", 2)
    with timings.span("facts"):
        pass
    err = io.StringIO()
    timings.report(err)
    phases = _phases(err.getvalue())
    assert list(phases) == ["fixes", "renames", "facts", "total"]
    assert phases["renames"] == ["6"]
    assert phases["fixes"] == []
    with timings.span("after"):
        pass
    timings.enable()
    again = io.StringIO()
    timings.report(again)
    assert list(_phases(again.getvalue())) == ["total"]


def test_an_enable_inside_a_recording_keeps_it_and_only_the_outer_report_prints() -> None:
    timings.enable()
    with timings.span("outer"):
        pass
    timings.enable()
    with timings.span("inner"):
        pass
    inner = io.StringIO()
    timings.report(inner)
    assert inner.getvalue() == ""
    with timings.span("after inner"):
        pass
    outer = io.StringIO()
    timings.report(outer)
    assert list(_phases(outer.getvalue())) == ["outer", "inner", "after inner", "total"]
    with timings.span("after outer"):
        pass
    timings.enable()
    fresh = io.StringIO()
    timings.report(fresh)
    assert list(_phases(fresh.getvalue())) == ["total"]


def test_a_span_in_a_worker_thread_adds_to_the_same_line() -> None:
    from concurrent.futures import ThreadPoolExecutor

    def work() -> None:
        with timings.span("frontend scan"):
            timings.count("frontend scan", 1)

    timings.enable()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for future in [pool.submit(work) for _ in range(8)]:
            future.result()
    err = io.StringIO()
    timings.report(err)
    assert _phases(err.getvalue())["frontend scan"] == ["8"]


def test_the_analysis_builds_are_spans_of_the_in_process_check(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo / "docs" / "README.md", "# Docs\n\nSee `GET /items` and `Page`.\n")
    out, err = io.StringIO(), io.StringIO()
    timings.enable()
    doc_check.check(make_runtime(repo, FakeAnalyzers()), out, err)
    timings.report(err)
    phases = list(_phases(err.getvalue()))
    assert phases.index("typescript toolchain") < phases.index("symbol index") < phases.index("frontend scan")
    assert phases.index("frontend scan") < phases.index("facts")
    assert {"backend model", "agent report", "total"} <= set(phases)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def stale_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two renamed files, one renamed twice, a deleted one, a path never committed, a path named twice
    and four missing names.
    """
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    repo = tmp_path / "repo"
    for name in ("alpha", "beta", "gamma", "delta"):
        body = f"def {name}_handler():\n    return 1\n\n\nclass {name.title()}Thing:\n    pass\n"
        write(repo / "src" / f"{name}.py", body)
    write(repo / ".stack-intel" / "config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    write(repo / "docs" / "README.md", "# Docs\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "mv", "src/alpha.py", "src/alpha_core.py")
    _git(repo, "mv", "src/beta.py", "src/beta_core.py")
    _git(repo, "rm", "-q", "src/gamma.py")
    _git(repo, "mv", "src/delta.py", "src/delta_mid.py")
    _git(repo, "commit", "-qm", "move")
    _git(repo, "mv", "src/delta_mid.py", "src/delta_new.py")
    _git(repo, "commit", "-qm", "move again")
    write(repo / "docs" / "README.md", STALE_DOC)
    _git(repo, "commit", "-qam", "doc")
    return repo


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["doc-check", *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_timings_only_add_their_block_to_standard_error(
    stale_repo: Path, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    flags = ["--repo-root", str(stale_repo), *(["--json"] if as_json else [])]
    code, out, err = _run(capsys, *flags)
    timed_code, timed_out, timed_err = _run(capsys, *flags, "--timings")
    assert code == timed_code == 1
    assert "timings:" not in err
    assert timed_err.startswith(err)
    assert timed_err[len(err) :].startswith("timings:\n")
    if as_json:
        assert json.loads(timed_out)["findings"] == json.loads(out)["findings"]
    else:
        assert timed_out == out


def test_every_span_of_a_stale_doc_appears_once_in_order_with_its_counts(
    stale_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "--repo-root", str(stale_repo), "--timings")
    assert code == 1
    assert "renamed to src/alpha_core.py" in out
    assert "renamed to src/delta_new.py" in out
    phases = _phases(err)
    assert list(phases) == [*DOC_CHECK_SPANS, "total"]
    # Each distinct stale path once, however often the doc names it, and the chain's middle path.
    assert phases["renames"] == ["6"]
    assert phases["removed definitions"] == ["4"]
    assert phases["close names"] == ["3"]
    assert phases["history words"] == ["2"]
