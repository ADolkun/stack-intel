"""``stack-intel hook stop`` as the two processes it is: the hook, and the worker that runs the check.

Each run is a script that patches the hook before it starts, which the forked worker inherits. A part is held
open by a file the test makes, and a limit passes once the run has got where the test wants it, so that load
moves neither.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from hook_runs import BUDGET_S
from test_hooks import (
    _assert_gone,
    _gone,
    _payload,
    _put,
    _recorded,
    _remove_render_page,
    _session,
    repo,
    start,
    stop,
)

from stack_intel import stop_record

pytestmark = [pytest.mark.os_dependent, pytest.mark.skipif(os.name == "nt", reason="fork")]

__all__ = ["repo"]

# The docs check says it got here, and waits for the gate; with a child of its own where the test asks.
HELD = """
import os, subprocess, sys, time
from pathlib import Path
from stack_intel import cli, hooks, stop_record

real_analyze = hooks._analyze

def held(*args, **kwargs):
    if SPAWN:
        child = subprocess.Popen(['sleep', '300'])
        Path(PIDS).open('a').write(f'{child.pid} ')
    Path(PIDS).open('a').write(f'{os.getpid()} ')
    while not Path(GATE).exists():
        time.sleep(0.02)
    return real_analyze(*args, **kwargs)

hooks._analyze = held
hooks.GIVE_UP_S['stop'] = GIVE_UP
"""

# A second part, done at once, that found something.
WITH_CALLS = """
from stack_intel import hook_calls
hook_calls.reads_frontend = lambda config, changes: False
hooks._Comparison.compares_calls = property(lambda self: True)
hooks._Comparison._calls = lambda self, before: ('LOST CALL', [['blocked_calls', ['k']]], None, [], {'k'})
"""

# The clock of one of the two processes stands still until the held part is reached: its limit passes then.
CLOCK = """
import types
hook = os.getpid()
def passed():
    held = (os.getpid() == hook) is (WHOSE == 'hook')
    return time.monotonic() if not held or Path(PIDS).exists() else 0.0
hooks.time = types.SimpleNamespace(monotonic=passed, time=time.time, sleep=time.sleep)
"""

SAYS_IT_WAITS = """
real_wait = stop_record.wait
def waiting(*args):
    Path(PIDS).open('a').write(f'{os.getpid()} ')
    real_wait(*args)
stop_record.wait = waiting
"""

RUN = "\nsys.exit(cli.main(['hook', 'stop']))\n"


class Run:
    def __init__(
        self,
        tmp_path: Path,
        name: str,
        repo: Path,
        *extra: str,
        give_up: float = BUDGET_S,
        spawn: bool = False,
        clock: str | None = None,
    ) -> None:
        self.gate = tmp_path / f"{name}-gate"
        self.pids = tmp_path / f"{name}-pids"
        names = {"GATE": str(self.gate), "PIDS": str(self.pids), "GIVE_UP": give_up, "SPAWN": spawn, "WHOSE": clock}
        script = "".join(f"{key} = {value!r}\n" for key, value in names.items())
        script += HELD + "".join(extra) + (CLOCK if clock else "") + RUN
        env = {key: value for key, value in os.environ.items() if key != "STACK_INTEL_HOOK_DEBUG"}
        self.process = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(_payload(repo, "Stop")).encode())
        self.process.stdin.close()
        self.process.stdin = None

    def reached(self) -> list[int]:
        """Wait for the run to get where it says so; the processes it named."""
        deadline = time.monotonic() + BUDGET_S
        while not self.pids.exists() or not self.pids.read_text(encoding="utf-8").endswith(" "):
            assert time.monotonic() < deadline, "the run never got there"
            time.sleep(0.02)
        return _recorded(self.pids)

    def release(self) -> None:
        self.gate.touch()

    def reply(self) -> dict[str, Any] | None:
        out, err = self.process.communicate(timeout=BUDGET_S)
        assert (self.process.returncode, err) == (0, b""), err.decode()
        return json.loads(out) if out else None

    def end(self) -> None:
        self.release()
        self.process.kill()
        self.process.communicate(timeout=BUDGET_S)
        for pid in _recorded(self.pids):
            if not _gone(pid):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


@pytest.fixture
def runs(tmp_path: Path, repo: Path) -> Generator[Any]:
    started: list[Run] = []

    def run(name: str, *extra: str, **options: Any) -> Run:
        started.append(Run(tmp_path, name, repo, *extra, **options))
        return started[-1]

    yield run
    for one in started:
        one.end()


def _record(repo: Path) -> stop_record.Record | None:
    (path,) = _session(repo).checks.glob("*.jsonl")
    return stop_record.read(path)


def _finished(repo: Path) -> None:
    """Wait until no check holds the session's record."""
    (path,) = _session(repo).checks.glob("*.jsonl")
    stop_record.wait(path.parent, path.stem)


