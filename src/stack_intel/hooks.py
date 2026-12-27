"""``stack-intel hook``: the hook entry points for Claude Code and Copilot CLI.

Copilot CLI runs the hooks of a trusted repository's ``.claude/settings.json``
and passes them Claude Code's field names. Each hook reads that JSON from
standard input and prints nothing, or one JSON object the harness reads:

- ``session-start`` records the session's start: ``HEAD``, then a snapshot of
  the files already changed then. A run cut before the snapshot leaves ``HEAD``
  alone as the start: ``post-edit`` says nothing then, and Stop says what such a
  start includes. It prints nothing.
- ``post-edit`` (PostToolUse on Write and Edit) reports, as
  ``additionalContext``, the doc references the edited file broke since the
  session started, each once per session. Claude Code reads it inside
  ``hookSpecificOutput``, Copilot CLI at the top level. After an edit of a
  file a frontend call is read from, it starts the frontend's reader, where the
  last reading took more than half of what Stop has.
- ``stop`` (Stop) checks what the session changed since it started, committed
  or not, made by any tool, for a ``broken`` reference and a frontend call with
  no backend route, each told once; anything less certain says nothing. The
  check runs in a worker of its own, which writes what it finds into a record
  (``stop_record``). With ``--rewake`` the hook runs in the background and ends
  with ``launcher.WAKE_CODE`` for a finding; without it, or for a client that
  sends no ``permission_mode`` and may wait for the hook (Copilot), it blocks
  (``decision: block``) with what the parts done by its limit found.
- ``route-context --experimental`` (PreToolUse on Grep and ``rg``) adds the
  handler and the frontend call sites of a route path the search names.

What a check found, or did not compare, and nobody was told, the next
``post-edit`` or ``session-start`` of the checkout says, once. Nothing that did
not finish sends the agent back. Where the config is refused, those two say
that instead, once a session.

Only what the session itself did is reported. Its start is a commit of its own,
``HEAD`` with the changed docs, code and definition files as they were then (at
most ``SNAPSHOT_FILES`` files and ``SNAPSHOT_BYTES``, what is left of them going to
other scripts a file claim can name; any other file changed then,
and one past that, is left out of every report), written to an object directory
in the session folder, and every analysis compares the work tree with it, within
the same limits. A work tree the session has no start for gets
one at its first hook. Commits count as the session's only
while the ``HEAD`` reflog records every commit since its start as made there (a
commit, an amend, a cherry-pick, a revert); a merge or fast-forward, a pull, a
rebase, a reset or a branch switch starts the session again there, silently, and
so does a work tree with no reflog.

git is read through a copy of the index (``GIT_INDEX_FILE``) and with the
session's object directory, so the hooks never write the repository: not its
index, which a concurrent ``git add`` locks, and not its objects.

The analysis root is the git work tree of the hook's ``cwd``, which follows
Claude into a worktree; ``CLAUDE_PROJECT_DIR`` does not. A repository without a
stack-intel config gets nothing.

A hook never fails a session: every error ends in exit 0, with nothing printed
but the line above (``STACK_INTEL_HOOK_DEBUG=1`` prints the error to standard
error). The hook runs in a
child process, in a process group of its own; at ``GIVE_UP_S``, or on SIGTERM,
SIGHUP or SIGINT, the parent sends that group SIGTERM, then SIGKILL, and exits 0
itself, so the shell that runs it has no killed process to report. A parent that
is killed takes the group with it (``_watch``). The TypeScript helper runs in a session of its
own and ends with the child (``ts_bridge.PARENT_PID_ENV``). The one process that outlives a run is the
frontend's reader (``read_ahead``).

Session state lives in ``<cache dir>/hooks/<session_id>/``: one start per work
tree, the objects, and ``events.jsonl``, appended one line per write so
concurrent hooks lose nothing. Folders older than ``SESSION_DAYS`` are deleted
at session start.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import io
import json
import math
import os
import re
import select
import shutil
import signal
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from stack_intel import stop_record
from stack_intel.process_group import KILL_S, end_group
from stack_intel.reading_turns import nobody_asked

if TYPE_CHECKING:
    from stack_intel.config import Config
    from stack_intel.doc_impact import Impact, ImpactReport, RuntimeHead
    from stack_intel.git_history import FileChange
    from stack_intel.hook_calls import Found
    from stack_intel.route_check import Call

# A part's text, what the session records once it is told, why it was not compared, the files its findings
# name, and the keys of all it found.
type _Answer = tuple[str | None, list[tuple[str, object]], str | None, list[str], set[str]]

NEEDS_CONFIG = False
DEBUG_ENV = "STACK_INTEL_HOOK_DEBUG"

# Wall-clock seconds after which a run gives up, under the `timeout` the
# documented settings give each hook. Stop's hook only waits that long: its check goes on.
GIVE_UP_S = {"session-start": 2.0, "post-edit": 5.0, "stop": 8.0, "route-context": 2.0}
GRACE_S = 0.5
# How long a Stop's check may run, in the worker no client ends.
CHECK_S = 120.0

POST_EDIT_FINDINGS = 5
POST_EDIT_CHARS = 1_200
STOP_LINES = 8
STOP_CHARS = 1_500
ROUTE_CHARS = 600
SESSION_DAYS = 7
# Records one reply speaks of; the rest wait on file.
LEFT_SAID = 3
# Longer than any run lasts, so that no check removes the files of one that still runs.
SCRATCH_S = 180
# The changed files a session's start keeps: docs, code and command definition files first.
SNAPSHOT_FILES = 200
SNAPSHOT_BYTES = 4 << 20

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# A URL path in a search pattern: two or more segments, or one of at least three letters.
_ROUTE_PATH_RE = re.compile(r"(?<![\w./\\-])/(?:[A-Za-z0-9_{}:.-]+/)*[A-Za-z0-9_{}:.-]+")
# A fixed identity and date for the start commit, which no one else sees.
_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "stack-intel",
    "GIT_AUTHOR_EMAIL": "stack-intel@localhost",
    "GIT_AUTHOR_DATE": "@0 +0000",
    "GIT_COMMITTER_NAME": "stack-intel",
    "GIT_COMMITTER_EMAIL": "stack-intel@localhost",
    "GIT_COMMITTER_DATE": "@0 +0000",
}
# Git settings for every git this process starts: none may leave a process behind (an fsmonitor
# daemon) or start work in the background (an automatic gc or maintenance). The hooks never fetch,
# so `fetch.writeCommitGraph` never applies.
_GIT_SETTINGS = {"core.fsmonitor": "false", "gc.auto": "0", "maintenance.auto": "false"}


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--experimental",
        action="store_true",
        help="turn on route-context, which is experimental (other hooks ignore it)",
    )
    parser.add_argument(
        "--rewake",
        action="store_true",
        help="stop runs in the background and ends with 42 to wake the agent (other hooks ignore it)",
    )


def run(args: argparse.Namespace, _context: object) -> int:
    event: str = args.subcommand
    os.environ.update(_git_settings(os.environ))
    if event == "stop" and hasattr(os, "fork"):
        return _stop_hook(rewake=args.rewake)
    _watch(GIVE_UP_S[event], lambda: _serve(event, experimental=args.experimental))
    return 0


@contextmanager
def _never_failing() -> Generator[None]:
    """Run a part of a hook so that it says nothing but what it prints, unless debugging."""
    debug = os.environ.get(DEBUG_ENV) == "1"
    err = sys.stderr
    if not debug:
        sys.stderr = io.StringIO()
    try:
        yield
    except Exception:  # noqa: BLE001 -- a hook must never fail the agent's tool call
        if debug:
            traceback.print_exc(file=err)
    finally:
        sys.stderr = err


def _read_payload(data: bytes) -> dict[str, Any] | None:
    payload = json.loads(data or b"{}")
    return payload if isinstance(payload, dict) else None


def _serve(event: str, *, experimental: bool) -> None:
    with _never_failing():
        payload = _read_payload(sys.stdin.buffer.read())
        if payload is not None:
            respond(event, payload, experimental=experimental, emit=_print)


def _stop_hook(*, rewake: bool) -> int:
    """Start the Stop's check in a worker of its own, and tell what it has found; the code to end with. The
    worker is forked twice with ``setsid`` between: a client that ends everything it started (Claude Code at
    ``/exit``) then does not reach it.

    Waited for (a client that sends no ``permission_mode``, and settings written before ``--rewake``), the hook
    tells at its limit what the parts done by then found. In the background (``rewake``) it waits for the whole
    check, at most until a part has found something once its limit has passed, and wakes the agent only for what
    was found.
    """
    data = sys.stdin.buffer.read()
    report, say = os.pipe()
    # Held until the parent has its handlers, as in `_watch`.
    before = signal.pthread_sigmask(signal.SIG_BLOCK, _FORWARDED)
    middle = os.fork()
    if middle == 0:
        try:
            os.setsid()
            if os.fork() == 0:
                os.close(report)
                _check_alone(data, say, before)
        finally:
            os._exit(0)
    os.waitpid(middle, 0)
    os.close(say)
    woken = _wake_on_signals()
    for sig in _FORWARDED:
        signal.signal(sig, lambda _signum, _frame: os._exit(0))
    signal.pthread_sigmask(signal.SIG_SETMASK, before)
    with _never_failing():
        payload = _read_payload(data)
        # Copilot, on the command line and in VS Code, reads the same settings and waits for the hook whatever
        # they say. Claude Code alone sends `permission_mode`.
        return _tell_when_due(report, woken, payload, background=rewake and "permission_mode" in (payload or {}))
    return 0


def _check_alone(data: bytes, say: int, mask: Iterable[signal.Signals | int]) -> None:
    """The worker of a Stop's check: no client's stream, its own signals, and ``CHECK_S`` to finish in. What it
    finds is in the record; through ``say`` it tells the hook where that is, after each part.
    """
    for sig in _FORWARDED:
        signal.signal(sig, signal.SIG_DFL)
    null = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1) if os.environ.get(DEBUG_ENV) == "1" else (0, 1, 2):
        os.dup2(null, stream)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(math.ceil(CHECK_S) + 2)
    signal.pthread_sigmask(signal.SIG_SETMASK, {*mask, signal.SIGTERM})
    opened: list[tuple[Config, Session]] = []
    # The record, and which file it was when the check got to it.
    reached: list[tuple[Path, int]] = []

    def report(path: Path, ident: str) -> None:
        if not reached:
            reached.append((path, path.stat().st_ino))
        # The hook may be gone, which the check does not mind.
        with suppress(OSError):
            os.write(say, (json.dumps({"record": str(path), "id": ident}) + "\n").encode("ascii"))

    def check() -> None:
        with _never_failing():
            payload = _read_payload(data)
            found = None if payload is None else _open(payload)
            if found is not None and found[2] is not None:
                opened.append((found[1], found[2]))
                _check_stop(found[1], found[2], report)

    def replaced() -> bool:
        # A newer check renames its own file over the record. This one is then told to nobody, and ends
        # at once, so that a session's checks never hold two analyses.
        return any(path.stat().st_ino != inode for path, inode in reached)

    if not _run_awaited(check, CHECK_S, replaced):
        with _never_failing():
            for config, session in opened:
                start = session.read_start()
                if not reached and start is not None:
                    _leave_uncompared(config, session, start)
        # Every git it started is in this group; the frontend's reader and helper end by their own.
        os.killpg(0, signal.SIGKILL)


def _wake_on_signals() -> int:
    """A file that reads as ready once a signal arrived. CPython runs a handler between bytecodes: without it a
    signal that lands just before `select`'s system call would be handled only once that wait ends by itself.
    """
    woken, wake = os.pipe()
    os.set_blocking(wake, False)
    signal.set_wakeup_fd(wake)
    return woken


def _tell_when_due(report: int, woken: int, payload: Mapping[str, Any] | None, *, background: bool) -> int:
    """Read where the check's record is from ``report``, whose end is the worker's, and tell what it holds: in
    the background once the check ended, or a part found something after this hook's limit; else then or at
    the limit. The code to end with.
    """
    deadline = time.monotonic() + GIVE_UP_S["stop"]
    data, ended = b"", False
    at: dict[str, str] | None = None
    while not ended:
        left = deadline - time.monotonic()
        if left <= 0:
            if not background:
                break
            if at is not None and payload is not None and _wake(payload, at, ended=False):
                return _wake_code()
        limit = left if left > 0 else None
        ready, _, _ = select.select([report, woken], cast("list[int]", []), cast("list[int]", []), limit)
        if woken in ready:
            os.read(woken, 1)
        if report in ready:
            chunk = os.read(report, 65_536)
            ended = not chunk
            data += chunk
            lines = data.split(b"\n")[:-1]
            at = json.loads(lines[-1]) if lines else None
    if at is None or payload is None:
        return 0
    if background:
        return _wake_code() if _wake(payload, at, ended=ended) else 0
    _tell_stop(Path(at["record"]), at["id"], _print, ended=ended)
    return 0


def _wake_code() -> int:
    from stack_intel.launcher import WAKE_CODE

    return WAKE_CODE


def _wake(payload: Mapping[str, Any], at: Mapping[str, str], *, ended: bool) -> bool:
    """Say on standard error what stands in the record on the tree as it is now; whether there was any. The
    agent went on while the check ran: a finding compared at another state is left in the record, for the check
    to compare again, or for the Stop of the turn under way.
    """
    path = Path(at["record"])
    record = stop_record.read(path)
    if record is None or record.header["id"] != at["id"] or not record.found:
        return False
    opened = _open(payload)
    if opened is None or (session := opened[2]) is None:
        return False
    start = session.read_start()
    if start is None or path.stem != f"{session.folder.name}-{start.commit[:12]}" or _moved(session.repo, start):
        return False
    with view(session):
        digest = _state_of(session, opened[1], start)[2]

    def wake(out: dict[str, Any]) -> None:
        # Claude Code takes a run that printed nothing and names a missing file on standard error for a
        # missing script, and drops it.
        os.write(1, b"{}\n")
        os.write(2, (out["reason"] + "\n").encode("utf-8", "backslashreplace"))

    return _tell_stop(path, at["id"], wake, ended=ended, digest=digest) is not None


def _git_settings(env: Mapping[str, str]) -> dict[str, str]:
    """``GIT_CONFIG_PARAMETERS`` with ``_GIT_SETTINGS`` after the entries it holds. It is where ``git -c``
    writes, and git reads it after ``GIT_CONFIG_COUNT``, so a later entry wins over both; the values here
    contain no character git's quoting escapes.
    """
    entries = [env.get("GIT_CONFIG_PARAMETERS", "")]
    entries += [f"'{key}'='{value}'" for key, value in _GIT_SETTINGS.items()]
    return {"GIT_CONFIG_PARAMETERS": " ".join(entry for entry in entries if entry)}


def _print(out: dict[str, Any]) -> None:
    # One write: a run ended at its limit has printed all of its reply or none of it.
    os.write(1, (json.dumps(out, ensure_ascii=True) + "\n").encode("ascii"))


def _watch(seconds: float, work: Callable[[], None]) -> None:
    """Run ``work`` in a child process, in a process group of its own, and end that group (SIGTERM,
    then SIGKILL) if it runs past ``seconds`` or this process is sent SIGTERM, SIGHUP or SIGINT. This
    process never kills itself, so a shell running it has no killed process to report.

    The group also ends when this process does, SIGKILL included: the child's lifeline thread reads a
    pipe only this process writes to, and kills the group when it closes. A child stuck in one call
    that holds the GIL, where that thread cannot run, is ended by its alarm (and runs no git then).
    Without ``fork`` (Windows) the run only exits at ``seconds``.
    """
    if not hasattr(os, "fork"):
        timer = threading.Timer(seconds, os._exit, (0,))
        timer.daemon = True
        timer.start()
        work()
        timer.cancel()
        return
    # Neither pipe is inheritable, so no git the child starts holds one open.
    done, held = os.pipe()
    lifeline, line = os.pipe()
    # Held until the parent has its handlers: before that, SIGINT prints a traceback, and SIGTERM or SIGHUP kills
    # the parent, so the run gets its lifeline's SIGKILL with no grace.
    before = signal.pthread_sigmask(signal.SIG_BLOCK, _FORWARDED)
    child = os.fork()
    if child == 0:
        try:
            os.close(done)
            os.close(line)
            os.setpgid(0, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.alarm(math.ceil(seconds) + 2)
            # This thread and the lifeline's keep SIGTERM blocked, so the kernel delivers it to the work's
            # thread, where `_uninterrupted` can hold it back; on any other thread it would end the run.
            signal.pthread_sigmask(signal.SIG_SETMASK, before | {signal.SIGTERM})
            threading.Thread(target=_end_with_parent, args=(lifeline,), daemon=True).start()
            if os.environ.get(DEBUG_ENV) != "1":
                os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
            _run_awaited(work)
        finally:
            os._exit(0)
    os.close(held)
    os.close(lifeline)
    # Both set the group, so it exists whichever runs first.
    with suppress(OSError):
        os.setpgid(child, child)

    def forward(_signum: int, _frame: object) -> None:
        for sig in _FORWARDED:
            signal.signal(sig, signal.SIG_IGN)
        _end_group(child)
        os._exit(0)

    woken = _wake_on_signals()
    for sig in _FORWARDED:
        signal.signal(sig, forward)
    # One sent since the fork is delivered here.
    signal.pthread_sigmask(signal.SIG_SETMASK, before)
    # The pipe reads as closed once the child has exited.
    ready, _, _ = select.select([done, woken], cast("list[int]", []), cast("list[int]", []), seconds)
    os.close(done)
    if done in ready:
        os.waitpid(child, 0)
    else:
        _end_group(child)


_FORWARDED = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT) if os.name != "nt" else ()
_replying = threading.Lock()


def _run_awaited(
    work: Callable[[], None], seconds: float | None = None, given_up: Callable[[], bool] = lambda: False
) -> bool:
    """Run ``work`` as the whole of a forked process that holds SIGTERM back, and close the fact store after;
    False where it still runs after ``seconds``, or once ``given_up``.
    """
    # The process ends with its work, so a collection frees nothing anyone waits for.
    gc.disable()
    worker = threading.Thread(target=_work_as_awaited, args=(work,), daemon=True)
    worker.start()
    until = math.inf if seconds is None else time.monotonic() + seconds
    # A SIGTERM that arrives while the work holds it back stays on this thread on macOS and never
    # reaches the work's, so this thread ends the run itself once the block is done.
    while worker.is_alive():
        if time.monotonic() >= until or given_up():
            return False
        worker.join(0.01)
        if signal.SIGTERM in signal.sigpending():
            with _replying:
                os._exit(0)
    # `os._exit` skips the store's atexit flush. The reply is already written, and a flush cut
    # short by a limit rolls back.
    fact_store = sys.modules.get("stack_intel.fact_store")
    if fact_store is not None:
        with suppress(Exception):
            fact_store.close_shared()
    return True


def _work_as_awaited(work: Callable[[], None]) -> None:
    """``work``, with SIGTERM let in, and on macOS at the priority of work a person waits for, which the
    agent's tool call is: on a busy machine a hook otherwise waits for a core past its limit.
    """
    if sys.platform == "darwin":
        # A priority is no reason not to check: a Python without ctypes works at the default one.
        with suppress(Exception):
            import ctypes

            # QOS_CLASS_USER_INITIATED. Only a thread started after the fork takes it: in a forked child the
            # main thread is refused, and a class set before the fork has no effect.
            ctypes.CDLL(None).pthread_set_qos_class_self_np(0x19, 0)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    work()


def _end_with_parent(lifeline: int) -> None:
    while os.read(lifeline, 1):
        pass
    os.killpg(0, signal.SIGKILL)


def _end_group(group: int) -> None:
    """SIGTERM lets git remove its lock files; SIGKILL then ends whatever ignored it."""
    end_group(group, GRACE_S)
    # A child the kill has not ended (stuck in I/O) is not waited for past this: this process has a limit to keep,
    # and the SIGKILL stays pending, ending the child when its call returns.
    deadline = time.monotonic() + KILL_S
    with suppress(ChildProcessError):
        while os.waitpid(group, os.WNOHANG) == (0, 0) and time.monotonic() < deadline:
            time.sleep(0.001)


@contextmanager
def _uninterrupted() -> Generator[None]:
    """Hold SIGTERM back while the block runs, so a run ended at its limit has shown its reply and
    recorded it, or neither; only the SIGKILL ``GRACE_S`` later can cut the block.
    """
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    with _replying:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


@nobody_asked()
def respond(
    event: str,
    payload: dict[str, Any],
    *,
    experimental: bool = False,
    emit: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any] | None:
    """What the hook prints for ``payload``, None for nothing. ``emit`` prints it; what the session
    records about it (a block, a reported finding, the changes a Stop answered) is written right
    after, with SIGTERM held back, so what is recorded as shown is what was shown.
    """
    opened = _open(payload)
    if opened is None:
        return _say_refused(payload, event, emit) if event in ("session-start", "post-edit") else None
    repo, config, session = opened
    if event == "stop":
        return None if session is None else _stop(config, session, emit)
    out = None
    if event == "route-context":
        out = route_context(payload, repo.root, config) if experimental else None
        session = None
    if session is not None:
        if event == "session-start":
            # Before any is told: a record past its days is of a tree long gone.
            stop_record.expire(session.checks.parent, SESSION_DAYS)
        # First, before any analysis or snapshot, so that this run's limit cannot swallow it.
        out = _tell_left(payload, event, session, emit)
        if event == "session-start":
            session.start(config, payload.get("source"))
            _read_ahead(config, session.root)
            return out
        if out is not None:
            # One reply a run: the Stop compares this edit anyway. A missing start is taken after the reply.
            session.start_after_reply = session.read_start() is None
        else:
            out = post_edit(payload, config, session)
            with _uninterrupted():
                if out is not None and emit is not None:
                    emit(out)
                session.flush()
    elif out is not None and emit is not None:
        emit(out)
    if session is not None and session.start_after_reply:
        # After the reply: a run cut here loses the snapshot, not what it had to say.
        session.never_started(config)
        session.record_in_two_steps(config, late=True)
    return out


def _open(payload: Mapping[str, Any]) -> tuple[Repo, Config, Session | None] | None:
    """The work tree, config and session ``payload`` is about, None outside a repository with a config."""
    repo = Repo.find(payload.get("cwd"))
    if repo is None:
        return None
    config = _config(repo.root)
    if config is None:
        return None
    return repo, config, Session.open(payload.get("session_id"), repo)


@dataclass(frozen=True)
class Repo:
    """A work tree, with where its index and its objects are."""

    root: Path
    index: Path
    objects: Path
    reflog: Path

    @classmethod
    def find(cls, cwd: object) -> Repo | None:
        from stack_intel import git_history

        if not isinstance(cwd, str) or not cwd or not Path(cwd).is_dir():
            return None
        code, out = git_history.git(
            Path(cwd),
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-path",
            "index",
            "--git-path",
            "objects",
            "--git-path",
            "logs/HEAD",
        )
        lines = out.split("\n")
        if code != 0 or len(lines) < 4 or not all(lines[:4]):
            return None
        return cls(*(Path(line) for line in lines[:4]))

    def read_reflog(self) -> list[str] | None:
        """The lines of the ``HEAD`` reflog, oldest first; none when there is none, None when it cannot be read."""
        try:
            return self.reflog.read_bytes().decode("utf-8", "surrogateescape").splitlines()
        except FileNotFoundError:
            return []
        except OSError:
            return None


def _config(root: Path) -> Config | None:
    from stack_intel.config import ConfigError, load_config

    try:
        return load_config(root)
    except ConfigError:
        return None


@dataclass(frozen=True)
class Start:
    """Where a session started in one work tree: ``commit``, a commit in the session's objects whose
    tree is the work tree then (``HEAD`` with the changed files as they were); ``head``, ``HEAD`` then;
    ``reflog``, the last line of the ``HEAD`` reflog then (None: it had none); ``out``, the changed
    files the snapshot left out; ``head_only``, taken without the snapshot, so the tree is ``HEAD``'s;
    ``late``, taken after the session had begun.
    """

    commit: str
    head: str | None
    reflog: str | None
    out: frozenset[str]
    head_only: bool = False
    late: bool = False

    def as_json(self) -> dict[str, Any]:
        data = {"commit": self.commit, "head": self.head, "reflog": self.reflog, "out": sorted(self.out)}
        flags = {"head_only": self.head_only, "late": self.late}
        return data | {name: True for name, on in flags.items() if on}

    @classmethod
    def from_json(cls, data: object) -> Start | None:
        if not isinstance(data, dict):
            return None
        commit, head, reflog, out = data.get("commit"), data.get("head"), data.get("reflog"), data.get("out")
        if not isinstance(commit, str) or not isinstance(out, list) or "reflog" not in data:
            return None
        if not all(value is None or isinstance(value, str) for value in (head, reflog)):
            return None
        files = frozenset(path for path in out if isinstance(path, str))
        return cls(commit, head, reflog, files, data.get("head_only") is True, data.get("late") is True)


def _hooks_dir(root: Path) -> Path | None:
    """The sessions' folder: in the cache directory, or in the default one when the configured one is
    inside the repository, and None when that is too.
    """
    from stack_intel.ts_bridge import repo_cache_dir

    return repo_cache_dir(root, "hooks") or repo_cache_dir(root, "hooks", {})


def _append_event(folder: Path, tree: str, kind: str, value: object) -> None:
    line = json.dumps({"tree": tree, "kind": kind, "value": value}, ensure_ascii=True) + "\n"
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("ascii"))
    finally:
        os.close(fd)


@dataclass
class Session:
    """One session's state for one work tree. A file that cannot be read counts as empty."""

    folder: Path
    repo: Repo
    tree: str = field(init=False)
    _deferred: list[tuple[str, object]] = field(init=False, default_factory=list)
    start_after_reply: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        self.tree = hashlib.sha256(os.fsencode(self.repo.root)).hexdigest()[:16]

    @classmethod
    def open(cls, session_id: object, repo: Repo) -> Session | None:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            return None
        hooks_dir = _hooks_dir(repo.root)
        return None if hooks_dir is None else cls(hooks_dir / session_id, repo)

    @property
    def root(self) -> Path:
        return self.repo.root

    @property
    def checks(self) -> Path:
        """The folder of this checkout's check records (``stop_record``), beside the sessions' folder."""
        return self.folder.parent.parent / "checks" / self.tree

    @property
    def _start_path(self) -> Path:
        return self.folder / f"start-{self.tree}.json"

    def start(self, config: Config, source: object = None) -> None:
        """Record the start unless one exists (SessionStart fires again on resume and compaction),
        and delete the folders of sessions older than ``SESSION_DAYS``.
        """
        if self.read_start() is None:
            late = source in ("resume", "compact")
            if late:
                # The session had begun before this: what it did until now is in the start taken here.
                self.never_started(config)
            self.record_in_two_steps(config, late=late)
        _delete_old_sessions(self.folder.parent, keep=self.folder)

    def record_in_two_steps(self, config: Config, *, late: bool) -> None:
        """``HEAD`` alone first, so that a snapshot cut at the hook's limit still leaves a start."""
        self.record_head(late=late)
        self.record_start(config, replace=True, late=late)

    def record_head(self, *, late: bool) -> None:
        """``HEAD`` as the start, without the changed files: two git reads."""
        from stack_intel import git_history

        reflog = self.repo.read_reflog()
        head = git_history.head_commit(self.root)
        if head is not None:
            last = reflog[-1] if reflog else None
            self._write(Start(head, head, last, frozenset(), head_only=True, late=late), replace=False)

    def never_started(self, config: Config) -> None:
        """Where no work tree has a start, leave a record that what the session did until now was not compared."""
        if not any(self.folder.glob("start-*.json")):
            header = _record_header(config, self, None, calls=False, changes=None, digest=None)
            stop_record.note(self.checks, f"{self.folder.name}-late", header)

    def record_start(self, config: Config, *, replace: bool, late: bool = False) -> None:
        """Take the start now. ``replace``: over the one there (the session moved), else only when there is none.
        The file appears whole or not at all, so a run killed while taking it leaves none.
        """
        with view(self):
            start = _take_start(self.repo, config)
        if start is not None:
            self._write(Start(start.commit, start.head, start.reflog, start.out, late=late), replace=replace)

    def _write(self, start: Start, *, replace: bool) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        temporary = self.folder / f".start-{self.tree}-{os.getpid()}.tmp"
        temporary.write_text(json.dumps(start.as_json()), encoding="utf-8")
        try:
            if replace:
                temporary.replace(self._start_path)
            else:
                # A hard link either creates the file whole or finds one there.
                os.link(temporary, self._start_path)
        except FileExistsError:
            pass
        finally:
            temporary.unlink(missing_ok=True)

    def read_start(self) -> Start | None:
        try:
            return Start.from_json(json.loads(self._start_path.read_text(encoding="utf-8", errors="replace")))
        except OSError, ValueError:
            return None

    def append(self, kind: str, value: object) -> None:
        _append_event(self.folder, self.tree, kind, value)

    def defer(self, kind: str, value: object) -> None:
        """Append after the output is printed (``flush``)."""
        self._deferred.append((kind, value))

    def flush(self) -> None:
        deferred, self._deferred = self._deferred, cast("list[tuple[str, object]]", [])
        for kind, value in deferred:
            self.append(kind, value)

    def events(self, kind: str, *, every_tree: bool = False) -> list[Any]:
        """The values written under ``kind`` for this work tree (``every_tree``: for the session), oldest first."""
        try:
            text = (self.folder / "events.jsonl").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        out = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and (every_tree or event.get("tree") == self.tree) and event.get("kind") == kind:
                out.append(event.get("value"))
        return out


