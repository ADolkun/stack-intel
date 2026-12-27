"""The Stop's check and what it leaves in its record (``stop_record``), in this process."""

from __future__ import annotations

import gc
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_hooks import (
    DOC,
    MODELS,
    _commit,
    _context,
    _payload,
    _put,
    _remove_render_page,
    _session,
    edit,
    repo,
    start,
    stop,
)

from stack_intel import hook_calls, hooks, stop_record

pytestmark = pytest.mark.os_dependent

__all__ = ["repo"]


def _records(repo: Path) -> dict[str, stop_record.Record]:
    checks = _session(repo).checks
    found = {path.name: stop_record.read(path) for path in checks.glob("*.jsonl")}
    return {name: record for name, record in found.items() if record is not None}


def _during_the_first_analysis(monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]) -> list[object]:
    """Run ``act`` right after the first docs analysis from here on; the analyses, one entry each."""
    analyze = hooks._analyze
    ran: list[object] = []

    def acting(*args: Any, **kwargs: Any) -> Any:
        report = analyze(*args, **kwargs)
        ran.append(report)
        if len(ran) == 1:
            act()
        return report

    monkeypatch.setattr(hooks, "_analyze", acting)
    return ran


def test_a_finding_fixed_while_the_check_ran_is_not_told(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    _during_the_first_analysis(monkeypatch, lambda: _put(repo, "backend/svc/models.py", MODELS))

    assert stop(repo) is None
    assert not _records(repo)


def test_a_finding_that_stands_is_told_with_its_new_line(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    _during_the_first_analysis(monkeypatch, lambda: _put(repo, "docs/api.md", "Moved down.\n" + DOC))

    out = stop(repo)

    assert out is not None
    assert "docs/api.md:5" in out["reason"]


def test_the_first_analysis_is_freed_before_the_recheck(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    analyze = hooks._analyze
    built: list[weakref.ref[object]] = []
    held: list[bool] = []

    def watched(*args: Any) -> Any:
        held.append(any(one() is not None for one in built))
        report = analyze(*args)
        built.append(weakref.ref(args[4].runtime))
        if len(built) == 1:
            _put(repo, "docs/other.md", "# Other\n\nAn edit during the check.\n")
        return report

    monkeypatch.setattr(hooks, "_analyze", watched)
    # As in the worker, which collects nothing on its own.
    gc.disable()
    try:
        assert stop(repo) is not None
    finally:
        gc.enable()

    assert held == [False, False]


def test_a_finding_made_while_the_check_ran_waits_for_its_own_stop(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    broken = MODELS.replace('def render_page():\n    return "page"\n\n\n', "").replace("render_list", "render_rows")
    with monkeypatch.context() as patch:
        _during_the_first_analysis(patch, lambda: _put(repo, "backend/svc/models.py", broken))
        out = stop(repo)

    assert out is not None
    assert "render_page" in out["reason"]
    assert "render_list" not in out["reason"]
    later = stop(repo)
    assert later is not None
    assert "render_list" in later["reason"]
    assert "render_page" not in later["reason"]


def _break(repo: Path) -> None:
    _remove_render_page(repo)


def _no_change(repo: Path) -> None:
    pass


def _failed_analysis(*_: object) -> Any:
    from stack_intel.doc_impact import ImpactReport

    note = {"kind": "analysis_unavailable", "message": "the listing failed."}
    return ImpactReport("base", None, limitations=(note,))


def _raises(*_: object) -> Any:
    raise RuntimeError("boom")


# What the first Stop meets, and whether a second Stop of the same changes analyzes them again.
AGAIN: list[tuple[str, Callable[[Path], None], Callable[..., Any] | None, bool]] = [
    ("clean", _no_change, None, False),
    ("told", _break, None, False),
    ("failed", _break, _failed_analysis, True),
    ("raised", _break, _raises, True),
]


@pytest.mark.parametrize(("name", "change", "analysis", "again"), AGAIN, ids=[case[0] for case in AGAIN])
def test_the_same_changes_are_analyzed_again_only_where_the_check_was_not_whole(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    change: Callable[[Path], None],
    analysis: Callable[..., Any] | None,
    again: bool,
) -> None:
    start(repo)
    _put(repo, "docs/other.md", "# Other\n\nAn edit.\n")
    change(repo)
    with monkeypatch.context() as patch:
        if analysis is not None:
            patch.setattr(hooks, "_analyze", analysis)
        assert (stop(repo) is not None) == (name == "told")
    ran = _during_the_first_analysis(monkeypatch, lambda: None)

    out = stop(repo)

    assert bool(ran) == again
    assert (out is not None) == again


def test_a_failed_analysis_is_kept_as_not_compared(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    monkeypatch.setattr(hooks, "_analyze", _failed_analysis)

    assert stop(repo) is None

    (record,) = _records(repo).values()
    assert [part.unchecked for part in record.reasons] == ["the listing failed"]
    assert record.header["changed"] == ["backend/svc/models.py"]
    assert _session(repo).events("stop_digest") == []


def test_an_analysis_that_raises_leaves_its_part_unanswered(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    monkeypatch.setattr(hooks, "_analyze", _raises)

    assert stop(repo) is None

    (record,) = _records(repo).values()
    assert record.unanswered == ["docs"]
    head = record.header["head"][:12]
    assert record.header["commands"] == {"docs": f"stack-intel doc-impact --base {head}"}


def test_changes_git_cannot_list_are_kept_as_not_compared(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(repo)
    _remove_render_page(repo)
    monkeypatch.setattr(hooks, "_worktree_changes", lambda root: None)

    with pytest.raises(RuntimeError):
        stop(repo)

    (record,) = _records(repo).values()
    assert (record.header["changed"], record.header["digest"], record.unanswered) == (None, None, ["docs"])
    assert _session(repo).events("stop_digest") == []


def test_an_untold_finding_is_told_by_the_next_stop_without_comparing_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_pipe(out: dict[str, Any]) -> None:
        raise BrokenPipeError

    start(repo)
    _remove_render_page(repo)
    with pytest.raises(BrokenPipeError):
        hooks.respond("stop", _payload(repo, "Stop"), emit=broken_pipe)
    ran = _during_the_first_analysis(monkeypatch, lambda: None)

    out = stop(repo)

    assert out is not None
    assert "render_page" in out["reason"]
    assert not ran
    assert not _records(repo)
    assert stop(repo) is None


def test_a_check_a_newer_one_replaced_tells_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def another() -> None:
        ((name, record),) = _records(repo).items()
        newer = stop_record.begin(_session(repo).checks, name.removesuffix(".jsonl"), {**record.header, "digest": "x"})
        assert newer is not None
        newer.close()

    start(repo)
    _remove_render_page(repo)
    with monkeypatch.context() as patch:
        _during_the_first_analysis(patch, another)
        assert stop(repo) is None

    assert _session(repo).events("blocked") == []
    assert _session(repo).events("stop_digest") == []
    out = stop(repo)
    assert out is not None
    assert "render_page" in out["reason"]


def test_a_session_with_no_start_is_not_sent_back_and_is_noted_before_the_snapshot(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut(*_: object) -> None:
        raise SystemExit("ended at the limit")

    _remove_render_page(repo)
    _commit(repo)
    with monkeypatch.context() as patch:
        patch.setattr(hooks, "_take_start", cut)
        with pytest.raises(SystemExit):
            stop(repo)

    (record,) = _records(repo).values()
    assert list(_records(repo)) == ["s1-late.jsonl"]
    assert record.header["commands"] == {"docs": "stack-intel doc-check"}
    assert stop(repo) is None


@pytest.mark.parametrize("source", ["resume", "compact"])
def test_a_start_first_taken_at_a_resume_or_compaction_is_noted(repo: Path, source: str) -> None:
    hooks.respond("session-start", _payload(repo, "SessionStart", source=source))

    assert list(_records(repo)) == ["s1-late.jsonl"]
    assert stop(repo) is None


@pytest.mark.parametrize("source", ["startup", "clear"])
def test_a_start_taken_as_the_session_begins_is_not_noted(repo: Path, source: str) -> None:
    hooks.respond("session-start", _payload(repo, "SessionStart", source=source))

    assert not _records(repo)


def test_what_follows_a_start_taken_by_a_stop_is_checked(repo: Path) -> None:
    assert stop(repo) is None
    _remove_render_page(repo)
    # The first edit says that the start was not recorded, and leaves its own check to the Stop.
    assert "no record of this session's start" in _context(edit(repo, "backend/svc/models.py"))
    assert "render_page" in _context(edit(repo, "backend/svc/models.py"))

    out = stop(repo, active=True)

    assert out is not None
    assert "render_page" in out["reason"]


FRONTEND = """
[frontend]
root = "frontend"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1
"""

# A changed path, whether git tracked it before, and whether writing it once more is another state of the changes.
READ = [
    ("a-new-log", "dev.log", False, False),
    ("a-log", "dev.log", True, False),
    ("a-database", "data/app.sqlite", True, False),
    ("json-a-doc-may-name", "data/app.json", True, True),
    ("yaml", "jobs.yaml", True, True),
    ("new-yaml", "jobs.yaml", False, True),
    ("a-shell-script", "scripts/run.sh", True, True),
    ("a-dockerfile", "deploy/Dockerfile", True, True),
    ("an-env-example", ".env.example", True, True),
    ("a-lock-of-names", "package-lock.json", True, False),
    ("a-doc", "docs/other.md", True, True),
    ("a-module", "backend/svc/other.py", True, True),
    ("a-new-module", "backend/svc/other.py", False, True),
    ("a-definition-file", "Makefile", True, True),
    ("a-go-file", "cmd/main.go", True, True),
    ("project-settings", "pyproject.toml", True, True),
    ("the-backends-lock", "backend/uv.lock", True, True),
    ("how-calls-resolve", "frontend/tsconfig.json", True, True),
]


@pytest.mark.parametrize(("name", "rel", "tracked", "again"), READ, ids=[case[0] for case in READ])
def test_a_file_written_again_is_compared_again_only_where_a_comparison_reads_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, rel: str, *, tracked: bool, again: bool
) -> None:
    del name
    config = repo / ".stack-intel" / "config.toml"
    locked = config.read_text(encoding="utf-8").replace("[backend]\n", '[backend]\nlock = "backend/uv.lock"\n')
    config.write_text(locked + FRONTEND, encoding="utf-8")
    if tracked:
        _put(repo, rel, "A = 0\n")
    _commit(repo, "frontend")
    monkeypatch.setattr(hooks, "_read_ahead", lambda *_: None)
    monkeypatch.setattr(hook_calls, "reads_frontend", lambda *_: False)
    monkeypatch.setattr(hooks._Comparison, "_calls", lambda *_: (None, [], None, [], set()))
    start(repo)
    ran = _during_the_first_analysis(monkeypatch, lambda: None)

    for text in ("A = 1\n", "A = 222\n"):
        _put(repo, rel, text)
        assert stop(repo) is None

    assert len(ran) == (2 if again else 1)


def test_the_checks_copy_of_the_index_is_where_it_gets_swept(repo: Path) -> None:
    start(repo)
    session = _session(repo)

    with hooks.view(session):
        assert list((session.folder / "scratch").glob("stack-intel-hook-*/index"))
