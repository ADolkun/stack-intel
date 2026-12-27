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
  or not, made by any tool. A ``broken`` reference sends the turn back
  (``decision: block``), once for each; anything less certain says nothing. A
  session that no ``session-start`` recorded a start for is sent back once
  instead, to run ``doc-check``.
- ``route-context --experimental`` (PreToolUse on Grep and ``rg``) adds the
  handler and the frontend call sites of a route path the search names.

A check of ``post-edit`` or ``stop`` that does not finish (its time limit, or an
error) says so, once per session, with the ``doc-impact`` command that does the
same check without a limit. The next Stop analyzes the same changes again.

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
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from stack_intel.process_group import KILL_S, end_group
from stack_intel.reading_turns import nobody_asked

if TYPE_CHECKING:
    from stack_intel.config import Config
    from stack_intel.doc_impact import Impact, ImpactReport, RuntimeHead
    from stack_intel.git_history import FileChange
    from stack_intel.hook_calls import Found

NEEDS_CONFIG = False
DEBUG_ENV = "STACK_INTEL_HOOK_DEBUG"

# Wall-clock seconds after which a run gives up, under the `timeout` the
# documented settings give each hook.
GIVE_UP_S = {"session-start": 2.0, "post-edit": 5.0, "stop": 8.0, "route-context": 2.0}
# However long a reading takes, Stop waits for one of the same changes no more often than this.
STOP_CUTS = 4
GRACE_S = 0.5

POST_EDIT_FINDINGS = 5
POST_EDIT_CHARS = 1_200
STOP_LINES = 8
STOP_CHARS = 1_500
ROUTE_CHARS = 600
SESSION_DAYS = 7
SCRATCH_S = 60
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


def run(args: argparse.Namespace, _context: object) -> int:
    event: str = args.subcommand
    os.environ.update(_git_settings(os.environ))
    _watch(GIVE_UP_S[event], lambda: _serve(event, experimental=args.experimental))
    return 0


def _serve(event: str, *, experimental: bool) -> None:
    debug = os.environ.get(DEBUG_ENV) == "1"
    err = sys.stderr
    if not debug:
        sys.stderr = io.StringIO()
    try:
        payload = json.loads(sys.stdin.buffer.read() or b"{}")
        if isinstance(payload, dict):
            respond(event, payload, experimental=experimental, emit=_print)
    except Exception:  # noqa: BLE001 -- a hook must never fail the agent's tool call
        if debug:
            traceback.print_exc(file=err)
    finally:
        sys.stderr = err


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


# Where a run tells the process that watches it what to print if it is cut, and that it has replied.
_notes: int | None = None


def _note(value: Mapping[str, object]) -> None:
    if _notes is not None:
        os.write(_notes, (json.dumps(value, ensure_ascii=True) + "\n").encode("ascii"))


def _if_cut(
    session: Session, config: Config, event: str, start: Start | None, *, copilot: bool = False, calls: bool = False
) -> None:
    """Have the check said unfinished if this run ends without a reply, unless the session was told once
    already, or with ``calls``, was not yet told that calls went uncompared. The text is built only then:
    its launcher costs imports every edit would pay.
    """
    told = "calls_unchecked_told" if calls else "unfinished_told"
    if start is not None and not session.events(told, every_tree=True):
        launcher = config.agents.launcher if config.agents is not None else None
        _note(
            {
                "folder": str(session.folder),
                "tree": session.tree,
                "event": event,
                "copilot": copilot,
                "calls": calls,
                "since": start.head,
                "launcher": launcher,
            }
        )