def test_at_its_limit_the_hook_tells_the_finished_part_and_the_check_goes_on(repo: Path, runs: Any) -> None:
    start(repo)
    _remove_render_page(repo)
    run = runs("a", WITH_CALLS, give_up=0.5, clock="hook")

    out = run.reply()

    assert out == {"decision": "block", "reason": "LOST CALL"}
    (worker,) = run.reached()
    record = _record(repo)
    assert record is not None
    assert (record.unanswered, record.found) == (["docs"], [])
    assert _session(repo).events("blocked_calls") == [["k"]]
    run.release()
    _finished(repo)
    record = _record(repo)
    assert record is not None
    assert [part.part for part in record.found] == ["docs"]
    assert "render_page" in str(record.found[0].text)
    _assert_gone([worker])


def test_a_check_past_its_limit_is_gone_with_all_it_started_and_its_record_is_open(repo: Path, runs: Any) -> None:
    start(repo)
    _remove_render_page(repo)
    run = runs("a", spawn=True, clock="worker")

    assert run.reply() is None

    _assert_gone(run.reached())
    record = _record(repo)
    assert record is not None
    assert record.unanswered == ["docs"]
    assert _session(repo).events("stop_digest") == []
    assert _session(repo).events("blocked") == []
    assert stop(repo) is not None


def test_a_check_past_its_limit_before_it_began_leaves_a_record_without_the_changes(repo: Path, runs: Any) -> None:
    start(repo)
    _remove_render_page(repo)
    stuck = """
def stuck(*args):
    Path(PIDS).open('a').write(f'{os.getpid()} ')
    time.sleep(300)
hooks.session_changes = stuck
"""
    run = runs("a", stuck, clock="worker")

    assert run.reply() is None

    _assert_gone(run.reached())
    record = _record(repo)
    assert record is not None
    assert (record.header["changed"], record.header["digest"], record.unanswered) == (None, None, ["docs"])


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=["TERM", "HUP", "INT"])
def test_a_signal_to_the_hooks_group_leaves_the_check(repo: Path, runs: Any, sig: signal.Signals) -> None:
    start(repo)
    _remove_render_page(repo)
    run = runs("a")
    (worker,) = run.reached()

    os.killpg(run.process.pid, sig)

    assert run.reply() is None
    run.release()
    _finished(repo)
    record = _record(repo)
    assert record is not None
    assert [part.part for part in record.found] == ["docs"]
    _assert_gone([worker])


def test_a_superseded_check_ends_without_a_word(repo: Path, runs: Any) -> None:
    start(repo)
    _remove_render_page(repo)
    older = runs("a")
    (worker,) = older.reached()
    _put(repo, "docs/other.md", "# Other\n\nA later turn.\n")
    newer = runs("b")
    newer.release()

    out = newer.reply()
    older.release()

    assert out is not None
    assert "render_page" in out["reason"]
    assert older.reply() is None
    _assert_gone([worker])
    assert len(_session(repo).events("blocked")) == 1


def test_a_second_stop_of_the_same_changes_waits_and_one_of_the_two_tells(repo: Path, runs: Any) -> None:
    start(repo)
    _remove_render_page(repo)
    first = runs("a")
    (worker,) = first.reached()
    second = runs("b", SAYS_IT_WAITS)
    (waiter,) = second.reached()

    first.release()
    replies = [first.reply(), second.reply()]

    (said,) = [reply for reply in replies if reply is not None]
    assert "render_page" in said["reason"]
    _assert_gone([worker, waiter])
    assert stop(repo) is None


def test_debug_prints_the_workers_error_to_stderr(repo: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-c", "import sys\nfrom stack_intel import cli" + RUN],
        input=b"{not json",
        capture_output=True,
        env={**os.environ, "STACK_INTEL_HOOK_DEBUG": "1"},
        cwd=repo,
        timeout=BUDGET_S,
        check=False,
    )

    assert (done.returncode, done.stdout) == (0, b"")
    assert b"JSONDecodeError" in done.stderr


def test_the_hook_exits_quietly_where_there_is_nothing_to_check(repo: Path, runs: Any) -> None:
    start(repo)
    (repo / ".stack-intel" / "config.toml").unlink()

    assert runs("a").reply() is None
    assert not _session(repo).checks.exists()
