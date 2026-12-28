"""``stack-intel setup``: install the TypeScript the frontend analysis needs.

The helper's pinned ``package.json`` and ``package-lock.json`` are installed into
``install_dir()`` in the user cache, with ``npm ci --ignore-scripts`` where
Node.js runs npm, and with ``bun install --frozen-lockfile --ignore-scripts``
where only Bun is there. Every checkout, worktree and repository shares that
install, and a second run finds it and does not call the installer. The install
is built in a staging directory and renamed into place, so a run that fails or
is killed leaves nothing half-installed, and a lock file makes runs at once take
turns: the one that waits finds the winner's install and does not call the
installer. ``provision`` runs the same install on first use.

Both installers check every download against the hashes in the packaged
lockfile. Bun does that only for what it downloads, and takes anything already
in its cache unchecked, so its install gets a cache of its own, new and empty
each time (``_bun_command``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from stack_intel import git_history, ts_bridge
from stack_intel.config import ConfigError, load_config

# `stack-intel setup` works without a repository or a config file.
NEEDS_CONFIG = False

INSTALL_TIMEOUT_S = 600.0
VERSION_TIMEOUT_S = 30.0
NPM_ARGS = ("ci", "--ignore-scripts", "--no-audit", "--no-fund")
# `--linker=hoisted`: with `linker = "isolated"` and a global store in the user's
# bunfig, node_modules becomes links into the cache, which is deleted afterwards.
BUN_ARGS = ("install", "--frozen-lockfile", "--ignore-scripts", "--no-progress", "--linker=hoisted")
BUN_CACHE = ".bun-cache"
BUN_LOCKFILES = ("bun.lock", "bun.lockb")
PACKAGED_FILES = ("package.json", "package-lock.json")
LOCKFILE = "package-lock.json"
PLATFORM_SCOPE = "@typescript"


class SetupError(RuntimeError):
    """Setup cannot finish; ``str()`` says why and what to do, ``summary`` is its first line."""

    def __init__(self, message: str, summary: str | None = None) -> None:
        super().__init__(message)
        self.summary = summary or message.splitlines()[0]


if sys.platform == "win32":

    def lock(_handle: IO[Any], *, wait: bool = True) -> None:
        del wait

    @contextmanager
    def exclusive(_path: Path, *, wait: bool = True) -> Generator[None]:
        del wait
        # No flock here; the rename in `_build` still keeps the install whole.
        yield

else:
    import fcntl

    def lock(handle: IO[Any], *, wait: bool = True) -> None:
        """Hold an exclusive lock on the open file until it is closed or the process dies.
        Without ``wait``, ``BlockingIOError`` where another holds it.
        """
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))

    @contextmanager
    def exclusive(path: Path, *, wait: bool = True) -> Generator[None]:
        """``lock`` on ``path`` (created when missing) until the block ends."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            lock(handle, wait=wait)
            yield


def add_arguments(parser: argparse.ArgumentParser) -> None:
    del parser


def _toolchain(
    env: Mapping[str, str],
    which: Callable[[str], str | None],
    run: Callable[..., Any],
    root: Path,
    frontend_root: str | None = None,
) -> ts_bridge.Toolchain:
    """The toolchain as ``setup`` would leave it: the cache install, whatever
    ``STACK_INTEL_TYPESCRIPT_DIR`` says, with the runtime probed as for ``root``
    (``ts_bridge.probe_directory``).
    """
    return ts_bridge.find_toolchain(
        root, frontend_root=frontend_root, env={**env, ts_bridge.TS_DIR_ENV: ""}, which=which, run=run
    )


@dataclass(frozen=True)
class _Installer:
    name: ts_bridge.Installer
    path: str
    env: dict[str, str] | None = None  # None: this process's environment

    @property
    def command(self) -> str:
        return "npm ci" if self.name == "npm" else "bun install"


def _install_failure(installer: _Installer, proc: subprocess.CompletedProcess[bytes]) -> SetupError:
    text = (proc.stderr or b"").decode("utf-8", "replace") or (proc.stdout or b"").decode("utf-8", "replace")
    lines = text.strip().splitlines()
    tail = "\n".join(lines[-10:]) or "(no output)"
    # Bun's first line is a timing note; the cause is its first `error:` line.
    first = next((line for line in lines if "error" in line.lower()), lines[0] if lines else "no output")
    return SetupError(
        f"{installer.command} exited with code {proc.returncode}:\n{tail}",
        f"{installer.command} exited with code {proc.returncode} ({first})",
    )