def _unfinished_reply(note: Mapping[str, Any]) -> dict[str, Any]:
    from stack_intel import agent_card, launcher

    run = launcher.current(note["launcher"] or agent_card.DEFAULT_LAUNCHER)
    since = note["since"]
    command = f"{run} doc-impact --base {since[:12]}" if since is not None else f"{run} doc-check"
    post_edit = note["event"] == "post-edit"
    text = (
        f"stack-intel: the docs check of {'this edit' if post_edit else 'the changes of this session'} did not "
        "finish within the hook's limits, so it says nothing either way. "
        f"Run `{command}` once your edits are in, and fix what this session broke or tell the user: "
        "the list can hold what was broken before. "
        "This is said once: later checks can end the same way."
    )
    if note.get("calls"):
        # Against the session's start: what it committed differs from HEAD no more.
        against = f" --base {since[:12]}" if since is not None else ""
        text += f" The frontend calls were not compared with the routes either: run `{run} route-check{against}`."
    if not post_edit:
        return {"decision": "block", "reason": text}
    if note["copilot"]:
        return {"additionalContext": text}
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def _say_unfinished(notes: int) -> None:
    """Print what the run that wrote ``notes`` left to say, when it ended with no reply decided."""
    data = b""
    os.set_blocking(notes, False)
    with suppress(BlockingIOError):
        while chunk := os.read(notes, 65_536):
            data += chunk
    lines = [json.loads(line) for line in data.split(b"\n")[:-1]]
    if not lines or any("decided" in line for line in lines):
        return
    cut = lines[-1]
    if "kept" in cut:
        _print_kept(Path(cut["kept"]))
        return
    try:
        _append_event(Path(cut["folder"]), cut["tree"], "unfinished_told", value=True)
        if cut.get("calls"):
            _append_event(Path(cut["folder"]), cut["tree"], "calls_unchecked_told", value=True)
    except OSError:
        # Unrecorded, the note would send every Stop back, without end.
        return
    _print(_unfinished_reply(cut))


def _keep_if_cut(session: Session, reason: str | None, records: Sequence[tuple[str, object]]) -> None:
    """From here a run that ends without a reply prints ``reason`` and records ``records``. In a file: the
    pipe a note goes through holds less than a reply's records can be.
    """
    if _notes is None:
        return
    session.folder.mkdir(parents=True, exist_ok=True)
    path = session.folder / f"kept-{session.tree}.json"
    # Replaced whole: a second write must not leave half a reply where the first one's path leads.
    written = path.with_suffix(f".{os.getpid()}")
    written.write_text(json.dumps({"tree": session.tree, "reason": reason, "records": records}), encoding="utf-8")
    written.replace(path)
    _note({"kept": str(path)})


def _print_kept(path: Path) -> None:
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        for kind, value in kept["records"]:
            _append_event(path.parent, kept["tree"], kind, value)
    except OSError:
        return
    if kept["reason"] is not None:
        _print({"decision": "block", "reason": kept["reason"]})