@contextmanager
def view(session: Session) -> Generator[None]:
    """Run this module's and ``git_history``'s git commands on a copy of the index, with the session's
    object directory in front of the repository's, so nothing they do writes the repository.
    """
    from stack_intel import git_history

    objects = session.folder / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    # A worker a newer check ends removes nothing: its copies are where they get swept.
    with _scratch(session):
        scratch = Path(tempfile.mkdtemp(prefix="stack-intel-hook-"))
        try:
            index = scratch / "index"
            with suppress(FileNotFoundError):
                # No newer than the original, or git trusts the stat of a file changed in the second it was
                # staged. Read before the copy: too old only makes git read more.
                staged = session.repo.index.stat().st_mtime_ns
                shutil.copyfile(session.repo.index, index)
                os.utime(index, ns=(staged, staged))
            env = {
                "GIT_INDEX_FILE": str(index),
                "GIT_OBJECT_DIRECTORY": str(objects),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(session.repo.objects),
                "GIT_OPTIONAL_LOCKS": "0",
            }
            with git_history.environment(env):
                yield
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def _worktree_changes(root: Path) -> tuple[list[str], list[str]] | None:
    """``(changed, untracked)``: the tracked paths whose work tree differs from the index, deleted
    ones included, and the untracked paths. None when git cannot say.
    """
    from concurrent.futures import ThreadPoolExecutor

    from stack_intel import git_history

    with ThreadPoolExecutor(max_workers=1) as pool:
        untracked_job = pool.submit(git_history.git_bytes, root, "ls-files", "-z", "--others", "--exclude-standard")
        code, changed = git_history.git_bytes(root, "diff", "--name-only", "-z", "--no-renames")
        if code != 0:
            return None
        code, untracked = untracked_job.result()
    if code != 0:
        return None
    # A nested repository is listed as its directory, which is not a file to compare.
    return _split(changed), [path for path in _split(untracked) if not path.endswith("/")]