def _find_installer(toolchain: ts_bridge.Toolchain, which: Callable[[str], str | None]) -> _Installer | None:
    """npm where a Node.js can run it, else Bun.

    The npm beside the Node.js that runs (``runtime``, or the
    ``STACK_INTEL_NODE`` path that led to it) comes first, with that directory
    first on PATH because npm starts ``node`` from there: a version manager's
    npm on PATH is a shim that works only where its config pins a version, and
    the install runs in the cache. npm on PATH is a script that starts ``node``
    from PATH, so it counts only when PATH has a Node.js. Bun installs as the
    runtime itself, run under the name ``bun`` (``_named_bun``).
    """  # noqa: D403 -- the first word is a command or an identifier
    runtime, kind = toolchain.runtime, toolchain.runtime_kind
    if runtime is not None and kind == "node":
        found = toolchain.runtime_found if toolchain.runtime_source == "env" else None
        for node in dict.fromkeys([runtime, *([found] if found else [])]):
            beside = Path(node).with_name("npm")
            if beside.is_file() and os.access(beside, os.X_OK):
                path = os.pathsep.join([str(beside.parent), os.environ.get("PATH", "")])
                return _Installer("npm", str(beside), {**os.environ, "PATH": path})
    # A runtime that came from PATH is PATH's `node` whenever PATH has one, and it has been probed.
    node_on_path = kind == "node" if toolchain.runtime_source == "path" else which("node") is not None
    if node_on_path and (npm := which("npm")) is not None:
        return _Installer("npm", npm)
    if runtime is not None and kind == "bun" and (named := _named_bun(runtime, toolchain.runtime_binary)) is not None:
        return _Installer("bun", named)
    if (bun := which("bun")) is not None:
        return _Installer("bun", bun)
    return None


def _named_bun(runtime: str, binary: str | None) -> str | None:
    """A path that runs this Bun under the name ``bun``, or None.

    Bun takes its role from the name it is started by: as ``node``, a link or
    a wrapper script, it acts as Node for every argument, so ``install`` is a
    script to run and ``--version`` is an error. ``binary`` is the executable
    the runtime says it is, which is the Bun behind such a name.
    """
    candidates = [runtime, *([binary, os.path.realpath(binary)] if binary else [])]
    return next((path for path in candidates if Path(path).stem == "bun"), None)


