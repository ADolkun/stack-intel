"""``stack-intel hook``: the Claude Code hook entry points.

Each reads the hook's JSON from standard input and prints nothing, or one JSON
object Claude Code reads:

- ``session-start`` records the session baseline: ``HEAD`` and the state of
  the paths already changed, so that what the session changes can be told
  apart from the work it started on. It prints nothing.
- ``post-edit`` (PostToolUse on Write and Edit) reports, as
  ``additionalContext``, the doc references the edited file broke since the
  baseline, each once per session.
- ``stop`` (Stop) checks what the session changed since its baseline, committed
  or not, made by any tool. A ``broken`` reference sends the turn back once per
  finding set (``decision: block``); a ``changed`` one is one line to the user
  (``systemMessage``).
- ``route-context --experimental`` (PreToolUse on Grep and ``rg``) adds the
  handler and the frontend call sites of a route path the search names.

The analysis root is the git work tree of the hook's ``cwd``, which follows
Claude into a worktree; ``CLAUDE_PROJECT_DIR`` does not. A repository without a
stack-intel config gets nothing.

A hook never fails a session: every error ends in exit 0 with nothing printed
(``STACK_INTEL_HOOK_DEBUG=1`` prints it to standard error), and a run that
reaches its ``GIVE_UP_S`` kills the git processes it started and exits 0
silently. The TypeScript helper runs in a session of its own and ends with
this process (``ts_bridge.PARENT_PID_ENV``).

Session state lives in ``<cache dir>/hooks/<session_id>/``: one baseline per
work tree, created once, and ``events.jsonl``, appended one line per write so
concurrent hooks lose nothing. Folders older than ``SESSION_DAYS`` are deleted
at session start.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import sys
import threading
import time
import traceback
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from stack_intel.config import Config
    from stack_intel.doc_impact import Impact
    from stack_intel.git_history import FileChange

NEEDS_CONFIG = False
DEBUG_ENV = "STACK_INTEL_HOOK_DEBUG"

# Wall-clock seconds after which a run gives up silently, under the `timeout`
# the documented settings give each hook.
GIVE_UP_S = {"session-start": 2.0, "post-edit": 5.0, "stop": 8.0, "route-context": 2.0}

POST_EDIT_FINDINGS = 5
POST_EDIT_CHARS = 1_200
STOP_LINES = 8
STOP_CHARS = 1_500
MESSAGE_CHARS = 300
ROUTE_CHARS = 600
SESSION_DAYS = 7
# Bigger dirty files are compared by size and mtime only.
HASH_LIMIT_BYTES = 8 << 20

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# A URL path in a search pattern: two or more segments, or one of at least three letters.
_ROUTE_PATH_RE = re.compile(r"(?<![\w./\\-])/(?:[A-Za-z0-9_{}:.-]+/)*[A-Za-z0-9_{}:.-]+")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--experimental",
        action="store_true",
        help="turn on route-context, which is experimental (other hooks ignore it)",
    )


def run(args: argparse.Namespace, context: object) -> int:
    event: str = args.subcommand
    debug = os.environ.get(DEBUG_ENV) == "1"
    _give_up_after(GIVE_UP_S[event])
    err = sys.stderr
    if not debug:
        sys.stderr = io.StringIO()
    try:
        payload = json.loads(sys.stdin.buffer.read() or b"{}")
        out = respond(event, payload, experimental=args.experimental) if isinstance(payload, dict) else None
    except Exception:
        if debug:
            traceback.print_exc(file=err)
        return 0
    finally:
        sys.stderr = err
    if out is not None:
        stream = sys.__stdout__ or sys.stdout
        stream.write(json.dumps(out, ensure_ascii=True) + "\n")
        stream.flush()
    return 0


def _give_up_after(seconds: float) -> None:
    """End this run silently after ``seconds``, with the git processes it started.

    The run leads a process group of its own when it can (a session leader
    already does), so the group holds only it and its children; a run that
    leads a group it did not make (a shell job) only exits."""
    own_group = False
    if os.name != "nt":
        if os.getsid(0) == os.getpid():
            own_group = True
        elif os.getpgrp() != os.getpid():
            try:
                os.setpgid(0, 0)
                own_group = True
            except OSError:
                pass
    if own_group:
        signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    timer = threading.Timer(seconds, _give_up, args=(own_group,))
    timer.daemon = True
    timer.start()


def _give_up(own_group: bool) -> None:
    if own_group:
        group = os.getpgrp()
        # SIGTERM reaches this process's handler once its main thread runs Python
        # again, which a child's death allows; SIGKILL covers one that does not.
        os.killpg(group, signal.SIGTERM)
        time.sleep(0.5)
        os.killpg(group, signal.SIGKILL)
    os._exit(0)


def respond(event: str, payload: dict[str, Any], *, experimental: bool = False) -> dict[str, Any] | None:
    """What the hook prints for ``payload``, None for nothing."""
    root = _work_tree(payload.get("cwd"))
    if root is None:
        return None
    config = _config(root)
    if config is None:
        return None
    if event == "route-context":
        return route_context(payload, root, config) if experimental else None
    session = Session.open(payload.get("session_id"), root)
    if session is None:
        return None
    if event == "session-start":
        session.start()
        return None
    if event == "post-edit":
        return post_edit(payload, root, config, session)
    if event == "stop":
        return stop(root, config, session)
    return None


def _work_tree(cwd: object) -> Path | None:
    from stack_intel import git_history

    if not isinstance(cwd, str) or not cwd or not Path(cwd).is_dir():
        return None
    code, out = git_history.git(Path(cwd), "rev-parse", "--show-toplevel")
    top = out.removesuffix("\n")
    return Path(top) if code == 0 and top else None


def _config(root: Path) -> Config | None:
    from stack_intel.config import ConfigError, load_config

    try:
        return load_config(root)
    except ConfigError:
        return None


# ── Session state ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PathState:
    """A path as it was: absent (``size`` None), or its size, mtime and content digest
    (None for a file over ``HASH_LIMIT_BYTES``)."""

    size: int | None
    mtime_ns: int = 0
    digest: str | None = None

    @classmethod
    def read(cls, path: Path, *, hash_content: bool = True) -> PathState:
        try:
            st = path.lstat()
        except OSError:
            return cls(None)
        digest = None
        if hash_content and st.st_size <= HASH_LIMIT_BYTES:
            digest = _digest(path, st)
        return cls(st.st_size, st.st_mtime_ns, digest)

    def same_content(self, path: Path) -> bool:
        """Whether ``path`` still holds what this state recorded."""
        try:
            st = path.lstat()
        except OSError:
            return self.size is None
        if self.size is None or st.st_size != self.size:
            return False
        if st.st_mtime_ns == self.mtime_ns:
            return True
        return self.digest is not None and _digest(path, st) == self.digest

    def as_json(self) -> list[Any]:
        return [self.size, self.mtime_ns, self.digest]

    @classmethod
    def from_json(cls, value: object) -> PathState | None:
        if not isinstance(value, list) or len(value) != 3:
            return None
        size, mtime_ns, digest = value
        if size is not None and not isinstance(size, int):
            return None
        if not isinstance(mtime_ns, int) or (digest is not None and not isinstance(digest, str)):
            return None
        return cls(size, mtime_ns, digest)


def _digest(path: Path, st: os.stat_result) -> str | None:
    try:
        if stat.S_ISLNK(st.st_mode):
            return "link:" + os.readlink(path)
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return None


@dataclass(frozen=True)
class Baseline:
    head: str | None
    dirty: dict[str, PathState]


def _hooks_dir() -> Path:
    from stack_intel.ts_bridge import cache_dir

    return cache_dir() / "hooks"


class Session:
    """One session's state for one work tree. A file that cannot be read counts as empty."""

    def __init__(self, folder: Path, root: Path) -> None:
        self.folder = folder
        self.root = root
        self.tree = hashlib.sha256(os.fsencode(root)).hexdigest()[:16]

    @classmethod
    def open(cls, session_id: object, root: Path) -> Session | None:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            return None
        return cls(_hooks_dir() / session_id, root)

    @property
    def _baseline_path(self) -> Path:
        return self.folder / f"baseline-{self.tree}.json"

    def start(self) -> None:
        """Record the baseline unless one exists (SessionStart fires again on resume and compaction),
        and delete the folders of sessions older than ``SESSION_DAYS``."""
        self.folder.mkdir(parents=True, exist_ok=True)
        if not self._baseline_path.exists():
            self._write_baseline(_take_baseline(self.root))
        _delete_old_sessions(self.folder.parent, keep=self.folder)

    def _write_baseline(self, baseline: Baseline) -> None:
        data = {"head": baseline.head, "dirty": {path: state.as_json() for path, state in baseline.dirty.items()}}
        temporary = self.folder / f".baseline-{self.tree}-{os.getpid()}.tmp"
        temporary.write_text(json.dumps(data), encoding="utf-8")
        try:
            # A hard link either creates the baseline whole or finds one there.
            os.link(temporary, self._baseline_path)
        except FileExistsError:
            pass
        finally:
            temporary.unlink(missing_ok=True)

    def baseline(self) -> Baseline | None:
        try:
            data = json.loads(self._baseline_path.read_text(encoding="utf-8", errors="replace"))
        except OSError, ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("dirty"), dict):
            return None
        head = data.get("head")
        dirty = {}
        for path, value in data["dirty"].items():
            state = PathState.from_json(value)
            if state is None:
                return None
            dirty[path] = state
        return Baseline(head if isinstance(head, str) else None, dirty)

    def append(self, kind: str, value: object) -> None:
        line = json.dumps({"tree": self.tree, "kind": kind, "value": value}, ensure_ascii=True) + "\n"
        self.folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.folder / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("ascii"))
        finally:
            os.close(fd)

    def events(self, kind: str) -> list[Any]:
        """The values written under ``kind`` for this work tree, oldest first."""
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
            if isinstance(event, dict) and event.get("tree") == self.tree and event.get("kind") == kind:
                out.append(event.get("value"))
        return out