def _stage(root: Path, paths: Sequence[str]) -> bool:
    """Put ``paths`` as the work tree has them into the (copied) index. ``update-index``, as ``add`` fails
    for a tracked file in an ignored directory, and for a path outside a sparse checkout's cone.
    """
    from stack_intel import git_history

    # A directory that is now a link holds no tracked file: git refuses a path through it, as `update-index
    # --add` does for the whole list.
    linked = {p for p in paths if any((root / parent).is_symlink() for parent in PurePosixPath(p).parents)}
    for flags, listed in (
        (("--force-remove",), linked),
        (("--add", "--remove", "--replace"), [p for p in paths if p not in linked]),
    ):
        if listed:
            stdin = b"".join(os.fsencode(path) + b"\0" for path in listed)
            code, _ = git_history.git_bytes(root, "update-index", *flags, "-z", "--stdin", stdin=stdin)
            if code != 0:
                return False
    return True


def _select(root: Path, config: Config, paths: Iterable[str]) -> tuple[list[str], set[str], set[str]]:
    """``(staged, past, other)`` of the changed ``paths``: the docs, code, definition files and other
    scripts a file claim can name within ``SNAPSHOT_FILES`` and ``SNAPSHOT_BYTES`` (and the deleted paths,
    which cost nothing to stage), the docs, code and definition files past that, and the other files, which a
    comparison sees by name only. Those other scripts get what the rest leaves, so that a tree full of them
    pushes no doc out.
    """
    from stack_intel.code_paths import is_claim_file
    from stack_intel.definition_files import is_definition_file
    from stack_intel.doc_impact import Relevance, may_be_read, read_through

    relevance = Relevance(config)
    paths = sorted(paths)
    linked, unlisted = read_through(root, config, relevance, paths)
    # Unlisted, any of them may be one a doc is read from: kept, so that a later check still compares it.
    read = set(linked) if unlisted is None else set(filter(may_be_read, paths))
    staged: list[str] = []
    past: set[str] = set()
    other: set[str] = set()
    first: list[tuple[str, int]] = []
    scripts: list[tuple[str, int]] = []
    for path in paths:
        try:
            st = (root / path).lstat()
        except OSError:
            staged.append(path)
            continue
        if relevance.is_doc(path) or relevance.is_code(path) or is_definition_file(path) or path in read:
            first.append((path, st.st_size))
        elif is_claim_file(path):
            scripts.append((path, st.st_size))
        else:
            other.add(path)
    count = size = 0
    # A change touching a file ``past`` the limits is not reported; a script with no room is still
    # compared by name, as ``other``, so that its move is seen.
    for files, left_out in ((first, past), (scripts, other)):
        for path, length in files:
            if count + 1 > SNAPSHOT_FILES or size + length > SNAPSHOT_BYTES:
                left_out.add(path)
            else:
                count += 1
                size += length
                staged.append(path)
    return staged, past, other


