"""What a check left that nobody was told, said by the next edit hook or SessionStart in the checkout."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import pytest
from test_hooks import (
    DOC,
    _git,
    _payload,
    _put,
    _remove_render_page,
    _session,
    edit,
    repo,
    start,
    stop,
)

from stack_intel import doc_impact, hook_calls, hooks, stop_record

pytestmark = pytest.mark.os_dependent

__all__ = ["repo"]


def _broken_pipe(_: dict[str, Any]) -> None:
    raise BrokenPipeError


def _raises(*_: object) -> Any:
    raise RuntimeError("boom")


def _failed_analysis(*_: object) -> Any:
    from stack_intel.doc_impact import ImpactReport

    note = {"kind": "analysis_unavailable", "message": "the listing failed."}
    return ImpactReport("base", None, limitations=(note,))


def _begin(repo: Path, session: str) -> None:
    hooks.respond("session-start", {**_payload(repo, "SessionStart", source="startup"), "session_id": session})


def _left(repo: Path, what: str, monkeypatch: pytest.MonkeyPatch, session: str = "s1", *, begin: bool = True) -> None:
    """A turn of ``session`` whose Stop leaves ``what`` untold: a finding, a part unanswered or a reason."""
    if begin:
        _begin(repo, session)
    payload = {**_payload(repo, "Stop"), "session_id": session}
    _remove_render_page(repo)
    with monkeypatch.context() as patch:
        if what == "finding":
            with pytest.raises(BrokenPipeError):
                hooks.respond("stop", payload, emit=_broken_pipe)
        else:
            patch.setattr(hooks, "_analyze", _raises if what == "unanswered" else _failed_analysis)
            assert hooks.respond("stop", payload) is None


def _told(repo: Path, event: str = "session-start", session: str = "new", **fields: Any) -> str | None:
    """What the event's hook says of what was left, None for nothing."""
    if event == "session-start":
        payload = {"source": "startup"} | fields
    else:
        payload = {"tool_name": "Edit", "tool_input": {"file_path": str(repo / "notes.txt")}} | fields
    out = hooks.respond(event, {"session_id": session, "cwd": str(repo), **payload})
    if out is None:
        return None
    return str(out["hookSpecificOutput"]["additionalContext"])


def _records(repo: Path) -> list[stop_record.Record]:
    checks = _session(repo).checks
    return [record for path in checks.glob("*.jsonl") if (record := stop_record.read(path)) is not None]


def _leave_it(repo: Path) -> None:
    pass


def _change_a_file(repo: Path) -> None:
    _put(repo, "docs/api.md", DOC + "\nMore.\n")


def _move_off_the_start(repo: Path) -> None:
    # The commit before holds the same tree, so no file is written again.
    _git(repo, "checkout", "-q", "--detach", "HEAD~1")


# Whose record it is, what it holds and what happened since; what is said of it.
OWN_UNFINISHED = "did not finish, so backend/svc/models.py were not compared yet (docs). The Stop"
EARLIER_UNCOMPARED = "was not compared with the docs: backend/svc/models.py"
MAY_BE_FIXED = 'Some may be fixed by now: "stack-intel doc-impact --base '
ROWS: list[tuple[str, str, str, Callable[[Path], None], list[str]]] = [
    ("this session", "s1", "finding", _leave_it, ["found when that turn ended", "docs/api.md:4"]),
    ("this session", "s1", "unanswered", _leave_it, [OWN_UNFINISHED]),
    ("this session", "s1", "reason", _leave_it, ["were not compared (docs)", '(the listing failed). Run "stack-intel']),
    ("another session", "new", "finding", _leave_it, ["an earlier session here left", MAY_BE_FIXED, "docs/api.md:4"]),
    ("another session", "new", "finding", _change_a_file, [MAY_BE_FIXED, "docs/api.md:4"]),
    ("another session", "new", "unanswered", _leave_it, [EARLIER_UNCOMPARED, '"stack-intel doc-impact --base ']),
    ("another session", "new", "reason", _leave_it, [f"{EARLIER_UNCOMPARED} (the listing failed)."]),
    ("another start", "s1", "finding", _move_off_the_start, ["an earlier session here left", "docs/api.md:4"]),
    ("another start", "s1", "unanswered", _move_off_the_start, [EARLIER_UNCOMPARED]),
]