def _take_baseline(root: Path) -> Baseline:
    from stack_intel import git_history

    head = git_history.head_commit(root)
    paths: set[str] = set()
    if head is not None:
        code, out = git_history.git_bytes(root, "diff", "--name-only", "-z", "--no-renames", head)
        if code == 0:
            paths.update(_split(out))
    code, out = git_history.git_bytes(root, "ls-files", "-z", "--others", "--exclude-standard")
    if code == 0:
        paths.update(_split(out))
    return Baseline(head, {path: PathState.read(root / path) for path in sorted(paths)})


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


# ── What the session changed ─────────────────────────────────────────────


def _session_base(root: Path, session: Session) -> tuple[str, Baseline | None] | None:
    """The commit the session's changes are measured from: the baseline's ``HEAD``
    (where this branch forked from it), or ``HEAD`` without a baseline."""
    from stack_intel import git_history

    baseline = session.baseline()
    rev = baseline.head if baseline is not None and baseline.head is not None else "HEAD"
    base = git_history.resolve_base(root, rev)
    return None if base is None else (base, baseline)


def _left_as_found(root: Path, change: FileChange, baseline: Baseline | None) -> bool:
    """Whether every path of ``change`` was already changed at the baseline and still holds what it held."""
    if baseline is None:
        return False
    return all(path in baseline.dirty and baseline.dirty[path].same_content(root / path) for path in change.paths)


