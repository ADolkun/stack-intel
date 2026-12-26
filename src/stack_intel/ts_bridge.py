"""Find the JavaScript runtime (Node.js or Bun) and the helper's TypeScript, and
run the TypeScript helper.

TypeScript is the helper's own pinned install (``stack-intel setup``, or the
first use of a command or tool, puts it in the user cache shared by every
checkout), or the directory named by ``STACK_INTEL_TYPESCRIPT_DIR``.

The helper (``ts/helper.cjs``) is one-shot: each batch spawns one process of
the runtime, writes one JSON request to stdin and reads one JSON document from
stdout. File lists travel over stdin, so no command line ever approaches the
Windows 32k limit. The helper reaches the compiler through TypeScript's async
API (``typescript/async``), the one that runs under Node and Bun alike.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from stack_intel import toolchain_pins
from stack_intel.code_paths import FileStamp, rel_posix
from stack_intel.process_group import kill_group

TOOL_DIR = Path(__file__).resolve().parent
HELPER_DIR = TOOL_DIR / "ts"
HELPER = HELPER_DIR / "helper.cjs"
# Bun reads `bunfig.toml` from its working directory; `--config` with this empty
# file is how it is told not to.
BUNFIG_EMPTY = HELPER_DIR / "bunfig-empty.toml"
# Bun applies the `paths` of the `tsconfig.json` or `jsconfig.json` it finds in its
# working directory, or above it or above a script, to the script it is asked to
# run and to what that imports; `--tsconfig-override` with this empty file is how
# it is told not to. Lying beside the helper, it is also the nearest one there.
TSCONFIG_EMPTY = HELPER_DIR / "tsconfig.json"
# Where the runtime is started: a directory the analyzed repository cannot put a
# file in or above, even when the tool is installed inside it (a `.venv`).
NEUTRAL_DIR = Path(TOOL_DIR.anchor)
# What a version manager (mise, asdf, volta, proto) reads, in the directory its shim runs in and in each one
# above, to pick the version the shim starts; with the home directory, which holds the global settings.
# `version_files` adds mise's `mise.<env>.toml` files for each environment `MISE_ENV` names.
VERSION_MANAGER_FILES = (
    "mise.toml",
    ".mise.toml",
    "mise.local.toml",
    ".mise.local.toml",
    "mise.lock",
    "mise/config.toml",
    "mise/config.local.toml",
    ".mise/config.toml",
    ".config/mise.toml",
    ".config/mise/config.toml",
    ".config/mise/config.local.toml",
    ".tool-versions",
    ".prototools",
    ".proto/.prototools",
    "package.json",
    ".node-version",
    ".nvmrc",
    ".bun-version",
)
# Set for every probe: a mise shim that finds no install of the version a config pins fails, rather
# than downloading and installing it. proto's variable is only a default, which a `.prototools`
# `auto-install = true` overrides; volta has no such setting and fetches a pinned Node it lacks.
NO_AUTO_INSTALL = {"MISE_NOT_FOUND_AUTO_INSTALL": "0", "PROTO_AUTO_INSTALL": "false"}
# Tells a script which process started it, so that it can end when that one is gone.
PARENT_PID_ENV = "STACK_INTEL_PARENT_PID"

TS_DIR_ENV = "STACK_INTEL_TYPESCRIPT_DIR"  # optional override; a relative value is taken from the repo root
CACHE_ENV = "STACK_INTEL_CACHE_DIR"
# Optional runtime override, a Node.js or a Bun binary: MCP clients launched from
# a GUI often get a PATH without the one a version manager installs.
NODE_ENV = "STACK_INTEL_NODE"
HELPER_PROTOCOL = 1
MIN_NODE_MAJOR = 18
# The Bun the helper, the sandbox flags and the frozen npm-lock install were verified on.
MIN_BUN = (1, 4, 5)
# The first TypeScript with a stable compiler API; 7.0 only has it under unstable paths.
MIN_TYPESCRIPT = (7, 1)
RUNTIME_PROBE_TIMEOUT_S = 5.0
# A runtime that failed is not asked again for this long: one command looks for the toolchain many
# times, and a version installed since (`mise install`) changes no file the probe cache keys on.
FAILED_PROBE_TTL_S = 10.0
FACTS_TIMEOUT_S = 120.0
ROUTES_TIMEOUT_S = 180.0
# Each helper starts a compiler that uses every core and some hundred megabytes, so no more than
# this many run at once in one process, whatever their mode.
MAX_HELPERS = 2
# Variables a runtime reads its own options, preloads and module paths from. A helper started
# without them answers the same however the process that asked was launched.
RUNTIME_OPTION_PREFIXES = ("NODE_", "TS_NODE_", "BUN_", "TSC_", "TSS_", "TSGO_")
# The helper exits 2, with {"protocol_error": ...} on stdout, when it rejects a request.
PROTOCOL_ERROR_EXIT = 2

FRONTEND_TS_FIX = f'run "stack-intel setup" (or set {TS_DIR_ENV} to a typescript package directory)'
_RUNTIMES_NEEDED = f"Node.js {MIN_NODE_MAJOR}+ or Bun {'.'.join(map(str, MIN_BUN))}+"
RUNTIME_FIX = f"install {_RUNTIMES_NEEDED} and put it on PATH, or set {NODE_ENV} to its binary"
RUNTIME_ENV_FIX = f"set {NODE_ENV} to a {_RUNTIMES_NEEDED} binary, or unset it"
RUNTIME_FAILED_FIX = (
    "make it run in that directory (a version manager's shim, such as mise's, asdf's, volta's or proto's, "
    "needs a version set for that directory or a global one, and installed), or try again in "
    f"{FAILED_PROBE_TTL_S:g} seconds after installing it, or set {NODE_ENV} to a {_RUNTIMES_NEEDED} binary"
)
PROVISIONING_MESSAGE = "TypeScript is not installed yet; it is being installed in the background (one-time, first use)"
PROVISIONING_FIX = "retry in a minute: the frontend answers once the install finishes"
HELPER_FIX = (
    'run the helper by hand (see docs/commands.md, "Running the TypeScript helper by hand") to see the full error'
)

ProblemCode = Literal[
    "runtime_not_found",
    "runtime_failed",
    "runtime_too_old",
    "typescript_not_found",
    "typescript_unreadable",
    "typescript_unsupported",
    "cache_dir_inside_repository",
    "toolchain_incomplete",
    "frontend_provisioning",
    "helper_failed",
    "frontend_not_found",
    "no_clients",
]
# The code of a `[frontend]` with no `[[frontend.clients]]`: no call can be found, so every backend route
# would look unused. Route matching only; the other frontend analyses need no client.
NO_CLIENTS: ProblemCode = "no_clients"
RuntimeKind = Literal["node", "bun"]
Installer = Literal["npm", "bun"]
HelperMode = Literal["facts", "routes", "nav", "vite"]
HelperStep = Literal["start", "write request", "busy", "timeout", "exit", "decode output", "protocol"]

# subprocess.CREATE_NO_WINDOW exists only on Windows; the value is fixed by the Win32 API.
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_IS_WINDOWS = os.name == "nt"
# `--print`, not `-p`: Bun 1.1 reads `-p` as `--port`. `||`, not `??`,
# so a Node too old for `??` is reported as too old, not as a failed probe.
_PROBE_ARGS = (
    "--print",
    (
        "JSON.stringify([process.versions.node, process.versions.bun || null, "
        "process.execPath, process.platform, process.arch])"
    ),
)
# Matched against the whole version: a release build reports exactly this, and
# anything else (a pre-release suffix) is not a version the minimum check can trust.
_RUNTIME_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")
# The name of the file `stack-intel setup` writes next to `node_modules`.
INSTALL_RECORD = "install.json"
# Starting or waiting on a process: OSError (missing binary, permissions) or a timeout.
_RUN_ERRORS: tuple[type[Exception], ...] = (OSError, subprocess.SubprocessError)
# Reading package.json: OSError, or ValueError for bad bytes and bad JSON.
_JSON_READ_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError)
# json.dumps on a request: TypeError for an unserializable value, ValueError for NaN or cycles.
_ENCODE_ERRORS: tuple[type[Exception], ...] = (TypeError, ValueError)


@dataclass(frozen=True)
class ToolchainProblem:
    code: ProblemCode
    message: str  # names the missing path or the failed operation
    missing: str | None  # repo-relative when under the repo, else absolute
    fix: str


@dataclass(frozen=True)
class InstallRecord:
    """What ``stack-intel setup`` recorded about the cache install (``install.json``)."""

    installer: Installer
    installer_version: str
    lock_sha256: str

    def write(self, directory: Path) -> None:
        (directory / INSTALL_RECORD).write_text(json.dumps(dataclasses.asdict(self), indent=2) + "\n", encoding="utf-8")

    @classmethod
    def read(cls, directory: Path) -> InstallRecord | None:
        """The record in ``directory``, or None without a readable one (an install made before records)."""
        try:
            data = json.loads((directory / INSTALL_RECORD).read_text(encoding="utf-8"))
        except _JSON_READ_ERRORS:
            return None
        if not isinstance(data, dict):
            return None
        installer, version, lock = data.get("installer"), data.get("installer_version"), data.get("lock_sha256")
        if installer not in ("npm", "bun") or not isinstance(version, str) or not isinstance(lock, str):
            return None
        return cls(installer, version, lock)


@dataclass(frozen=True)
class RuntimeProbe:
    """What a runtime binary says about itself, run in ``probe_directory``."""

    kind: RuntimeKind
    version: str
    # `process.execPath`: the binary that runs, behind a link or a wrapper script of another name.
    binary: str
    # "<process.platform>-<process.arch>", the suffix of the TypeScript package that holds its compiler.
    platform: str


@dataclass(frozen=True)
class Toolchain:
    # Absolute path of what runs the helper. For a runtime found on PATH, the binary it reported itself
    # to be (`runtime_binary`) when that is an executable file: a version manager's shim runs only in a
    # directory its config pins a version for, and the binary it started runs anywhere. Otherwise
    # `runtime_found`: $STACK_INTEL_NODE runs as it is set, so a wrapper there keeps its options.
    runtime: str | None
    # What the binary reports itself to be, whatever its name: a `node` that links to bun is "bun".
    runtime_kind: RuntimeKind | None
    runtime_version: str | None  # "26.14.0" or "1.4.5"
    runtime_source: Literal["env", "path"] | None
    typescript_dir: Path | None
    typescript_version: str | None  # typescript_dir/package.json "version"
    typescript_source: Literal["env", "helper"] | None
    lockfile_typescript_version: str | None  # the packaged ts/package-lock.json
    problem: ToolchainProblem | None
    warnings: tuple[str, ...]
    # The repository the probe was made for: relative settings were taken from it.
    repo_root: Path | None = None
    # The compiler file the helper loads, as stat facts: a same-version
    # reinstall or a patched compiler changes it (`compiler_stamp`).
    compiler_stamp: str | None = None
    # `runtime`'s stat facts (`runtime_stamp`): a reinstall or upgrade in
    # place changes them even when the path and the version string do not.
    runtime_stamp: str | None = None
    # None for a `STACK_INTEL_TYPESCRIPT_DIR` package, and for a cache install made before records.
    install: InstallRecord | None = None
    # `RuntimeProbe.binary` and `RuntimeProbe.platform`.
    runtime_binary: str | None = None
    runtime_platform: str | None = None
    # What was found: $STACK_INTEL_NODE when set, else node, else bun, from PATH (`runtime_source`);
    # probed in `probe_directory`. None in a toolchain made by hand.
    runtime_found: str | None = None

    @property
    def available(self) -> bool:
        return (
            self.problem is None
            and self.runtime is not None
            and self.runtime_kind is not None
            and self.typescript_dir is not None
        )

    @property
    def pinned(self) -> bool:
        """Whether the compiler is the helper's own install of the locked version, with a stamp: only then do
        the versions and stamps say all of what reads a file.
        """
        return (
            self.typescript_source == "helper"
            and bool(self.typescript_version)
            and self.typescript_version == self.lockfile_typescript_version
            and self.compiler_stamp is not None
        )

    def runtime_argv(self) -> list[str]:
        """The command that runs a script under the runtime, up to the script's path.

        Bun, unlike Node, reads its surroundings: it runs the ``preload`` of a
        ``bunfig.toml`` in the working directory, loads ``.env`` files there,
        resolves the script and its imports through the ``paths`` of a
        ``tsconfig.json`` or ``jsconfig.json`` there or above (which can name
        another file to run instead), and downloads a package an import does
        not find. The flags turn all four off, so the analyzed repository's
        code and settings stay out of the run under either runtime, whatever
        the working directory. Raises ``ToolchainUnavailable`` without a
        probed runtime.
        """
        if self.runtime is None or self.runtime_kind is None:
            raise ToolchainUnavailable(incomplete_toolchain_problem(self))
        if self.runtime_kind == "bun":
            return [
                self.runtime,
                "--no-env-file",
                "--no-install",
                f"--config={BUNFIG_EMPTY}",
                f"--tsconfig-override={TSCONFIG_EMPTY}",
            ]
        return [self.runtime]

    def stamp(self) -> tuple[str, ...]:
        """Cache stamp: changes when the runtime, the TypeScript package or compiler, or the helper code changes."""
        return (
            self.runtime_kind or "",
            self.runtime_version or "",
            self.runtime or "",
            self.runtime_stamp or "",
            str(self.typescript_dir) if self.typescript_dir is not None else "",
            self.typescript_version or "",
            self.compiler_stamp or "",
            helper_digest(),
        )


class ToolchainUnavailable(RuntimeError):
    """Raised when a frontend analysis needs the toolchain and it is unavailable."""

    def __init__(self, problem: ToolchainProblem) -> None:
        super().__init__(f"{problem.message}. Fix: {problem.fix}")
        self.problem = problem


class HelperError(RuntimeError):
    """The helper process failed; ``step`` names where. ``stopped`` is what a helper killed at
    its timeout was doing, as a clause that follows "was stopped", or empty when nothing tells.
    """

    def __init__(self, mode: str, step: HelperStep, detail: str, *, stopped: str = "") -> None:
        super().__init__(f"typescript helper ({mode} mode) failed at step '{step}': {detail}")
        self.mode = mode
        self.step = step
        self.detail = detail
        self.stopped = stopped

    def problem(self) -> ToolchainProblem:
        """The failure as a ``helper_failed`` problem, so every frontend path
        reports a crashed helper the same way it reports a missing toolchain.
        """
        return ToolchainProblem("helper_failed", f"{HELPER.as_posix()}: {self}", None, HELPER_FIX)


def incomplete_toolchain_problem(toolchain: Toolchain) -> ToolchainProblem:
    """The problem for a toolchain that is unavailable without a recorded
    problem, naming which piece is missing.
    """
    if toolchain.problem is not None:
        return toolchain.problem
    runtime = toolchain.runtime if toolchain.runtime_kind is not None else None
    missing = [
        name
        for name, value in (("JavaScript runtime", runtime), ("typescript directory", toolchain.typescript_dir))
        if value is None
    ]
    what = " and ".join(missing) or "JavaScript runtime and typescript"
    return ToolchainProblem(
        "toolchain_incomplete",
        f"toolchain incomplete: {what} not resolved "
        f"(runtime={toolchain.runtime}, kind={toolchain.runtime_kind}, typescript_dir={toolchain.typescript_dir})",
        None,
        # The runtime is probed first, so its fix comes first when both are missing.
        RUNTIME_FIX if runtime is None else FRONTEND_TS_FIX,
    )


def frontend_not_found_problem(repo_root: Path, frontend_root: str) -> ToolchainProblem | None:
    """The problem for a checkout without the configured frontend root, or None
    when it is there. Every frontend tool reports a missing root this way, before
    the toolchain.
    """
    if (repo_root / frontend_root).is_dir():
        return None
    return ToolchainProblem(
        "frontend_not_found",
        f"{frontend_root}: frontend root not found",
        frontend_root,
        f"run the analysis from a checkout that has {frontend_root}/, or correct frontend.root in the config",
    )


VersionFiles = tuple[tuple[str, str], ...]
ProbeKey = tuple[str, FileStamp, str, VersionFiles]
# (runtime path, its stamp, the directory it is probed in, `version_files` there) -> (probe, the stat
# facts of the binary it reported), so repeated probes do not respawn it, a shim that runs another
# version per directory is asked in each, and a binary removed or replaced since is asked again.
_runtime_probes: dict[ProbeKey, tuple[RuntimeProbe, str | None]] = {}
# The same key -> (when it failed, the probe and problem), for `FAILED_PROBE_TTL_S`.
_failed_probes: dict[ProbeKey, tuple[float, RuntimeProbe | None, ToolchainProblem]] = {}
_runtime_probes_lock = threading.Lock()


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _creationflags() -> int:
    # Without this flag every helper run flashes a console window on Windows.
    return _CREATE_NO_WINDOW if _IS_WINDOWS else 0


_probe_in: list[Path] = []


@contextmanager
def probing_in(repo_root: Path) -> Generator[None]:
    """While the block runs, a version manager is asked in ``repo_root``, whatever tree is analyzed."""
    _probe_in.append(repo_root)
    try:
        yield
    finally:
        _probe_in.pop()


def probe_directory(repo_root: Path, frontend_root: str | None = None) -> Path:
    """Where a runtime from PATH that fails in ``NEUTRAL_DIR`` is probed again: the frontend's root
    (``[frontend] root``) when it is configured and there, else the repository root, so that a version
    manager's shim starts the version pinned where the frontend lives. Version managers apply a
    directory's config to the directories below it, so the frontend sees the repository's pin and one
    of its own (volta's key in its ``package.json``, a ``.tool-versions`` or ``mise.toml`` there).
    ``NEUTRAL_DIR`` when neither is a directory, which leaves no second place.
    """
    repo_root = _probe_in[-1] if _probe_in else repo_root
    for directory in (repo_root / frontend_root if frontend_root else None, repo_root):
        if directory is not None and directory.is_dir():
            return directory
    return NEUTRAL_DIR


def version_files(directory: Path, env: Mapping[str, str] = os.environ) -> VersionFiles:
    """(path, stat facts) of each ``VERSION_MANAGER_FILES`` file, and each ``mise.<env>.toml`` for the
    environments ``MISE_ENV`` names, in ``directory``, the directories above it and the home
    directory: what a version manager's shim started there reads to choose a version. A change
    another way (an environment variable, a file not listed) reaches a new process only.
    """
    directory = directory.absolute()
    directories = [directory, *directory.parents]
    home = Path.home()
    if home not in directories:
        directories.append(home)
    environments = [name for name in env.get("MISE_ENV", "").split(",") if name.strip()]
    names = [
        *VERSION_MANAGER_FILES,
        *(
            f"{prefix}mise.{name.strip()}{suffix}.toml"
            for name in environments
            for prefix in ("", ".")
            for suffix in ("", ".local")
        ),
    ]
    found: list[tuple[str, str]] = []
    for each in directories:
        for name in names:
            facts = _stat_facts(each / name)
            if facts is not None:
                found.append((str(each / name), facts))
    return tuple(found)


def _runtime_probe_key(runtime: str, directory: Path) -> ProbeKey | None:
    """The probe cache key: a binary replaced in place gets a new key, even
    one copied over with its modification time preserved (the stamp has ctime).
    """
    try:
        st = Path(runtime).stat()
    except OSError:
        return None
    return (runtime, FileStamp.from_stat(st), str(directory), version_files(directory))


def _probe_runtime(
    runtime: str, where: str, *, env_chosen: bool, run: Callable[..., Any], directory: Path
) -> tuple[RuntimeProbe | None, ToolchainProblem | None]:
    """(probe, problem) for ``runtime`` run in ``directory``; ``where`` is how a problem names it."""
    # Only the real subprocess.run is cached, so injected fakes stay deterministic.
    key = _runtime_probe_key(runtime, directory) if run is subprocess.run else None
    if key is not None:
        with _runtime_probes_lock:
            cached = _runtime_probes.get(key)
            failed = _failed_probes.get(key)
        # A version manager prunes or upgrades installs while a server runs.
        if cached is not None and _stat_facts(Path(cached[0].binary)) == cached[1]:
            return cached[0], None
        if failed is not None and time.monotonic() - failed[0] < FAILED_PROBE_TTL_S:
            return failed[1], failed[2]
    probe, problem = _run_runtime_probe(runtime, where, env_chosen=env_chosen, directory=directory, run=run)
    if key is not None:
        with _runtime_probes_lock:
            if problem is None and probe is not None:
                _runtime_probes[key] = (probe, _stat_facts(Path(probe.binary)))
            elif problem is not None:
                _failed_probes[key] = (time.monotonic(), probe, problem)
    return probe, problem


def _choose_runtime(
    candidates: list[str],
    *,
    env_chosen: bool,
    raw: str,
    run: Callable[..., Any],
    directory: Path,
) -> tuple[str | None, str | None, RuntimeProbe | None, ToolchainProblem | None]:
    """(the candidate chosen, what runs it, its probe, its problem): the first candidate that works.

    Each is probed in ``NEUTRAL_DIR`` first, where the helper runs, so a runtime that works there runs
    nothing in the repository and runs as it was found. Only one from PATH that fails there is probed
    again in ``directory``, where a version manager's shim runs with the repository's config, and then
    runs as the binary it reports (``_executable``). ``$STACK_INTEL_NODE`` is used as it is set, so it is
    probed only where it runs. With no candidate that works, the first one's last problem.
    """
    first: tuple[str, RuntimeProbe | None, ToolchainProblem | None] | None = None
    for found in candidates:
        where = _env_label(NODE_ENV, raw, found) if env_chosen else found
        probe, problem = _probe_runtime(found, where, env_chosen=env_chosen, run=run, directory=NEUTRAL_DIR)
        if problem is None:
            return found, found, probe, None
        if not env_chosen and directory != NEUTRAL_DIR:
            probe, problem = _probe_runtime(found, where, env_chosen=env_chosen, run=run, directory=directory)
            if problem is None:
                return found, _executable(found, probe), probe, None
        if first is None:
            first = (found, probe, problem)
    if first is None:
        return None, None, None, None
    found, probe, problem = first
    return found, found, probe, problem


def _probe_environment() -> dict[str, str]:
    """``neutral_environment`` with ``NO_AUTO_INSTALL``, and ``BUN_OPTIONS``, which Node ignores, set to
    the flags ``runtime_argv`` gives Bun: the probe may run in the repository, where Bun would otherwise
    run the preload of its ``bunfig.toml`` and load its ``.env``. ``/dev/null`` stands for the empty
    files because Bun splits the variable at spaces, quotes or not, and ignores the whole of it for a
    quoted argument.
    """
    empty = os.devnull
    flags = f"--no-env-file --no-install --config={empty} --tsconfig-override={empty}"
    return {**neutral_environment(), **NO_AUTO_INSTALL, "BUN_OPTIONS": flags}


def _run_runtime_probe(
    runtime: str, where: str, *, env_chosen: bool, directory: Path, run: Callable[..., Any]
) -> tuple[RuntimeProbe | None, ToolchainProblem | None]:
    """Ask the binary which runtime and version it is, and check the minimum.

    One command that Node and Bun both accept, because which of them this is
    is the question. It runs in ``directory`` (``_choose_runtime``), and
    reports the binary that ran (``process.execPath``). Bun is kept from the repository's settings by ``BUN_OPTIONS``
    (``_probe_environment``). An older Bun may not read that variable (1.1 does
    not), so where a ``bunfig.toml`` could run code, a Bun older than ``MIN_BUN``
    is refused from its ``--version``, which runs none. A Bun started as ``node``
    has no ``--version`` and is not caught this way.
    """
    fix, failed_fix = (RUNTIME_ENV_FIX, RUNTIME_ENV_FIX) if env_chosen else (RUNTIME_FIX, RUNTIME_FAILED_FIX)

    def failed(cause: str) -> tuple[None, ToolchainProblem]:
        ran = f'"{runtime} --print …" run in {directory}: {cause}'
        message = f"{where}: could not tell which JavaScript runtime it is ({ran}); expected Node.js or Bun"
        return None, ToolchainProblem("runtime_failed", message, runtime, failed_fix)

    def started(args: tuple[str, ...], env: Mapping[str, str]) -> subprocess.CompletedProcess[bytes]:
        return run(
            [runtime, *args],
            capture_output=True,
            timeout=RUNTIME_PROBE_TIMEOUT_S,
            cwd=str(directory),
            check=False,
            creationflags=_creationflags(),
            env=env,
        )

    try:
        if (directory / "bunfig.toml").is_file():
            # Node prints "v26.1.0" and Bun started as `node` fails; only Bun under its own name matches.
            proc = started(("--version",), _probe_environment())
            version = _text(proc.stdout).strip() if proc.returncode == 0 else ""
            match = _RUNTIME_VERSION_RE.fullmatch(version)
            if match is not None and tuple(map(int, match.groups())) < MIN_BUN:
                needed = ".".join(map(str, MIN_BUN))
                message = f"bun {version} at {where} is older than the {needed} the helper needs"
                return None, ToolchainProblem("runtime_too_old", message, runtime, fix)
        proc = started(_PROBE_ARGS, _probe_environment())
    except _RUN_ERRORS as exc:
        return failed(f"it could not be run: {type(exc).__name__}: {exc}")
    stdout = _text(proc.stdout)
    if proc.returncode != 0:
        return failed(f"it exited with code {proc.returncode}: {_first_line(_text(proc.stderr)) or '(no output)'}")
    probe = _reported_runtime(stdout)
    if probe is None:
        return failed(f"it printed {stdout.strip()[:80]!r}")
    match = _RUNTIME_VERSION_RE.fullmatch(probe.version)
    if match is None:
        return None, ToolchainProblem(
            "runtime_failed",
            f"{where}: {probe.kind} reports version {probe.version!r}, and the minimum is only checked against "
            "a release version, exactly MAJOR.MINOR.PATCH",
            runtime,
            fix,
        )
    needed = (MIN_NODE_MAJOR,) if probe.kind == "node" else MIN_BUN
    if tuple(map(int, match.groups()))[: len(needed)] < needed:
        message = (
            f"{probe.kind} {probe.version} at {where} is older than the {'.'.join(map(str, needed))} the helper needs"
        )
        return probe, ToolchainProblem("runtime_too_old", message, runtime, fix)
    return probe, None


def _text(output: bytes | str | None) -> str:
    return output.decode("utf-8", "replace") if isinstance(output, bytes) else output or ""


def _reported_runtime(output: str) -> RuntimeProbe | None:
    """The probe's output, which must be exactly ``[node version, bun version
    or null, executable, platform, arch]``: Bun reports a Node version too, so
    the second item decides which runtime it is. None for anything else.
    """
    try:
        data = json.loads(output)
    except ValueError:
        return None
    if not isinstance(data, list) or len(data) != 5:
        return None
    node, bun, binary, platform, arch = data
    if not all(isinstance(item, str) and item for item in (node, binary, platform, arch)):
        return None
    if not (bun is None or isinstance(bun, str)):
        return None
    kind: RuntimeKind = "node" if bun is None else "bun"
    return RuntimeProbe(kind, node if bun is None else bun, binary, f"{platform}-{arch}")


def _env_label(name: str, raw: str, resolved: str) -> str:
    """``NAME=raw``, plus the resolved path when it differs from what was written."""
    return f"{name}={raw}" + ("" if resolved == raw else f" ({resolved})")


def _typescript_package(
    ts_dir: Path, repo_root: Path, source: Literal["env", "helper"], raw: str = ""
) -> tuple[str | None, ToolchainProblem | None]:
    package_json = ts_dir / "package.json"
    shown = rel_posix(package_json, repo_root)
    fix = (
        f"set {TS_DIR_ENV} to a directory holding the typescript package (its package.json names typescript)"
        if source == "env"
        else FRONTEND_TS_FIX
    )
    if not package_json.is_file():
        where = f"{_env_label(TS_DIR_ENV, raw, str(ts_dir))}: " if source == "env" else ""
        return None, ToolchainProblem("typescript_not_found", f"{where}{shown} not found", shown, fix)
    try:
        data = json.loads(package_json.read_bytes().decode("utf-8-sig"))
    except _JSON_READ_ERRORS as exc:
        return None, ToolchainProblem(
            "typescript_unreadable", f"{shown}: could not read package.json ({type(exc).__name__}: {exc})", shown, fix
        )
    name = data.get("name") if isinstance(data, dict) else None
    if name != "typescript":
        return None, ToolchainProblem(
            "typescript_unreadable", f"{shown}: package name is {name!r}, expected 'typescript'", shown, fix
        )
    version = data.get("version")
    if not isinstance(version, str) or not version:
        return None, ToolchainProblem("typescript_unreadable", f"{shown}: no version field", shown, fix)
    if (parsed := _major_minor(version)) is not None and parsed < MIN_TYPESCRIPT:
        # The helper uses the TypeScript 7 API: 6 and older expose a different,
        # in-process one, and 7.0 has this one only under unstable paths.
        needed = ".".join(map(str, MIN_TYPESCRIPT))
        unsupported_fix = (
            f"set {TS_DIR_ENV} to a directory holding TypeScript {needed} or newer"
            if source == "env"
            else FRONTEND_TS_FIX
        )
        return None, ToolchainProblem(
            "typescript_unsupported",
            f"{shown}: typescript {version} has no compiler API the helper can use; it needs {needed} or newer",
            shown,
            unsupported_fix,
        )
    return version, None


def _major_minor(version: str) -> tuple[int, int] | None:
    """``(7, 1)`` for ``7.1.1-rc``; None for a version that does not start with two numbers."""
    match = re.match(r"(\d+)\.(\d+)", version)
    return (int(match.group(1)), int(match.group(2))) if match else None


def find_toolchain(
    repo_root: Path,
    *,
    frontend_root: str | None = None,
    env: Mapping[str, str] = os.environ,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., Any] = subprocess.run,
) -> Toolchain:
    """Probe the runtime and TypeScript without running the helper.

    The runtime comes from ``$STACK_INTEL_NODE`` when it is set and non-empty (a
    path, or a command name looked up on PATH; a Node.js or a Bun binary),
    otherwise from ``node`` on PATH, otherwise from ``bun`` on PATH
    (``runtime_found``); the first that works is taken (``_choose_runtime``):
    one that works in the filesystem root runs as found, and only one from PATH
    that fails there is probed in ``probe_directory`` and then runs as the
    binary it reports itself to be (``runtime``).
    TypeScript comes from ``$STACK_INTEL_TYPESCRIPT_DIR`` when it is set and
    non-empty (a relative value is taken relative to ``repo_root``), otherwise
    from the install ``stack-intel setup`` made in the cache (``install_dir``). A
    version that differs from the packaged ``ts/package-lock.json`` is a warning,
    not a problem. When several things are wrong, ``problem`` reports the runtime first.
    """
    candidates, runtime_source, runtime_problem = _find_runtime(env, which, repo_root)
    found, runtime, probe, probe_problem = _choose_runtime(
        candidates,
        env_chosen=runtime_source == "env",
        raw=env.get(NODE_ENV, ""),
        run=run,
        directory=probe_directory(repo_root, frontend_root),
    )
    ts_dir, source, raw = _typescript_dir(env, repo_root)
    if source == "helper" and inside_repository(ts_dir, repo_root):
        typescript_version, ts_problem = None, cache_inside_repository(cache_dir(env))
    else:
        typescript_version, ts_problem = _typescript_package(ts_dir, repo_root, source, raw)
    lockfile_version, warnings = _lockfile_warnings(repo_root, ts_dir, typescript_version)
    problems = [p for p in (runtime_problem, probe_problem, ts_problem) if p is not None]
    return Toolchain(
        runtime=runtime,
        runtime_kind=probe.kind if probe else None,
        runtime_version=probe.version if probe else None,
        runtime_source=runtime_source if runtime is not None else None,
        typescript_dir=ts_dir if typescript_version else None,
        typescript_version=typescript_version,
        typescript_source=source if typescript_version else None,
        lockfile_typescript_version=lockfile_version,
        problem=problems[0] if problems else None,
        warnings=warnings,
        repo_root=repo_root,
        compiler_stamp=compiler_stamp(ts_dir) if typescript_version else None,
        runtime_stamp=runtime_stamp(runtime),
        install=InstallRecord.read(install_dir(env)) if typescript_version and source == "helper" else None,
        runtime_binary=probe.binary if probe else None,
        runtime_platform=probe.platform if probe else None,
        runtime_found=found,
    )


def _executable(runtime: str | None, probe: RuntimeProbe | None) -> str | None:
    binary = probe.binary if probe is not None else None
    if binary is not None and os.path.isabs(binary) and os.path.isfile(binary) and os.access(binary, os.X_OK):  # noqa: PTH113, PTH117 -- a trailing slash is not a file
        return binary
    return runtime


def runtime_identity(
    repo_root: Path,
    *,
    frontend_root: str | None = None,
    env: Mapping[str, str] = os.environ,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[tuple[tuple[str, str | None], ...], Path, VersionFiles]:
    """(each runtime ``find_toolchain`` would try now with its stat facts, the
    directory it would probe one from PATH in, and the ``version_files`` there),
    without running any: a stat per PATH entry and per version manager file, so
    callers can check a cached toolchain's runtime on every call.
    """
    candidates, _, _ = _find_runtime(env, which, repo_root)
    directory = probe_directory(repo_root, frontend_root)
    return tuple((found, runtime_stamp(found)) for found in candidates), directory, version_files(directory)


def typescript_entry(ts_dir: Path) -> Path:
    """The file the helper loads for the compiler API: the ``./async`` entry of
    package.json "exports", else package.json itself (the package has no "main").
    """
    package_json = ts_dir / "package.json"
    try:
        exports = json.loads(package_json.read_text(encoding="utf-8")).get("exports")
    except _JSON_READ_ERRORS:
        exports = None
    entry = exports.get("./async") if isinstance(exports, dict) else None
    return ts_dir / entry if isinstance(entry, str) and entry else package_json


def compiler_stamp(ts_dir: Path | None) -> str | None:
    """The compiler entry file's stat facts, or None when it cannot be read."""
    return _stat_facts(typescript_entry(ts_dir)) if ts_dir is not None else None