def _take_start(repo: Repo, config: Config) -> Start | None:
    """The work tree now, as a commit: the changed and untracked docs, code and definition files within
    the snapshot's limits, staged over a copy of the index and committed with ``HEAD`` as parent. Every
    other changed file is left out of the session's reports.
    """
    from stack_intel import git_history

    root = repo.root
    reflog = repo.read_reflog()
    try:
        head = _head(root)
    except git_history.GitError:
        return None
    listed = _worktree_changes(root)
    if listed is None:
        return None
    changed, untracked = listed
    staged, past, other = _select(root, config, {*changed, *untracked})
    if not _stage(root, staged):
        return None
    code, tree = git_history.git(root, "write-tree")
    if code != 0:
        return None
    parents = ["-p", head] if head is not None else []
    with git_history.environment(_COMMIT_ENV):
        code, commit = git_history.git(root, "commit-tree", tree.strip(), *parents, "-m", "stack-intel session start")
    if code != 0 or not commit.strip():
        return None
    return Start(commit.strip(), head, reflog[-1] if reflog else None, frozenset(past | other))


def _split(data: bytes) -> list[str]:
    return [item.decode("utf-8", "surrogateescape") for item in data.split(b"\0") if item]


def _delete_old_sessions(hooks_dir: Path, *, keep: Path) -> None:
    cutoff = time.time() - SESSION_DAYS * 86_400
    try:
        folders = [entry for entry in hooks_dir.iterdir() if entry.is_dir() and entry != keep]
    except OSError:
        return
    for folder in folders:
        try:
            newest = max([folder.stat().st_mtime, *(entry.stat().st_mtime for entry in folder.iterdir())])
        except OSError:
            continue
        if newest < cutoff:
            shutil.rmtree(folder, ignore_errors=True)


def _current_start(session: Session, config: Config) -> Start | None:
    """The session's start in this work tree, None after taking one: there was none (the first hook
    there), or the session moved off it (a branch switch, a merge of older commits, a reset).
    """
    start = session.read_start()
    if start is None:
        session.never_started(config)
        session.record_start(config, replace=False)
        return None
    if _moved(session.repo, start):
        session.record_start(config, replace=True)
        return None
    return start


# Taking a git failure for a move retakes the start, which drops everything the session changed.
def _head(root: Path) -> str | None:
    """The commit ``HEAD`` names, None where there is none; ``GitError`` where git cannot say."""
    from stack_intel import git_history

    code, out = git_history.git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    # 1 is git's answer where there is no commit.
    if code not in (0, 1):
        raise git_history.GitError("git could not name HEAD")
    return out.strip() or None


