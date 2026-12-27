"""The TypeScript helper's life as a client of the compiler process.

The helper reaches the compiler through TypeScript's async API: every request
is a promise, and the compiler is a child process whose death the API reports
to no one. These tests run the real ``ts/helper.cjs`` against a ``typescript``
package that wraps the installed one and changes one behaviour of its API, so
the client, the pipe and the compiler process are the real ones.

They run under Node, and also under Bun when ``STACK_INTEL_TEST_BUN`` names a
Bun binary.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pickle
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from processes import alive

from stack_intel import ts_bridge, verify

pytestmark = pytest.mark.os_dependent

BUN_ENV = "STACK_INTEL_TEST_BUN"
PIDS_ENV = "STACK_INTEL_TEST_COMPILER_PIDS"
ATTEMPTS_ENV = "STACK_INTEL_TEST_COMPILER_ATTEMPTS"
EXIT_WITHIN_S = 5.0
# The scripts look for their parent twice a second.
ORPHAN_GONE_WITHIN_S = 2.0

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX signals and process ids")

# The wrapper's API class. Each compiler process it starts adds its id to the
# file PIDS_ENV names; `__BODY__` holds what one test changes.
_ASYNC_MODULE = r"""
import fs from "node:fs";
import * as real from "__REAL__";
export * from "__REAL__";

const base = (file) => file.split(/[\\/]/).pop();
let requests = 0;

export class API extends real.API {
  constructor(options) {
    super(options);
    const client = this.client;
    const connect = client.connect.bind(client);
    let recorded = false;
    client.connect = async () => {
      await connect();
      if (!recorded && process.env.__PIDS_ENV__) fs.appendFileSync(process.env.__PIDS_ENV__, `${client.process.pid}\n`);
      recorded = true;
    };
  }
__BODY__
}
"""

# The compiler dies holding the request for crash.ts and whatever else is in
# flight. The client is cut off from its answers first, so it gets none
# between the request and the death, nor from what the runtime drains out of
# the pipe once the process is gone: the request is written and left pending,
# as after a crash in the parser. Stopping the process instead (SIGSTOP)
# leaves that to chance: a stop takes effect when a thread of the process
# handles the signal, and on a busy Linux machine the compiler answers first.
_DIES_ON_ONE_FILE = r"""
  async createSourceFile(file, ...rest) {
    if (base(file) !== "crash.ts") return super.createSourceFile(file, ...rest);
    const child = this.client.process;
    child.stdout.removeAllListeners("data");
    const request = super.createSourceFile(file, ...rest);
    setTimeout(() => child.kill("SIGKILL"), 25);
    return request;
  }
"""

# The compiler is dead before the requests of its window are written: the wait
# blocks the event loop, so the death takes effect before the queued requests
# go out and before the helper can learn of it. Each write then fails, which
# the client reports twice (see isCompilerWriteError in ts/tsapi.cjs).
_DIES_BEFORE_ITS_REQUESTS_ARE_WRITTEN = r"""
  createSourceFile(file, ...rest) {
    if (base(file) === "crash.ts") {
      this.client.process.kill("SIGKILL");
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 100);
    }
    return super.createSourceFile(file, ...rest);
  }
"""

# A stopped compiler stands for one busy with a request: it does not see its
# stdin close, so it ends only when it is killed.
_FAILS_AND_STAYS_BUSY = r"""
  async createModuleResolver() { throw new Error("resolver failed"); }
  async close() { process.kill(this.client.process.pid, "SIGSTOP"); }
"""

_STAYS_BUSY = r"""
  async close() { process.kill(this.client.process.pid, "SIGSTOP"); }
"""

_NEVER_ANSWERS = r"""
  createSourceFile() { return new Promise(() => {}); }
"""

_NEVER_ANSWERS_AND_STAYS_BUSY = r"""
  createSourceFile() {
    process.kill(this.client.process.pid, "SIGSTOP");
    return new Promise(() => {});
  }
"""

# The compiler holds each answer until a message reaches it after the request, as one that
# golang/go#81759 stopped does: its read of stdin returns only then. A client waiting for its
# answers has nothing else to send, so only a ping ends the wait.
_STALLS_UNTIL_PINGED = r"""
  async createSourceFile(...args) {
    const connection = this.client.connection;
    if (!connection.pingsWake) {
      connection.pingsWake = [];
      const send = connection.sendRequest.bind(connection);
      connection.sendRequest = (type, ...rest) => {
        if (type === "ping") for (const wake of connection.pingsWake.splice(0)) wake();
        return send(type, ...rest);
      };
    }
    const answer = await super.createSourceFile(...args);
    await new Promise((resolve) => connection.pingsWake.push(resolve));
    return answer;
  }