@pytest.mark.parametrize("event", ["session-start", "post-edit"])
@pytest.mark.parametrize(
    ("whose", "asker", "what", "since", "said"), ROWS, ids=[f"{r[0]}-{r[2]}-{r[3].__name__}" for r in ROWS]
)
def test_what_was_left_is_said_once(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    whose: str,
    asker: str,
    what: str,
    since: Callable[[Path], None],
    said: list[str],
) -> None:
    _git(repo, "commit", "-q", "--allow-empty", "-m", "earlier")
    # The session that asks began before there was anything to tell, so it has a start of its own.
    _begin(repo, "new")
    _left(repo, what, monkeypatch)
    since(repo)

    text = _told(repo, event, session=asker)

    assert text is not None
    for phrase in said:
        assert phrase in text
    assert _told(repo, event, session=asker) is None
    assert not [record for record in _records(repo) if record.pending]


def test_a_finding_said_to_its_session_is_not_said_again_by_its_stop(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _left(repo, "finding", monkeypatch)

    assert _told(repo, "post-edit", session="s1") is not None

    _put(repo, "docs/other.md", "# Other\n\nA later edit.\n")
    assert stop(repo) is None


def test_another_sessions_events_are_left_alone(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _left(repo, "finding", monkeypatch)

    assert _told(repo) is not None

    assert _session(repo).events("blocked") == []


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("post-edit", {"agent_id": "sub"}),
        ("session-start", {"source": "resume"}),
        ("session-start", {"source": "compact"}),
    ],
    ids=["subagent", "resume", "compact"],
)
def test_a_line_nobody_would_read_is_left_for_the_next(
    repo: Path, monkeypatch: pytest.MonkeyPatch, event: str, fields: dict[str, str]
) -> None:
    _left(repo, "finding", monkeypatch)

    assert _told(repo, event, **fields) is None
    assert _told(repo, "post-edit") is not None


