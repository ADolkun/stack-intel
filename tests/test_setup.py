"""``stack-intel setup``: the shared TypeScript install, with a fake npm or bun and a private cache."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, Unpack

import pytest
from fake_npm import (
    BUN,
    BUN_VERSION,
    NODE,
    NPM,
    NPM_VERSION,
    PLATFORM_PACKAGE,
    FakeInstaller,
    bun_probe,
    node_probe,
    which,
    which_bun,
)
from spawn_options import RunOptions
from typing_extensions import TypedDict

from stack_intel import cli, setup, ts_bridge


def _env(tmp_path: Path) -> dict[str, str]:
    return {ts_bridge.CACHE_ENV: str(tmp_path / "cache")}


def _entries(target: Path) -> list[str]:
    """What the cache holds besides the lock file."""
    return sorted(p.name for p in target.parent.iterdir() if not p.name.endswith(".lock"))


def test_install_runs_npm_ci_once_in_the_shared_cache(tmp_path: Path) -> None:
    npm = FakeInstaller()
    toolchain, ran = setup.install(_env(tmp_path), which=which, run=npm)
    target = ts_bridge.install_dir(_env(tmp_path))
    assert ran
    assert toolchain.available
    assert toolchain.typescript_dir == target / "node_modules" / "typescript"
    [call] = npm.calls
    assert call["cmd"] == [NPM, "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
    assert call["files"] == ["package-lock.json", "package.json"]
    lock = (ts_bridge.HELPER_DIR / "package-lock.json").read_bytes()
    assert (target / "package-lock.json").read_bytes() == lock
    assert _entries(target) == [target.name]
    record = ts_bridge.InstallRecord("npm", NPM_VERSION, hashlib.sha256(lock).hexdigest())
    assert json.loads((target / "install.json").read_text()) == {
        "installer": "npm",
        "installer_version": NPM_VERSION,
        "lock_sha256": record.lock_sha256,
    }
    assert toolchain.install == record
    assert record.lock_sha256.startswith(target.name)


def test_a_second_run_does_not_call_npm(tmp_path: Path) -> None:
    npm = FakeInstaller()
    setup.install(_env(tmp_path), which=which, run=npm)
    toolchain, ran = setup.install(_env(tmp_path), which=which, run=npm)
    assert not ran
    assert toolchain.available
    assert len(npm.calls) == 1


def test_the_install_directory_is_named_by_the_lock_digest(tmp_path: Path) -> None:
    target = ts_bridge.install_dir(_env(tmp_path))
    assert target.parent == tmp_path / "cache" / "ts"
    assert len(target.name) == 16
    assert set(target.name) <= set("0123456789abcdef")
    assert ts_bridge.cache_dir({}) == Path.home() / ".cache" / "stack-intel"


@pytest.mark.os_dependent
def test_a_cache_directory_inside_the_repository_is_not_the_repository_cache_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(repo / "sub", target_is_directory=True)

    def found(cache: Path, sub: str = "") -> Path | None:
        return ts_bridge.repo_cache_dir(repo, sub, {ts_bridge.CACHE_ENV: str(cache)})

    assert [found(path) for path in (repo, repo / "sub", repo / "not-yet" / "deeper", tmp_path / "link")] == [None] * 4
    assert found(tmp_path / "link", "hooks") is None
    for outside in (tmp_path / "cache", tmp_path, tmp_path / "repo-cache"):
        assert found(outside) == outside
        assert found(outside, "hooks") == outside / "hooks"
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "history").symlink_to(repo / "sub", target_is_directory=True)
    assert found(tmp_path / "cache") == tmp_path / "cache"
    assert found(tmp_path / "cache", "history") is None


def test_a_spelling_of_the_repository_that_differs_in_case_is_still_the_repository(tmp_path: Path) -> None:
    (tmp_path / "Repo").mkdir()
    if not (tmp_path / "repo").exists():
        pytest.skip("the filesystem is case-sensitive")
    assert ts_bridge.inside_repository(tmp_path / "repo" / ".cache" / "later", tmp_path / "Repo")
    assert ts_bridge.inside_repository(tmp_path / "Repo" / ".cache", tmp_path / "repo")
    assert not ts_bridge.inside_repository(tmp_path / "other", tmp_path / "Repo")


def test_a_repository_that_is_gone_contains_nothing(tmp_path: Path) -> None:
    assert not ts_bridge.inside_repository(tmp_path / "cache", tmp_path / "missing")


def test_the_install_is_refused_inside_the_repository_with_the_probe_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {ts_bridge.CACHE_ENV: str(repo / ".cache")}
    npm = FakeInstaller()
    with pytest.raises(setup.SetupError, match="neither installs nor runs TypeScript from it") as refused:
        setup.install(env, which=which, run=npm, repo_root=repo)
    assert ts_bridge.CACHE_ENV in str(refused.value)
    assert ts_bridge.TS_DIR_ENV in str(refused.value)
    assert npm.calls == []
    assert not (repo / ".cache").exists()

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(repo / ".cache"))
    assert cli.main(["setup"]) == 1
    assert "is inside the analyzed repository" in capsys.readouterr().err
    assert not (repo / ".cache").exists()


def test_the_typescript_dir_override_does_not_redirect_the_install(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    env = {**_env(tmp_path), ts_bridge.TS_DIR_ENV: str(other)}
    toolchain, ran = setup.install(env, which=which, run=FakeInstaller())
    assert ran
    assert toolchain.typescript_dir == ts_bridge.install_dir(env) / "node_modules" / "typescript"


def test_a_failing_npm_leaves_nothing_behind(tmp_path: Path) -> None:
    npm = FakeInstaller(exit_code=1)
    with pytest.raises(setup.SetupError, match="npm ci exited with code 1:\nnpm error 404\nnpm error not found"):
        setup.install(_env(tmp_path), which=which, run=npm)
    assert _entries(ts_bridge.install_dir(_env(tmp_path))) == []


def test_an_unrunnable_npm_is_named(tmp_path: Path) -> None:
    def run(cmd: list[str], **kwargs: Unpack[RunOptions]) -> SimpleNamespace:
        if cmd[0] == NODE:
            return SimpleNamespace(returncode=0, stdout=node_probe(), stderr=b"")
        raise subprocess.TimeoutExpired(cmd, 600)

    with pytest.raises(setup.SetupError, match="could not run npm \\(TimeoutExpired"):
        setup.install(_env(tmp_path), which=which, run=run)
    assert _entries(ts_bridge.install_dir(_env(tmp_path))) == []


def test_a_missing_runtime_or_installer_stops_before_installing(tmp_path: Path) -> None:
    npm = FakeInstaller()
    with pytest.raises(setup.SetupError, match=r"neither node nor bun found on PATH. Fix: install Node.js 18\+ or Bun"):
        setup.install(_env(tmp_path), which=lambda name: None, run=npm)
    with pytest.raises(setup.SetupError, match=f"node 16.20.0 at {NODE} is older than the 18"):
        setup.install(_env(tmp_path), which=which, run=FakeInstaller(probe_out=node_probe("16.20.0")))
    with pytest.raises(setup.SetupError, match=f"bun 1.4.3 at {BUN} is older than the 1.4.5"):
        setup.install(_env(tmp_path), which=which_bun, run=FakeInstaller(runtime=BUN, probe_out=bun_probe("1.4.3")))
    with pytest.raises(setup.SetupError, match=r"no package installer on PATH: neither npm .* nor bun"):
        setup.install(_env(tmp_path), which=lambda name: NODE if name == "node" else None, run=npm)
    assert npm.calls == []


@pytest.mark.os_dependent
def test_a_real_node_with_no_npm_beside_it_or_on_path_is_a_missing_installer(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """The npm beside the runtime is taken first, so this only holds where that directory has none."""
    if typescript_toolchain.runtime_kind != "node" or typescript_toolchain.runtime_binary is None:
        pytest.skip("this job has no Node.js")
    node = tmp_path / "bin" / "node"
    node.parent.mkdir()
    node.symlink_to(typescript_toolchain.runtime_binary)
    with pytest.raises(setup.SetupError, match=r"no package installer on PATH: neither npm .* nor bun"):
        setup.install(_env(tmp_path), which={"node": str(node)}.get)
    real_npm = Path(typescript_toolchain.runtime_binary).with_name("npm")
    if real_npm.is_file():
        (node.parent / "npm").symlink_to(real_npm)
        toolchain = ts_bridge.find_toolchain(tmp_path, env=_env(tmp_path), which={"node": str(node)}.get)
        installer = setup._find_installer(toolchain, lambda name: None)
        assert installer is not None
        assert installer.path == str(node.parent / "npm")


def test_an_install_that_is_not_usable_is_reported(tmp_path: Path) -> None:
    with pytest.raises(setup.SetupError, match=r"not usable: .*no compiler API"):
        setup.install(_env(tmp_path), which=which, run=FakeInstaller(version="7.0.2"))


def test_a_damaged_install_is_replaced(tmp_path: Path) -> None:
    target = ts_bridge.install_dir(_env(tmp_path))
    (target / "node_modules").mkdir(parents=True)
    (target / "leftover").write_text("x")
    npm = FakeInstaller()
    toolchain, ran = setup.install(_env(tmp_path), which=which, run=npm)
    assert ran
    assert toolchain.available
    assert not (target / "leftover").exists()


def test_a_run_that_loses_the_race_keeps_the_winners_install(tmp_path: Path) -> None:
    npm = FakeInstaller()
    target = ts_bridge.install_dir(_env(tmp_path))

    def winner_finishes_first(cwd: Path) -> None:
        package = target / "node_modules" / "typescript"
        package.mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({"name": "typescript", "version": "7.1.2"}))

    npm.before_exit = winner_finishes_first
    toolchain, ran = setup.install(_env(tmp_path), which=which, run=npm)
    assert ran
    assert toolchain.available
    assert _entries(target) == [target.name]


def test_two_installs_at_once_run_npm_once(tmp_path: Path) -> None:
    npm = FakeInstaller()
    npm.before_exit = lambda cwd: threading.Event().wait(0.3)
    start = threading.Barrier(2)
    results: list[tuple[ts_bridge.Toolchain, bool]] = []

    def install() -> None:
        start.wait()
        results.append(setup.install(_env(tmp_path), which=which, run=npm))

    threads = [threading.Thread(target=install) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(npm.calls) == 1
    assert sorted(ran for _, ran in results) == [False, True]
    assert all(toolchain.available for toolchain, _ in results)
    assert _entries(ts_bridge.install_dir(_env(tmp_path))) == [ts_bridge.install_dir(_env(tmp_path)).name]


def test_an_interrupted_install_leaves_nothing_the_probe_accepts(tmp_path: Path) -> None:
    npm = FakeInstaller()
    target = ts_bridge.install_dir(_env(tmp_path))

    def interrupted(cwd: Path) -> None:
        raise KeyboardInterrupt

    npm.before_exit = interrupted
    with pytest.raises(KeyboardInterrupt):
        setup.install(_env(tmp_path), which=which, run=npm)
    assert not target.exists()
    assert _entries(target) == []
    assert not setup._toolchain(_env(tmp_path), which, FakeInstaller(), tmp_path).available


def test_a_killed_install_s_staging_directory_is_never_accepted_and_is_cleaned_up(tmp_path: Path) -> None:
    target = ts_bridge.install_dir(_env(tmp_path))
    dead = target.parent / ".stage-dead"
    (dead / "node_modules" / "typescript").mkdir(parents=True)
    (dead / "node_modules" / "typescript" / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "7.1.2"})
    )
    assert not setup._toolchain(_env(tmp_path), which, FakeInstaller(), tmp_path).available
    setup.install(_env(tmp_path), which=which, run=FakeInstaller())
    assert _entries(target) == [target.name]


def test_an_npm_failure_summary_is_the_first_line_npm_printed(tmp_path: Path) -> None:
    with pytest.raises(setup.SetupError) as failed:
        setup.install(_env(tmp_path), which=which, run=FakeInstaller(exit_code=1))
    assert failed.value.summary == "npm ci exited with code 1 (npm error 404)"
    assert setup.SetupError("one\ntwo").summary == "one"


def test_the_command_needs_no_repository_or_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    installed = SimpleNamespace(
        typescript_version="7.1.2",
        typescript_dir="/cache/typescript",
        runtime_kind="bun",
        runtime_version="1.4.5",
        install=ts_bridge.InstallRecord("bun", "1.4.5", "0" * 64),
    )
    monkeypatch.setattr(setup, "install", lambda **_: (installed, True))
    assert cli.main(["setup"]) == 0
    assert capsys.readouterr().out == (
        "ok: typescript 7.1.2 installed at /cache/typescript with bun 1.4.5 (runtime: bun 1.4.5)\n"
    )
    installed.install = None
    monkeypatch.setattr(setup, "install", lambda **_: (installed, False))
    assert cli.main(["setup"]) == 0
    assert capsys.readouterr().out == (
        "ok: typescript 7.1.2 already installed at /cache/typescript (runtime: bun 1.4.5)\n"
    )

    def fail(**_: object) -> None:
        raise setup.SetupError("no package installer on PATH")

    monkeypatch.setattr(setup, "install", fail)
    assert cli.main(["setup"]) == 1
    assert capsys.readouterr().err == "stack-intel setup: no package installer on PATH\n"


def test_setup_probes_where_the_config_s_frontend_lives(tmp_path: Path) -> None:
    """Without a config, or with one setup cannot read, the runtime is probed in the repository root."""
    assert setup._frontend_root(None) is None
    assert setup._frontend_root(tmp_path) is None
    config = tmp_path / ".stack-intel" / "config.toml"
    config.parent.mkdir()
    config.write_text("[frontend\n")
    assert setup._frontend_root(tmp_path) is None
    config.write_text('[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n')
    assert setup._frontend_root(tmp_path) == "web"


def _runtime(
    path: str | Path, kind: ts_bridge.RuntimeKind, source: Literal["env", "path"], binary: str | Path | None = None
) -> ts_bridge.Toolchain:
    """A probed runtime; ``binary`` is the executable it reports, itself by default."""
    return ts_bridge.Toolchain(
        str(path), kind, "1.0.0", source, None, None, None, None, None, (), runtime_binary=str(binary or path)
    )


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    path.chmod(0o755)
    return path


def _chosen(toolchain: ts_bridge.Toolchain, on_path: dict[str, str]) -> tuple[str, str] | None:
    installer = setup._find_installer(toolchain, on_path.get)
    return None if installer is None else (installer.name, installer.path)


def test_npm_beside_an_explicit_node_comes_first(tmp_path: Path) -> None:
    node = _executable(tmp_path / "bin" / "node")
    npm = _executable(tmp_path / "bin" / "npm")
    installer = setup._find_installer(_runtime(node, "node", "env"), {"node": NODE, "npm": NPM, "bun": BUN}.get)
    assert installer is not None
    assert (installer.name, installer.path) == ("npm", str(npm))
    assert installer.env is not None
    assert installer.env["PATH"].split(os.pathsep)[0] == str(tmp_path / "bin")
    # The npm beside a Bun is not Bun's: Bun installs with itself.
    bun = _executable(tmp_path / "bun-bin" / "bun")
    _executable(tmp_path / "bun-bin" / "npm")
    assert _chosen(_runtime(bun, "bun", "env"), {}) == ("bun", str(bun))


def test_the_installer_is_beside_the_binary_a_version_manager_s_shim_started(tmp_path: Path) -> None:
    """A version manager's npm or bun on PATH is a shim that works only where its config pins a
    version, and the install runs in the cache, so the installer is the one beside the binary the
    runtime reported when it was probed in the repository.
    """
    shims = {name: str(tmp_path / "shims" / name) for name in ("node", "npm", "bun")}
    node = _executable(tmp_path / "node" / "bin" / "node")
    npm = _executable(tmp_path / "node" / "bin" / "npm")
    from_shim = dataclasses.replace(_runtime(node, "node", "path"), runtime_found=shims["node"])
    installer = setup._find_installer(from_shim, shims.get)
    assert installer is not None
    assert (installer.name, installer.path) == ("npm", str(npm))
    assert installer.env is not None
    assert installer.env["PATH"].split(os.pathsep)[0] == str(node.parent)
    bun = _executable(tmp_path / "bun" / "bin" / "bun")
    from_bun_shim = dataclasses.replace(_runtime(bun, "bun", "path"), runtime_found=shims["bun"])
    assert _chosen(from_bun_shim, shims) == ("bun", str(bun))


def test_npm_on_path_needs_a_node_on_path(tmp_path: Path) -> None:
    node = _executable(tmp_path / "bin" / "node")
    everything = {"node": NODE, "npm": NPM, "bun": BUN}
    assert _chosen(_runtime(NODE, "node", "path"), everything) == ("npm", NPM)
    assert _chosen(_runtime(node, "node", "env"), everything) == ("npm", NPM)
    assert _chosen(_runtime(node, "node", "env"), {"npm": NPM, "bun": BUN}) == ("bun", BUN)
    assert _chosen(_runtime(node, "node", "env"), {"npm": NPM}) is None


@pytest.mark.os_dependent
def test_bun_installs_as_itself_only_under_its_own_name(tmp_path: Path) -> None:
    bun = _executable(tmp_path / "opt" / "bun")
    assert _chosen(_runtime(bun, "bun", "path"), {"bun": BUN}) == ("bun", str(bun))
    # A version manager's shim is named bun and links to the manager, not to Bun.
    shim = tmp_path / "shims" / "bun"
    shim.parent.mkdir()
    shim.symlink_to(_executable(tmp_path / "opt" / "manager"))
    assert _chosen(_runtime(shim, "bun", "path"), {}) == ("bun", str(shim))

    # `node install` under a `node` link runs Bun as Node, so the binary it says it is installs;
    # an npm on PATH would be run by that same link, so it is not used.
    as_node = tmp_path / "shims" / "node"
    as_node.symlink_to(bun)
    on_path = {"node": str(as_node), "npm": NPM}
    assert _chosen(_runtime(as_node, "bun", "path", bun), on_path) == ("bun", str(bun))
    # The same behind a wrapper script named node, whose own path leads to no Bun.
    wrapper = _executable(tmp_path / "wrap" / "node")
    assert _chosen(_runtime(wrapper, "bun", "path", bun), {"node": str(wrapper)}) == ("bun", str(bun))
    # A Bun that reports a link to itself is reached through the link.
    assert _chosen(_runtime(wrapper, "bun", "path", as_node), {}) == ("bun", os.path.realpath(bun))

    # A copy of Bun named node has no bun name to run under: `bun` from PATH installs, or nothing does.
    copy = _executable(tmp_path / "copy" / "node")
    assert _chosen(_runtime(copy, "bun", "path"), {"node": str(copy), "npm": NPM, "bun": BUN}) == ("bun", BUN)
    assert _chosen(_runtime(copy, "bun", "path"), {"node": str(copy), "npm": NPM}) is None


class BunOptions(TypedDict, total=False, closed=True):
    exit_code: int
    version: str
    typescript: Path | None
    works_in: Path | None


def _bun(**kwargs: Unpack[BunOptions]) -> FakeInstaller:
    return FakeInstaller(runtime=BUN, probe_out=bun_probe(), **kwargs)


def test_bun_installs_from_the_packaged_lock_with_a_cache_of_its_own(tmp_path: Path) -> None:
    """Before Bun was an installer this failed with "npm not found on PATH"."""
    bun = _bun()
    toolchain, ran = setup.install(_env(tmp_path), which=which_bun, run=bun)
    target = ts_bridge.install_dir(_env(tmp_path))
    assert ran
    assert toolchain.available
    assert (toolchain.runtime_kind, toolchain.runtime_version) == ("bun", BUN_VERSION)
    [call] = bun.calls
    cache = call["cwd"] / ".bun-cache"
    assert call["cmd"] == [
        BUN,
        "install",
        "--frozen-lockfile",
        "--ignore-scripts",
        "--no-progress",
        "--linker=hoisted",
        f"--cache-dir={cache}",
    ]
    assert call["env"]["BUN_INSTALL_CACHE_DIR"] == str(cache)
    assert call["env"]["PATH"] == os.environ["PATH"]
    assert call["cwd"].parent == target.parent
    assert call["cwd"].name.startswith(".stage-")
    assert call["files"] == [".bun-cache", "package-lock.json", "package.json"], "the cache starts empty, in the stage"
    assert sorted(p.name for p in target.iterdir()) == [
        "install.json",
        "node_modules",
        "package-lock.json",
        "package.json",
    ]
    assert (target / "node_modules" / PLATFORM_PACKAGE).is_dir()
    assert toolchain.install is not None
    assert (toolchain.install.installer, toolchain.install.installer_version) == ("bun", BUN_VERSION)
    assert _entries(target) == [target.name]


def _failed_bun_install(tmp_path: Path, layout: Callable[..., object]) -> str:
    bun = _bun()
    bun.bun_layout = layout
    with pytest.raises(setup.SetupError) as failed:
        setup.install(_env(tmp_path), which=which_bun, run=bun)
    target = ts_bridge.install_dir(_env(tmp_path))
    assert not target.exists(), "nothing is renamed into place"
    assert _entries(target) == [], "nothing is renamed into place"
    return str(failed.value)


@pytest.mark.os_dependent
def test_a_linked_typescript_package_fails_the_bun_install(tmp_path: Path) -> None:
    """The isolated linker with a global store leaves links into the cache, which is deleted."""

    def link(cwd: Path) -> None:
        package = cwd / "node_modules" / "typescript"
        package.rename(cwd / ".bun-cache" / "typescript")
        package.symlink_to(cwd / ".bun-cache" / "typescript")

    assert _failed_bun_install(tmp_path, link) == (
        "node_modules/typescript: bun install did not make it a real directory (a link, or nothing)"
    )


@pytest.mark.os_dependent
def test_a_linked_or_missing_platform_package_fails_the_bun_install(tmp_path: Path) -> None:
    def link(cwd: Path) -> None:
        package = cwd / "node_modules" / PLATFORM_PACKAGE
        package.rename(cwd / ".bun-cache" / "platform")
        package.symlink_to(cwd / ".bun-cache" / "platform")

    assert _failed_bun_install(tmp_path, link) == (
        f"node_modules/{PLATFORM_PACKAGE}: bun install did not make it a real directory (a link, or nothing)"
    )

    def remove(cwd: Path) -> None:
        (cwd / "node_modules" / PLATFORM_PACKAGE / "package.json").unlink()
        (cwd / "node_modules" / PLATFORM_PACKAGE).rmdir()

    left_out = (
        f"node_modules/{PLATFORM_PACKAGE}: bun install left out the package that holds the compiler for linux-x64. "
        "A bunfig.toml of yours can cause that (~/.bunfig.toml, or .bunfig.toml in $XDG_CONFIG_HOME): under "
        "[install], `optional = false`, `dryRun = true`, or an `os` or `cpu` that is not this machine's"
    )
    assert _failed_bun_install(tmp_path, remove) == left_out

    def another_platform(cwd: Path) -> None:
        """What `os` or `cpu` in a bunfig leaves: a locked compiler, for a machine the runtime is not on."""
        scope = cwd / "node_modules" / "@typescript"
        (scope / "typescript-linux-x64").rename(scope / "typescript-darwin-arm64")

    assert _failed_bun_install(tmp_path, another_platform) == left_out


def test_a_lockfile_written_by_bun_fails_the_install(tmp_path: Path) -> None:
    message = _failed_bun_install(tmp_path, lambda cwd: (cwd / "bun.lock").write_text("{}"))
    assert message == "bun.lock: bun install wrote its own lockfile, so it did not install from package-lock.json"


def test_a_version_the_lock_does_not_name_fails_the_bun_install(tmp_path: Path) -> None:
    def newer(cwd: Path) -> None:
        manifest = cwd / "node_modules" / "typescript" / "package.json"
        manifest.write_text(json.dumps({"name": "typescript", "version": "7.2.0"}))

    assert _failed_bun_install(tmp_path, newer) == (
        "node_modules/typescript/package.json: bun installed version 7.2.0, package-lock.json has 7.1.2"
    )

    def unlocked(cwd: Path) -> None:
        extra = cwd / "node_modules" / "@typescript" / "typescript-plan9-mips"
        extra.mkdir()
        (extra / "package.json").write_text(json.dumps({"name": extra.name, "version": "7.1.2"}))

    assert _failed_bun_install(tmp_path, unlocked) == (
        "node_modules/@typescript/typescript-plan9-mips/package.json: bun installed version 7.1.2, "
        "package-lock.json has None"
    )


def test_a_failing_bun_install_reports_its_error_line(tmp_path: Path) -> None:
    bun = _bun()

    def run(cmd: list[str], **kwargs: Unpack[RunOptions]) -> SimpleNamespace:
        if cmd[1] != "install":
            return bun(cmd, **kwargs)
        stderr = b"[0.24ms] migrated lockfile from package-lock.json\nerror: Integrity check failed for tarball: x\n"
        return SimpleNamespace(returncode=1, stdout=b"bun install v1.4.5\n", stderr=stderr)

    with pytest.raises(setup.SetupError) as failed:
        setup.install(_env(tmp_path), which=which_bun, run=run)
    assert failed.value.summary == "bun install exited with code 1 (error: Integrity check failed for tarball: x)"
    assert _entries(ts_bridge.install_dir(_env(tmp_path))) == []
