"""The lines ``init`` writes for Claude Code and the MCP server, run through ``sh`` with real uv against a built
wheel: cold, warm, after uv has seen newer dependencies, and when the locked set cannot be installed; and the
offline spelling against stand-in releases on a local index, while that index lists a release uv has not
downloaded.

Runs when ``STACK_INTEL_TEST_WHEEL_DIR`` names the directory holding one wheel that ``scripts/build_locked.py``
built (CI's wheel job sets it). uv finds the wheel there through ``UV_FIND_LINKS`` and its dependencies on PyPI,
so the tests need the network; the lines run ``@latest``, so the wheel must be the newest release those two
offer. Each uv cache is new, so nothing on the machine decides the outcome.
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import functools
import hashlib
import http.server
import json
import os
import re
import select
import shutil
import subprocess
import threading
import time
import zipfile
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import override

import pytest
from fixture_repo import git_init, write

from stack_intel import hooks, wiring_json
from stack_intel.launcher import Launcher

pytestmark = pytest.mark.os_dependent

WHEEL_DIR_ENV = "STACK_INTEL_TEST_WHEEL_DIR"
# Absolute, since the lines run in a scratch repository.
WHEEL_DIR = str(Path(os.environ[WHEEL_DIR_ENV]).resolve()) if os.environ.get(WHEEL_DIR_ENV) else ""
DOC = "docs/guide.md"
GUIDE = "# Guide\n\nBack to the [README](../README.md).\n"
BROKEN_GUIDE = "# Guide\n\nSee [the missing page](missing.md).\n"
CONFIG = '[docs]\nscope = ["README.md", "docs/**/*.md"]\n'
WARM_S = 300.0

needs_wheel = pytest.mark.skipif(not WHEEL_DIR, reason=f"{WHEEL_DIR_ENV} does not name a wheel directory")


def _uv_env() -> dict[str, str]:
    """The environment the lines run in: none of the caller's uv settings except where its Pythons are installed
    (setup-uv moves them), and only uvx's directory and the system's on ``PATH``.
    """
    uvx = shutil.which("uvx")
    env = {key: value for key, value in os.environ.items() if not key.startswith("UV_")}
    if installed := os.environ.get("UV_PYTHON_INSTALL_DIR"):
        env["UV_PYTHON_INSTALL_DIR"] = installed
    return env | {"UV_NO_CONFIG": "1", "PATH": f"{Path(uvx).parent if uvx else '/usr/bin'}:/usr/bin:/bin"}


def _has_python_314() -> bool:
    """Whether uvx finds a Python 3.14 without a download, the way the stand-in lines look for one."""
    if shutil.which("uvx") is None:
        return False
    probe = "uvx -p 3.14 --offline python -c ''"
    env = _uv_env() | {"UV_PYTHON_DOWNLOADS": "never"}
    return subprocess.run(["/bin/sh", "-c", probe], capture_output=True, env=env, check=False).returncode == 0


# The stand-in releases need no wheel of stack-intel: uv and a Python 3.14 it can find without a download.
needs_uv = pytest.mark.skipif(
    not _has_python_314(), reason="uv or a Python 3.14 it finds without a download is missing"
)


def _wheel() -> Path:
    wheels = sorted(Path(WHEEL_DIR).glob("stack_intel-*.whl"))
    assert len(wheels) == 1, f"expected one stack-intel wheel in {WHEEL_DIR}, found {wheels}"
    return wheels[0]


def _pin(wheel: Path, package: str) -> str:
    """The version the wheel's ``locked`` extra pins ``package`` to."""
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        metadata = archive.read(name).decode()
    match = re.search(rf"^Requires-Dist: {re.escape(package)}==(\S+) ;.*extra == 'locked'", metadata, re.MULTILINE)
    assert match is not None, f"the wheel's locked extra does not pin {package}"
    return match[1]


