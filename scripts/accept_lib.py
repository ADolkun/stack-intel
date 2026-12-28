"""What the acceptance cases share: an installed stack-intel, throwaway repositories and the hooks as a client runs them."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PYTHON = "3.14"
EVENTS = ("SessionStart", "PostToolUse", "Stop")
RECORD_S = 30.0
# A real `uvx` starts the release it is asked for. This one starts the side under test, whatever release of
# stack-intel it is asked for, and hands anything else to the real one.
UVX = """\
#!/bin/sh
for arg; do
  case $arg in
  stack-intel | stack-intel[[=@]* | *stack_intel*.whl*) found=1 && break ;;
  esac
done
[ -n "$found" ] || exec {uvx} "$@"
while [ $# -gt 0 ]; do
  case $1 in
  --offline) shift ;;
  -p | --python | --from) shift 2 ;;
  *) break ;;
  esac
done
shift
{command} "$@"
status=$?
[ -z "$SHIM_STARTED" ] || [ "$1 $2" != "hook session-start" ] || : >>"$SHIM_STARTED"
exit $status
"""


class Broken(Exception):
    """The case could not be run, which says nothing about the fault."""


class Killed(Broken):
    """A command ran into its limit."""


@dataclass(frozen=True)
class Done:
    code: int
    out: str
    err: str
    seconds: float

    def json(self) -> Any:  # noqa: ANN401 -- the shape is the command's
        try:
            return json.loads(self.out)
        except ValueError as failure:
            raise Broken(f"no JSON from the command (exit {self.code}): {(self.err or self.out)[-600:]}") from failure


def run(argv: list[str], cwd: Path, env: Mapping[str, str] | None = None, stdin: str = "", limit: float = 600) -> Done:
    started = time.monotonic()
    try:
        done = subprocess.run(
            argv, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=limit, check=False
        )
    except subprocess.TimeoutExpired:
        return Done(124, "", f"killed after {limit} s", time.monotonic() - started)
    return Done(done.returncode, done.stdout, done.stderr, time.monotonic() - started)


def git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=accept", "-c", "user.email=accept@localhost", "-c", f"core.hooksPath={os.devnull}")
    # A commit otherwise leaves maintenance running behind it, whose lock file vanishes while the repository is copied.
    done = run(["git", *identity, "-c", "maintenance.auto=false", *args], repo)
    if done.code:
        raise Broken(f"git {' '.join(args)}: {done.err.strip()[-600:]}")
    return done.out


@dataclass
class Side:
    """One stack-intel, installed, with a cache of its own."""

    name: str
    venv: Path
    work: Path
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def command(self) -> Path:
        return self.venv / "bin" / "stack-intel"

    def prepare(self) -> None:
        self.tools = self.work / "tools"
        done = run([str(self.command), "setup"], self.venv, os.environ | {"STACK_INTEL_CACHE_DIR": str(self.tools)})
        if done.code:
            raise Broken(f"setup: {done.err[-600:]}")
        self.shim = self.work / "shim"
        self.shim.mkdir()
        real = shutil.which("uvx")
        if not real:
            raise Broken("no uvx on PATH")
        script = UVX.format(uvx=shlex.quote(real), command=shlex.quote(str(self.command)))
        (self.shim / "uvx").write_text(script, encoding="utf-8")
        (self.shim / "uvx").chmod(0o755)
        version = run([str(self.command), "--version"], self.work).out.split()
        if not version:
            raise Broken("stack-intel --version said nothing")
        self.version = version[-1]

    def env(self, cache: Path | None = None) -> dict[str, str]:
        cache = cache or self.work / "cache"
        if not (cache / "ts").exists():
            cache.mkdir(parents=True, exist_ok=True)
            with self._lock:
                if not (cache / "ts").exists():
                    (cache / "ts").symlink_to(self.tools / "ts")
        (cache / f"latest-{PYTHON}").write_text(f"{self.version} locked\n", encoding="utf-8")
        kept = {
            key: value
            for key, value in os.environ.items()
            if key not in ("VIRTUAL_ENV", "STACK_INTEL_TYPESCRIPT_DIR") and not key.startswith("GIT_")
        }
        return kept | {
            "STACK_INTEL_CACHE_DIR": str(cache),
            "PATH": f"{self.shim}{os.pathsep}{kept['PATH']}",
        }


@dataclass
class Repo:
    side: Side
    root: Path

    def read(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8")

    def write(self, files: Mapping[str, str]) -> None:
        for path, text in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def replace(self, path: str, old: str, new: str) -> None:
        text = self.read(path)
        if old not in text:
            raise Broken(f"{path} holds no {old!r} to replace")
        self.write({path: text.replace(old, new, 1)})

    def move(self, old: str, new: str) -> None:
        (self.root / new).parent.mkdir(parents=True, exist_ok=True)
        git(self.root, "mv", old, new)

    def commit(self, message: str = "change") -> None:
        git(self.root, "add", "-A")
        git(self.root, "commit", "--quiet", "--no-verify", "--allow-empty", "-m", message)

    def cli(self, *args: str, limit: float = 600, cache: Path | None = None) -> Done:
        done = run([str(self.side.command), *args], self.root, self.side.env(cache), limit=limit)
        if done.code not in (0, 1):
            failure = Killed if done.code == 124 else Broken
            raise failure(f"stack-intel {' '.join(args)} exited {done.code}: {(done.err or done.out)[-600:]}")
        return done

    def line(self, path: str, holds: str) -> int:
        for number, text in enumerate(self.read(path).splitlines(), 1):
            if holds in text:
                return number
        raise Broken(f"{path} has no line with {holds!r}")

    def impacts(self, *args: str) -> list[dict[str, Any]]:
        done = self.cli("doc-impact", "--json", *args)
        # Where there is nothing to report, it prints nothing, not an empty list.
        return [] if not done.code and not done.out.strip() else done.json()["impacts"]

    def findings(self) -> list[dict[str, Any]]:
        return self.cli("doc-check", "--json").json()["findings"]

    def found(self, path: str, holds: str) -> list[dict[str, Any]]:
        line = self.line(path, holds)
        return [f for f in self.findings() if f["file"] == path and f["line"] == line]


@dataclass
class Session:
    """A client's session on a repository: SessionStart, the edits, PostToolUse and Stop, under the settings' limits."""

    repo: Repo
    hooks: dict[str, tuple[str, float]]
    cache: Path | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    seconds: dict[str, float] = field(default_factory=dict)
    # The last Stop's whole answer, what only the user sees included.
    raw: str = ""

    def fire(self, event: str, **payload: Any) -> str:  # noqa: ANN401 -- the client's own JSON
        command, limit = self.hooks[event]
        given = {
            "session_id": self.id,
            "cwd": str(self.repo.root),
            "hook_event_name": event,
            "permission_mode": "default",
        } | payload
        started = self.repo.root.parent / f"started-{self.id}"
        env = self.repo.side.env(self.cache) | {
            "CLAUDE_PROJECT_DIR": str(self.repo.root),
            "SHIM_STARTED": str(started),
            # SessionStart would otherwise ask PyPI for the newest release.
            "UV_OFFLINE": "1",
        }
        done = run(["sh", "-c", command], self.repo.root, env, json.dumps(given), limit)
        self.seconds[event] = done.seconds
        if event == "SessionStart":
            # The line records the session in the background; a user types their prompt meanwhile.
            until = time.monotonic() + RECORD_S
            while not started.exists():
                if time.monotonic() > until:
                    raise Broken("SessionStart never recorded the session")
                time.sleep(0.05)
        if done.code == 2:
            # Exit 2 hands the model stderr, not stdout.
            return json.dumps({"decision": "block", "reason": done.err}) + "\n" + done.out
        return done.out + (done.err if done.code == 124 else "")

    def start(self) -> None:
        self.fire("SessionStart", source="startup")

    def edited(self, path: str) -> str:
        """PostToolUse's whole answer to an edit of ``path``."""
        return self.fire("PostToolUse", tool_name="Edit", tool_input={"file_path": str(self.repo.root / path)})

    def stop(self) -> str:
        self.raw = self.fire("Stop", stop_hook_active=False)
        return context(self.raw)


