"""Running the packaged FastAPI oracle under the consumer's Python.

This is the only place code of the analyzed repository runs, for exactly three
commands: ``capture``, ``verify`` (its ``library-capture`` check) and
``runtime-check``. The oracle runs in a subprocess from an empty temporary
directory, with a timeout, and with a clean environment: ``PATH``, ``HOME``,
``LANG`` and ``LC_ALL`` when set, ``TMPDIR``, ``TMP`` and ``TEMP`` naming a
directory removed after the run, plus the configured ``env``. It runs in a
process group of its own, killed when it exits, times out, or this process
gets SIGTERM, SIGHUP or SIGINT.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from pathlib import Path

from stack_intel.config import CaptureConfig
from stack_intel.oracles import fastapi_oracle

ORACLE = Path(fastapi_oracle.__file__).resolve()
TIMEOUT_S = 300
INHERITED_ENV = ("PATH", "HOME", "LANG", "LC_ALL")
TEMP_ENV = ("TMPDIR", "TMP", "TEMP")
OUTPUT_TAIL_BYTES = 16384
# A killed process is reaped at once; the bound is for a kernel that does not deliver the signal.
REAP_S = 5.0


class OracleRunError(Exception):
    """The oracle could not run or failed; the message says why."""


class _Interrupted(BaseException):
    """This process got a signal that ends it while the oracle ran; its process group is killed first."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


ENDING_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


def clean_environment(env: Mapping[str, str], temp: Path) -> dict[str, str]:
    """The inherited names, the temporary directory ``temp`` and ``env``, which wins. The oracle exits
    without running the app's exit handlers, so what the app creates in ``temp`` is removed with it."""
    inherited = {name: os.environ[name] for name in INHERITED_ENV if name in os.environ}
    return {**inherited, **dict.fromkeys(TEMP_ENV, str(temp)), **env}


def resolve_python(value: Path, repo_root: Path, *, label: str, from_cwd: bool) -> Path:
    """``value`` as an absolute path, taken from the repository root (and first
    from the current directory when ``from_cwd``). The path is not resolved: a
    virtual environment's interpreter is found through the link's own location."""
    path = value.expanduser()
    bases = [] if path.is_absolute() else [*([Path.cwd()] if from_cwd else []), repo_root]
    for candidate in [path] if path.is_absolute() else [base / path for base in bases]:
        if candidate.is_file():
            return candidate
    where = f", from {' or '.join(str(base) for base in bases)}" if bases else ""
    raise OracleRunError(f"{label} {value}: no such file{where}")


def interpreter(option: Path | None, capture: CaptureConfig | None, repo_root: Path) -> Path:
    """``--python``, else the configured interpreter."""
    if option is not None:
        return resolve_python(option, repo_root, label="--python", from_cwd=True)
    if capture is None:
        raise OracleRunError("give --python, or set python in [backend.capture]")
    return resolve_python(Path(capture.python), repo_root, label="[backend.capture] python", from_cwd=False)


def _run(command: Sequence[str], cwd: Path, logs: Path, env: Mapping[str, str]) -> int:
    """The exit code of ``command``, run in a session of its own with its output in ``logs``. It waits
    for that process alone, not for EOF on its output, so a thread or child the app leaves running
    cannot keep this call waiting. Once it exits or times out, its process group is killed: a child
    the app started in it does not outlive the run (one that left the group, through ``setsid``,
    ``setpgid`` or a double fork, does)."""
    pending: list[int] = []
    try:
        with ExitStack() as restore:
            _defer_ending_signals(pending, restore)
            _raise_pending(pending)
            with (logs / "stdout.txt").open("wb") as stdout, (logs / "stderr.txt").open("wb") as stderr:
                process = subprocess.Popen(
                    command, stdout=stdout, stderr=stderr, cwd=cwd, env=dict(env), start_new_session=True
                )
                try:
                    _wait_unreaped(process.pid, command, pending)
                finally:
                    _kill_group(process.pid)
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(REAP_S)
        if process.returncode is None:
            raise subprocess.SubprocessError(f"{command[0]} exited but was not reaped within {REAP_S} s")
        return process.returncode
    finally:
        _raise_pending(pending)


def _defer_ending_signals(pending: list[int], restore: ExitStack) -> None:
    """While the oracle runs in a session of its own, a signal that ends this process would leave it
    running: such a signal is only appended to ``pending``, and `_raise_pending` turns it into
    `_Interrupted` where the group is sure to be killed on the way out; `run_oracle` then delivers it
    again. A handler that raised could fire between the fork and the ``try`` that kills the group.
    Each previous handler is put back by ``restore``. A signal this process ignores (SIGHUP under
    ``nohup``) ends nothing and stays ignored. Only the main thread can set handlers."""
    if threading.current_thread() is not threading.main_thread():
        return
    for signum in ENDING_SIGNALS:
        previous = signal.getsignal(signum)
        if previous is signal.SIG_IGN:
            continue
        # Registered before the swap, so no handler of ours is ever left without its restore.
        restore.callback(signal.signal, signum, previous)
        signal.signal(signum, lambda signum, _frame: pending.append(signum))


def _raise_pending(pending: list[int]) -> None:
    if pending:
        raise _Interrupted(pending[0])


def _wait_unreaped(pid: int, command: Sequence[str], pending: list[int]) -> None:
    """Waits for ``pid`` to exit, or for a signal in ``pending``, without reaping it: while it is
    unreaped its id, which is also the process group's, cannot be reused, so the group kill cannot
    reach an unrelated process."""
    deadline = time.monotonic() + TIMEOUT_S
    delay = 0.001
    while os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
        _raise_pending(pending)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, TIMEOUT_S)
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        # No process is left in the group; macOS reports EPERM instead when only zombies are.
        pass


def _tail(path: Path) -> str:
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - OUTPUT_TAIL_BYTES))
        return stream.read().decode("utf-8", errors="replace")


def run_oracle(
    python: Path, arguments: Sequence[str], env: Mapping[str, str], *, request: object | None = None
) -> dict:
    """The oracle's ``--out`` JSON for ``arguments``. ``request`` is written as JSON and passed as ``--capture``."""
    try:
        return _run_oracle(python, arguments, env, request)
    except _Interrupted as exc:
        # The group is killed and the temporary directory removed: now the signal does what it would have.
        signal.raise_signal(exc.signum)
        raise


def _run_oracle(python: Path, arguments: Sequence[str], env: Mapping[str, str], request: object | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="stack-intel-oracle-") as tmp:
        root = Path(tmp)
        out = root / "result.json"
        command = [str(python), str(ORACLE), *arguments, "--out", str(out)]
        if request is not None:
            request_file = root / "request.json"
            request_file.write_text(json.dumps(request), encoding="utf-8")
            command += ["--capture", str(request_file)]
        cwd, temp = root / "cwd", root / "tmp"
        cwd.mkdir()
        temp.mkdir()
        try:
            returncode = _run(command, cwd, root, clean_environment(env, temp))
        except (OSError, subprocess.SubprocessError) as exc:
            raise OracleRunError(f"could not run {python} ({type(exc).__name__}: {exc})") from exc
        if returncode != 0:
            tail = (_tail(root / "stderr.txt") or _tail(root / "stdout.txt")).strip()[-3000:]
            raise OracleRunError(f"the app did not import under {python} (exit code {returncode}):\n{tail}")
        try:
            return json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OracleRunError(f"the oracle wrote no readable result ({type(exc).__name__}: {exc})") from exc