def _parents(root: Path, *spec: str) -> list[list[str]]:
    """Each commit ``git rev-list`` gives for ``spec``, followed by its parents."""
    from stack_intel import git_history

    code, out = git_history.git(root, "rev-list", "--parents", *spec, "--")
    if code != 0:
        raise git_history.GitError("git could not list the commits since the session started")
    return [line.split() for line in out.splitlines()]


def _moved(repo: Repo, start: Start) -> bool:
    """Whether ``HEAD`` holds a commit the session did not make. The session's commits are those the
    ``HEAD`` reflog records since the start as made in this work tree, each on the start or on another
    of them (an amend on the start's parents); without a reflog to tell, it moved.
    """
    root = repo.root
    head = _head(root)
    if head == start.head:
        return False
    if head is None:
        return True
    made = _made_since(repo, start)
    if made is None:
        return True
    span = head if start.head is None else f"{start.head}..{head}"
    listed = _parents(root, span)
    if not listed:
        return True
    based = {start.head, *(commit for commit, *_ in listed)}
    amend_bases: set[str] | None = None
    for commit, *parents in listed:
        kind = made.get(commit)
        if kind is None:
            return True
        allowed = based
        if kind == "commit (amend)" and start.head is not None:
            if amend_bases is None:
                amend_bases = set(_parents(root, "-n", "1", start.head)[0][1:])
            allowed = based | amend_bases
        if not allowed.issuperset(parents):
            return True
    return False


# The reflog entries of commits made in the work tree, from the message before its ": ".
_MADE_HERE = frozenset({"commit", "commit (initial)", "commit (amend)", "commit (merge)", "cherry-pick", "revert"})


def _made_since(repo: Repo, start: Start) -> dict[str, str] | None:
    """The commits the ``HEAD`` reflog records as made in the work tree since the start, with the
    entry's kind; None when the reflog cannot tell (none, unreadable, or its start line is gone).
    """
    lines = repo.read_reflog()
    if lines is None:
        return None
    if start.reflog is None:
        if start.head is not None:
            return None
        since = lines
    else:
        at = next((index for index in range(len(lines) - 1, -1, -1) if lines[index] == start.reflog), None)
        if at is None:
            return None
        since = lines[at + 1 :]
    made = {}
    for line in since:
        refs, _, message = line.partition("\t")
        kind = message.partition(": ")[0]
        fields = refs.split(" ", 2)
        if kind in _MADE_HERE and len(fields) >= 2:
            made[fields[1]] = kind
    return made


def session_changes(session: Session, config: Config, start: Start) -> tuple[list[FileChange], set[str]]:
    """What the session changed since ``start`` (committed, staged, unstaged and untracked), less every
    change that touches a file the start left out or one past the snapshot's limits now. Only docs, code
    and definition files are staged; the others are compared by name, and come with the changes. Runs inside
    ``view``. Raises when git cannot say, so that the check is said unfinished rather than pass for a clean
    one.
    """
    from stack_intel import git_history

    unsaid = "git could not say what the session changed"
    listed = _worktree_changes(session.root)
    if listed is None:
        raise RuntimeError(unsaid)
    changed, untracked = listed
    staged, past, other = _select(session.root, config, {*changed, *untracked} - start.out)
    if not _stage(session.root, staged):
        raise RuntimeError(unsaid)
    found = git_history.changed_files(session.root, git_history.Scope("base", start.commit))
    if found is None:
        raise RuntimeError(unsaid)
    out = start.out | past
    return [change for change in found if not out.intersection(change.paths)], other


def _state_of(session: Session, config: Config, start: Start) -> tuple[list[FileChange], frozenset[str], str]:
    """``session_changes``, the paths of them no comparison reads, and which state of the changes that is."""
    changes, other = session_changes(session, config, start)
    unread = _unread(config, changes, other)
    return changes, unread, _changes_digest(session.root, start, changes, unread)


def _unread(config: Config, changes: Sequence[FileChange], other: set[str]) -> frozenset[str]:
    """The paths of ``changes`` among ``other`` whose text no comparison reads: a log or a database that
    something writes all the time would otherwise never leave the changes at rest.
    """
    from stack_intel import route_judgement
    from stack_intel.code_words import is_code_file
    from stack_intel.doc_impact import Relevance

    relevance = Relevance(config)
    compares = route_judgement.compares(config)
    return frozenset(
        path
        for change in changes
        for path in change.paths
        if path in other
        and not relevance.relevant(change)
        # A name a doc writes is looked for in every such file.
        and not is_code_file(path)
        and not (compares and route_judgement.compared_from(config, path))
    )


def _stamp(root: Path, path: str) -> list[int] | None:
    """The size and time of ``path``, None where there is none."""
    try:
        st = (root / path).lstat()
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _changes_digest(root: Path, start: Start, changes: Sequence[FileChange], unread: frozenset[str]) -> str:
    """Which state of the changes this is: an ``unread`` path by its status alone."""
    digest = hashlib.sha256(start.commit.encode())
    for change in changes:
        for path in change.paths:
            stamp = None if path in unread else _stamp(root, path)
            digest.update(json.dumps([change.status, path, stamp]).encode())
    return digest.hexdigest()


def _analyze(
    root: Path, config: Config, start: Start, changes: Sequence[FileChange], head: RuntimeHead | None = None
) -> ImpactReport:
    from stack_intel import doc_impact

    head = head or doc_impact.RuntimeHead(root, None)
    # The hooks print impacts and no limitation, so the analysis may focus on what the change can touch.
    return doc_impact.analyze(
        root,
        config,
        "base",
        "HEAD",
        head,
        changes=changes,
        broken_only=True,
        base_commit=start.commit,
        focus=True,
    )


def _in_scope(impacts: Iterable[Impact], start: Start) -> list[Impact]:
    return [impact for impact in impacts if impact.doc not in start.out]


def _key(impact: Impact) -> str:
    return f"{impact.doc}\x00{impact.kind}\x00{impact.text}"


def _occurrence_keys(impacts: Sequence[Impact]) -> list[str]:
    """A key per impact that tells apart the same text failing twice in one doc (its occurrence number),
    and stays when an edit above it moves its line.
    """
    seen: dict[str, int] = {}
    keys = []
    for impact in sorted(impacts, key=lambda i: (i.doc, i.line)):
        base = _key(impact)
        seen[base] = seen.get(base, 0) + 1
        keys.append(f"{base}\0{seen[base]}")
    return keys


def _finding(impact: Impact) -> str:
    from stack_intel.terminal import printable

    text = impact.text if impact.kind in ("route", "link") else f"`{impact.text}`"
    fix = impact.fix or "correct or remove the reference"
    return printable(f"- {impact.doc}:{impact.line}: {text} ({impact.cause}). Fix: {fix}")


def _fit(head: str, lines: Sequence[str], max_lines: int, max_chars: int, command: str) -> tuple[str, int]:
    """``head`` and the leading ``lines`` within ``max_lines`` lines and ``max_chars`` characters,
    with a line that gives the count left out and the ``command`` that lists them, when some are;
    and how many of ``lines`` it holds.
    """

    def more(count: int) -> str:
        return f"- … {count} more: `{command}` lists them"

    shown: list[str] = []
    for index, line in enumerate(lines):
        rest = len(lines) - index - 1
        tail = [more(rest)] if rest else []
        candidate = [head, *shown, line, *tail]
        if len(candidate) > max_lines or len("\n".join(candidate)) > max_chars:
            break
        shown.append(line)
    left = len(lines) - len(shown)
    text = "\n".join([head, *shown, *([more(left)] if left else [])])
    return text[:max_chars], len(shown)


def _context_reply(payload: Mapping[str, Any], event: str, text: str) -> dict[str, Any]:
    if event == "session-start":
        # Its payload has nothing that tells the clients apart: each takes its own key.
        inside = {"hookEventName": "SessionStart", "additionalContext": text}
        return {"hookSpecificOutput": inside, "additionalContext": text}
    tool_input = payload.get("tool_input")
    if not (isinstance(tool_input, dict) and "file_path" in tool_input):
        return {"additionalContext": text}
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


_PARTS = {"docs": "docs", "calls": "frontend calls"}
_WERE = {"docs": "these doc references were broken", "calls": "these frontend calls had no backend route"}
_LEFT = {"docs": "these doc references broken", "calls": "these frontend calls with no backend route"}


@dataclass(frozen=True)
class _Told:
    """What one reply says of one record. ``findings``: the parts whose findings it tells; ``whole``: it says
    all the record holds; ``events``: what the record's session notes once it is said; ``uncompared``: it says
    that something was not compared.
    """

    text: str
    findings: list[str]
    whole: bool
    events: list[list[Any]]
    uncompared: bool = False


def _files(changed: object) -> str | None:
    """The changed files a line names: two, and the number of the others."""
    from stack_intel.terminal import printable

    if not isinstance(changed, list):
        return None
    paths = [printable(str(path)) for path in cast("list[object]", changed)]
    shown = ", ".join(paths[:2])
    return f"{shown} and {len(paths) - 2} more" if len(paths) > 2 else shown


def _moment(at: float, *, today: bool) -> str:
    when = time.localtime(at)
    return time.strftime("%H:%M", when) if today else f"{when.tm_mday} {time.strftime('%b %H:%M', when)}"


