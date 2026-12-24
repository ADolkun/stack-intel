"""The LSP client of one short-lived server: framing, the deadline, the request window, and that
no process outlives a session, however it ends.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from nav_fixture import fake_engine
from processes import alive

from stack_intel import lsp_session, process_group
from stack_intel.lsp_session import LspDied, LspReplyError, LspSession, LspTimeout

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="the session uses POSIX process groups"),
    pytest.mark.os_dependent,
]


def session(tmp_path: Path, deadline_s: float = 5.0, **spec: object) -> LspSession:
    return LspSession(fake_engine(tmp_path, **spec), tmp_path, deadline_s=deadline_s)


@contextmanager
def session_near_its_deadline(tmp_path: Path, left_s: float, **spec: object) -> Generator[LspSession]:
    """An initialized session with ``left_s`` before its deadline.

    The deadline counts from the start of the server process, so a short one passed to the session
    can run out before a slow machine has started the server. The session gets a long deadline and
    its clock is moved ahead once ``initialize`` has answered, so the test times only what follows.
    """
    skew = 0.0

    def clock() -> float:
        return time.monotonic() + skew

    built_at, deadline_s = clock(), 10.0
    with LspSession(fake_engine(tmp_path, **spec), tmp_path, deadline_s=deadline_s, clock=clock) as opened:
        opened.initialize(tmp_path, {})
        skew += built_at + deadline_s - left_s - clock()
        yield opened


def gone(pid: int, within_s: float = 2.0) -> bool:
    deadline = time.monotonic() + within_s
    while alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def assert_nothing_left(opened: LspSession) -> None:
    # A zombie child still answers signal 0, so this also says both were reaped.
    assert not alive(opened.pid), "the server is still there"
    assert not alive(opened.group), "the guard is still there"


def test_a_reply_split_across_reads_is_one_message(tmp_path: Path) -> None:
    with session(tmp_path, split=True, actions={"echo": {"result": {"text": "é" * 3000}}}) as opened:
        opened.initialize(tmp_path, {})
        assert opened.request("echo", {}) == {"text": "é" * 3000}
    assert_nothing_left(opened)


def test_an_error_reply_is_an_error_and_never_an_empty_result(tmp_path: Path) -> None:
    with session(tmp_path, actions={"broken": "error", "fine": {"result": []}}) as opened:
        opened.initialize(tmp_path, {})
        with pytest.raises(LspReplyError) as raised:
            opened.request("broken", {})
        assert raised.value.code == -32603
        assert opened.request("fine", {}) == []
        (reply,) = opened.request_many("broken", [{}])
        assert isinstance(reply, LspReplyError)


def test_a_server_that_never_answers_is_ended_at_the_deadline(tmp_path: Path) -> None:
    with session_near_its_deadline(tmp_path, 0.4, actions={"slow": "hang"}) as opened:
        started = time.monotonic()
        with pytest.raises(LspTimeout):
            opened.request("slow", {})
        with pytest.raises(LspDied):
            opened.request("slow", {})
    assert time.monotonic() - started < 0.4 + lsp_session.GRACE_S + 1.5
    assert_nothing_left(opened)


def test_a_server_that_stops_reading_cannot_hold_the_caller_past_the_deadline(tmp_path: Path) -> None:
    with session_near_its_deadline(tmp_path, 0.5, actions={"stuck": "stall"}) as opened:
        # More than a pipe holds, so a blocking write would never return.
        with pytest.raises(LspTimeout):
            opened.request_many("stuck", [{"text": "x" * 100_000}] * 20)
    assert_nothing_left(opened)


def test_a_server_that_dies_mid_request_is_reported_and_reaped(tmp_path: Path) -> None:
    opened = session(tmp_path, actions={"fatal": "die"})
    with opened:
        opened.initialize(tmp_path, {})
        with pytest.raises(LspDied):
            opened.request("fatal", {})
    assert_nothing_left(opened)


@pytest.mark.parametrize("fault", ["garbage", "unknown_id"])
def test_what_is_not_an_answer_ends_the_session(tmp_path: Path, fault: str) -> None:
    opened = session(tmp_path, actions={"odd": fault})
    with opened:
        opened.initialize(tmp_path, {})
        with pytest.raises(LspDied):
            opened.request("odd", {})
    assert_nothing_left(opened)


def test_a_megabyte_on_standard_error_does_not_block_the_answer(tmp_path: Path) -> None:
    with session(tmp_path, deadline_s=3.0, actions={"loud": "flood_stderr"}) as opened:
        opened.initialize(tmp_path, {})
        assert opened.request("loud", {}) is None
        assert len(opened.stderr_tail) <= 2000
        assert set(opened.stderr_tail) == {"x"}


def test_requests_past_the_window_wait_their_turn(tmp_path: Path) -> None:
    count = lsp_session.MAX_IN_FLIGHT * 2 + 100
    with session(tmp_path, deadline_s=20.0, hold=True, actions={"ask": {"result": 1}}) as opened:
        opened.initialize(tmp_path, {})
        assert opened.request_many("ask", [{"n": n} for n in range(count)]) == [1] * count
        assert cast("dict[str, object]", opened.request("stats", {}))["max_outstanding"] == lsp_session.MAX_IN_FLIGHT
        assert opened.requests == count + 2


def test_a_request_from_the_server_is_answered(tmp_path: Path) -> None:
    with session(tmp_path, ask_client=True) as opened:
        opened.initialize(tmp_path, {})
        assert cast("dict[str, object]", opened.request("stats", {}))["client_answered"] is True


def test_the_position_encoding_is_the_servers_choice_and_utf_16_without_one(tmp_path: Path) -> None:
    with session(tmp_path, encoding="utf-16") as opened:
        opened.initialize(tmp_path, {})
        assert opened.encoding == "utf-16"
    with session(tmp_path) as opened:
        opened.initialize(tmp_path, {})
        assert opened.encoding == "utf-32"


def test_utf_16_columns_count_an_astral_character_twice() -> None:
    line = 's = "𝒳𝒳"; return m.Basket'
    column = line.index("Basket")
    assert lsp_session.wire_column(line, column, "utf-32") == column
    assert lsp_session.wire_column(line, column, "utf-16") == column + 2
    assert lsp_session.code_point_column(line, column + 2, "utf-16") == column
    assert lsp_session.code_point_column(line, column, "utf-32") == column


def test_a_server_that_ignores_shutdown_and_sigterm_is_killed(tmp_path: Path) -> None:
    opened = session(tmp_path, ignore_sigterm=True, ignore_eof=True, actions={"shutdown": "hang"})
    opened.initialize(tmp_path, {})
    started = time.monotonic()
    opened.close()
    assert time.monotonic() - started < lsp_session.SHUTDOWN_S + lsp_session.GRACE_S + 1.5
    assert_nothing_left(opened)


def test_a_server_that_left_the_group_and_ignores_sigterm_is_killed_by_its_own_id(tmp_path: Path) -> None:
    opened = session(tmp_path, own_session=True, ignore_sigterm=True, ignore_eof=True, actions={"shutdown": "hang"})
    opened.initialize(tmp_path, {})
    assert os.getpgid(opened.pid) != opened.group
    started = time.monotonic()
    opened.close()
    assert time.monotonic() - started < lsp_session.SHUTDOWN_S + lsp_session.GRACE_S + 1.0
    assert_nothing_left(opened)


def test_a_clean_exchange_leaves_no_process(tmp_path: Path) -> None:
    with session(tmp_path) as opened:
        opened.initialize(tmp_path, {})
        assert alive(opened.pid)
        assert alive(opened.group)
    assert_nothing_left(opened)
    opened.close()


def test_a_command_that_cannot_start_leaves_no_guard(tmp_path: Path) -> None:
    before = set(children())
    with pytest.raises(OSError):
        LspSession([str(tmp_path / "missing-binary")], tmp_path, deadline_s=1.0)
    assert set(children()) == before


def test_a_failure_after_the_server_started_ends_it_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_descriptor(*_args: object) -> None:
        raise OSError(24, "Too many open files")

    before = set(children())
    monkeypatch.setattr(lsp_session.os, "set_blocking", no_descriptor)
    with pytest.raises(OSError, match="Too many open files"):
        session(tmp_path, ignore_eof=True, ignore_sigterm=True)
    assert set(children()) == before


def test_an_interrupt_while_closing_still_ends_the_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = session(tmp_path, ignore_eof=True, ignore_sigterm=True)
    opened.initialize(tmp_path, {})

    def interrupted(_done: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(opened, "_pump", interrupted)
    with pytest.raises(KeyboardInterrupt):
        opened.close()
    assert_nothing_left(opened)


SLEEPER = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"


def test_an_interrupt_during_the_grace_period_still_kills_the_whole_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's own child is reached through the group only."""
    pidfile = tmp_path / "child.pid"
    opened = session(
        tmp_path,
        ignore_eof=True,
        ignore_sigterm=True,
        upstream=[sys.executable, "-c", SLEEPER],
        upstream_pidfile=str(pidfile),
    )
    child = int(pidfile.read_text()) if wait_for(pidfile.exists) else 0
    assert child
    assert alive(child)

    def interrupted(_seconds: float) -> None:
        # The grace period only: the kill that follows runs on the real clock.
        monkeypatch.setattr(process_group, "time", time)
        raise KeyboardInterrupt

    # Only this module's clock: the reaping that follows sleeps too.
    monkeypatch.setattr(process_group, "time", SimpleNamespace(sleep=interrupted))
    with pytest.raises(KeyboardInterrupt):
        opened.close()
    assert_nothing_left(opened)
    assert gone(child), "the server's child outlived the session"