"""

# Within each window of requests, the first sent is the last answered.
_ANSWERS_OUT_OF_ORDER = r"""
  async createSourceFile(...args) {
    const n = requests++;
    const sourceFile = await super.createSourceFile(...args);
    await new Promise((resolve) => setTimeout(resolve, 31 - (n % 32)));
    return sourceFile;
  }
"""

# A promise nobody awaits rejects with an error that looks like a failed write
# to a pipe, but comes from elsewhere.
_LOSES_A_REJECTION = r"""
  createSourceFile(...args) {
    Promise.reject(Object.assign(new Error("lost step"), { code: "__CODE__" }));
    return super.createSourceFile(...args);
  }
"""

# No compiler can be started, as when the package for the platform is missing.
# Each attempt adds a line to the file ATTEMPTS_ENV names.
_NO_COMPILER = r"""
import fs from "node:fs";
import * as real from "__REAL__";
export * from "__REAL__";

export class API extends real.API {
  constructor(options) {
    super(options);
    this.client.connect = async () => {
      fs.appendFileSync(process.env.__ATTEMPTS_ENV__, "attempt\n");
      throw new Error("no compiler for this platform");
    };
  }
}
"""

_NO_CLIENT_INTERNALS = r"""
export class API {
  constructor() { this.client = { connect: async () => {} }; }
}
"""


def _wrapped_typescript(tmp_path: Path, real: Path, api_body: str | None, *, module: str | None = None) -> Path:
    """A ``typescript`` package whose modules are the installed ones, except for the API class."""
    package = json.loads((real / "package.json").read_text(encoding="utf-8"))

    def url(specifier: str) -> str:
        return (real / package["exports"][specifier]).resolve().as_uri()

    fake = tmp_path / "wrapped" / "typescript"
    fake.mkdir(parents=True)
    modules = {"./async": "async.mjs", "./ast": "ast.mjs", "./ast/is": "is.mjs", "./fs": "fs.mjs"}
    (fake / "package.json").write_text(
        json.dumps(
            {
                "name": "typescript",
                "version": package["version"],
                "exports": {
                    **{specifier: f"./{name}" for specifier, name in modules.items()},
                    "./package.json": "./package.json",
                },
            }
        ),
        encoding="utf-8",
    )
    for specifier, name in modules.items():
        (fake / name).write_text(f'export * from "{url(specifier)}";\n', encoding="utf-8")
    if module is None:
        assert api_body is not None
        module = _ASYNC_MODULE.replace("__BODY__", api_body)
    for placeholder, value in (
        ("__REAL__", url("./async")),
        ("__PIDS_ENV__", PIDS_ENV),
        ("__ATTEMPTS_ENV__", ATTEMPTS_ENV),
    ):
        module = module.replace(placeholder, value)
    (fake / "async.mjs").write_text(module, encoding="utf-8")
    return fake


@pytest.fixture(params=["node", "bun"])
def runtime(request: pytest.FixtureRequest, typescript_toolchain: ts_bridge.Toolchain) -> str:
    if request.param == "node":
        if typescript_toolchain.runtime_kind != "node":
            pytest.skip("this job has no Node.js")
        assert typescript_toolchain.runtime is not None
        return typescript_toolchain.runtime
    bun = os.environ.get(BUN_ENV)
    if not bun:
        pytest.skip(f"{BUN_ENV} names no Bun binary")
    return bun


@pytest.fixture
def real_typescript(typescript_toolchain: ts_bridge.Toolchain) -> Path:
    assert typescript_toolchain.typescript_dir is not None
    return typescript_toolchain.typescript_dir


@pytest.fixture
def pid_file(tmp_path: Path) -> Iterator[Path]:
    """Where the wrapped API records its compiler processes. A failing test
    may leave a stopped one behind, which nothing else would ever end.
    """
    path = tmp_path / "compiler-pids.txt"
    yield path
    for pid in _compiler_pids(path):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _request(mode: str, typescript_dir: Path, **fields: object) -> bytes:
    return json.dumps({"protocol": 1, "mode": mode, "typescript_dir": str(typescript_dir), **fields}).encode()


def _routes_fields(root: Path) -> dict[str, object]:
    test_rule: dict[str, object] = {"dirs": [], "name": "$^"}
    return {
        "repo_root": str(root),
        "frontend_root": str(root),
        "tsconfig": None,
        "files": [],
        "clients": [],
        "test_rule": test_rule,
    }


def _run(runtime: str, body: bytes, pid_file: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    """Runs the helper; one that has not exited after EXIT_WITHIN_S fails the test with TimeoutExpired."""
    env = {**os.environ, PIDS_ENV: str(pid_file)} if pid_file is not None else None
    return subprocess.run(
        [runtime, str(ts_bridge.HELPER)], input=body, capture_output=True, timeout=EXIT_WITHIN_S, env=env, check=False
    )


def _compiler_pids(pid_file: Path) -> list[int]:
    return [int(line) for line in pid_file.read_text(encoding="utf-8").split()] if pid_file.exists() else []


def _assert_compilers_gone(pid_file: Path, *, started: int) -> None:
    """Every compiler the helper started is gone; a killed one may take a moment to be reaped."""
    pids = _compiler_pids(pid_file)
    deadline = time.monotonic() + EXIT_WITHIN_S
    while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (len(pids), [pid for pid in pids if alive(pid)]) == (started, [])


def _numbered_sources(root: Path, count: int) -> list[Path]:
    files = [root / f"f{i}.ts" for i in range(count)]
    for i, file in enumerate(files):
        file.write_text(f"export const v{i} = {i};\n", encoding="utf-8")
    return files


def _facts_with_one_fatal_file(runtime: str, fake: Path, root: Path, position: int) -> dict[str, Any]:
    """Facts of forty files of which the one at `position` kills the compiler.
    Returns that file's entry, having checked that every other file has its facts.
    """
    files = _numbered_sources(root, 40)
    crash = root / "crash.ts"
    crash.write_text("export const crash = 1;\n", encoding="utf-8")
    files[position] = crash
    proc = subprocess.run(
        [runtime, str(ts_bridge.HELPER)],
        input=_request("facts", fake, files=[str(f) for f in files]),
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    entries = json.loads(proc.stdout)["files"]
    assert [entry["path"] for entry in entries] == [str(f) for f in files]
    failed = entries.pop(position)
    assert (failed["status"], failed["elements"], failed["decls"]) == ("parse_failed", [], [])
    assert {entry["status"] for entry in entries} == {"ok"}
    expected = [f"v{i}" for i in range(40) if i != position]
    assert [[decl["name"] for decl in entry["decls"]] for entry in entries] == [[name] for name in expected]
    return failed


_POSITIONS = pytest.mark.parametrize("position", [3, 36], ids=["in-the-first-requests", "with-a-full-window-in-flight"])


@posix_only
@_POSITIONS
def test_a_compiler_death_fails_only_the_file_that_caused_it(
    runtime: str, real_typescript: Path, tmp_path: Path, position: int
) -> None:
    """The compiler process dies on one file of forty while other requests are
    in flight. The client leaves all of them pending; the helper must fail
    them, start a compiler again and report only the file that kills it alone.
    """
    fake = _wrapped_typescript(tmp_path, real_typescript, _DIES_ON_ONE_FILE)
    failed = _facts_with_one_fatal_file(runtime, fake, tmp_path, position)
    assert failed["error"] == "Error: the compiler process exited (SIGKILL)"


@posix_only
@_POSITIONS
def test_requests_written_to_a_dead_compiler_fail_only_the_file_that_killed_it(
    runtime: str, real_typescript: Path, tmp_path: Path, position: int
) -> None:
    """A request made after the compiler died, but before its exit was
    reported, fails in the write, or on a connection that has seen the
    compiler's stdout end. The client then raises a write's error a
    second time where nothing can catch it, which must not end the helper.
    Whether the write or the exit is seen first for the file retried alone is
    the runtime's choice, and so is the wording of a failed write.
    """
    fake = _wrapped_typescript(tmp_path, real_typescript, _DIES_BEFORE_ITS_REQUESTS_ARE_WRITTEN)
    failed = _facts_with_one_fatal_file(runtime, fake, tmp_path, position)
    assert failed["error"].startswith(("Error: the compiler process exited (", "Error: the compiler process is gone ("))


@posix_only
def test_a_failed_request_ends_the_helper_and_its_compilers(
    runtime: str, real_typescript: Path, tmp_path: Path, pid_file: Path
) -> None:
    """`routes` fails after two compiler processes were started, and neither
    ends when it is closed: the helper still exits at once, with the failure
    on stderr, and leaves neither behind.
    """
    fake = _wrapped_typescript(tmp_path, real_typescript, _FAILS_AND_STAYS_BUSY)
    proc = _run(runtime, _request("routes", fake, **_routes_fields(tmp_path)), pid_file)
    assert (proc.returncode, proc.stdout) == (1, b""), proc.stderr.decode()
    stderr = proc.stderr.decode()
    assert stderr.startswith("helper: request failed: Error: resolver failed\n")
    _assert_compilers_gone(pid_file, started=2)


@posix_only
def test_an_answered_request_ends_the_helper_and_its_compilers(
    runtime: str, real_typescript: Path, tmp_path: Path, pid_file: Path
) -> None:
    files = _numbered_sources(tmp_path, 3)
    fake = _wrapped_typescript(tmp_path, real_typescript, _STAYS_BUSY)
    proc = _run(runtime, _request("facts", fake, files=[str(f) for f in files]), pid_file)
    assert proc.returncode == 0, proc.stderr.decode()
    assert [entry["status"] for entry in json.loads(proc.stdout)["files"]] == ["ok", "ok", "ok"]
    _assert_compilers_gone(pid_file, started=1)


def test_a_rejected_request_ends_the_helper(runtime: str, real_typescript: Path) -> None:
    proc = _run(runtime, _request("facts", real_typescript, files="a.ts"))
    assert proc.returncode == 2
    assert proc.stderr == b""
    assert "files must be an array" in json.loads(proc.stdout)["protocol_error"]


@posix_only
def test_a_terminated_helper_takes_its_compiler_with_it(
    runtime: str, real_typescript: Path, tmp_path: Path, pid_file: Path
) -> None:
    files = _numbered_sources(tmp_path, 1)
    fake = _wrapped_typescript(tmp_path, real_typescript, _NEVER_ANSWERS_AND_STAYS_BUSY)
    # The helper's output goes nowhere: a compiler left behind would hold a pipe open and block its reader.
    process = subprocess.Popen(
        [runtime, str(ts_bridge.HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**os.environ, PIDS_ENV: str(pid_file)},
    )
    try:
        assert process.stdin is not None
        process.stdin.write(_request("facts", fake, files=[str(f) for f in files]))
        process.stdin.close()
        deadline = time.monotonic() + 30
        while not _compiler_pids(pid_file) and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert process.poll() is None, "the helper waits on a request that is never answered"
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=EXIT_WITHIN_S) == -signal.SIGTERM
    finally:
        process.kill()
        process.wait()
    _assert_compilers_gone(pid_file, started=1)


@posix_only
def test_a_helper_killed_at_the_timeout_leaves_no_idle_compiler(
    typescript_toolchain: ts_bridge.Toolchain,
    real_typescript: Path,
    tmp_path: Path,
    pid_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bridge's timeout kills the helper outright, so the helper cannot
    clean up: a compiler waiting for its next request ends when the pipe from
    the helper closes. (One busy with a request does not; killing it too is
    for the bridge to do.)
    """
    files = _numbered_sources(tmp_path, 1)
    fake = _wrapped_typescript(tmp_path, real_typescript, _NEVER_ANSWERS)
    monkeypatch.setenv(PIDS_ENV, str(pid_file))
    toolchain = dataclasses.replace(typescript_toolchain, typescript_dir=fake)
    with pytest.raises(ts_bridge.HelperError) as info:
        ts_bridge.run_helper(toolchain, "facts", {"files": [str(f) for f in files]}, timeout_s=3)
    assert info.value.step == "timeout"
    _assert_compilers_gone(pid_file, started=1)