def runtime_stamp(runtime: str | None) -> str | None:
    """The runtime binary's stat facts, or None when it is gone. Symlinks are
    followed, so a version manager or package manager that repoints a stable
    path at another install changes it.
    """
    return _stat_facts(Path(runtime)) if runtime is not None else None


def _stat_facts(path: Path) -> str | None:
    try:
        st = FileStamp.from_stat(path.stat())
    except OSError:
        return None
    return f"{st.mtime_ns}:{st.size}:{st.ino}:{st.ctime_ns}"


def cache_dir(env: Mapping[str, str] = os.environ) -> Path:
    """``$STACK_INTEL_CACHE_DIR``, else ``~/.cache/stack-intel``."""
    override = env.get(CACHE_ENV, "")
    return Path(override).expanduser().absolute() if override else Path.home() / ".cache" / "stack-intel"


def inside_repository(path: Path, repo_root: Path) -> bool:
    """Whether ``path`` (which may not exist yet) is ``repo_root`` or under it, found by file
    identity: a symlink, or a spelling of the repository's path that differs in case on a
    case-insensitive filesystem, still names the same directory.
    """
    try:
        root = repo_root.stat()
    except OSError:
        return False
    resolved = Path(os.path.realpath(path))
    for candidate in (resolved, *resolved.parents):
        try:
            found = candidate.stat()
        except OSError:
            continue
        if (found.st_dev, found.st_ino) == (root.st_dev, root.st_ino):
            return True
    return False