def _watch(seconds: float, work: Callable[[], None]) -> None:
    """Run ``work`` in a child process, in a process group of its own, and end that group (SIGTERM,
    then SIGKILL) if it runs past ``seconds`` or this process is sent SIGTERM, SIGHUP or SIGINT. This
    process never kills itself, so a shell running it has no killed process to report.

    The group also ends when this process does, SIGKILL included: the child's lifeline thread reads a
    pipe only this process writes to, and kills the group when it closes. A child stuck in one call
    that holds the GIL, where that thread cannot run, is ended by its alarm (and runs no git then).
    Without ``fork`` (Windows) the run only exits at ``seconds``. A run that ends without a reply,
    whatever ended it but a signal to this process, gets what it noted printed (``_if_cut``).
    """
    global _notes  # noqa: PLW0603 -- one run a process
    said, say = os.pipe()
    if not hasattr(os, "fork"):
        _notes = say

        def give_up() -> None:
            _say_unfinished(said)
            os._exit(0)

        timer = threading.Timer(seconds, give_up)
        timer.daemon = True
        timer.start()
        work()
        timer.cancel()
        _say_unfinished(said)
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
            os.close(said)
            _notes = say
            os.setpgid(0, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.alarm(math.ceil(seconds) + 2)
            # This thread and the lifeline's keep SIGTERM blocked, so the kernel delivers it to the work's
            # thread, where `_uninterrupted` can hold it back; on any other thread it would end the run.
            signal.pthread_sigmask(signal.SIG_SETMASK, before | {signal.SIGTERM})
            threading.Thread(target=_end_with_parent, args=(lifeline,), daemon=True).start()
            if os.environ.get(DEBUG_ENV) != "1":
                os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
            # The process ends with its reply, so a collection frees nothing anyone waits for.
            gc.disable()
            worker = threading.Thread(target=_work_as_awaited, args=(work,))
            worker.start()
            # A SIGTERM that arrives while the work holds it back stays on this thread on macOS and never
            # reaches the work's, so this thread ends the run itself once the block is done.
            while worker.is_alive():
                worker.join(0.01)
                if signal.SIGTERM in signal.sigpending():
                    with _replying:
                        os._exit(0)
            # `os._exit` skips the store's atexit flush. The reply is already written, and a flush cut
            # short by the parent's limit rolls back.
            fact_store = sys.modules.get("stack_intel.fact_store")
            if fact_store is not None:
                with suppress(Exception):
                    fact_store.close_shared()
        finally:
            os._exit(0)
    os.close(held)
    os.close(lifeline)
    os.close(say)
    # Both set the group, so it exists whichever runs first.
    with suppress(OSError):
        os.setpgid(child, child)

    def forward(_signum: int, _frame: object) -> None:
        for sig in _FORWARDED:
            signal.signal(sig, signal.SIG_IGN)
        _end_group(child)
        os._exit(0)

    # CPython runs a handler between bytecodes: a signal that lands just before `select`'s system call would have
    # `forward` run only once that wait ends by itself. The C handler writes to `wake` at once, which ends it.
    woken, wake = os.pipe()
    os.set_blocking(wake, False)
    signal.set_wakeup_fd(wake)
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
    _say_unfinished(said)


_FORWARDED = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT) if os.name != "nt" else ()
_replying = threading.Lock()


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
    repo = Repo.find(payload.get("cwd"))
    if repo is None:
        return None
    config = _config(repo.root)
    if config is None:
        return None
    out = None
    session = None
    if event == "route-context":
        out = route_context(payload, repo.root, config) if experimental else None
    else:
        session = Session.open(payload.get("session_id"), repo)
    if session is not None:
        if event == "session-start":
            session.start(config, payload.get("source"))
            _read_ahead(config, session.root)
        elif event == "post-edit":
            out = post_edit(payload, config, session)
        elif event == "stop":
            out = stop(config, session)
    with _uninterrupted():
        _note({"decided": True})
        if out is not None and emit is not None:
            emit(out)
        if session is not None:
            session.flush()
    if session is not None and session.start_after_reply:
        # After the reply: a run cut here loses the snapshot, not what it had to say.
        session.record_in_two_steps(config, late=True)
    return out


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
                self.never_started()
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

    def never_started(self) -> bool:
        """Whether no work tree has a start, noted so that Stop says the session was not checked."""
        if any(self.folder.glob("start-*.json")):
            return False
        self.append("unchecked", True)
        return True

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
    scratch = Path(tempfile.mkdtemp(prefix="stack-intel-hook-"))
    try:
        index = scratch / "index"
        with suppress(FileNotFoundError):
            # No newer than the original, or git trusts the stat of a file changed in the second it was staged.
            # Read before the copy: too old only makes git read more.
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
        session.never_started()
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


def session_changes(session: Session, config: Config, start: Start) -> list[FileChange]:
    """What the session changed since ``start`` (committed, staged, unstaged and untracked), less every
    change that touches a file the start left out or one past the snapshot's limits now. Only docs, code
    and definition files are staged; the others are compared by name. Runs inside ``view``. Raises when
    git cannot say, so that the check is said unfinished rather than pass for a clean one.
    """
    from stack_intel import git_history

    unsaid = "git could not say what the session changed"
    listed = _worktree_changes(session.root)
    if listed is None:
        raise RuntimeError(unsaid)
    changed, untracked = listed
    staged, past, _ = _select(session.root, config, {*changed, *untracked} - start.out)
    if not _stage(session.root, staged):
        raise RuntimeError(unsaid)
    found = git_history.changed_files(session.root, git_history.Scope("base", start.commit))
    if found is None:
        raise RuntimeError(unsaid)
    out = start.out | past
    return [change for change in found if not out.intersection(change.paths)]