@dataclass
class Uv:
    """A repository and a uv cache of its own, and the lines ``init`` writes for the wheel's release."""

    repo: Path
    env: dict[str, str]
    at: Launcher

    def sh(self, line: str, payload: object = None, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", line],
            input=json.dumps(payload) if payload is not None else "",
            capture_output=True,
            text=True,
            cwd=self.repo,
            env={**self.env, **extra},
            timeout=WARM_S,
            check=False,
        )

    def hook(self, event: str, session: str, file: str | None = None) -> subprocess.CompletedProcess[str]:
        line = next(hook for hook in wiring_json.HOOKS if hook.event == event).command(self.at)
        payload: dict[str, object] = {"session_id": session, "cwd": str(self.repo), "hook_event_name": event}
        # As Claude Code sends it, which is what lets a Stop run in the background.
        payload["permission_mode"] = "default"
        if file is not None:
            payload |= {"tool_name": "Edit", "tool_input": {"file_path": str(self.repo / file)}}
        if event == "SessionStart":
            payload["source"] = "startup"
        if event == "Stop":
            payload["stop_hook_active"] = False
        return self.sh(line, payload)

    def started(self, session: str) -> bool:
        """Whether the session's start is recorded, which every later hook of the session compares with."""
        return any((Path(self.env["STACK_INTEL_CACHE_DIR"]) / "hooks" / session).glob("start-*.json"))

    def ran(
        self, event: str, session: str, file: str | None = None, *, code: int = 0
    ) -> subprocess.CompletedProcess[str]:
        """The hook line's result, after asserting that it exited ``code`` and, for SessionStart, recorded the start.
        A hook that reaches its own limit gives up silently, so a failure says how long the line took against
        that limit, whether the start is recorded and what the hook wrote to standard error.
        """
        hook = next(hook for hook in wiring_json.HOOKS if hook.event == event)
        assert hook.args is not None
        limit = hooks.GIVE_UP_S[hook.args.split()[-1]]
        before = self.started(session)
        began = time.monotonic()
        out = self.hook(event, session, file)
        took = time.monotonic() - began
        after = self.started(session)
        assert out.returncode == code, (
            f"the {event} line exited {out.returncode} after {took:.2f} s (the hook gives up at {limit} s); "
            f"start recorded before it: {before}, after it: {after}; stdout: {out.stdout!r}; "
            f"stderr: {out.stderr[-2000:]}"
        )
        assert after if event == "SessionStart" else out.stdout, (
            f"the {event} line exited {out.returncode} after {took:.2f} s (the hook gives up at {limit} s); "
            f"start recorded before it: {before}, after it: {after}; stdout: {out.stdout!r}; "
            f"stderr: {out.stderr[-2000:]}"
        )
        return out

    def cached(self) -> bool:
        return self.sh(f"{self.at.offline} --version").returncode == 0


def _uv(root: Path) -> Uv:
    uvx = shutil.which("uvx")
    assert uvx is not None, "uvx is not on PATH"
    repo = git_init(root / "repo")
    write(repo / "README.md", "# Shop\n\nSee [the guide](docs/guide.md).\n")
    write(repo / DOC, GUIDE)
    write(repo / ".stack-intel" / "config.toml", CONFIG)
    for argv in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "first"]):
        subprocess.run(["git", *argv], cwd=repo, check=True, capture_output=True)
    env = _uv_env() | {
        "UV_CACHE_DIR": str(root / "uv-cache"),
        "UV_FIND_LINKS": WHEEL_DIR,
        "STACK_INTEL_CACHE_DIR": str(root / "cache"),
        "CLAUDE_PROJECT_DIR": str(repo),
        hooks.DEBUG_ENV: "1",
    }
    return Uv(repo, env, Launcher())


@dataclass
class Warmed:
    uv: Uv
    session_start_s: float
    session_start: subprocess.CompletedProcess[str]


@pytest.fixture(scope="module")
def warmed(tmp_path_factory: pytest.TempPathFactory) -> Warmed:
    """A cold cache warmed by the SessionStart line alone: it returns at once and fetches in the background,
    which ends by writing the record. Then one more SessionStart, unchecked, so that no checked hook is the
    first to run: on a macOS runner in its first minutes (load average above 100) the first one makes the
    first call to ``/usr/bin/git``, Xcode's shim (0.85 s), and compiles the release and the standard library,
    which took it to 1.84 s of its 2.0 s limit.
    """
    uv = _uv(tmp_path_factory.mktemp("warm"))
    record = Path(uv.env["STACK_INTEL_CACHE_DIR"]) / f"latest-{uv.at.python}"
    start = time.monotonic()
    out = uv.hook("SessionStart", "warm-1")
    took = time.monotonic() - start
    deadline = time.monotonic() + WARM_S
    while not (record.exists() and uv.cached()):
        if time.monotonic() >= deadline:
            fore = uv.sh(f"{uv.at.text} --version")
            offline = uv.sh(f"{uv.at.offline} --version")
            pytest.fail(
                f"the SessionStart line did not fill uv's cache and write {record.name}; in the foreground the "
                f"download gives {fore.returncode}: {fore.stderr[-2000:]}\n"
                f"and the offline line {offline.returncode}: {offline.stderr[-2000:]}"
            )
        time.sleep(1)
    inode = record.stat().st_ino
    uv.hook("SessionStart", "first-run")
    _settled(record, inode)
    return Warmed(uv, took, out)


@needs_wheel
def test_a_cold_post_tool_use_line_exits_0_and_prints_nothing(tmp_path: Path) -> None:
    uv = _uv(tmp_path)
    out = uv.hook("PostToolUse", "cold", DOC)
    assert (out.returncode, out.stdout) == (0, "")
    assert not uv.cached(), "a hook must not download"


@needs_wheel
def test_the_session_start_line_returns_and_leaves_the_cache_warm(warmed: Warmed) -> None:
    assert (warmed.session_start.returncode, warmed.session_start.stdout) == (0, "")
    assert warmed.session_start_s < 30
    assert warmed.uv.cached()


@contextlib.contextmanager
def _broken_guide(uv: Uv, session: str) -> Generator[None]:
    """A session started on the intact guide, which then links a missing page; the guide is intact again
    after, whatever the test asserted, so the next session starts where this one did.
    """
    uv.ran("SessionStart", session)
    try:
        (uv.repo / DOC).write_text(BROKEN_GUIDE, encoding="utf-8")
        yield
    finally:
        (uv.repo / DOC).write_text(GUIDE, encoding="utf-8")