def test_a_second_unfinished_check_of_a_session_waits_for_a_session_start(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _left(repo, "unanswered", monkeypatch)
    assert _told(repo, "post-edit", session="s1") is not None
    _put(repo, "docs/other.md", "# Other\n\nA later turn.\n")
    monkeypatch.setattr(hooks, "_analyze", _raises)
    assert stop(repo) is None

    assert _told(repo, "post-edit", session="s1") is None
    text = _told(repo, "session-start", session="s1", source="clear")

    assert text is not None
    assert "did not finish" in text


def test_a_later_check_that_covers_it_says_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _left(repo, "unanswered", monkeypatch)
    out = stop(repo)
    assert out is not None

    assert _told(repo) is None


def test_no_more_than_three_checks_are_said_at_once(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(5):
        _begin(repo, f"s{number}")
    for number in range(5):
        _left(repo, "unanswered", monkeypatch, session=f"s{number}", begin=False)

    text = _told(repo)
    assert text is not None
    assert text.count("an earlier session here changed") == hooks.LEFT_SAID
    assert "2 more such checks are kept for later" in text
    later = _told(repo)
    assert later is not None
    assert later.count("an earlier session here changed") == 2
    assert _told(repo) is None


@pytest.mark.parametrize(
    ("event", "asker", "whose"),
    [("post-edit", "s1", "this session's start"), ("session-start", "new", "the start of an earlier session")],
)
def test_a_missing_start_is_said_once(repo: Path, event: str, asker: str, whose: str) -> None:
    _remove_render_page(repo)
    assert stop(repo) is None

    text = _told(repo, event, session=asker)

    assert text is not None
    assert f"there is no record of {whose}" in text
    assert '"stack-intel doc-check"' in text
    assert _told(repo, event, session=asker) is None


def test_the_edit_that_tells_still_takes_the_start(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _left(repo, "finding", monkeypatch)

    assert _told(repo, "post-edit") is not None

    found = hooks.Repo.find(str(repo))
    assert found is not None
    session = hooks.Session.open("new", found)
    assert session is not None
    assert session.read_start() is not None


@pytest.mark.parametrize("event", ["session-start", "post-edit"])
def test_the_reply_is_out_before_what_could_be_cut(repo: Path, monkeypatch: pytest.MonkeyPatch, event: str) -> None:
    def cut(*_: object) -> None:
        raise SystemExit("ended at the limit")

    _left(repo, "finding", monkeypatch)
    monkeypatch.setattr(hooks, "_take_start", cut)
    said: list[dict[str, Any]] = []
    payload = {"session_id": "new", "cwd": str(repo), "source": "startup", "tool_input": {"file_path": "x.txt"}}

    with pytest.raises(SystemExit):
        hooks.respond(event, payload, emit=said.append)

    assert "docs/api.md:4" in said[0]["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    ("tool_input", "keys"),
    [({"file_path": "x.txt"}, ["hookSpecificOutput"]), ({"path": "x.txt"}, ["additionalContext"])],
    ids=["claude", "copilot"],
)
def test_each_client_gets_the_shape_it_reads(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tool_input: dict[str, str], keys: list[str]
) -> None:
    _left(repo, "finding", monkeypatch)
    payload = {"session_id": "new", "cwd": str(repo), "tool_name": "edit", "tool_input": tool_input}

    out = hooks.respond("post-edit", payload)

    assert out is not None
    assert list(out) == keys


def test_a_session_start_answers_both_clients_in_one_object(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _left(repo, "finding", monkeypatch)

    out = hooks.respond("session-start", {"session_id": "new", "cwd": str(repo), "source": "new"})

    assert out is not None
    assert out["additionalContext"] == out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_a_session_start_deletes_old_records(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _left(repo, "unanswered", monkeypatch)
    (path,) = _session(repo).checks.glob("*.jsonl")
    os.utime(path, (0, 0))

    start(repo)

    assert not path.exists()


def test_an_edit_with_nothing_left_still_reports_its_own_break(repo: Path) -> None:
    start(repo)
    _remove_render_page(repo)

    out = edit(repo, "backend/svc/models.py")

    assert out is not None
    assert "render_page" in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("event", ["session-start", "post-edit"])
def test_a_sessions_own_finding_in_files_changed_since_is_said_once_as_it_may_be_fixed(
    repo: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    _left(repo, "finding", monkeypatch)
    _change_a_file(repo)

    text = _told(repo, event, session="s1")

    assert text is not None
    assert "found when that turn ended" in text
    assert MAY_BE_FIXED in text
    assert "docs/api.md:4" in text
    assert _told(repo, event, session="s1") is None
    assert stop(repo) is None


@pytest.mark.parametrize("what", ["finding", "unanswered", "reason"])
def test_changes_taken_back_leave_nothing_to_tell(repo: Path, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    _begin(repo, "s1")
    assert stop(repo) is None
    _left(repo, what, monkeypatch, begin=False)

    _git(repo, "checkout", "-q", ".")

    assert stop(repo) is None
    assert _told(repo, "post-edit", session="s1") is None
    assert _told(repo) is None


@pytest.mark.parametrize("what", ["unanswered", "reason"])
def test_another_sessions_unfinished_check_is_said_once_to_each_that_asks(
    repo: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    _begin(repo, "new")
    _left(repo, what, monkeypatch)
    assert _told(repo, "post-edit") is not None

    # The other session is still at work, and its next turn ends the same way.
    _put(repo, "docs/other.md", "# Other\n\nA later turn.\n")
    _left(repo, what, monkeypatch, begin=False)

    assert _told(repo, "post-edit") is None
    assert _told(repo, session="third") is not None


def test_a_stop_that_looks_while_a_hook_tells_the_finding_says_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _left(repo, "finding", monkeypatch)
    (path,) = _session(repo).checks.glob("*.jsonl")
    record = stop_record.read(path)
    assert record is not None
    said: list[dict[str, Any]] = []
    looked = threading.Event()

    def look() -> None:
        hooks._tell_stop(path, record.header["id"], said.append, ended=False)
        looked.set()

    looking = threading.Thread(target=look)

    def tell(_: dict[str, Any]) -> None:
        looking.start()
        # It waits for this one to be done, so it cannot have looked yet.
        looked.wait(1)

    payload = {"session_id": "s1", "cwd": str(repo), "tool_name": "Edit"}
    hooks.respond("post-edit", payload | {"tool_input": {"file_path": str(repo / "notes.txt")}}, emit=tell)
    looking.join()

    assert said == []


def test_telling_a_finding_keeps_what_was_not_compared_for_who_has_not_heard_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _begin(repo, "new")
    _left(repo, "unanswered", monkeypatch)
    assert _told(repo, "post-edit") is not None
    _put(repo, "docs/other.md", "# Other\n\nA later turn.\n")
    # This time a part finds something before the other fails, and the Stop cannot say it.
    monkeypatch.setattr(hook_calls, "reads_frontend", lambda *_: False)
    monkeypatch.setattr(hooks._Comparison, "compares_calls", property(lambda _: True))
    monkeypatch.setattr(hooks._Comparison, "_calls", lambda *_: ("head\nLOST CALL", [], None, [], {"k"}))
    monkeypatch.setattr(hooks, "_analyze", _raises)
    with pytest.raises(BrokenPipeError):
        hooks.respond("stop", {**_payload(repo, "Stop"), "session_id": "s1"}, emit=_broken_pipe)

    text = _told(repo, "post-edit")

    assert text is not None
    assert "LOST CALL" in text
    third = _told(repo, session="third")
    assert third is not None
    assert "was not compared" in third


@contextmanager
def _unwritable_scratch(repo: Path, _: pytest.MonkeyPatch) -> Generator[None]:
    folder = _session(repo).folder / "scratch"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o500)
    try:
        yield
    finally:
        folder.chmod(0o700)


def _failing_at(target: object, name: str) -> Callable[[Path, pytest.MonkeyPatch], AbstractContextManager[None]]:
    @contextmanager
    def fail(_: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
        with monkeypatch.context() as patch:
            patch.setattr(target, name, _raises)
            yield

    return fail


@pytest.mark.parametrize("event", ["session-start", "post-edit"])
@pytest.mark.parametrize(
    "failing",
    [_unwritable_scratch, _failing_at(hook_calls, "applies"), _failing_at(doc_impact, "RuntimeHead")],
    ids=["no-scratch-folder", "the-records-header", "the-comparison"],
)
def test_a_stop_that_fails_before_its_record_is_said_not_to_have_compared(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    failing: Callable[[Path, pytest.MonkeyPatch], AbstractContextManager[None]],
) -> None:
    _begin(repo, "s1")
    _remove_render_page(repo)

    with failing(repo, monkeypatch), pytest.raises((OSError, RuntimeError)):
        hooks.respond("stop", {**_payload(repo, "Stop"), "session_id": "s1"})

    text = _told(repo, event, session="s1")
    assert text is not None
    assert "did not finish, so they were not compared yet (docs)" in text
    assert _told(repo, event, session="s1") is None


@pytest.mark.parametrize(
    ("target", "name"), [(stop_record, "wait"), (hooks._Comparison, "recheck")], ids=["waiting", "rechecking"]
)
def test_a_stop_that_fails_once_there_is_a_record_leaves_what_it_holds(
    repo: Path, monkeypatch: pytest.MonkeyPatch, target: object, name: str
) -> None:
    if name == "wait":
        # A finding nobody was told: the next Stop of the same changes reads it instead of checking.
        _left(repo, "finding", monkeypatch)
    else:
        _begin(repo, "s1")
        _remove_render_page(repo)
    monkeypatch.setattr(target, name, _raises)

    with pytest.raises(RuntimeError):
        hooks.respond("stop", {**_payload(repo, "Stop"), "session_id": "s1"})

    (record,) = _records(repo)
    assert [part.part for part in record.found] == ["docs"]


BROKEN = "[backend\n"
EDIT: dict[str, Any] = {"tool_name": "Edit", "tool_input": {"file_path": "notes.txt"}}
COPILOT_EDIT: dict[str, Any] = {"tool_name": "edit", "tool_input": {"path": "notes.txt"}}


def _hook(repo: Path, event: str, session: str, fields: dict[str, Any]) -> str | None:
    out = hooks.respond(event, {"session_id": session, "cwd": str(repo), **fields})
    if out is None:
        return None
    return str(out.get("additionalContext") or out["hookSpecificOutput"]["additionalContext"])


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("session-start", {"source": "startup"}),
        ("session-start", {"source": "clear"}),
        ("session-start", {"source": "new"}),
        ("post-edit", EDIT),
        ("post-edit", COPILOT_EDIT),
    ],
    ids=["startup", "clear", "copilot-new", "edit", "copilot-edit"],
)
def test_a_refused_config_is_said_once_a_session(repo: Path, event: str, fields: dict[str, Any]) -> None:
    _put(repo, ".stack-intel/config.toml", BROKEN)

    text = _hook(repo, event, "s1", fields)

    assert text is not None
    assert "nothing here is checked" in text
    assert ".stack-intel/config.toml: " in text
    assert "\n" not in text
    assert _hook(repo, event, "s1", fields) is None
    assert _hook(repo, "post-edit", "s1", EDIT) is None
    assert _hook(repo, event, "s2", fields) is not None


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("stop", {}),
        ("session-start", {"source": "resume"}),
        ("session-start", {"source": "compact"}),
        ("post-edit", EDIT | {"agent_id": "a1"}),
        ("route-context", EDIT),
    ],
    ids=["stop", "resume", "compact", "subagent", "search"],
)
def test_a_refused_config_is_not_said_where_nobody_would_read_it(
    repo: Path, event: str, fields: dict[str, Any]
) -> None:
    _put(repo, ".stack-intel/config.toml", BROKEN)

    assert _hook(repo, event, "s1", fields) is None
    assert _hook(repo, "post-edit", "s1", EDIT) is not None


@pytest.mark.parametrize(("event", "fields"), [("session-start", {"source": "startup"}), ("post-edit", EDIT)])
def test_a_repository_without_a_config_gets_nothing(repo: Path, event: str, fields: dict[str, Any]) -> None:
    (repo / ".stack-intel/config.toml").unlink()

    assert _hook(repo, event, "s1", fields) is None