def _toolchain_under(runtime: str, toolchain: ts_bridge.Toolchain, typescript_dir: Path) -> ts_bridge.Toolchain:
    """``toolchain`` with the ``runtime`` fixture's binary, so that its command is the one the bridge runs."""
    kind: ts_bridge.RuntimeKind = "bun" if runtime == os.environ.get(BUN_ENV) else "node"
    return dataclasses.replace(toolchain, runtime=runtime, runtime_kind=kind, typescript_dir=typescript_dir)


@posix_only
def test_an_oracle_killed_at_the_timeout_leaves_no_busy_compiler(
    runtime: str,
    typescript_toolchain: ts_bridge.Toolchain,
    real_typescript: Path,
    tmp_path: Path,
    pid_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``verify`` kills an oracle that does not finish. Its compiler, stopped
    here as one busy with a request is, does not see its stdin close: only the
    kill of the oracle's whole process group ends it.
    """
    source = tmp_path / "src"
    source.mkdir()
    _numbered_sources(source, 1)
    fake = _wrapped_typescript(tmp_path, real_typescript, _NEVER_ANSWERS_AND_STAYS_BUSY)
    monkeypatch.setenv(PIDS_ENV, str(pid_file))
    monkeypatch.setattr(verify, "ORACLE_TIMEOUT_S", 3)
    toolchain = _toolchain_under(runtime, typescript_toolchain, fake)
    with pytest.raises(verify.CannotRun, match="TimeoutExpired"):
        verify.run_oracle(
            toolchain.runtime_argv(),
            verify.ORACLES_DIR / "decl_oracle.cjs",
            [str(fake), str(source), str(tmp_path / "out.json")],
        )
    _assert_compilers_gone(pid_file, started=1)


# Far above the oracle's run on five files and its pings 100 ms apart, and far below the 300 s it
# would otherwise be given: without the pings the compiler never answers, and the run ends here.
_PINGED_AWAKE_WITHIN_S = 60


@posix_only
@pytest.mark.parametrize("oracle", ["decl_oracle.cjs", "jsx_oracle.cjs"])
def test_an_oracle_pings_its_stalled_compiler_awake(
    oracle: str,
    runtime: str,
    typescript_toolchain: ts_bridge.Toolchain,
    real_typescript: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oracle pings its compiler as the helper does, so a compiler stopped
    in its read of stdin goes on, and the oracle's answer is the one it gives
    with the unwrapped compiler.
    """
    source = tmp_path / "src"
    source.mkdir()
    for i in range(5):
        (source / f"c{i}.tsx").write_text(f"export const C{i} = () => <div />;\n", encoding="utf-8")
    fake = _wrapped_typescript(tmp_path, real_typescript, _STALLS_UNTIL_PINGED)
    monkeypatch.setattr(verify, "ORACLE_TIMEOUT_S", _PINGED_AWAKE_WITHIN_S)

    def answer(typescript_dir: Path) -> dict[str, Any]:
        out = tmp_path / "out.json"
        arguments = {
            "decl_oracle.cjs": [str(typescript_dir), str(source), str(out)],
            "jsx_oracle.cjs": [str(typescript_dir), str(tmp_path), "src", str(source), str(out)],
        }[oracle]
        toolchain = _toolchain_under(runtime, typescript_toolchain, typescript_dir)
        verify.run_oracle(toolchain.runtime_argv(), verify.ORACLES_DIR / oracle, arguments)
        return json.loads(out.read_text(encoding="utf-8"))

    pinged = answer(fake)
    unwrapped = answer(real_typescript)
    assert len(unwrapped["decls" if oracle == "decl_oracle.cjs" else "elements"]) == 5
    assert pinged == unwrapped


def test_the_declaration_oracle_writes_no_lone_surrogate(
    runtime: str, typescript_toolchain: ts_bridge.Toolchain, real_typescript: Path, tmp_path: Path
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "o.ts").write_text('export const o = { "\\ud800": () => 1 };\n', encoding="utf-8")
    out = tmp_path / "out.json"
    toolchain = _toolchain_under(runtime, typescript_toolchain, real_typescript)
    verify.run_oracle(
        toolchain.runtime_argv(), verify.ORACLES_DIR / "decl_oracle.cjs", [str(real_typescript), str(source), str(out)]
    )

    rows = json.loads(out.read_text(encoding="utf-8"))["decls"]
    assert "\ufffd" in {row["name"] for row in rows}, rows


# The Python process that starts a script the way the tool does, and waits for it.
_BRIDGE = """
import pickle, sys
from stack_intel import ts_bridge, verify

with open(sys.argv[1], "rb") as stream:
    toolchain, oracle, arguments = pickle.load(stream)
if oracle is None:
    ts_bridge.run_helper(toolchain, "facts", arguments, timeout_s=120)
else:
    verify.run_oracle(toolchain.runtime_argv(), verify.ORACLES_DIR / oracle, arguments)
"""


def _parent(pid: int) -> int:
    return int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, check=True).stdout)