@needs_wheel
def test_the_warm_lines_run_the_hooks(warmed: Warmed) -> None:
    uv = warmed.uv
    with _broken_guide(uv, "warm-2"):
        edit = uv.ran("PostToolUse", "warm-2", DOC)
        assert "missing.md" in json.loads(edit.stdout)["hookSpecificOutput"]["additionalContext"]
        # The line runs in the background: it wakes the agent for what it found.
        stop = uv.ran("Stop", "warm-2", code=2)
        assert "missing.md" in stop.stderr


@needs_wheel
def test_the_offline_line_still_runs_after_uv_sees_newer_dependencies(warmed: Warmed) -> None:
    """A metadata-only resolve elsewhere in the same cache moves what uv knows of uvicorn; the locked line
    keeps its own set and still starts offline.
    """
    uv = warmed.uv
    compiled = uv.sh("echo uvicorn | uv pip compile - --quiet --python-version 3.14")
    assert compiled.returncode == 0, compiled.stderr
    newest = re.search(r"^uvicorn==(\S+)", compiled.stdout, re.MULTILINE)
    assert newest is not None
    assert uv.cached()
    with _broken_guide(uv, "warm-3"):
        edit = uv.ran("PostToolUse", "warm-3", DOC)
        assert "missing.md" in json.loads(edit.stdout)["hookSpecificOutput"]["additionalContext"]


INITIALIZE: dict[str, object] = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
}