def _changes_digest(root: Path, start: Start, changes: Sequence[FileChange]) -> str:
    digest = hashlib.sha256(start.commit.encode())
    for change in changes:
        for path in change.paths:
            try:
                st = (root / path).lstat()
                stamp = [st.st_size, st.st_mtime_ns]
            except OSError:
                stamp = None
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
            session.never_started()
            session.record_start(config, replace=False)
        return None

    _if_cut(session, config, "post-edit", session.read_start(), copilot=copilot)
    start = _current_start(session, config)
    # Against `HEAD` alone, what was uncommitted at the start would read as this edit's; Stop says what it includes.
    if start is None or start.head_only or rel in start.out:
        return None
    with view(session):
        changes = session_changes(session, config, start)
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
    if copilot:
        return {"additionalContext": text}
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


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


def stop(config: Config, session: Session) -> dict[str, Any] | None:
    session.never_started()
    if session.events("unchecked", every_tree=True) and not session.events("unchecked_told", every_tree=True):
        session.defer("unchecked_told", value=True)
        # What the session does about this is checked: a start taken now, unless an edit took one.
        session.start_after_reply = session.read_start() is None
        return {"decision": "block", "reason": _unchecked_reason(config)}
    _if_cut(session, config, "stop", session.read_start())
    start = _current_start(session, config)
    if start is None:
        return None
    with view(session):
        changes = session_changes(session, config, start)
        digest = _changes_digest(session.root, start, changes)
        done = session.events("stop_digest")
        # The same changes as the last Stop that finished.
        if done and done[-1] == digest:
            return None
        from stack_intel import doc_impact, hook_calls, read_ahead

        compared = hook_calls.applies(config, changes)
        if compared:
            _if_cut(session, config, "stop", session.read_start(), calls=True)
        # Beside the docs check, and on after a cut: a frontend that changed takes longest to read.
        reading = None
        if compared and hook_calls.reads_frontend(config, changes):
            reading = read_ahead.start(session.root, backend=False, awaited=True)
        head = doc_impact.RuntimeHead(session.root, None)
        report = _analyze(session.root, config, start, changes, head) if changes else None
        docs, records = _docs_block(config, session, start, report)
        # A part of the analysis that failed found nothing: the next Stop of these changes looks again.
        failed = _failed(report)
        finished = [] if failed else [("stop_digest", digest)]
        found = hook_calls.Found()
        if compared:
            unfinished = hook_calls.Found(unchecked="the comparison did not finish")
            calls, unsaid = _calls_block(config, session, start, unfinished)
            # The first cut leaves a reading behind for the next Stop to find. After a second of the same
            # changes, the next would only wait out the limit again, unless the reading was still to come.
            cuts = session.events("stop_cut").count(digest)
            said_cut = _joined(docs, calls)
            last = cuts >= STOP_CUTS - 1 or (cuts > 0 and reading is None)
            done_at_cut = "stop_digest" if last else "stop_cut"
            _keep_if_cut(session, said_cut, [(done_at_cut, digest), *records, *unsaid])
            if reading is not None and reading.wait() == 0 and cuts > 0 and not failed:
                _keep_if_cut(session, said_cut, [("stop_digest", digest), *records, *unsaid])
            with _scratch(session):
                found = hook_calls.compare(session.root, config, start.commit, start.out, changes, head.runtime)
    calls, said = _calls_block(config, session, start, found)
    for kind, value in [*finished, *records, *said]:
        session.defer(kind, value)
    reason = _joined(docs, calls)
    return None if reason is None else {"decision": "block", "reason": reason}


@contextmanager
def _scratch(session: Session) -> Generator[None]:
    """Make the block's temporary files in the session's folder. A run ended at its limit removes none, and
    removing a copy of a large base would hold its reply past the hook's timeout: the next comparison and the
    session's end of life do.
    """
    folder = session.folder / "scratch"
    with suppress(OSError):
        for left in folder.iterdir():
            # No run lasts this long, so no run is using it.
            if left.stat().st_mtime < time.time() - SCRATCH_S:
                shutil.rmtree(left, ignore_errors=True)
    folder.mkdir(parents=True, exist_ok=True)
    before, tempfile.tempdir = tempfile.tempdir, str(folder)
    try:
        yield
    finally:
        tempfile.tempdir = before