def repo_cache_dir(repo_root: Path, sub: str = "", env: Mapping[str, str] = os.environ) -> Path | None:
    """``cache_dir`` (or its ``sub`` directory) when it is outside ``repo_root``, else None: whatever is
    written there is the repository's own untracked files (a checkout could plant them, and writing them
    changes what git lists), so every cache writer treats it as absent.
    """
    path = cache_dir(env) / sub
    return None if inside_repository(path, repo_root) else path


def install_dir(env: Mapping[str, str] = os.environ) -> Path:
    """Where ``stack-intel setup`` installs the helper's TypeScript: a directory
    named by the packaged lockfile's digest, so every checkout, worktree and
    repository on the machine shares one install per pinned version.

    It is the helper's own TypeScript, not the frontend's: the helper needs the
    7.1 line, whose compiler API is at stable paths (7.0 has it only under
    unstable ones), and a second TypeScript in frontend/node_modules would race
    the frontend's own ``tsc`` for the .bin link.
    """
    digest = hashlib.sha256(toolchain_pins.HELPER_LOCK.read_bytes()).hexdigest()[:16]
    return cache_dir(env) / "ts" / digest


def cache_inside_repository(cache: Path) -> ToolchainProblem:
    return ToolchainProblem(
        "cache_dir_inside_repository",
        f"the cache directory {cache} is inside the analyzed repository, so stack-intel neither installs "
        "nor runs TypeScript from it",
        str(cache),
        f"set {CACHE_ENV} to a directory outside the repository, or {TS_DIR_ENV} to a typescript package directory",
    )