def context(said: str) -> str:
    """What a hook's answer puts before the model: a blocked Stop's reason, or added context."""
    if said.startswith("killed after"):
        return said
    out = []
    for line in said.splitlines():
        try:
            answer = json.loads(line)
        except ValueError:
            continue
        if not isinstance(answer, dict):
            continue
        if answer.get("decision") == "block":
            out.append(str(answer.get("reason", "")))
        added = answer.get("hookSpecificOutput", answer)
        if isinstance(added, dict):
            out.append(str(added.get("additionalContext", "")))
    return "\n".join(part for part in out if part)


def settings_hooks(path: Path) -> dict[str, tuple[str, float]]:
    try:
        hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
        return {
            event: (hooks[event][0]["hooks"][0]["command"], float(hooks[event][0]["hooks"][0]["timeout"]))
            for event in EVENTS
        }
    except (OSError, ValueError, KeyError, IndexError) as failure:
        raise Broken(f"init wrote no usable hooks into {path}: {failure!r}") from failure


class Fixtures:
    """Each named fixture made once as a committed repository, then copied for every case."""

    def __init__(self, side: Side, makers: Mapping[str, Callable[[], Mapping[str, str]]]) -> None:
        self.side, self._makers = side, makers
        self._made: dict[str, Path] = {}
        self._lock = threading.Lock()

    def repo(self, name: str, extra: Mapping[str, str] | None = None) -> Repo:
        with self._lock:
            if name not in self._made:
                source = self.side.work / "fixtures" / name
                source.mkdir(parents=True)
                git(source, "init", "--quiet", "--initial-branch=main")
                made = Repo(self.side, source)
                made.write(self._makers[name]())
                made.commit("base")
                self._made[name] = source
        target = self.side.work / "cases" / uuid.uuid4().hex[:12] / name
        shutil.copytree(self._made[name], target, symlinks=True)
        repo = Repo(self.side, target)
        if extra:
            repo.write(extra)
            repo.commit("case")
        return repo


def named(rows: Iterable[dict[str, Any]]) -> str:
    return "; ".join(f"{r.get('file', r.get('doc'))}:{r['line']} {r.get('message', r.get('cause'))}" for r in rows)[
        :200
    ]


def mcp(repo: Repo, tool: str, arguments: Mapping[str, object]) -> str:
    """The text one MCP tool answers, asked of a server started on the repository as a client starts it."""
    capabilities: dict[str, object] = {}
    info = {"name": "accept", "version": "0"}
    hello = {"protocolVersion": "2025-06-18", "capabilities": capabilities, "clientInfo": info}
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": dict(arguments)}},
    ]
    server = subprocess.Popen(
        [str(repo.side.command), "mcp"],
        cwd=repo.root,
        env=repo.side.env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    stop = threading.Timer(120, server.kill)
    stop.start()
    try:
        if server.stdin is None or server.stdout is None:
            raise Broken("the MCP server has no pipes")
        for message in calls:
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()
        for line in server.stdout:
            reply = json.loads(line)
            if reply.get("id") == 2:
                content = reply.get("result", {}).get("content", [])
                return "\n".join(str(part.get("text", "")) for part in content)
        raise Broken(f"the MCP server ended without answering {tool}")
    finally:
        stop.cancel()
        server.kill()
        server.wait()