def session_changes(root: Path, base: str, baseline: Baseline | None) -> list[FileChange] | None:
    """The changes since ``base`` (committed, staged, unstaged and untracked), less the paths
    the session found changed and left as they were. None when git cannot list them."""
    from stack_intel import git_history

    listed = git_history.changed_files(root, git_history.Scope("base", base))
    if listed is None:
        return None
    return [change for change in listed if not _left_as_found(root, change, baseline)]


def _changes_digest(root: Path, base: str, changes: Sequence[FileChange]) -> str:
    digest = hashlib.sha256(base.encode())
    for change in changes:
        for path in change.paths:
            state = PathState.read(root / path, hash_content=False)
            digest.update(json.dumps([change.status, path, state.size, state.mtime_ns]).encode())
    return digest.hexdigest()


def _analyze(root: Path, config: Config, base: str, changes: Sequence[FileChange], *, broken_only: bool) -> Any:
    from stack_intel import doc_impact

    head = doc_impact.RuntimeHead(root, None)
    return doc_impact.analyze(root, config, "base", base, head, changes=changes, broken_only=broken_only)


def _key(impact: Impact) -> str:
    return "\0".join((impact.doc, impact.kind, impact.text))


def _set_key(impacts: Iterable[Impact]) -> str:
    return hashlib.sha256("\n".join(sorted({_key(i) for i in impacts})).encode()).hexdigest()


def _finding(impact: Impact) -> str:
    from stack_intel.terminal import printable

    text = impact.text if impact.kind in ("route", "link") else f"`{impact.text}`"
    fix = impact.fix or "correct or remove the reference"
    return printable(f"- {impact.doc}:{impact.line}: {text} ({impact.cause}). Fix: {fix}")