def _typescript_dir(env: Mapping[str, str], repo_root: Path) -> tuple[Path, Literal["env", "helper"], str]:
    """(directory, where it came from, the raw ``$STACK_INTEL_TYPESCRIPT_DIR``)."""
    override = env.get(TS_DIR_ENV, "")
    if not override:
        return install_dir(env) / "node_modules" / "typescript", "helper", ""
    ts_dir = Path(override).expanduser()
    return (ts_dir if ts_dir.is_absolute() else repo_root / ts_dir), "env", override


def _lockfile_warnings(
    repo_root: Path, ts_dir: Path, typescript_version: str | None
) -> tuple[str | None, tuple[str, ...]]:
    """(the lockfile's TypeScript version, a warning when the found one differs)."""
    lockfile_version = toolchain_pins.helper_typescript_version(toolchain_pins.HELPER_LOCK)
    if not (typescript_version and lockfile_version) or typescript_version == lockfile_version:
        return lockfile_version, ()
    return lockfile_version, (
        (
            f"typescript {typescript_version} at {rel_posix(ts_dir, repo_root)} differs from "
            f"the packaged lockfile ({lockfile_version}); results may differ from CI"
        ),
    )


def _find_runtime(
    env: Mapping[str, str], which: Callable[[str], str | None], repo_root: Path
) -> tuple[list[str], Literal["env", "path"] | None, ToolchainProblem | None]:
    """(absolute runtime paths to try in order, where they came from, problem).
    ``$STACK_INTEL_NODE`` must name an executable file, either as a path (a
    relative one is taken relative to ``repo_root``, like
    ``$STACK_INTEL_TYPESCRIPT_DIR``) or as a command found on PATH, and is the
    only one. Without it, ``node`` on PATH comes before ``bun``. The paths are
    absolute because the runtime is not started in the caller's directory.
    """
    override = env.get(NODE_ENV, "")
    if not override:
        found = [os.path.abspath(path) for name in ("node", "bun") if (path := which(name)) is not None]  # noqa: PTH100 -- `resolve` would follow links
        if not found:
            return (
                [],
                None,
                ToolchainProblem("runtime_not_found", "neither node nor bun found on PATH", "node or bun", RUNTIME_FIX),
            )
        return found, "path", None
    candidate = Path(override).expanduser()
    if os.sep in override or (os.altsep and os.altsep in override) or candidate.is_absolute():
        if not candidate.is_absolute():
            candidate = repo_root / candidate
        resolved = os.path.abspath(candidate)  # noqa: PTH100 -- `resolve` would follow links
        where = _env_label(NODE_ENV, override, resolved)
        if not candidate.is_file():
            return (
                [],
                "env",
                ToolchainProblem("runtime_not_found", f"{where}: no such file", override, RUNTIME_ENV_FIX),
            )
        if not os.access(resolved, os.X_OK):
            return (
                [],
                "env",
                ToolchainProblem("runtime_not_found", f"{where}: file is not executable", override, RUNTIME_ENV_FIX),
            )
        return [resolved], "env", None
    found = which(override)
    if found is None:
        return (
            [],
            "env",
            ToolchainProblem(
                "runtime_not_found", f"{NODE_ENV}={override}: command not found on PATH", override, RUNTIME_ENV_FIX
            ),
        )
    return [os.path.abspath(found)], "env", None  # noqa: PTH100 -- `resolve` would follow links


