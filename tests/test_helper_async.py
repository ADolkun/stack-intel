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

import pytest

from stack_intel import ts_bridge, verify

BUN_ENV = "STACK_INTEL_TEST_BUN"
PIDS_ENV = "STACK_INTEL_TEST_COMPILER_PIDS"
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
# flight. Stopped first, it cannot answer before it is killed, so the request
# is written, unanswered and left pending by the client, as after a crash in
# the parser.
_DIES_ON_ONE_FILE = r"""
  async createSourceFile(file, ...rest) {
    if (base(file) !== "crash.ts") return super.createSourceFile(file, ...rest);
    const child = this.client.process;
    process.kill(child.pid, "SIGSTOP");
    const request = super.createSourceFile(file, ...rest);
    setTimeout(() => child.kill("SIGKILL"), 25);
    return request;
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

# Within each window of requests, the first sent is the last answered.
_ANSWERS_OUT_OF_ORDER = r"""
  async createSourceFile(...args) {
    const n = requests++;
    const sourceFile = await super.createSourceFile(...args);
    await new Promise((resolve) => setTimeout(resolve, 31 - (n % 32)));
    return sourceFile;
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
        module = _ASYNC_MODULE.replace("__BODY__", api_body).replace("__REAL__", url("./async"))
    (fake / "async.mjs").write_text(module.replace("__PIDS_ENV__", PIDS_ENV), encoding="utf-8")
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
    may leave a stopped one behind, which nothing else would ever end."""
    path = tmp_path / "compiler-pids.txt"
    yield path
    for pid in _compiler_pids(path):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _request(mode: str, typescript_dir: Path, **fields: object) -> bytes:
    return json.dumps({"protocol": 1, "mode": mode, "typescript_dir": str(typescript_dir), **fields}).encode()


def _routes_fields(root: Path) -> dict[str, object]:
    return {"repo_root": str(root), "frontend_root": str(root), "tsconfig": None, "files": [], "clients": []}


def _run(runtime: str, body: bytes, pid_file: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    """Runs the helper; one that has not exited after EXIT_WITHIN_S fails the test with TimeoutExpired."""
    env = {**os.environ, PIDS_ENV: str(pid_file)} if pid_file is not None else None
    return subprocess.run(
        [runtime, str(ts_bridge.HELPER)], input=body, capture_output=True, timeout=EXIT_WITHIN_S, env=env
    )


def _compiler_pids(pid_file: Path) -> list[int]:
    return [int(line) for line in pid_file.read_text(encoding="utf-8").split()] if pid_file.exists() else []


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _assert_compilers_gone(pid_file: Path, *, started: int) -> None:
    """Every compiler the helper started is gone; a killed one may take a moment to be reaped."""
    pids = _compiler_pids(pid_file)
    deadline = time.monotonic() + EXIT_WITHIN_S
    while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (len(pids), [pid for pid in pids if _alive(pid)]) == (started, [])


def _numbered_sources(root: Path, count: int) -> list[Path]:
    files = [root / f"f{i}.ts" for i in range(count)]
    for i, file in enumerate(files):
        file.write_text(f"export const v{i} = {i};\n", encoding="utf-8")
    return files


@posix_only
@pytest.mark.parametrize("position", [3, 36], ids=["in-the-first-requests", "with-a-full-window-in-flight"])
def test_a_compiler_death_fails_only_the_file_that_caused_it(
    runtime: str, real_typescript: Path, tmp_path: Path, position: int
) -> None:
    """The compiler process dies on one file of forty while other requests are
    in flight. The client leaves all of them pending; the helper must fail
    them, start a compiler again and report only the file that kills it alone."""
    files = _numbered_sources(tmp_path, 40)
    crash = tmp_path / "crash.ts"
    crash.write_text("export const crash = 1;\n", encoding="utf-8")
    files[position] = crash
    fake = _wrapped_typescript(tmp_path, real_typescript, _DIES_ON_ONE_FILE)
    proc = subprocess.run(
        [runtime, str(ts_bridge.HELPER)],
        input=_request("facts", fake, files=[str(f) for f in files]),
        capture_output=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    entries = json.loads(proc.stdout)["files"]
    assert [entry["path"] for entry in entries] == [str(f) for f in files]
    failed = entries.pop(position)
    assert (failed["status"], failed["error"]) == ("parse_failed", "Error: the compiler process exited (SIGKILL)")
    assert (failed["elements"], failed["decls"]) == ([], [])
    assert {entry["status"] for entry in entries} == {"ok"}
    expected = [f"v{i}" for i in range(40) if i != position]
    assert [[decl["name"] for decl in entry["decls"]] for entry in entries] == [[name] for name in expected]


@posix_only
def test_a_failed_request_ends_the_helper_and_its_compilers(
    runtime: str, real_typescript: Path, tmp_path: Path, pid_file: Path
) -> None:
    """`routes` fails after two compiler processes were started, and neither
    ends when it is closed: the helper still exits at once, with the failure
    on stderr, and leaves neither behind."""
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
    assert proc.returncode == 2 and proc.stderr == b""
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
    for the bridge to do.)"""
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
    kill of the oracle's whole process group ends it."""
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
def test_a_script_ends_with_its_compiler_when_the_python_process_that_started_it_is_killed(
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
    neither would end by itself."""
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
        assert _parent(client) == bridge.pid
        assert os.getsid(client) != os.getsid(bridge.pid), "the group kill below does not reach the script"
    finally:
        os.killpg(bridge.pid, signal.SIGKILL)
        bridge.wait()
    killed = time.monotonic()
    while (_alive(client) or _alive(compiler)) and time.monotonic() - killed < ORPHAN_GONE_WITHIN_S:
        time.sleep(0.02)
    assert (_alive(client), _alive(compiler)) == (False, False), f"{script} or its compiler outlived the Python process"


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
    )
    assert proc.returncode == 0, proc.stderr.decode()
    entries = json.loads(proc.stdout)["files"]
    assert [entry["path"] for entry in entries] == [str(f) for f in files]
    assert [[decl["name"] for decl in entry["decls"]] for entry in entries] == [[f"v{i}"] for i in range(100)]


def test_a_client_without_the_fields_the_helper_reads_is_refused_by_name(
    runtime: str, real_typescript: Path, tmp_path: Path
) -> None:
    """The helper makes a dead compiler fail its requests through two fields of
    the client that the package does not document. A package without them is
    refused before any request, not left to hang on the first crash."""
    fake = _wrapped_typescript(tmp_path, real_typescript, None, module=_NO_CLIENT_INTERNALS)
    proc = _run(runtime, _request("facts", fake, files=[]))
    assert proc.returncode == 2, proc.stderr.decode()
    reason = json.loads(proc.stdout)["protocol_error"]
    assert str(fake) in reason and "typescript/async client without the connect(), process and connection" in reason
    assert 'run "stack-intel setup"' in reason and "\n" not in reason


def _lost_promises(toolchain: ts_bridge.Toolchain, files: list[Path]) -> list[dict]:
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
    )
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout)


# Session.api keeps the promise of the compiler it is starting, so that every
# file of a window waits for the same one.
_PROMISES_KEPT_ON_PURPOSE = [("facts.cjs", "this.ts.openApi({ cwd: process.cwd() })")]


def test_the_helper_loses_no_promise(typescript_toolchain: ts_bridge.Toolchain) -> None:
    """A missed ``await`` in the helper does not throw: the promise is truthy,
    an array of promises has a length, and a visitor that returns one stops
    pruning its walk. So the sources are checked: no callback that returns a
    promise goes to an array method or a synchronous walk, and no call of an
    async function is left without ``await`` or ``return``."""
    findings = _lost_promises(typescript_toolchain, sorted(ts_bridge.HELPER_DIR.glob("*.cjs")))
    unexpected = [f for f in findings if (f["file"], f["source"]) not in _PROMISES_KEPT_ON_PURPOSE]
    assert [f"{f['file']}:{f['line']}: {f['what']}: {f['source']}" for f in unexpected] == []
    assert len(findings) == len(_PROMISES_KEPT_ON_PURPOSE)


_LOSES_PROMISES = """\
class A {
  async ask(x) { return x; }
  relay(x) { return this.ask(x); }
  async lost(xs, root) {
    xs.map(async (x) => x);
    xs.forEach((x) => this.ask(x));
    xs.filter((x) => this.relay(x));
    walkNodes(ts, root, (node) => { return this.ask(node); });
    const value = this.ask(1);
    this.field = this.relay(2);
    if (this.ask(3)) return value;
    this.ask(4);
  }
  async kept(xs, flag) {
    await Promise.all(xs.map((x) => this.ask(x)));
    const [a, b] = await Promise.all([this.ask(1), this.relay(2)]);
    const c = await (flag ? this.ask(a) : this.relay(b));
    for (const x of xs) await this.ask(x);
    xs.map((x) => x + c);
    this.ask(5).catch(() => {});
    return this.relay(6);
  }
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
        (5, callback.format("map")),
        (6, callback.format("forEach")),
        (7, callback.format("filter")),
        (8, callback.format("walkNodes")),
        (9, call),
        (10, call),
        (11, call),
        (12, call),
    ]