def _say_record(
    root: Path, record: stop_record.Record, *, late: bool, mine: bool, current: bool, due: bool, heard: bool
) -> _Told | None:
    """What to say of a record. ``mine``: of this session; ``current``: and of its start as it is now;
    ``due``: the session may be told of its own unfinished check; ``heard``: the asking session was told that
    this other one's check left something uncompared.
    """
    header = record.header
    at = header["at"]
    if late:
        whose = "this session's start" if mine else "the start of an earlier session here"
        text = (
            f"stack-intel: there is no record of {whose}, so what it changed before {_moment(at, today=mine)} was not "
            f'compared. "{header["commands"]["docs"]}" checks the docs as they are now.'
        )
        return _Told(text, findings=[], whole=True, events=[])
    found = sorted(record.found, key=lambda part: part.part != "docs")
    blocks: list[str] = []
    events: list[list[Any]] = []
    for part in found:
        lines = str(part.text).partition("\n")[2]
        unsure = (
            f'Some may be fixed by now: "{header["commands"][part.part]}" says which stand. Fix each of those, '
            "or tell the user why it stays:"
        )
        if current:
            changed = any(_stamp(root, path) != was for path, was in part.files.items())
            head = (
                f"stack-intel: found when that turn ended, at {_moment(at, today=True)}, {_WERE[part.part]}. "
                f"{unsure if changed else 'Fix each, or tell the user why it stays:'}"
            )
        else:
            left = f"{_LEFT[part.part]}, as of {_moment(at, today=False)}"
            head = f"stack-intel: an earlier session here left {left}. {unsure}"
        blocks.append(f"{head}\n{lines}")
        events += part.events
    reasons = record.reasons
    names = {*record.unanswered, *(part.part for part in reasons)}
    uncompared = [name for name in ("docs", "calls") if name in names]
    whole, said = True, False
    if uncompared and header["changed"] != []:
        # Kept for whoever has not heard it.
        if heard or (current and not due):
            whole = False
        else:
            said = True
            blocks.append(_uncompared(header, uncompared, reasons, current=current))
            for part in reasons:
                events += part.events
            if current:
                events.append(["unfinished_told", True])
    if not blocks:
        return None
    return _Told("\n\n".join(blocks), [part.part for part in found], whole, events, said)


def _uncompared(
    header: Mapping[str, Any], parts: Sequence[str], reasons: Sequence[stop_record.Part], *, current: bool
) -> str:
    """One line: which changes were not compared, and what compares them."""
    files = _files(header["changed"])
    why = "; ".join(dict.fromkeys(str(part.unchecked) for part in reasons))
    why = f" ({why})" if why else ""
    commands = [f'"{header["commands"][name]}"' for name in parts]
    of = f": {files}" if files else ""
    if current:
        named = ", ".join(_PARTS[name] for name in parts)
        since = f"your changes up to {_moment(header['at'], today=True)}"
        if why:
            return f"stack-intel: {since} were not compared ({named}){of}{why}. Run {' and '.join(commands)}."
        return (
            f"stack-intel: the check of {since} did not finish, so {files or 'they'} were not compared yet "
            f"({named}). The Stop at the end of this turn compares them again; there is nothing to do now."
        )
    named = " and ".join(f"the {_PARTS[name]}" for name in parts)
    return (
        f"stack-intel: what an earlier session here changed up to {_moment(header['at'], today=False)} was not "
        f"compared with {named}{of}{why}. {' and '.join(commands)} {'do' if len(commands) > 1 else 'does'} it."
    )


def _tell_left(
    payload: Mapping[str, Any], event: str, session: Session, emit: Callable[[dict[str, Any]], None] | None
) -> dict[str, Any] | None:
    """Say what a check of this checkout found, or left uncompared, that nobody was told: at an edit of the
    agent's own, and as a session begins.
    """
    if _unread_reply(payload, event) or not session.checks.is_dir():
        return None
    with stop_record.telling(session.checks), stop_record.left(session.checks) as records:
        if not records:
            return None
        start = session.read_start()
        if start is not None and _moved(session.repo, start):
            start = None
        name = session.folder.name
        records.sort(key=lambda one: (one.record.header["session"] != name, -one.record.header["at"]))
        due = event == "session-start" or not session.events("unfinished_told", every_tree=True)
        said: list[tuple[stop_record.Left, _Told, bool]] = []
        more = 0
        for one in records:
            mine = one.record.header["session"] == name
            current = start is not None and one.path.stem == f"{name}-{start.commit[:12]}"
            late = one.path.stem.endswith("-late")
            heard = not mine and one.path.stem in session.events("uncompared_told", every_tree=True)
            told = _say_record(session.root, one.record, late=late, mine=mine, current=current, due=due, heard=heard)
            if told is None:
                continue
            if len(said) == LEFT_SAID:
                more += 1
                continue
            said.append((one, told, mine))
            due = due and (event == "session-start" or ["unfinished_told", True] not in told.events)
        if not said:
            return None
        text = "\n\n".join(told.text for _, told, _ in said)
        if more:
            text += f"\n\nstack-intel: {more} more such check{'s are' if more != 1 else ' is'} kept for later."
        out = _context_reply(payload, event, text)
        with _uninterrupted():
            if emit is not None:
                emit(out)
            for one, told, mine in said:
                # Another session's events are its own: it may still be running.
                for kind, value in told.events if mine else ():
                    session.append(kind, value)
                # Still running, it leaves the same at each turn's end: this one hears it once.
                if told.uncompared and not mine:
                    session.append("uncompared_told", one.path.stem)
                if told.whole:
                    one.told()
                else:
                    one.said(told.findings)
    return out


def _unread_reply(payload: Mapping[str, Any], event: str) -> bool:
    """Whether a line said now would be used up unread: a subagent's edit, and the launcher's run after a fetch
    (sent as a resume, its output thrown away).
    """
    return "agent_id" in payload or (
        event == "session-start" and payload.get("source") not in ("startup", "clear", "new")
    )


def _say_refused(
    payload: Mapping[str, Any], event: str, emit: Callable[[dict[str, Any]], None] | None
) -> dict[str, Any] | None:
    """Say once a session that the config is refused: every hook is silent then, which reads as checked and
    clean. A repository without the file gets nothing.
    """
    from stack_intel.config import CONFIG_REL, ConfigError, load_config
    from stack_intel.terminal import printable

    repo = None if _unread_reply(payload, event) else Repo.find(payload.get("cwd"))
    if repo is None or not (repo.root / CONFIG_REL).exists():
        return None
    session = Session.open(payload.get("session_id"), repo)
    if session is None or session.events("config_refused_told"):
        return None
    try:
        load_config(repo.root)
    except ConfigError as exc:
        why = printable(" ".join(str(exc).split()))
    else:
        return None
    text = f"stack-intel: nothing here is checked until the config is fixed: {why}"
    out = _context_reply(payload, event, text)
    with _uninterrupted():
        if emit is not None:
            emit(out)
        session.append("config_refused_told", True)
    return out


def post_edit(payload: dict[str, Any], config: Config, session: Session) -> dict[str, Any] | None:
    from stack_intel.code_paths import is_claim_file
    from stack_intel.definition_files import is_definition_file
    from stack_intel.doc_impact import Relevance, may_be_read, read_through
    from stack_intel.terminal import printable

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    # Claude Code's Write and Edit name the file `file_path`; the Copilot CLI tools the `Write|Edit`
    # matcher selects (`edit`, `create`, `str_replace_editor`) name it `path`, so the key also says
    # which harness asked and how to answer it. `str_replace_editor` also views a file, which is no
    # edit. Copilot's `apply_patch` names no path (they are inside the patch); Stop checks it.
    copilot = "file_path" not in tool_input
    if copilot and tool_input.get("command") == "view":
        return None
    file_path = tool_input.get("path" if copilot else "file_path")
    if not isinstance(file_path, str) or not file_path:
        return None
    rel = _relative(session.root, Path(str(payload.get("cwd"))), file_path)
    if rel is None:
        return None
    # Before what follows: a call may be read through a file that is neither code nor a doc.
    _read_after_edit(config, session.root, rel)
    relevance = Relevance(config)
    # An edit through a link changes the file it points at.
    written = {rel, _relative(session.root, session.root, os.path.realpath(session.root / rel)) or rel}
    checked = relevance.is_doc(rel) or relevance.is_code(rel) or is_claim_file(rel) or is_definition_file(rel)
    if not checked:
        read, unlisted = read_through(session.root, config, relevance, written)
        checked = not written.isdisjoint(read) or (unlisted is not None and any(map(may_be_read, written)))
    if not checked:
        if session.read_start() is None:
            session.never_started(config)
            session.record_start(config, replace=False)
        return None

    start = _current_start(session, config)
    # Against `HEAD` alone, what was uncommitted at the start would read as this edit's; Stop says what it includes.
    if start is None or start.head_only or rel in start.out:
        return None
    with view(session):
        changes, _ = session_changes(session, config, start)
        edited = [change for change in changes if written.intersection(change.paths)]
        if not edited:
            return None
        report = _analyze(session.root, config, start, edited)
    impacts = sorted(_in_scope(report.impacts, start), key=lambda i: (i.doc, i.line))
    reported = {key for value in session.events("reported") if isinstance(value, list) for key in value}
    new = [(impact, key) for impact, key in zip(impacts, _occurrence_keys(impacts), strict=True) if key not in reported]
    if not new:
        return None
    session.defer("reported", sorted(key for _, key in new))
    count = len(new)
    head = printable(f"stack-intel: this edit of {rel} broke {count} doc reference{'s' if count != 1 else ''}:")
    text, _ = _fit(
        head, [_finding(impact) for impact, _ in new], POST_EDIT_FINDINGS + 1, POST_EDIT_CHARS, _doc_impact(config)
    )
    return _context_reply(payload, "post-edit", text)