def _initialize(uv: Uv, **extra: str) -> dict[str, object]:
    """Start the MCP line as a client would and return its answer to ``initialize``."""
    script = Path(uv.repo) / wiring_json.MCP_SCRIPT_REL
    script.parent.mkdir(exist_ok=True)
    script.write_text(wiring_json.mcp_script_text(uv.at), encoding="utf-8")
    args = wiring_json.mcp_entry(uv.at)["args"]
    assert isinstance(args, list)
    server = subprocess.Popen(
        ["sh", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=uv.repo,
        env={**uv.env, **extra},
        text=True,
    )
    try:
        assert server.stdin is not None
        assert server.stdout is not None
        server.stdin.write(json.dumps(INITIALIZE) + "\n")
        server.stdin.flush()
        ready, _, _ = select.select([server.stdout], list[int](), list[int](), WARM_S)
        assert ready, "the MCP line did not answer initialize"
        return json.loads(server.stdout.readline())
    finally:
        server.kill()
        server.wait()


@needs_wheel
def test_the_mcp_line_answers_initialize(warmed: Warmed) -> None:
    answer = _initialize(warmed.uv)
    result = answer["result"]
    assert isinstance(result, dict)
    assert result["serverInfo"]["name"] == "stack-intel"


def _lines(at: Launcher, args: str) -> dict[str, str]:
    """Each kind of line ``init`` writes, running ``args``."""
    return {
        "hook": at.hook(args),
        "session-start": at.session_start(args),
        "mcp": at.mcp(args)[1],
        "git-hook": at.git_hook(args),
        "ci": at.ci(args),
    }


# The lines that start a background fetch, which ends by renaming a new record into place.
_REFRESHING = frozenset({"session-start", "mcp", "git-hook"})


def _settled(record: Path, inode: int) -> None:
    """Until ``record`` is replaced since it had ``inode``: the fetch a line started has finished, so the next
    line runs alone, as each line does unless a test is about lines that overlap.
    """
    deadline = time.monotonic() + WARM_S
    while not (record.exists() and record.stat().st_ino != inode):
        assert time.monotonic() < deadline, f"{record} was never replaced"
        time.sleep(0.1)


def _each_alone(
    run: Callable[[str], subprocess.CompletedProcess[str]], lines: dict[str, str], record: Path
) -> Iterator[tuple[str, subprocess.CompletedProcess[str]]]:
    """Each line's result, run one after another, waiting for a line's fetch before the next line starts."""
    for name, line in lines.items():
        inode = record.stat().st_ino
        out = run(line)
        if name in _REFRESHING:
            _settled(record, inode)
        yield name, out


def _wait_for(path: Path, text: str) -> None:
    deadline = time.monotonic() + WARM_S
    while not (path.exists() and path.read_text(encoding="utf-8") == text):
        assert time.monotonic() < deadline, f"{path} never held {text!r}"
        time.sleep(0.2)


@needs_wheel
def test_when_the_locked_set_cannot_be_installed_every_line_runs_the_newest_release_unlocked(
    warmed: Warmed, tmp_path: Path
) -> None:
    """A user-level constraint that refuses one pin: the newest release's locked set cannot resolve, and uv
    would backtrack ``'stack-intel[locked]@latest'`` to an older release whose set does. Every line runs the
    newest release unlocked instead, with a note, from the first refresh on. (A ``UV_EXCLUDE_NEWER`` date does
    not show this for releases so far: each pins ``ty`` exactly in both forms, so a date that refuses a locked
    pin usually refuses the unlocked release too.)
    """
    uv = warmed.uv
    version = _wheel().name.split("-")[1]
    idna = _pin(_wheel(), "idna")
    constraint = write(tmp_path / "constraints.txt", f"idna!={idna}\n")
    refuse = {"UV_CONSTRAINT": str(constraint)}
    assert uv.sh(f"uvx -p 3.14 'stack-intel[locked]=={version}' --version", **refuse).returncode != 0
    marker = Path(uv.env["STACK_INTEL_CACHE_DIR"]) / "latest-3.14"
    try:
        assert uv.sh(uv.at.session_start("--version"), **refuse).returncode == 0
        _wait_for(marker, f"{version} unlocked\n")
        note = f"stack-intel {version}: its locked dependencies could not be installed; running it unlocked"
        for name, out in _each_alone(lambda line: uv.sh(line, **refuse), _lines(uv.at, "--version"), marker):
            assert f"stack-intel {version}\n" in out.stdout, (name, out.stdout, out.stderr[-2000:])
            assert note in out.stdout + out.stderr, name
        for event in ("SessionStart", "PostToolUse", "Stop"):
            line = next(hook for hook in wiring_json.HOOKS if hook.event == event).command(uv.at)
            inode = marker.stat().st_ino
            out = uv.sh(line, {"session_id": "constrained", "cwd": str(uv.repo)}, **refuse)
            assert out.returncode == 0, event
            if event == "SessionStart":
                _settled(marker, inode)
        answer = _initialize(uv, **refuse)
        result = answer["result"]
        assert isinstance(result, dict)
        assert result["serverInfo"]["name"] == "stack-intel"
    finally:
        _wait_for(marker, f"{version} unlocked\n")
        marker.unlink()


def _standin_wheel(directory: Path, name: str, version: str, files: dict[str, str], metadata: str = "") -> Path:
    """A pure-Python wheel of ``name`` at ``version`` holding ``files``."""
    dist = f"{name.replace('-', '_')}-{version}"
    info = f"{dist}.dist-info"
    contents = {
        **files,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{metadata}",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = []
    for path, text in contents.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=").decode()
        record.append(f"{path},sha256={digest},{len(text.encode())}")
    record.append(f"{info}/RECORD,,")
    wheel = directory / f"{dist}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in {**contents, f"{info}/RECORD": "\n".join(record) + "\n"}.items():
            archive.writestr(path, text)
    return wheel


# Prints its version; with ``STANDIN_LOG`` set, also appends its arguments and standard input there.
_PRINTS = """def main():
    import os, sys
    if (log := os.environ.get('STANDIN_LOG')) and sys.argv[1:] != ['--version']:
        with open(log, 'a') as out:
            out.write(' '.join(sys.argv[1:]) + ' ' + sys.stdin.read())
    print('stack-intel {version}')
"""


def _standin_release(directory: Path, version: str, pin: str = "1.0", refuses: bool = False) -> Path:
    """A ``stack-intel`` whose command prints its version, needing ``depa``, with a ``locked`` extra that pins
    it to ``pin``. With ``refuses``, any command but ``--version`` prints the line the releases in the field
    print for a config they cannot read, and exits 2.
    """
    refusal = (
        "def main():\n"
        "    import sys\n"
        f"    if sys.argv[1:] == ['--version']:\n        print('stack-intel {version}')\n        return\n"
        "    print(\"stack-intel: .stack-intel/config.toml: unknown key 'home_paths' in [docs]\", file=sys.stderr)\n"
        "    raise SystemExit(2)\n"
    )
    return _standin_wheel(
        directory,
        "stack-intel",
        version,
        {
            "standin/__init__.py": refusal if refuses else _PRINTS.format(version=version),
            f"stack_intel-{version}.dist-info/entry_points.txt": "[console_scripts]\nstack-intel = standin:main\n",
        },
        f"Requires-Dist: depa\nProvides-Extra: locked\nRequires-Dist: depa=={pin} ; extra == 'locked'\n",
    )


class _Index(http.server.SimpleHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


def _serve(root: Path) -> tuple[http.server.ThreadingHTTPServer, str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Index, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/simple/"


def _list(root: Path, project: str, wheels: list[str]) -> None:
    links = "".join(f'<a href="../../files/{name}">{name}</a>\n' for name in wheels)
    write(root / "simple" / project / "index.html", f"<!DOCTYPE html>\n<html><body>\n{links}</body></html>\n")


@dataclass
class _StandIn:
    """A local index of stand-in releases, and ``sh`` against it with a uv cache of its own."""

    root: Path
    env: dict[str, str]

    def run(self, line: str, cwd: Path | None = None, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", line],
            input=stdin,
            capture_output=True,
            text=True,
            env=self.env,
            cwd=cwd,
            timeout=WARM_S,
            check=False,
        )


@pytest.fixture
def stand_in(tmp_path: Path) -> Iterator[_StandIn]:
    uvx = shutil.which("uvx")
    assert uvx is not None, "uvx is not on PATH"
    root = tmp_path / "index"
    (root / "files").mkdir(parents=True)
    server, url = _serve(root)
    env = _uv_env() | {
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_DEFAULT_INDEX": url,
        "UV_PYTHON_DOWNLOADS": "never",
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache"),
    }
    try:
        yield _StandIn(root, env)
    finally:
        server.shutdown()
        server.server_close()


def _refused_newest(index: _StandIn, constraint: Path) -> None:
    """1.0.0 pins ``depa`` 1.0, which installs; 1.0.1 pins 1.1, which ``constraint`` refuses."""
    files = index.root / "files"
    releases = [_standin_release(files, "1.0.0", "1.0").name, _standin_release(files, "1.0.1", "1.1").name]
    deps = [_standin_wheel(files, "depa", version, {"depa/__init__.py": ""}).name for version in ("1.0", "1.1")]
    _list(index.root, "depa", deps)
    _list(index.root, "stack-intel", releases)
    write(constraint, "depa!=1.1\n")
    index.env["UV_CONSTRAINT"] = str(constraint)


@needs_uv
def test_the_offline_line_runs_the_cached_release_while_the_index_lists_an_uncached_one(stand_in: _StandIn) -> None:
    """A ``REFRESH`` that read the index and died before the download leaves uv's cached index naming a release
    whose locked set is not in the cache. The offline line names no version, so it still runs the cached one.
    """
    files = stand_in.root / "files"
    first = _standin_release(files, "1.0.0").name
    _list(stand_in.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    _list(stand_in.root, "stack-intel", [first])
    at = Launcher()
    fetched = stand_in.run(f"{at.text} --version")
    assert (fetched.returncode, fetched.stdout) == (0, "stack-intel 1.0.0\n"), fetched.stderr
    _list(stand_in.root, "stack-intel", [first, "stack_intel-1.0.1-py3-none-any.whl"])
    died = stand_in.run(f"{at.text} --version")
    assert died.returncode != 0, "the listed 1.0.1 has no wheel to download"
    offline = stand_in.run(f"{at.offline} --version")
    assert (offline.returncode, offline.stdout) == (0, "stack-intel 1.0.0\n"), offline.stderr


@needs_uv
def test_the_lines_run_the_newest_stand_in_unlocked_when_its_locked_pin_is_refused(
    stand_in: _StandIn, tmp_path: Path
) -> None:
    """1.0.0 is cached locked; 1.0.1's locked pin is refused. Every line runs 1.0.1 unlocked, never 1.0.0."""
    _refused_newest(stand_in, tmp_path / "constraints.txt")
    at = Launcher()
    older = stand_in.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version")
    assert older.stdout == "stack-intel 1.0.0\n", older.stderr
    assert stand_in.run(f"{at.offline} --version").stdout == "stack-intel 1.0.0\n", "the cached locked release"
    note = "stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked"
    ci = stand_in.run(at.ci("--version"))
    assert ci.stdout == f"::warning::{note}\nstack-intel 1.0.1\n", ci.stderr
    assert "No solution found" in ci.stderr, "uv's reason is in the log"
    assert stand_in.run(at.session_start("--version")).returncode == 0
    _wait_for(tmp_path / "cache" / "latest-3.14", "1.0.1 unlocked\n")
    for name, out in _each_alone(stand_in.run, _lines(at, "--version"), tmp_path / "cache" / "latest-3.14"):
        assert out.stdout.endswith("stack-intel 1.0.1\n"), (name, out.stderr)
        assert "1.0.0" not in out.stdout, (name, out.stderr)
        assert note in out.stdout + out.stderr, name


@needs_uv
def test_the_offline_lines_start_while_fetches_run_beside_them(stand_in: _StandIn, tmp_path: Path) -> None:
    """Fetches from other sessions and hooks run at any time. Learning the newest version with
    ``uvx stack-intel@latest`` dropped uv's cached index entry for stack-intel and fetched it again, and an
    offline start that read the entry in between found nothing (about 1 in 40 here); the lines now learn it
    without uv's cache, and the downloads they make name the version, which uv revalidates in place.
    """
    _refused_newest(stand_in, tmp_path / "constraints.txt")
    at = Launcher()
    record = tmp_path / "cache" / "latest-3.14"
    assert stand_in.run(f"{at.record}; {at.fetch}").returncode == 0
    assert record.read_text() == "1.0.1 unlocked\n"
    assert stand_in.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version").returncode == 0
    stop = threading.Event()

    def fetch_again() -> None:
        while not stop.is_set():
            stand_in.run(f"{at.record}; {at.fetch}")

    beside = [threading.Thread(target=fetch_again) for _ in range(2)]
    for thread in beside:
        thread.start()
    try:
        failed = [
            out.stderr
            for _ in range(100)
            for line in (at.hook("--version"), f"{at.offline} --version")
            if (out := stand_in.run(line)).returncode != 0 or not out.stdout.startswith("stack-intel 1.0.")
        ]
    finally:
        stop.set()
        for thread in beside:
            thread.join()
    assert failed == [], "\n".join(map(repr, failed))


def _three_releases(index: _StandIn) -> None:
    files = index.root / "files"
    releases = [_standin_release(files, version).name for version in ("1.0.0", "1.0.1", "1.0.2")]
    _list(index.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    _list(index.root, "stack-intel", releases)


@needs_uv
def test_lowest_resolution_does_not_make_the_lines_learn_the_oldest_release(stand_in: _StandIn, tmp_path: Path) -> None:
    _three_releases(stand_in)
    stand_in.env["UV_RESOLUTION"] = "lowest"
    at = Launcher()
    assert stand_in.run(f"{at.record}; {at.fetch}").returncode == 0
    assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.2 locked\n"
    assert stand_in.run(at.hook("--version")).stdout == "stack-intel 1.0.2\n"
    ci = stand_in.run(at.ci("--version"))
    assert (ci.returncode, ci.stdout) == (0, "stack-intel 1.0.2\n"), ci.stderr


@contextlib.contextmanager
def _older_index(tmp_path: Path, index: _StandIn) -> Generator[str]:
    """A second index that lists only 1.0.0, for a project to name."""
    root = tmp_path / "older-index"
    shutil.copytree(index.root / "files", root / "files")
    _list(root, "stack-intel", ["stack_intel-1.0.0-py3-none-any.whl"])
    _list(root, "depa", ["depa-1.0-py3-none-any.whl"])
    server, url = _serve(root)
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()


_PROJECT_SETTINGS = {
    "resolution": '[tool.uv]\nresolution = "lowest"\n',
    "pip-resolution": '[tool.uv.pip]\nresolution = "lowest"\n',
    "exclude-newer": '[tool.uv]\nexclude-newer = "2000-01-01T00:00:00Z"\n',
    "output": "[tool.uv.pip]\nemit-index-url = true\nemit-find-links = true\ngenerate-hashes = true\n",
    "index": '[[tool.uv.index]]\nname = "older"\nurl = "{url}"\ndefault = true\n',
}


@needs_uv
@pytest.mark.parametrize("settings", _PROJECT_SETTINGS.values(), ids=_PROJECT_SETTINGS.keys())
def test_a_projects_uv_settings_do_not_make_learning_differ_from_what_uvx_runs(
    stand_in: _StandIn, tmp_path: Path, settings: str
) -> None:
    """A project's uv settings reach ``uv pip compile`` but not ``uvx``, which the lines run from the
    repository; the learning step runs from ``/``, so it learns what uvx would run.
    """
    _three_releases(stand_in)
    del stand_in.env["UV_NO_CONFIG"]
    stand_in.env["XDG_CONFIG_HOME"] = str(tmp_path / "no-user-config")
    with _older_index(tmp_path, stand_in) as older:
        project = write(
            tmp_path / "project" / "pyproject.toml",
            '[project]\nname = "app"\nversion = "0"\n' + settings.format(url=older),
        ).parent
        at = Launcher()
        fetched = stand_in.run(f"{at.record}; {at.fetch}", cwd=project)
        assert fetched.returncode == 0, fetched.stderr
        assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.2 locked\n"
        assert stand_in.run(f"{at.unlocked} --version", cwd=project).stdout == "stack-intel 1.0.2\n"
        ci = stand_in.run(at.ci("--version"), cwd=project)
        assert (ci.returncode, ci.stdout) == (0, "stack-intel 1.0.2\n"), ci.stderr


def _older_release_cached(index: _StandIn) -> None:
    """1.0.0 in uv's cache with its locked set, as a release that wrote no record (0.3.0rc6 and earlier) leaves
    it, and 1.0.1 newer on the index; no line has fetched, so there is no record. The index lists 1.0.1 before
    uv caches its page: a download of a version that page does not list finds no solution while uv holds the
    page fresh, as it does PyPI's for 10 minutes.
    """
    files = index.root / "files"
    _list(index.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    releases = [_standin_release(files, version).name for version in ("1.0.0", "1.0.1")]
    _list(index.root, "stack-intel", releases)
    cached = index.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version")
    assert cached.stdout == "stack-intel 1.0.0\n", cached.stderr


def _without_record(index: _StandIn, root: Path) -> None:
    """A stack-intel cache of its own, so no record is there and no other line's fetch writes one."""
    index.env["STACK_INTEL_CACHE_DIR"] = str(root)


@needs_uv
def test_without_a_record_no_line_runs_the_older_release_in_uvs_cache(stand_in: _StandIn, tmp_path: Path) -> None:
    """The git hooks and the MCP server fetch the newest release in the foreground and run it, also two at
    once, which race to write the record; the agent hooks print nothing and run nothing, and SessionStart
    fetches in the background.
    """
    _older_release_cached(stand_in)
    at = Launcher()
    _without_record(stand_in, tmp_path / "edit")
    edit = stand_in.run(at.hook("--version"))
    assert (edit.returncode, edit.stdout) == (0, ""), edit.stderr
    assert not (tmp_path / "edit" / "latest-3.14").exists(), "an edit hook never fetches"
    _without_record(stand_in, tmp_path / "racing")
    lines = {"git-hook": at.git_hook("--version"), "mcp": at.mcp("--version")[1]}
    with concurrent.futures.ThreadPoolExecutor(len(lines)) as pool:
        racing = dict(zip(lines, pool.map(stand_in.run, lines.values()), strict=True))
    for name, out in racing.items():
        assert (out.returncode, out.stdout) == (0, "stack-intel 1.0.1\n"), (name, out.stderr[-2000:])
    assert (tmp_path / "racing" / "latest-3.14").read_text() == "1.0.1 locked\n"
    _without_record(stand_in, tmp_path / "start")
    start = stand_in.run(at.session_start("--version"))
    assert (start.returncode, start.stdout) == (0, ""), start.stderr
    _wait_for(tmp_path / "start" / "latest-3.14", "1.0.1 locked\n")


@needs_uv
@pytest.mark.parametrize("refused", [False, True], ids=["locked-installs", "locked-pin-refused"])
def test_a_release_published_after_uv_cached_the_index_page_is_fetched(
    stand_in: _StandIn, tmp_path: Path, refused: bool
) -> None:
    """uv caches the index page that lists 1.0.0 and holds it fresh (PyPI's for 10 minutes); then 1.0.1 is
    published. The lookup, which reads no cache, learns 1.0.1, and the download, reading the cached page, finds
    no solution; the retry refreshes the page. A locked pin that is refused for real still ends unlocked.
    """
    files = stand_in.root / "files"
    _list(
        stand_in.root, "depa", [_standin_wheel(files, "depa", v, {"depa/__init__.py": ""}).name for v in ("1.0", "1.1")]
    )
    older = _standin_release(files, "1.0.0").name
    _list(stand_in.root, "stack-intel", [older])
    uv_caches = {name: str(tmp_path / f"uv-cache-{name}") for name in ("git-hook", "ci")}
    for uv_cache in uv_caches.values():
        stand_in.env["UV_CACHE_DIR"] = uv_cache
        assert stand_in.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version").stdout == "stack-intel 1.0.0\n"
    _list(stand_in.root, "stack-intel", [older, _standin_release(files, "1.0.1", "1.1" if refused else "1.0").name])
    if refused:
        stand_in.env["UV_CONSTRAINT"] = str(write(tmp_path / "constraints.txt", "depa!=1.1\n"))
    how = "unlocked" if refused else "locked"
    note = "stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked"
    at = Launcher()
    stand_in.env["UV_CACHE_DIR"] = uv_caches["git-hook"]
    git = stand_in.run(at.git_hook("--version"))
    assert (git.returncode, git.stdout.endswith("stack-intel 1.0.1\n")) == (0, True), (git.stdout, git.stderr[-2000:])
    assert (note in git.stderr) is refused
    assert (tmp_path / "cache" / "latest-3.14").read_text() == f"1.0.1 {how}\n"
    stand_in.env["UV_CACHE_DIR"] = uv_caches["ci"]
    ci = stand_in.run(at.ci("--version"))
    assert (ci.returncode, ci.stdout) == (0, f"::warning::{note}\n" * refused + "stack-intel 1.0.1\n"), ci.stderr


_UNREACHABLE: dict[str, dict[str, str]] = {
    "UV_OFFLINE": {"UV_OFFLINE": "1"},
    "uv.toml": {},
    "index-unreachable": {"UV_DEFAULT_INDEX": "http://127.0.0.1:9/simple/", "UV_HTTP_RETRIES": "0"},
}
_NO_RECORD = "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it"


@needs_uv
@pytest.mark.parametrize("setting", _UNREACHABLE)
def test_with_no_record_and_no_index_no_line_runs_the_older_cached_release(
    stand_in: _StandIn, tmp_path: Path, setting: str
) -> None:
    """A machine where only an older release ran: uv's cache holds 1.0.0 and its cached index page lists only
    1.0.0, so an offline ``@latest`` would run it. With no record and no index, the agent hooks print nothing,
    the git hooks pass with a note, the MCP server exits 1 saying why, and none of them runs 1.0.0.
    """
    files = stand_in.root / "files"
    _list(stand_in.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    _list(stand_in.root, "stack-intel", [_standin_release(files, "1.0.0").name])
    cached = stand_in.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version")
    assert cached.stdout == "stack-intel 1.0.0\n", cached.stderr
    assert stand_in.run("uvx --offline -p 3.14 stack-intel@latest --version").stdout == "stack-intel 1.0.0\n"
    stand_in.env |= _UNREACHABLE[setting]
    if setting == "uv.toml":
        del stand_in.env["UV_NO_CONFIG"]
        stand_in.env["XDG_CONFIG_HOME"] = str(
            write(tmp_path / "config" / "uv" / "uv.toml", "offline = true\n").parents[1]
        )
    at = Launcher()
    record = tmp_path / "cache" / "latest-3.14"
    for name, line in (("hook", at.hook("--version")), ("session-start", at.session_start("--version"))):
        out = stand_in.run(line)
        assert (out.returncode, out.stdout) == (0, ""), (name, out.stderr)
    git = stand_in.run(at.git_hook("--version"))
    assert (git.returncode, git.stdout) == (0, f"{_NO_RECORD}; skipped\n"), git.stderr
    server = stand_in.run(at.mcp("--version")[1])
    assert (server.returncode, server.stdout) == (1, ""), server.stderr
    assert server.stderr.endswith(f"{_NO_RECORD}\n")
    assert stand_in.run(f"{at.record}; {at.fetch}").returncode != 0
    assert not record.exists()


@needs_uv
def test_the_agents_locked_launcher_fails_rather_than_run_an_older_release(stand_in: _StandIn, tmp_path: Path) -> None:
    """``[agents] launcher`` names no version and cannot learn one first. uv pins ``@latest`` to the newest
    final release before it resolves the extra, so a refused locked pin fails the command; it never falls back
    to 1.0.0 (the bare ``'stack-intel[locked]'`` does). The agent then runs the unlocked fallback the docs give.
    (While an index holds only pre-releases, as PyPI did up to 0.3.0rc6, uv 0.13.15 does not pin ``@latest``
    and does fall back.)
    """
    _refused_newest(stand_in, tmp_path / "constraints.txt")
    out = stand_in.run(f"{Launcher().text} --version")
    assert out.returncode != 0, out.stdout
    assert "1.0.0" not in out.stdout, out.stdout
    assert stand_in.run(f"{Launcher().unlocked} --version").stdout == "stack-intel 1.0.1\n"


@needs_uv
def test_a_git_hook_fetches_the_newest_release_when_the_recorded_one_refuses_the_config(
    stand_in: _StandIn, tmp_path: Path
) -> None:
    files = stand_in.root / "files"
    _list(stand_in.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    releases = [_standin_release(files, "1.0.0", refuses=True).name, _standin_release(files, "1.0.1").name]
    _list(stand_in.root, "stack-intel", releases)
    cached = stand_in.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version")
    assert cached.stdout == "stack-intel 1.0.0\n", cached.stderr
    write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")
    out = stand_in.run(Launcher().git_hook("doc-check"))
    assert (out.returncode, out.stdout) == (0, "stack-intel 1.0.1\n"), out.stderr[-2000:]
    assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.1 locked\n"


@needs_uv
def test_agent_hooks_whose_recorded_release_left_uvs_cache_say_so_and_record_the_start_late(
    stand_in: _StandIn, tmp_path: Path
) -> None:
    files = stand_in.root / "files"
    _list(stand_in.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    _list(stand_in.root, "stack-intel", [_standin_release(files, "1.0.0").name])
    write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")
    log = tmp_path / "log"
    stand_in.env["STANDIN_LOG"] = str(log)
    at = Launcher()
    payload = '{\n  "session_id": "s"\n}'
    start = stand_in.run(at.session_start("hook session-start"), stdin=payload)
    assert start.returncode == 0
    assert start.stdout.startswith("stack-intel 1.0.0 could not run; "), start.stdout
    _wait_for(log, 'hook session-start {\n  "session_id": "s"\n,"source":"resume"}\n')

    log.unlink()
    again = stand_in.run(at.session_start("hook session-start"), stdin=payload)
    assert again.stdout == "stack-intel 1.0.0\n", "a release in the cache starts at once"
    assert log.read_text(encoding="utf-8") == f"hook session-start {payload}\n"

    stand_in.env |= {"UV_CACHE_DIR": str(tmp_path / "empty"), "UV_OFFLINE": "1"}
    stop = stand_in.run(at.hook("hook stop"), stdin="{}")
    assert stop.returncode == 0
    said = json.loads(stop.stdout)["systemMessage"]
    assert said.startswith("stack-intel 1.0.0 could not run, "), said
    assert stand_in.run(at.hook("hook post-edit"), stdin="{}").stdout == ""


@needs_uv
def test_a_session_start_before_the_first_record_takes_the_start_after_the_fetch_in_silence(
    stand_in: _StandIn, tmp_path: Path
) -> None:
    files = stand_in.root / "files"
    _list(stand_in.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    _list(stand_in.root, "stack-intel", [_standin_release(files, "1.0.0").name])
    log = tmp_path / "log"
    stand_in.env["STANDIN_LOG"] = str(log)
    start = stand_in.run(Launcher().session_start("hook session-start"), stdin='{"session_id": "s"}')

    assert (start.returncode, start.stdout) == (0, ""), start.stderr
    _wait_for(log, 'hook session-start {"session_id": "s","source":"resume"}\n')


@needs_uv
def test_a_stop_that_fails_says_so_though_the_release_runs(stand_in: _StandIn, tmp_path: Path) -> None:
    files = stand_in.root / "files"
    _list(stand_in.root, "depa", [_standin_wheel(files, "depa", "1.0", {"depa/__init__.py": ""}).name])
    _list(stand_in.root, "stack-intel", [_standin_release(files, "1.0.0", refuses=True).name])
    assert stand_in.run("uvx -p 3.14 'stack-intel[locked]==1.0.0' --version").stdout == "stack-intel 1.0.0\n"
    write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")

    stop = stand_in.run(Launcher().hook("hook stop"), stdin="{}")

    assert "could not run" in json.loads(stop.stdout)["systemMessage"]