def helper_files() -> list[Path]:
    """The helper's ``ts/*.cjs`` files, sorted, for code watching and cache stamps."""
    return sorted(HELPER_DIR.glob("*.cjs"))


@functools.lru_cache(maxsize=1)
def _digest_of(stamped: tuple[tuple[Path, FileStamp], ...]) -> str:
    digest = hashlib.sha256(usedforsecurity=False)
    for f, _stamp in stamped:
        digest.update(f.name.encode("utf-8") + b"\0" + f.read_bytes() + b"\0")
    return digest.hexdigest()


def helper_digest() -> str:
    """SHA-256 over the helper files' names and bytes, recomputed only when their stats change."""
    # The stamp has ctime, so a script rewritten with its mtime set back still misses.
    return _digest_of(tuple((f, FileStamp.from_stat(f.stat())) for f in helper_files()))


def neutral_environment(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """``env`` without the variables of ``RUNTIME_OPTION_PREFIXES``: no ``NODE_OPTIONS`` preload, no
    ``NODE_PATH``, no ``TS_NODE_*`` or ``BUN_*`` setting reaches the runtime.
    """
    return {name: value for name, value in env.items() if not name.upper().startswith(RUNTIME_OPTION_PREFIXES)}


def run_in_own_session(
    cmd: list[str],
    *,
    input: bytes | None = None,  # noqa: A002 -- `subprocess.run` names it so
    timeout: float,
    cwd: str | None = None,
    creationflags: int = 0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """``subprocess.run`` with the output captured, for a process that starts
    processes of its own: the helper and the oracles run the TypeScript compiler
    as a child.

    The child leads a new session, and its whole process group is killed when
    the wait ends: early (a timeout, an interrupt), where ``subprocess.run``
    kills only the process it started and leaves a busy compiler running with
    no reader, and after a normal exit too, so nothing the child started
    outlives it.

    A signal sent to this process's group no longer reaches the child, and no
    signal can be passed on when this process is killed outright; the scripts
    watch for that themselves, with ``PARENT_PID_ENV``, and end when this
    process is gone.
    """
    with subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        creationflags=creationflags,
        env={**(os.environ if env is None else env), PARENT_PID_ENV: str(os.getpid())},
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if not _IS_WINDOWS:
                # The exception carries what was read by then, and None for nothing. On Windows
                # the reader threads keep it, and None stays "not known".
                exc.stdout, exc.stderr = exc.stdout or b"", exc.stderr or b""
            raise
        finally:
            # After a normal exit the leader is already reaped. Its id stays taken while the group
            # has a member; once it has none, a repeat of the signal could in theory reach a new
            # group that was given the id.
            _kill_session(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _kill_session(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL every process of the session ``proc`` leads."""
    if _IS_WINDOWS:
        proc.kill()
        return
    kill_group(proc.pid)


_slots = threading.BoundedSemaphore(MAX_HELPERS)
_deadline: ContextVar[float | None] = ContextVar("stack_intel_helper_deadline", default=None)


@contextmanager
def helper_deadline(at: float) -> Generator[None]:
    """Inside the block, a helper this thread runs, or a worker thread started with a copy of its
    context (``contextvars.copy_context``), must be done by ``at`` (``time.monotonic``): the wait for one of the
    ``MAX_HELPERS`` slots and the run both end there, the first as a ``HelperError`` at step ``busy`` and the second at
    step ``timeout``. Without it a helper waits for a slot as long as it takes, and then has its own timeout.
    """
    token = _deadline.set(at)
    try:
        yield
    finally:
        _deadline.reset(token)


def run_helper(
    toolchain: Toolchain,
    mode: HelperMode,
    request: Mapping[str, object],
    *,
    timeout_s: float,
    run: Callable[..., Any] = run_in_own_session,
) -> dict[str, Any]:
    """Run one helper batch and return its parsed response.

    ``protocol``, ``mode`` and ``typescript_dir`` are filled in from the
    arguments, and the helper is asked for its progress reports
    (``ts/progress.cjs``), which a timeout quotes. The helper gets
    ``neutral_environment`` and one of the ``MAX_HELPERS`` slots
    (``helper_deadline`` bounds the wait for it). Raises
    ``ToolchainUnavailable`` when the toolchain is not available and
    ``HelperError`` naming the failed step otherwise.
    """
    if not toolchain.available or toolchain.runtime_kind is None or toolchain.typescript_dir is None:
        raise ToolchainUnavailable(incomplete_toolchain_problem(toolchain))
    payload = {
        **request,
        "protocol": HELPER_PROTOCOL,
        "mode": mode,
        "typescript_dir": str(toolchain.typescript_dir),
        "progress": True,
    }
    try:
        # ASCII escapes keep lone surrogates from Python paths from failing the encode.
        data = json.dumps(payload, ensure_ascii=True).encode("ascii")
    except _ENCODE_ERRORS as exc:
        raise HelperError(mode, "write request", f"{type(exc).__name__}: {exc}") from exc
    until = _deadline.get()
    asked = time.monotonic()
    held = False
    try:
        held = _slots.acquire(timeout=None if until is None else max(until - asked, 0.0))
        if not held:
            waited = time.monotonic() - asked
            raise HelperError(
                mode, "busy", f"waited {waited:.1f} s for one of the {MAX_HELPERS} helpers that run at once"
            )
        if until is not None:
            timeout_s = min(timeout_s, max(until - time.monotonic(), 0.01))
        proc = run(
            [*toolchain.runtime_argv(), str(HELPER)],
            input=data,
            timeout=timeout_s,
            cwd=str(NEUTRAL_DIR),
            creationflags=_creationflags(),
            env=neutral_environment(),
        )
    except subprocess.TimeoutExpired as exc:
        stopped = _stopped(exc.stdout, exc.stderr, time.time() * 1000)
        detail = f"no response within {timeout_s:.3g} s"
        if stopped:
            detail += f": the helper was stopped {stopped}"
        raise HelperError(mode, "timeout", detail, stopped=stopped) from exc
    except _RUN_ERRORS as exc:
        raise HelperError(mode, "start", f"{toolchain.runtime}: {type(exc).__name__}: {exc}") from exc
    finally:
        if held:
            _slots.release()
    stdout: bytes = proc.stdout or b""
    _check_exit(mode, toolchain.runtime_kind, proc.returncode, stdout, _reports(proc.stderr or b"")[1])
    return _parse_response(mode, stdout)


_REPORT = b"progress "
# The helper reports twice a second: one older than this was not followed by the next two.
_REPORT_MISSED_MS = 1500
# The compiler answers a ping within milliseconds, whatever else it is doing.
_PING_UNANSWERED_MS = 1000


def _reports(stderr: bytes) -> tuple[dict[str, object] | None, str]:
    """The helper's last progress report (``ts/progress.cjs``), and its stderr without the reports."""
    last: dict[str, object] | None = None
    rest: list[bytes] = []
    for line in stderr.splitlines(keepends=True):
        if not line.startswith(_REPORT):
            rest.append(line)
            continue
        try:
            report = json.loads(line[len(_REPORT) :])
        except ValueError:
            # The line the kill cut off.
            continue
        if isinstance(report, dict) and isinstance(report.get("doing"), str):
            last = report
    return last, b"".join(rest).decode("utf-8", "replace")


def _stopped(stdout: bytes | None, stderr: bytes | None, now_ms: float) -> str:
    """What a helper killed at its timeout was doing: its last report, what it had written, and
    the first line of its other stderr. Empty when the runner kept none of it (``stderr`` is None).
    """
    if stderr is None:
        return ""
    report, rest = _reports(stderr)
    said = "before it had read its request" if report is None else _reported(report, now_ms)
    if stdout:
        said += f"; it had written {len(stdout)} bytes of its answer"
    first = _first_line(rest)
    return f"{said}; its stderr: {first}" if first else said


def _reported(report: dict[str, object], now_ms: float) -> str:
    def time_of(key: str) -> float | None:
        value = report.get(key)
        return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None

    def seconds(start: float, end: float) -> str:
        return f"{max(end - start, 0) / 1000:.1f} s"

    at, since = time_of("at"), time_of("since")
    said = f"while {report['doing']}"
    if since is not None:
        said += f" (for {seconds(since, now_ms)})"
    if at is None:
        return said
    asked, asked_at, pinged_at = report.get("asked"), time_of("asked_at"), time_of("pinged_at")
    unanswered = pinged_at is not None and at - pinged_at >= _PING_UNANSWERED_MS and seconds(pinged_at, at)
    if isinstance(asked, str) and asked_at is not None:
        said += f"; the compiler had not answered {asked} for {seconds(asked_at, at)}"
        ponged_at = time_of("ponged_at")
        if unanswered:
            said += f", nor a ping for {unanswered}"
        elif ponged_at is not None and ponged_at >= asked_at:
            said += ", but answered pings"
    elif unanswered:
        said += f"; the compiler had not answered a ping for {unanswered}"
    if now_ms - at >= _REPORT_MISSED_MS:
        said += f"; the helper had reported nothing for the last {seconds(at, now_ms)}"
    return said


def _check_exit(mode: HelperMode, kind: RuntimeKind, returncode: int, stdout: bytes, stderr: str) -> None:
    """Raise ``HelperError`` for a non-zero exit, naming the protocol error
    the helper reported when it rejected the request.
    """
    if returncode == PROTOCOL_ERROR_EXIT:
        reason = _protocol_error(stdout)
        if reason is not None:
            raise HelperError(mode, "protocol", reason)
    if returncode != 0:
        raise HelperError(mode, "exit", f"{kind} exited with code {returncode}: {_first_line(stderr) or '(no stderr)'}")


def _parse_response(mode: HelperMode, stdout: bytes) -> dict[str, Any]:
    """The helper's JSON response, checked against the protocol and mode."""
    try:
        response = json.loads(stdout.decode("utf-8"))
    except ValueError as exc:
        raise HelperError(mode, "decode output", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(response, dict):
        raise HelperError(mode, "decode output", f"expected a JSON object, got {type(response).__name__}")
    if "protocol_error" in response:
        raise HelperError(mode, "protocol", _first_line(str(response["protocol_error"])) or "(empty protocol error)")
    if response.get("protocol") != HELPER_PROTOCOL or response.get("mode") != mode:
        raise HelperError(
            mode,
            "protocol",
            f"response has protocol {response.get('protocol')!r} and mode {response.get('mode')!r}, "
            f"expected {HELPER_PROTOCOL} and {mode!r}",
        )
    return response


def _protocol_error(stdout: bytes) -> str | None:
    try:
        body = json.loads(stdout.decode("utf-8"))
    except ValueError:
        return None
    if isinstance(body, dict) and isinstance(body.get("protocol_error"), str):
        # One line: a stack or "Require stack" after it would only repeat local paths.
        return _first_line(body["protocol_error"]) or body["protocol_error"]
    return None