def _relative(root: Path, cwd: Path, file_path: str) -> str | None:
    """``file_path`` relative to ``root`` (both through their real paths), None outside it."""
    path = Path(file_path)
    if not path.is_absolute():
        path = cwd / path
    real_root = Path(os.path.realpath(root))
    real = Path(os.path.realpath(path.parent)) / path.name
    try:
        rel = real.relative_to(real_root)
    except ValueError:
        return None
    return rel.as_posix() if rel.parts and ".git" not in rel.parts[:1] else None


def _read_ahead(config: Config, root: Path) -> None:
    """Have both sides read before the first comparison, where calls are compared with routes."""
    from stack_intel import read_ahead, route_judgement

    if route_judgement.compares(config):
        read_ahead.start(root, backend=True)


def _read_after_edit(config: Config, root: Path, rel: str) -> None:
    """Have the state an edit left read before the Stop that compares it."""
    # `hook_calls` would load the comparison, which an edit does not run.
    from stack_intel import read_ahead, route_judgement

    # Only where Stop could not make the reading beside the rest of its work: elsewhere it costs nothing to wait.
    if (
        route_judgement.compares(config)
        and route_judgement.call_read_from(config, rel)
        and read_ahead.took(root) > GIVE_UP_S["stop"] / 2
    ):
        read_ahead.start(root, backend=False)


@nobody_asked()
def _check_stop(config: Config, session: Session, reached: Callable[[Path, str], None]) -> None:
    """Compare what the session changed since it started, the calls first and the docs second, into a record
    (``stop_record``). ``reached`` is told where the record is and which check's it is: once it is there, and
    after each part.
    """
    start = session.read_start()
    check, told = None, dict[str, set[str]]()
    began = False
    try:
        from stack_intel import doc_impact

        start = _current_start(session, config)
        if start is None:
            return
        name = f"{session.folder.name}-{start.commit[:12]}"
        path = session.checks / f"{name}.jsonl"
        with view(session):
            changes, unread, digest = _state_of(session, config, start)
            done = session.events("stop_digest")
            # The same changes as the last Stop that was told all of it.
            if done and done[-1] == digest:
                # Changed back to them: a record of another state is over.
                stop_record.forget(session.checks, name, digest)
                return
            # Held by the comparison alone, which frees it before a recheck builds the next.
            comparison = _Comparison(
                config, session, start, changes, unread, digest, doc_impact.RuntimeHead(session.root, None)
            )
            header = _record_header(
                config, session, start, calls=comparison.compares_calls, changes=changes, digest=digest
            )
            check = stop_record.begin(session.checks, name, header)
            began = True
            if check is not None:
                reached(path, check.id)
                told = comparison.run(check, lambda: reached(path, check.id))
    except Exception:
        # Until a record is begun, or found running, nothing else would say that these were not compared.
        if not began and start is not None:
            _leave_uncompared(config, session, start)
        raise
    if check is None:
        # A check of these changes runs, or left a finding nobody was told: that one is this Stop's.
        running = stop_record.read(path)
        if running is not None:
            reached(path, running.header["id"])
            stop_record.wait(session.checks, name)
        return
    comparison.recheck(check, told, lambda: reached(path, check.id))
    superseded = check.superseded()
    if check.close() and not superseded:
        session.append("stop_digest", digest)


def _leave_uncompared(config: Config, session: Session, start: Start) -> None:
    """A record that says the changes were not compared, where git cannot list them."""
    from stack_intel import route_judgement

    header = _record_header(config, session, start, calls=route_judgement.compares(config), changes=None, digest=None)
    check = stop_record.begin(session.checks, f"{session.folder.name}-{start.commit[:12]}", header)
    if check is not None:
        check.close()


def _record_header(
    config: Config,
    session: Session,
    start: Start | None,
    *,
    calls: bool,
    changes: Sequence[FileChange] | None,
    digest: str | None,
) -> dict[str, Any]:
    """The header of a check's record: whose it is, of which changes, and for each part it owes the command
    that compares it by hand.
    """
    run = _launcher(config)
    head = None if start is None else start.head
    since = "" if head is None else f" --base {head[:12]}"
    commands = {"calls": f"{run} route-check{since}"} if calls else {}
    commands["docs"] = f"{run} doc-impact{since}" if head is not None else f"{run} doc-check"
    return {
        "session": session.folder.name,
        "folder": str(session.folder),
        "at": time.time(),
        "head": head,
        "digest": digest,
        "changed": None if changes is None else sorted({path for change in changes for path in change.paths}),
        "commands": commands,
    }


@contextmanager
def _part_of_check() -> Generator[None]:
    """A part that fails stays unanswered in the record, and the next one runs."""
    try:
        yield
    except Exception:  # noqa: BLE001 -- as above
        if os.environ.get(DEBUG_ENV) == "1":
            traceback.print_exc()


def _among[T](found: Sequence[T], keys: Sequence[str], before: set[str] | None) -> list[T]:
    return [one for one, key in zip(found, keys, strict=True) if before is None or key in before]


@dataclass
class _Comparison:
    """One state of the changes a Stop compares. Each part gives what goes into the record, and the keys of
    all it found, so that a second comparison can keep what both found.
    """

    config: Config
    session: Session
    start: Start
    changes: list[FileChange]
    unread: frozenset[str]
    digest: str
    head: RuntimeHead

    @property
    def compares_calls(self) -> bool:
        from stack_intel import hook_calls

        return hook_calls.applies(self.config, self.changes)

    def run(self, check: stop_record.Check, answered: Callable[[], None]) -> dict[str, set[str]]:
        """Answer the parts in turn, while no newer check has the record; the keys of what each found."""
        from stack_intel import hook_calls, read_ahead

        # A frontend that changed takes longest to read, and the reader keeps what it read if this run ends.
        reading = None
        if self.compares_calls and hook_calls.reads_frontend(self.config, self.changes):
            reading = read_ahead.start(self.session.root, backend=False, awaited=True)
        # Where neither side changed no call can be lost, so what was told of one is over.
        if not self.compares_calls and not check.superseded():
            self.session.append("blocked_calls", [])
        found: dict[str, set[str]] = {}
        for part in ("calls", "docs") if self.compares_calls else ("docs",):
            if check.superseded():
                break
            with _part_of_check():
                if part == "calls" and reading is not None:
                    reading.wait()
                found[part] = self.answer(check, part, None)
            answered()
        return found

    def recheck(self, check: stop_record.Check, found: Mapping[str, set[str]], answered: Callable[[], None]) -> None:
        """Where something was found and the tree has changed since, compare those parts once more and keep
        what both comparisons found: a finding the session fixed meanwhile is gone, and one it made since is
        an edit half made, which the Stop of the turn under way finds.
        """
        from stack_intel import doc_impact

        record = check.record()
        untold = [part.part for part in record.found] if record is not None else []
        if not untold or check.superseded():
            return
        with view(self.session):
            changes, unread, digest = _state_of(self.session, self.config, self.start)
            # Moved off its start, the session has nothing to compare with.
            if digest == self.digest or _moved(self.session.repo, self.start):
                return
            self.changes, self.unread, self.digest = changes, unread, digest
            # The first analysis is freed before the second is built, so that the worker never holds both.
            self.head = doc_impact.RuntimeHead(self.session.root, None)
            gc.collect()
            for part in untold:
                with _part_of_check():
                    self.answer(check, part, found[part])
                answered()

    def answer(self, check: stop_record.Check, part: str, before: set[str] | None) -> set[str]:
        compare = self._calls if part == "calls" else self._docs
        text, events, unchecked, named, keys = compare(before)
        files = sorted({*named, *(path for change in self.changes for path in change.paths)} - self.unread)
        stamps = {path: _stamp(self.session.root, path) for path in files}
        clean = text is None and unchecked is None
        kept: list[list[Any]] = [] if clean else [list(event) for event in events]
        check.answer(stop_record.Part(part, text, kept, unchecked, self.digest, stamps))
        # With nothing to tell there is nothing to wait for.
        if clean and not check.superseded():
            for kind, value in events:
                self.session.append(kind, value)
        return keys

    def _calls(self, before: set[str] | None) -> _Answer:
        from stack_intel import hook_calls

        found = hook_calls.compare(
            self.session.root,
            self.config,
            self.start.commit,
            self.start.out,
            self.changes,
            self.head.runtime,
        )
        keys = _call_keys(found.calls)
        found = replace(found, calls=tuple(_among(found.calls, keys, before)))
        text, events, unchecked = _calls_block(self.config, self.session, self.start, found)
        return text, events, unchecked, [call.file for call in found.calls], set(keys)

    def _docs(self, before: set[str] | None) -> _Answer:
        report = None
        if self.changes:
            report = _analyze(self.session.root, self.config, self.start, self.changes, self.head)
        broken = sorted(_in_scope(report.impacts if report else (), self.start), key=lambda i: (i.doc, i.line))
        keys = _occurrence_keys(broken)
        broken = _among(broken, keys, before)
        unchecked = _failed(report)
        text, events = _docs_block(self.config, self.session, self.start, broken, failed=unchecked is not None)
        return text, events, unchecked, [impact.doc for impact in broken], set(keys)