def _installer_version(installer: _Installer, stage: Path, run: Callable[..., Any]) -> str:
    try:
        proc = run(
            [installer.path, "--version"],
            cwd=str(stage),
            env=installer.env,
            capture_output=True,
            timeout=VERSION_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupError(f"could not run {installer.name} ({type(exc).__name__}: {exc})") from exc
    version = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0 or not version:
        raise SetupError(f"{installer.path} --version exited with code {proc.returncode} and printed {version!r}")
    return version


def _bun_command(installer: _Installer, stage: Path) -> tuple[list[str], dict[str, str]]:
    """``bun install`` with a cache that is new, empty and inside the staging directory.

    Bun checks a package against the lockfile's hash when it downloads it, and
    installs one it finds in its cache without checking. With the shared cache,
    a lockfile whose hashes do not match the packages would install all the
    same. The cache is named twice, by the environment variable (which a
    bunfig ``[install.cache]`` does not override) and by the flag, so no user
    setting brings the shared cache back.
    """
    cache = stage / BUN_CACHE
    cache.mkdir()
    env = {**(installer.env or os.environ), "BUN_INSTALL_CACHE_DIR": str(cache)}
    return [installer.path, *BUN_ARGS, f"--cache-dir={cache}"], env


def _package_version(package: Path) -> str | None:
    try:
        data = json.loads((package / "package.json").read_bytes())
    except OSError, ValueError:
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def _check_bun_install(stage: Path, platform: str) -> None:
    """Fail unless Bun installed what the packaged lockfile names, as real directories.

    Bun reads the npm lockfile by converting it on each run, which a later Bun
    may do differently, and ``package.json`` allows any newer TypeScript. So
    what landed is compared with the lockfile: no lockfile of Bun's own, the
    ``typescript`` package and every compiler package at the locked versions,
    the compiler of the runtime's ``platform`` among them, and none a link,
    since a link would point into the cache deleted next.
    """
    for name in BUN_LOCKFILES:
        if (stage / name).exists():
            raise SetupError(f"{name}: bun install wrote its own lockfile, so it did not install from {LOCKFILE}")
    packages = json.loads((stage / LOCKFILE).read_bytes())["packages"]
    modules = stage / "node_modules"
    scope = modules / PLATFORM_SCOPE
    compiler = scope / f"typescript-{platform}"
    if not compiler.exists() and not compiler.is_symlink():
        # Which optional packages Bun installs is the user's to set, and these settings leave this one out.
        raise SetupError(
            f"{compiler.relative_to(stage).as_posix()}: bun install left out the package that holds the compiler "
            f"for {platform}. A bunfig.toml of yours can cause that (~/.bunfig.toml, or .bunfig.toml in "
            "$XDG_CONFIG_HOME): under [install], `optional = false`, `dryRun = true`, or an `os` or `cpu` "
            "that is not this machine's"
        )
    for directory in (modules / "typescript", scope, *sorted(scope.iterdir())):
        shown = directory.relative_to(stage).as_posix()
        if directory.is_symlink() or not directory.is_dir():
            raise SetupError(f"{shown}: bun install did not make it a real directory (a link, or nothing)")
        if directory == scope:
            continue
        locked = packages.get(shown, {}).get("version")
        installed = _package_version(directory)
        if installed is None or installed != locked:
            raise SetupError(f"{shown}/package.json: bun installed version {installed}, {LOCKFILE} has {locked}")


def _build(target: Path, installer: _Installer, platform: str, run: Callable[..., Any]) -> None:
    """Install in a staging directory, then rename it to ``target``. ``platform``
    is the runtime's, whose compiler the install must hold.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=target.parent))
    try:
        for name in PACKAGED_FILES:
            shutil.copyfile(ts_bridge.HELPER_DIR / name, stage / name)
        version = _installer_version(installer, stage, run)
        if installer.name == "bun":
            command, env = _bun_command(installer, stage)
        else:
            command, env = [installer.path, *NPM_ARGS], installer.env
        try:
            proc = run(command, cwd=str(stage), env=env, capture_output=True, timeout=INSTALL_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SetupError(f"could not run {installer.name} ({type(exc).__name__}: {exc})") from exc
        if proc.returncode != 0:
            raise _install_failure(installer, proc)
        if installer.name == "bun":
            _check_bun_install(stage, platform)
            shutil.rmtree(stage / BUN_CACHE)
        lock_sha256 = hashlib.sha256((stage / LOCKFILE).read_bytes()).hexdigest()
        ts_bridge.InstallRecord(installer.name, version, lock_sha256).write(stage)
        try:
            stage.rename(target)
        except OSError:
            # Another run installed it first; theirs stays.
            if not target.exists():
                raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def install(
    env: Mapping[str, str] = os.environ,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., Any] = subprocess.run,
    repo_root: Path | None = None,
    frontend_root: str | None = None,
) -> tuple[ts_bridge.Toolchain, bool]:
    """Make the cache install usable. Returns the toolchain and whether the
    installer ran (not when another run installed it while this one waited for the lock).
    The runtime is the one a version manager picks in ``frontend_root`` under ``repo_root``,
    else in ``repo_root``, else in the current directory.

    Raises ``SetupError`` when the cache directory is inside ``repo_root``, no runtime is
    found or it is too old, no installer is found or it fails, or the install does not
    pass the toolchain probe afterwards.
    """
    if repo_root is not None and ts_bridge.inside_repository(ts_bridge.install_dir(env), repo_root):
        problem = ts_bridge.cache_inside_repository(ts_bridge.cache_dir(env))
        raise SetupError(f"{problem.message}. Fix: {problem.fix}")
    root = repo_root if repo_root is not None else Path.cwd()
    toolchain = _toolchain(env, which, run, root, frontend_root)
    if toolchain.available:
        return toolchain, False
    problem = toolchain.problem
    if problem is not None and problem.code.startswith("runtime_"):
        raise SetupError(f"{problem.message}. Fix: {problem.fix}")
    platform = toolchain.runtime_platform
    if platform is None:
        raise SetupError(ts_bridge.incomplete_toolchain_problem(toolchain).message)
    installer = _find_installer(toolchain, which)
    if installer is None:
        # A Bun reached here has no path named `bun` (a copy called `node`).
        renamed = (
            f"; the Bun at {toolchain.runtime} installs only when it is started as bun"
            if toolchain.runtime_kind == "bun"
            else ""
        )
        raise SetupError(f"no package installer on PATH: neither npm (which also needs node there) nor bun{renamed}")
    target = ts_bridge.install_dir(env)
    with exclusive(target.parent / f".{target.name}.lock"):
        toolchain = _toolchain(env, which, run, root, frontend_root)
        if toolchain.available:
            return toolchain, False
        # Under the lock no install is running, so a staging directory is a killed run's.
        for stale in target.parent.glob(".stage-*"):
            shutil.rmtree(stale, ignore_errors=True)
        if target.exists():
            shutil.rmtree(target)
        _build(target, installer, platform, run)
    toolchain = _toolchain(env, which, run, root, frontend_root)
    if not toolchain.available:
        detail = f"{toolchain.problem.message}. Fix: {toolchain.problem.fix}" if toolchain.problem else "unknown"
        raise SetupError(f"{installer.command} finished but the install is not usable: {detail}")
    return toolchain, True


def _frontend_root(repo_root: Path | None) -> str | None:
    """The config's ``[frontend] root``, or None without one. Setup needs no config, so one it
    cannot read leaves the runtime probed in the repository root rather than failing setup.
    """
    if repo_root is None:
        return None
    try:
        frontend = load_config(repo_root).frontend
    except ConfigError:
        return None
    return frontend.root if frontend is not None else None


def run(args: argparse.Namespace, context: object = None) -> int:
    del args, context
    top = git_history.run_git(Path.cwd(), "rev-parse", "--show-toplevel")
    repo_root = Path(top.removesuffix("\n")) if top else None
    try:
        toolchain, installed = install(repo_root=repo_root, frontend_root=_frontend_root(repo_root))
    except (SetupError, OSError) as exc:
        print(f"stack-intel setup: {exc}", file=sys.stderr)
        return 1
    verb = "installed" if installed else "already installed"
    record = toolchain.install
    by = f" with {record.installer} {record.installer_version}" if record is not None else ""
    print(
        f"ok: typescript {toolchain.typescript_version} {verb} at {toolchain.typescript_dir}{by} "
        f"(runtime: {toolchain.runtime_kind} {toolchain.runtime_version})"
    )
    return 0