def _fit(head: str, lines: Sequence[str], max_lines: int, max_chars: int, more: str) -> str:
    """``head`` and the leading ``lines`` within ``max_lines`` lines and ``max_chars`` characters,
    with ``more`` (given the count left out) when some are."""
    shown: list[str] = []
    for index, line in enumerate(lines):
        rest = len(lines) - index - 1
        tail = [more.format(rest)] if rest else []
        candidate = [head, *shown, line, *tail]
        if len(candidate) > max_lines or len("\n".join(candidate)) > max_chars:
            break
        shown.append(line)
    left = len(lines) - len(shown)
    text = "\n".join([head, *shown, *([more.format(left)] if left else [])])
    return text[:max_chars]


# ── Hooks ────────────────────────────────────────────────────────────────


def post_edit(payload: dict[str, Any], root: Path, config: Config, session: Session) -> dict[str, Any] | None:
    from stack_intel.definition_files import is_definition_file
    from stack_intel.doc_impact import Relevance

    tool_input = payload.get("tool_input")
    file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(file_path, str) or not file_path:
        return None
    rel = _relative(root, Path(str(payload.get("cwd"))), file_path)
    if rel is None:
        return None
    relevance = Relevance(config)
    if not (relevance.is_doc(rel) or relevance.is_code(rel) or is_definition_file(rel)):
        return None
    found = _session_base(root, session)
    if found is None:
        return None
    base, baseline = found
    changes = session_changes(root, base, baseline)
    edited = [change for change in changes or () if rel in change.paths]
    if not edited:
        return None
    report = _analyze(root, config, base, edited, broken_only=True)
    reported = {key for value in session.events("reported") if isinstance(value, list) for key in value}
    new = [impact for impact in report.impacts if _key(impact) not in reported]
    if not new:
        return None
    session.append("reported", sorted({_key(impact) for impact in new}))
    head = f"stack-intel: this edit of {rel} broke {len(new)} doc reference{'s' if len(new) != 1 else ''}:"
    more = "- … {} more: `stack-intel doc-impact` lists them"
    text = _fit(head, [_finding(impact) for impact in new], POST_EDIT_FINDINGS + 1, POST_EDIT_CHARS, more)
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


def stop(root: Path, config: Config, session: Session) -> dict[str, Any] | None:
    found = _session_base(root, session)
    if found is None:
        return None
    base, baseline = found
    changes = session_changes(root, base, baseline)
    if changes is None:
        return None
    digest = _changes_digest(root, base, changes)
    previous = session.events("stop_digest")
    if previous and previous[-1] == digest:
        return None
    report = _analyze(root, config, base, changes, broken_only=False) if changes else None
    session.append("stop_digest", digest)
    if report is None:
        return None
    broken = [impact for impact in report.impacts if impact.cls == "broken"]
    changed = [impact for impact in report.impacts if impact.cls != "broken"]
    out: dict[str, Any] = {}
    if broken and (key := _set_key(broken)) not in session.events("blocked"):
        session.append("blocked", key)
        out["decision"] = "block"
        out["reason"] = _block_reason(broken, base)
    if changed and (key := _set_key(changed)) not in session.events("told"):
        session.append("told", key)
        out["systemMessage"] = _changed_message(changed, base)
    return out or None


def _block_reason(broken: Sequence[Impact], base: str) -> str:
    head = (
        f"stack-intel: the changes of this session broke {len(broken)} doc reference"
        f"{'s' if len(broken) != 1 else ''}. Fix each, or tell the user why it stays:"
    )
    more = f"- … {{}} more: `stack-intel doc-impact --base {base[:12]}` lists them"
    return _fit(head, [_finding(impact) for impact in broken], STOP_LINES, STOP_CHARS, more)


def _changed_message(changed: Sequence[Impact], base: str) -> str:
    from stack_intel.terminal import printable

    places = ", ".join(dict.fromkeys(f"{impact.doc}:{impact.line}" for impact in changed))
    noun = "reference" if len(changed) == 1 else "references"
    tail = f" (`stack-intel doc-impact --base {base[:12]}`)"
    text = f"stack-intel: {len(changed)} doc {noun} name code this session changed: {places}"
    if len(text) + len(tail) > MESSAGE_CHARS:
        text = text[: MESSAGE_CHARS - len(tail) - 1] + "…"
    return printable(text + tail)


def route_context(payload: dict[str, Any], root: Path, config: Config) -> dict[str, Any] | None:
    if config.backend is None or config.frontend is None:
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