def wait_for(condition: Callable[[], bool], within_s: float = 5.0) -> bool:
    deadline = time.monotonic() + within_s
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_the_wait_for_a_polite_exit_ends_with_the_deadline(tmp_path: Path) -> None:
    with session_near_its_deadline(tmp_path, 0.05, ignore_eof=True, actions={"exit": "ignore"}) as opened:
        started = time.monotonic()
        opened.close()
    assert time.monotonic() - started < lsp_session.SHUTDOWN_S / 2
    assert_nothing_left(opened)


def children() -> list[int]:
    listed = subprocess.run(
        ["pgrep", "-P", str(os.getpid())], capture_output=True, text=True, check=False
    ).stdout.split()
    return sorted(int(pid) for pid in listed)


CALLER = """
    import sys, time
    from pathlib import Path
    from stack_intel.lsp_session import LspSession

    opened = LspSession(sys.argv[2:], Path(sys.argv[1]), deadline_s=60.0)
    opened.initialize(Path(sys.argv[1]), {})
    print(opened.pid, opened.group, flush=True)
    time.sleep(60)
"""


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_a_killed_caller_takes_a_stuck_server_with_it(tmp_path: Path, sig: signal.Signals) -> None:
    """The server here does not leave when its input closes, as a stuck one would not."""
    command = fake_engine(tmp_path, ignore_eof=True, ignore_sigterm=True)
    caller = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(CALLER), str(tmp_path), *command], stdout=subprocess.PIPE, text=True
    )
    assert caller.stdout is not None
    server, group = map(int, caller.stdout.readline().split())
    try:
        assert alive(server)
        assert alive(group)
        caller.send_signal(sig)
        caller.wait(5)
        assert gone(server), "the server outlived its caller"
        assert gone(group), "the guard outlived its caller"
    finally:
        for pid in (server, group):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        caller.kill()
        caller.wait()