@posix_only
@pytest.mark.parametrize("script", ["helper.cjs", "decl_oracle.cjs", "jsx_oracle.cjs"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["started-directly", "behind-a-wrapper-that-stays-its-parent"])
def test_a_script_ends_with_its_compiler_when_the_python_process_that_started_it_is_killed(
    wrapped: bool,
    script: str,
    runtime: str,
    typescript_toolchain: ts_bridge.Toolchain,
    real_typescript: Path,
    tmp_path: Path,
    pid_file: Path,
) -> None:
    """A script leads a session of its own, so the kill of the Python process's
    group (a client ending its MCP server) reaches neither the script nor its
    compiler, and a killed process can pass nothing on. The script waits here
    on a request that is never answered, and its compiler is stopped, so
    neither would end by itself.

    Behind a wrapper script that does not ``exec`` the runtime, the script's
    parent is the wrapper, which lives on; what tells the script is that the
    process named in ``STACK_INTEL_PARENT_PID`` is gone.
    """
    source = tmp_path / "src"
    source.mkdir()
    files = [str(f) for f in _numbered_sources(source, 1)]
    fake = _wrapped_typescript(tmp_path, real_typescript, _NEVER_ANSWERS_AND_STAYS_BUSY)
    out = str(tmp_path / "out.json")
    arguments = {
        "helper.cjs": {"files": files},
        "decl_oracle.cjs": [str(fake), str(source), out],
        "jsx_oracle.cjs": [str(fake), str(tmp_path), "src", str(source), out],
    }[script]
    call = tmp_path / "call.pickle"
    toolchain = _toolchain_under(runtime, typescript_toolchain, fake)
    if wrapped:
        wrapper = tmp_path / "wrapper" / "runtime"
        wrapper.parent.mkdir()
        wrapper.write_text(f'#!/bin/sh\n"{runtime}" "$@"\nexit $?\n', encoding="utf-8")
        wrapper.chmod(0o755)
        toolchain = dataclasses.replace(toolchain, runtime=str(wrapper))
    call.write_bytes(pickle.dumps((toolchain, None if script == "helper.cjs" else script, arguments)))
    errors = tmp_path / "bridge-stderr.txt"
    with errors.open("wb") as stderr:
        bridge = subprocess.Popen(
            [sys.executable, "-c", _BRIDGE, str(call)],
            env={**os.environ, PIDS_ENV: str(pid_file)},
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 30
        while not _compiler_pids(pid_file) and bridge.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bridge.poll() is None, errors.read_text(encoding="utf-8")
        (compiler,) = _compiler_pids(pid_file)
        client = _parent(compiler)
        assert _parent(_parent(client) if wrapped else client) == bridge.pid
        assert os.getsid(client) != os.getsid(bridge.pid), "the group kill below does not reach the script"
    finally:
        os.killpg(bridge.pid, signal.SIGKILL)
        bridge.wait()
    killed = time.monotonic()
    while (alive(client) or alive(compiler)) and time.monotonic() - killed < ORPHAN_GONE_WITHIN_S:
        time.sleep(0.02)
    assert (alive(client), alive(compiler)) == (False, False), f"{script} or its compiler outlived the Python process"


@posix_only
def test_a_helper_whose_starter_is_already_gone_does_no_work(
    runtime: str, real_typescript: Path, tmp_path: Path
) -> None:
    """The process that started the helper can die before the helper has read
    its parent's id, which then never changes.
    """
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    files = _numbered_sources(tmp_path, 1)
    result = subprocess.run(
        [runtime, str(ts_bridge.HELPER)],
        input=_request("facts", real_typescript, files=[str(f) for f in files]),
        capture_output=True,
        timeout=EXIT_WITHIN_S,
        env={**os.environ, ts_bridge.PARENT_PID_ENV: str(gone.pid)},
        check=False,
    )
    assert (result.returncode, result.stdout) == (1, b"")


def test_facts_come_back_in_request_order_when_answers_do_not(
    runtime: str, real_typescript: Path, tmp_path: Path
) -> None:
    files = _numbered_sources(tmp_path, 100)
    fake = _wrapped_typescript(tmp_path, real_typescript, _ANSWERS_OUT_OF_ORDER)
    proc = subprocess.run(
        [runtime, str(ts_bridge.HELPER)],
        input=_request("facts", fake, files=[str(f) for f in files]),
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    entries = json.loads(proc.stdout)["files"]
    assert [entry["path"] for entry in entries] == [str(f) for f in files]
    assert [[decl["name"] for decl in entry["decls"]] for entry in entries] == [[f"v{i}"] for i in range(100)]


@pytest.mark.parametrize("code", ["EPIPE", "ERR_STREAM_DESTROYED", "ERR_STREAM_WRITE_AFTER_END"])
def test_a_lost_rejection_with_a_pipe_error_code_still_fails_the_request(
    runtime: str, real_typescript: Path, tmp_path: Path, code: str
) -> None:
    """The helper lets pass the errors the client raises a second time for a
    write to a dead compiler. It knows them by identity: any other rejection
    nobody handles is a lost step of the analysis, whatever code it carries,
    and must fail the request instead of answering without that step.
    """
    files = _numbered_sources(tmp_path, 3)
    fake = _wrapped_typescript(tmp_path, real_typescript, _LOSES_A_REJECTION.replace("__CODE__", code))
    proc = _run(runtime, _request("facts", fake, files=[str(f) for f in files]))
    assert (proc.returncode, proc.stdout) == (1, b""), proc.stderr.decode()
    assert proc.stderr.decode().startswith("helper: request failed: Error: lost step\n")


def test_a_compiler_that_cannot_start_fails_the_request_once(
    runtime: str, real_typescript: Path, tmp_path: Path
) -> None:
    """No file can be parsed without a compiler, so the request fails with the
    reason, as `routes` does, instead of answering with every file
    `parse_failed` after one attempt to start a compiler per file.
    """
    files = _numbered_sources(tmp_path, 5)
    fake = _wrapped_typescript(tmp_path, real_typescript, None, module=_NO_COMPILER)
    attempts = tmp_path / "attempts.txt"
    proc = subprocess.run(
        [runtime, str(ts_bridge.HELPER)],
        input=_request("facts", fake, files=[str(f) for f in files]),
        capture_output=True,
        timeout=EXIT_WITHIN_S,
        env={**os.environ, ATTEMPTS_ENV: str(attempts)},
        check=False,
    )
    assert (proc.returncode, proc.stdout) == (1, b""), proc.stderr.decode()
    assert proc.stderr.decode().startswith("helper: request failed: Error: no compiler for this platform\n")
    assert attempts.read_text(encoding="utf-8") == "attempt\n"


def test_a_client_without_the_fields_the_helper_reads_is_refused_by_name(
    runtime: str, real_typescript: Path, tmp_path: Path
) -> None:
    """The helper makes a dead compiler fail its requests through two fields of
    the client that the package does not document. A package without them is
    refused before any request, not left to hang on the first crash.
    """
    fake = _wrapped_typescript(tmp_path, real_typescript, None, module=_NO_CLIENT_INTERNALS)
    proc = _run(runtime, _request("facts", fake, files=[]))
    assert proc.returncode == 2, proc.stderr.decode()
    reason = json.loads(proc.stdout)["protocol_error"]
    assert str(fake) in reason
    assert "typescript/async client without the connect(), process and connection" in reason
    assert 'run "stack-intel setup"' in reason
    assert "\n" not in reason


def _lost_promises(toolchain: ts_bridge.Toolchain, files: list[Path]) -> list[dict[str, object]]:
    proc = subprocess.run(
        [
            *toolchain.runtime_argv(),
            str(Path(__file__).with_name("async_check.cjs")),
            str(ts_bridge.HELPER_DIR),
            str(toolchain.typescript_dir),
            *map(str, files),
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout)


# Session.api keeps the promise of the compiler it is starting, so that every
# file of a window waits for the same one. MemberWrites keeps the promise of
# each answer it is working out, so that every reader waits for the same one.
# Compiler.resolveModule keeps the promise of each question for every import that asks it, and of its recording
# for the end of the scan.
# The last two answer at once: a snapshot holds its projects, a program its options.
_PROMISES_KEPT_ON_PURPOSE = {
    "ts": [
        ("facts.cjs", "this.ts.openApi({ cwd: process.cwd() })"),
        ("member_writes.cjs", "this.resolveWrites(this.sitesNamed(name))"),
        ("member_writes.cjs", "this.findUnreadable(holder)"),
        ("member_writes.cjs", "this.findHandedTo(holder)"),
        ("member_writes.cjs", "this.findReach(holder)"),
        ("member_writes.cjs", "this.fileByMark(this.unreadableSites())"),
        ("member_writes.cjs", "this.fileByMark(this.allArguments())"),
        ("member_writes.cjs", "this.makeMark(base, keys)"),
        ("member_writes.cjs", "this.traceWrites(sites, byHolder, files)"),
        ("member_writes.cjs", "this.writesOnCalls(sites.filter((site) => files.has(site.write.at.getSourceFile())))"),
        ("nav.cjs", "entry.project.program.getCompilerOptions()"),
        ("routes.cjs", "this.renameEdgesOf(node, src.sf, edges)"),
        ("tsapi.cjs", "this.resolver.resolveModuleName(name, from)"),
        ("tsapi.cjs", "this.record(resolution, this.recorder.resolveModuleName(name, from))"),
        ("tsapi.cjs", "snapshot.getProjects()"),
    ]
}


@pytest.mark.parametrize("unit", ["ts", "jsx_oracle", "decl_oracle"])
def test_the_helper_loses_no_promise(typescript_toolchain: ts_bridge.Toolchain, unit: str) -> None:
    """A missed ``await`` in the helper does not throw: the promise is truthy,
    an array of promises has a length, and a visitor that returns one stops
    pruning its walk. So the sources are checked: no function that returns a
    promise goes to an array method or a synchronous walk, and no request to
    the compiler or call of an async function is left without ``await`` or
    ``return``. The helper's modules are one unit, each oracle its own, since
    the check goes by name.
    """
    oracles = ts_bridge.TOOL_DIR / "oracles"
    files = sorted(ts_bridge.HELPER_DIR.glob("*.cjs")) if unit == "ts" else [oracles / f"{unit}.cjs"]
    findings = _lost_promises(typescript_toolchain, files)
    kept = _PROMISES_KEPT_ON_PURPOSE.get(unit, [])
    unexpected = [f for f in findings if (f["file"], f["source"]) not in kept]
    assert [f"{f['file']}:{f['line']}: {f['what']}: {f['source']}" for f in unexpected] == []
    assert len(findings) == len(kept)


_LOSES_PROMISES = """\
class A {
  async ask(x) { return x; }
  relay(x) { return this.ask(x); }
  field = async (x) => x;
  async lost(xs, root, p) {
    xs.map(async (x) => x);
    xs.forEach((x) => this.ask(x));
    xs.filter((x) => this.relay(x));
    walkNodes(ts, root, (node) => { return this.ask(node); });
    const value = this.ask(1);
    this.member = this.relay(2);
    if (this.ask(3)) return value;
    this.ask(4);
    if (!this.program.getSourceFile(p)) return null;
    const names = program.getSourceFileNames();
    const first = this.checker.getSymbolAtLocation(root).name;
    xs.map(this.ask, this);
    xs.forEach(this.relay.bind(this));
    Array.from(xs, async (x) => x);
    Array.from(xs, this.field);
    if (this.field(5)) return names;
    return this.ask(6)[0];
  }
  async kept(xs, flag, node, p) {
    await Promise.all(xs.map((x) => this.ask(x)));
    await Promise.all(Array.from(xs, this.field));
    const [a, b] = await Promise.all([this.ask(1), this.relay(2)]);
    const c = await (flag ? this.ask(a) : this.relay(b));
    for (const x of xs) await this.ask(x);
    xs.map((x) => x + c);
    this.ask(5).catch(() => {});
    const sf = node.getSourceFile();
    const key = this.api.getCanonicalFileName(p);
    const program = snapshot.getProgram(key);
    const text = JSON.parse(await this.field(sf));
    if (!(await this.program.getSourceFile(p))) return text;
    return this.relay(6);
  }
  parse(text) { return this.ask(text); }
}
"""


def test_the_lost_promise_check_finds_each_way_to_lose_one(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    sample = tmp_path / "sample.cjs"
    sample.write_text(_LOSES_PROMISES, encoding="utf-8")
    findings = _lost_promises(typescript_toolchain, [sample])
    callback = "the callback given to {} returns a promise that nothing awaits"
    call = "the promise of this call is neither awaited nor returned"
    assert [(f["line"], f["what"]) for f in findings] == [
        (6, callback.format("map")),
        (7, callback.format("forEach")),
        (8, callback.format("filter")),
        (9, callback.format("walkNodes")),
        (10, call),
        (11, call),
        (12, call),
        (13, call),
        (14, call),
        (15, call),
        (16, call),
        (17, callback.format("map")),
        (18, callback.format("forEach")),
        (19, callback.format("from")),
        (20, callback.format("from")),
        (21, call),
        (22, call),
    ]