def _joined(*parts: str | None) -> str | None:
    return "\n\n".join(part for part in parts if part is not None) or None


def _failed(report: ImpactReport | None) -> bool:
    return report is not None and any(note.get("kind") == "analysis_unavailable" for note in report.limitations)


def _docs_block(
    config: Config, session: Session, start: Start, report: ImpactReport | None
) -> tuple[str | None, list[tuple[str, object]]]:
    """What a Stop says of the docs, and what the session records once it is said."""
    broken = sorted(_in_scope(report.impacts if report else (), start), key=lambda i: (i.doc, i.line))
    blocked = session.events("blocked")
    before = cast("dict[str, list[int]]", blocked[-1]) if blocked and isinstance(blocked[-1], dict) else {}
    new, told = _untold(broken, before)
    # A part of the analysis that failed finds nothing, so what was told there stays told.
    record = before | told if _failed(report) else told
    if not new:
        return None, [("blocked", record)]
    command = _doc_impact(config, start.head or "HEAD")
    reason, shown = _block_reason(new, command, start)
    # Only what the reason names is told: the rest comes at a later Stop.
    for impact in new[: max(shown, 1)]:
        record[_key(impact)][0] += 1
    return reason, [("blocked", record)]


def _calls_block(
    config: Config, session: Session, start: Start, found: Found
) -> tuple[str | None, list[tuple[str, object]]]:
    """What a Stop says of the frontend calls, and what the session records once it is said."""
    from stack_intel.terminal import printable

    command = f"{_launcher(config)} route-check" + (f" --base {start.head[:12]}" if start.head is not None else "")
    if found.unchecked is not None:
        if session.events("calls_unchecked_told", every_tree=True):
            return None, []
        text = (
            "stack-intel: the frontend calls were not checked against the backend routes "
            f"({found.unchecked.rstrip('.')}), so this says nothing either way about them. "
            f"Run `{command}` once your edits are in, and fix what this session broke or tell the user. "
            "This is said once: later checks can end the same way."
        )
        return printable(text), [("calls_unchecked_told", True)]
    before = session.events("blocked_calls")
    told = set(before[-1]) if before and isinstance(before[-1], list) else set()
    # Numbered, so that two calls of one path in a file are told apart, and an edit above moves neither.
    seen: Counter[str] = Counter()
    keys = []
    for call in found.calls:
        key = f"{call.cls}\0{call.method} {call.path}\0{call.file}\0{call.function}"
        seen[key] += 1
        keys.append(f"{key}\0{seen[key]}")
    new = [(call, key) for call, key in zip(found.calls, keys, strict=True) if key not in told]
    kept = told & set(keys)
    if not new:
        return None, [("blocked_calls", sorted(kept))]
    head = (
        f"stack-intel: {_since(start)} left {len(new)} frontend call{'s' if len(new) != 1 else ''} with no "
        "backend route. Fix each, or tell the user why it stays:"
    )
    lines = [printable(f"- {c.method} {c.path}  {c.file}:{c.line}: {c.detail}") for c, _ in new]
    text, shown = _fit(head, lines, STOP_LINES, STOP_CHARS, command)
    return text, [("blocked_calls", sorted(kept | {key for _, key in new[: max(shown, 1)]}))]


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


def _unchecked_reason(config: Config) -> str:
    from stack_intel import route_judgement

    calls = ""
    if route_judgement.compares(config):
        calls = (
            " Its frontend calls were not compared with the backend routes either: run "
            f"`{_launcher(config)} route-check --base <the commit this session started from>`."
        )
    return (
        "stack-intel: there is no record of this session's start, so some of what it changed may not have been checked. "
        f"Run `{_launcher(config)} doc-check` to check the docs as they are now, "
        f"and fix what this session broke or tell the user.{calls}"
    )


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