def _stop(config: Config, session: Session, emit: Callable[[dict[str, Any]], None] | None) -> dict[str, Any] | None:
    """The check and then its reply, in this process."""
    reached: list[tuple[Path, str]] = []
    _check_stop(config, session, lambda path, ident: reached.append((path, ident)))
    return _tell_stop(*reached[-1], emit, ended=True) if reached else None


def _tell_stop(
    path: Path, ident: str, emit: Callable[[dict[str, Any]], None] | None, *, ended: bool, digest: str | None = None
) -> dict[str, Any] | None:
    """What a Stop says of the check ``ident``'s record at ``path``: each finished part that found something
    and was not told, with ``digest``, only of those compared at it. Nothing where a newer check has the record.
    """
    running = stop_record.read(path)
    if running is None or running.header["id"] != ident:
        return None
    # A worker that ``ended`` may not have freed the record yet.
    if ended:
        stop_record.wait(path.parent, path.stem)
    with stop_record.telling(path.parent), stop_record.taken(path) as left:
        record = left.record if left is not None else stop_record.read(path)
        if record is None or record.header["id"] != ident:
            return None
        found = [part for part in record.found if digest is None or part.digest == digest]
        if not found:
            return None
        found.sort(key=lambda part: part.part != "docs")
        out = {"decision": "block", "reason": "\n\n".join(cast("str", part.text) for part in found)}
        folder, tree = Path(record.header["folder"]), path.parent.name
        with _uninterrupted():
            if emit is not None:
                emit(out)
            for part in found:
                for kind, value in part.events:
                    _append_event(folder, tree, kind, value)
            names = [part.part for part in found]
            if left is None:
                stop_record.say(path, ident, names)
            elif left.said(names):
                _append_event(folder, tree, "stop_digest", record.header["digest"])
    return out


@contextmanager
def _scratch(session: Session) -> Generator[None]:
    """Make the block's temporary files in the session's folder. A run ended at its limit removes none, and
    removing a copy of a large base would hold its reply past the hook's timeout: the next comparison and the
    session's end of life do.
    """
    folder = session.folder / "scratch"
    with suppress(OSError):
        for left in folder.iterdir():
            if left.stat().st_mtime < time.time() - SCRATCH_S:
                shutil.rmtree(left, ignore_errors=True)
    folder.mkdir(parents=True, exist_ok=True)
    before, tempfile.tempdir = tempfile.tempdir, str(folder)
    try:
        yield
    finally:
        tempfile.tempdir = before


def _failed(report: ImpactReport | None) -> str | None:
    """Why a part of the analysis did not run, None where all of it did."""
    from stack_intel.terminal import printable

    notes = report.limitations if report is not None else ()
    for note in notes:
        if note.get("kind") == "analysis_unavailable":
            return printable(str(note.get("message") or "a part of the analysis failed").rstrip("."))
    return None


def _docs_block(
    config: Config, session: Session, start: Start, broken: Sequence[Impact], *, failed: bool
) -> tuple[str | None, list[tuple[str, object]]]:
    """What a Stop says of the docs, and what the session records once it is said."""
    blocked = session.events("blocked")
    before = cast("dict[str, list[int]]", blocked[-1]) if blocked and isinstance(blocked[-1], dict) else {}
    new, told = _untold(broken, before)
    # A part of the analysis that failed finds nothing, so what was told there stays told.
    record = before | told if failed else told
    if not new:
        return None, [("blocked", record)]
    command = _doc_impact(config, start.head or "HEAD")
    reason, shown = _block_reason(new, command, start)
    # Only what the reason names is told: the rest comes at a later Stop.
    for impact in new[: max(shown, 1)]:
        record[_key(impact)][0] += 1
    return reason, [("blocked", record)]


def _call_keys(calls: Sequence[Call]) -> list[str]:
    """Numbered, so that two calls of one path in a file are told apart, and an edit above moves neither."""
    seen: Counter[str] = Counter()
    keys = []
    for call in calls:
        key = f"{call.cls}\0{call.method} {call.path}\0{call.file}\0{call.function}"
        seen[key] += 1
        keys.append(f"{key}\0{seen[key]}")
    return keys


def _calls_block(
    config: Config, session: Session, start: Start, found: Found
) -> tuple[str | None, list[tuple[str, object]], str | None]:
    """What a Stop says of the frontend calls, what the session records once it is said, and why they were
    not compared, unless the session was told that.
    """
    from stack_intel.terminal import printable

    if found.unchecked is not None:
        if session.events("calls_unchecked_told", every_tree=True):
            return None, [], None
        return None, [("calls_unchecked_told", True)], printable(found.unchecked.rstrip("."))
    before = session.events("blocked_calls")
    told = set(before[-1]) if before and isinstance(before[-1], list) else set()
    keys = _call_keys(found.calls)
    new = [(call, key) for call, key in zip(found.calls, keys, strict=True) if key not in told]
    kept = told & set(keys)
    if not new:
        return None, [("blocked_calls", sorted(kept))], None
    command = f"{_launcher(config)} route-check" + (f" --base {start.head[:12]}" if start.head is not None else "")
    head = (
        f"stack-intel: {_since(start)} left {len(new)} frontend call{'s' if len(new) != 1 else ''} with no "
        "backend route. Fix each, or tell the user why it stays:"
    )
    lines = [printable(f"- {c.method} {c.path}  {c.file}:{c.line}: {c.detail}") for c, _ in new]
    text, shown = _fit(head, lines, STOP_LINES, STOP_CHARS, command)
    return text, [("blocked_calls", sorted(kept | {key for _, key in new[: max(shown, 1)]}))], None


def _untold(broken: Sequence[Impact], before: Mapping[str, list[int]]) -> tuple[list[Impact], dict[str, list[int]]]:
    """The findings of ``broken`` not yet sent back, and for each text how many were sent and how many
    failed. A text that fails fewer times than before lost ones that were sent, not ones still to send.
    """
    record: dict[str, list[int]] = {}
    for impact in broken:
        record.setdefault(_key(impact), [0, 0])[1] += 1
    for key, counts in record.items():
        sent, failing = before.get(key, (0, 0))
        counts[0] = max(0, sent - max(0, failing - counts[1]))
    skip = {key: sent for key, (sent, _) in record.items()}
    new: list[Impact] = []
    for impact in broken:
        key = _key(impact)
        if skip[key]:
            skip[key] -= 1
        else:
            new.append(impact)
    return new, record


def _launcher(config: Config) -> str:
    """How a text runs stack-intel: the config's launcher, as a next step runs it."""
    from stack_intel import agent_card, launcher

    return launcher.current(agent_card.launcher_of(config))


def _doc_impact(config: Config, since: str | None = None) -> str:
    return f"{_launcher(config)} doc-impact" + (f" --base {since[:12]}" if since is not None else "")


def _since(start: Start) -> str:
    since = "the changes of this session"
    if start.head_only:
        since = (
            "the changes since stack-intel first checked this session, with what was not committed then,"
            if start.late
            else "the changes since this session started, with what was not committed then (its start was cut short),"
        )
    return since


def _block_reason(broken: Sequence[Impact], command: str, start: Start) -> tuple[str, int]:
    head = (
        f"stack-intel: {_since(start)} broke {len(broken)} doc reference"
        f"{'s' if len(broken) != 1 else ''}. Fix each, or tell the user why it stays:"
    )
    return _fit(head, [_finding(impact) for impact in broken], STOP_LINES, STOP_CHARS, command)


def route_context(payload: dict[str, Any], root: Path, config: Config) -> dict[str, Any] | None:
    if config.missing("backend", "frontend.clients"):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    field_name = {"Grep": "pattern", "Bash": "command"}.get(str(payload.get("tool_name")))
    text = tool_input.get(field_name) if field_name else None
    if not isinstance(text, str):
        return None
    paths = route_paths(text)
    if not paths:
        return None
    from stack_intel import presenters, queries
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.config import ConfigFile
    from stack_intel.terminal import printable

    data = AnalysisRuntime(root, ConfigFile.locate(root), []).get_routes()
    blocks = []
    for path in paths:
        result = queries.route_match(data, path=path, handler=None, frontend_func=None, match="exact", limit=3)
        if isinstance(result, queries.RouteMatches):
            blocks.append(presenters.route_match(result, budget=ROUTE_CHARS).text)
    if not blocks:
        return None
    lines = ["stack-intel route_match:", *(line for block in blocks for line in block.splitlines())]
    text = "\n".join(printable(line) for line in lines)[:ROUTE_CHARS]
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}


def route_paths(text: str) -> list[str]:
    """The URL paths a search names, regex escapes removed, at most three."""
    found: list[str] = []
    for match in _ROUTE_PATH_RE.finditer(text.replace("\\", "")):
        path = match.group(0).rstrip(".")
        literals = [s for s in path.split("/") if s and not s.startswith(("{", ":"))]
        if (len(path.split("/")) > 2 or any(len(s) >= 3 for s in literals)) and path not in found:
            found.append(path)
    return found[:3]
