"""Provisioning TypeScript on first use: the fake installer and a private cache, then the real helper through the CLI
and the MCP tools.
"""

from __future__ import annotations

import functools
import io
import json
import os
import stat
import threading
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Never, Unpack

import pytest
from fake_npm import BUN, NODE, NPM, FakeInstaller, bun_probe, which, which_bun
from fixture_repo import FULL_CONFIG, git_init, hermetic_git, make_repo, write
from spawn_options import RunOptions

from stack_intel import analysis_runtime, cli, provision, setup, timings, tool_answers, toolchain_pins, ts_bridge
from stack_intel import server as mcp_server
from stack_intel.config import ConfigFile


def _env(tmp_path: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    return {ts_bridge.CACHE_ENV: str(tmp_path / "cache"), **(extra or {})}


def _find(
    tmp_path: Path, npm: FakeInstaller, extra: Mapping[str, str] | None = None, *, background: bool = False
) -> ts_bridge.Toolchain:
    return provision.find_toolchain(
        tmp_path / "repo", background=background, env=_env(tmp_path, extra), which=which, run=npm
    )


PROGRESS = "stack-intel: installing TypeScript (first use, one time)…"


def test_a_missing_toolchain_is_provisioned_once_with_one_progress_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    npm = FakeInstaller()
    toolchain = _find(tmp_path, npm)
    assert toolchain.available
    assert toolchain.typescript_dir == ts_bridge.install_dir(_env(tmp_path)) / "node_modules" / "typescript"
    [call] = npm.calls
    assert call["cmd"][1:] == ["ci", "--ignore-scripts", "--no-audit", "--no-fund"]
    assert capsys.readouterr().err == f"{PROGRESS}\n"

    assert _find(tmp_path, npm).available
    assert len(npm.calls) == 1
    assert capsys.readouterr().err == ""


def test_the_install_is_a_timed_phase(tmp_path: Path) -> None:
    timings.enable()
    _find(tmp_path, FakeInstaller())
    _find(tmp_path, FakeInstaller())
    err = io.StringIO()
    timings.report(err)
    assert [line for line in err.getvalue().splitlines() if "typescript install" in line]


def test_two_provisions_in_one_process_install_once(tmp_path: Path) -> None:
    npm = FakeInstaller()
    npm.before_exit = lambda cwd: threading.Event().wait(0.3)
    found: list[ts_bridge.Toolchain] = []
    threads = [threading.Thread(target=lambda: found.append(_find(tmp_path, npm))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(npm.calls) == 1
    assert [toolchain.available for toolchain in found] == [True, True]


def test_the_background_mode_answers_provisioning_then_the_toolchain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    npm = FakeInstaller()
    release = threading.Event()
    npm.before_exit = lambda cwd: release.wait(30)
    first = _find(tmp_path, npm, background=True)
    assert first.problem is not None
    assert first.problem.code == "frontend_provisioning"
    assert "shortly" in first.problem.fix or "finishes" in first.problem.fix
    assert _find(tmp_path, npm, background=True).problem == first.problem
    release.set()
    provision._attempts[ts_bridge.install_dir(_env(tmp_path))].done.wait(30)
    assert _find(tmp_path, npm, background=True).available
    assert len(npm.calls) == 1
    assert capsys.readouterr().err == ""


def test_a_failed_attempt_names_the_cause_and_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    npm = FakeInstaller(exit_code=1)
    problem = _find(tmp_path, npm).problem
    assert capsys.readouterr().err == f"{PROGRESS}\n"
    assert problem is not None
    assert problem.code == "typescript_not_found"
    assert "npm ci exited with code 1 (npm error 404)" in problem.fix
    assert 'run "stack-intel setup" to retry' in problem.fix
    assert _find(tmp_path, npm).problem == problem
    assert len(npm.calls) == 1

    other_lock = tmp_path / "package-lock.json"
    other_lock.write_bytes(toolchain_pins.HELPER_LOCK.read_bytes() + b"\n")
    monkeypatch.setattr(toolchain_pins, "HELPER_LOCK", other_lock)
    _find(tmp_path, npm)
    assert len(npm.calls) == 2


def test_an_install_that_leaves_no_toolchain_prints_only_the_progress_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(setup, "install", lambda *args, **kwargs: None)
    assert not _find(tmp_path, FakeInstaller()).available
    assert capsys.readouterr().err == f"{PROGRESS}\n"


def test_an_install_that_raises_prints_only_the_progress_line_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("boom")

    monkeypatch.setattr(setup, "install", broken)
    with pytest.raises(RuntimeError, match="boom"):
        _find(tmp_path, FakeInstaller())
    assert capsys.readouterr().err == f"{PROGRESS}\n"


def test_a_missing_installer_is_the_cause(tmp_path: Path) -> None:
    toolchain = provision.find_toolchain(
        tmp_path / "repo", env=_env(tmp_path), which=lambda name: NODE if name == "node" else None, run=FakeInstaller()
    )
    assert toolchain.problem is not None
    assert toolchain.problem.code == "typescript_not_found"
    assert "automatic setup failed: no package installer on PATH" in toolchain.problem.fix
    assert "stack-intel setup" in toolchain.problem.fix


def test_a_missing_runtime_is_reported_as_the_runtime_and_nothing_is_installed(tmp_path: Path) -> None:
    npm = FakeInstaller()
    toolchain = provision.find_toolchain(tmp_path / "repo", env=_env(tmp_path), which=lambda name: None, run=npm)
    assert toolchain.problem is not None
    assert toolchain.problem.code == "runtime_not_found"
    assert npm.calls == []


def test_a_machine_with_only_bun_is_provisioned_with_bun(tmp_path: Path) -> None:
    bun = FakeInstaller(runtime=BUN, probe_out=bun_probe())
    toolchain = provision.find_toolchain(tmp_path / "repo", env=_env(tmp_path), which=which_bun, run=bun)
    assert toolchain.available
    assert (toolchain.runtime, toolchain.runtime_kind) == (BUN, "bun")
    assert toolchain.install is not None
    assert toolchain.install.installer == "bun"
    [call] = bun.calls
    assert call["cmd"][:2] == [BUN, "install"]


@pytest.mark.parametrize(
    "extra",
    [
        {provision.NO_AUTO_ENV: "1"},
        {ts_bridge.TS_DIR_ENV: "elsewhere/typescript"},
    ],
    ids=["opt-out", "typescript-dir"],
)
def test_an_opt_out_or_an_explicit_override_is_never_provisioned_over(tmp_path: Path, extra: dict[str, str]) -> None:
    npm = FakeInstaller()
    toolchain = _find(tmp_path, npm, extra)
    assert toolchain.problem is not None
    assert toolchain.problem.code in ("typescript_not_found", "runtime_not_found")
    assert npm.calls == []
    assert not ts_bridge.install_dir(_env(tmp_path)).exists()


def test_a_cache_directory_inside_the_repository_is_never_provisioned_into(tmp_path: Path) -> None:
    npm = FakeInstaller()
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {ts_bridge.CACHE_ENV: str(repo / ".cache")}
    toolchain = provision.find_toolchain(repo, env=env, which=which, run=npm)
    assert toolchain.problem is not None
    assert toolchain.problem.code == "cache_dir_inside_repository"
    assert str(repo / ".cache") in toolchain.problem.message
    assert ts_bridge.CACHE_ENV in toolchain.problem.fix
    assert ts_bridge.TS_DIR_ENV in toolchain.problem.fix
    assert "stack-intel setup" not in toolchain.problem.fix
    assert npm.calls == []
    assert not (repo / ".cache").exists()


def test_a_typescript_a_checkout_planted_in_the_cache_directory_is_not_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {ts_bridge.CACHE_ENV: str(repo / ".cache")}
    planted = ts_bridge.install_dir(env) / "node_modules" / "typescript"
    write(planted / "package.json", json.dumps({"name": "typescript", "version": "7.1.2"}))
    found = ts_bridge.find_toolchain(repo, env=env, which=which, run=FakeInstaller())
    assert not found.available
    assert found.typescript_dir is None
    assert found.problem is not None
    assert found.problem.code == "cache_dir_inside_repository"

    elsewhere = tmp_path / "elsewhere" / "typescript"
    write(elsewhere / "package.json", json.dumps({"name": "typescript", "version": "7.1.2"}))
    chosen = ts_bridge.find_toolchain(
        repo, env={**env, ts_bridge.TS_DIR_ENV: str(elsewhere)}, which=which, run=FakeInstaller()
    )
    assert chosen.available
    assert chosen.typescript_dir == elsewhere


def test_the_install_probes_the_runtime_where_the_helper_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A runtime that works in the filesystem root is probed there, the install's probes too,
    whatever the directory the process was started in.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    npm = FakeInstaller()
    assert _find(tmp_path, npm).available
    assert len(npm.calls) == 1
    assert set(npm.probed_in) == {ts_bridge.NEUTRAL_DIR}


def test_the_install_takes_the_runtime_the_frontend_runs(tmp_path: Path) -> None:
    """A shim that works only where the frontend's config pins a version is probed there, by the
    install too, after it fails in the filesystem root.
    """
    web = tmp_path / "repo" / "web"
    web.mkdir(parents=True)
    npm = FakeInstaller(works_in=web)
    found = provision.find_toolchain(tmp_path / "repo", frontend_root="web", env=_env(tmp_path), which=which, run=npm)
    assert found.available
    assert len(npm.calls) == 1
    assert set(npm.probed_in) == {ts_bridge.NEUTRAL_DIR, web}


def test_an_explicit_node_is_still_provisioned_with_the_npm_beside_it(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    node = write(bin_dir / "node", "")
    npm_binary = write(bin_dir / "npm", "")
    for binary in (node, npm_binary):
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    npm = FakeInstaller(runtime=str(node))
    toolchain = provision.find_toolchain(
        tmp_path / "repo",
        env=_env(tmp_path, {ts_bridge.NODE_ENV: str(node)}),
        which=lambda name: None,
        run=npm,
    )
    assert toolchain.available
    assert toolchain.runtime == str(node)
    [call] = npm.calls
    assert call["cmd"][0] == str(npm_binary)
    assert call["env"]["PATH"].split(os.pathsep)[0] == str(bin_dir)


def test_an_explicit_node_without_a_sibling_npm_uses_npm_on_path(tmp_path: Path) -> None:
    node = write(tmp_path / "bin" / "node", "")
    node.chmod(node.stat().st_mode | stat.S_IXUSR)
    npm = FakeInstaller(runtime=str(node))
    toolchain = provision.find_toolchain(
        tmp_path / "repo",
        env=_env(tmp_path, {ts_bridge.NODE_ENV: str(node)}),
        which=which,
        run=npm,
    )
    assert toolchain.available
    assert npm.calls[0]["cmd"][0] == NPM
    assert npm.calls[0]["env"] is None


def test_npm_on_path_is_not_used_without_a_node_on_path_to_run_it(tmp_path: Path) -> None:
    node = write(tmp_path / "bin" / "node", "")
    node.chmod(node.stat().st_mode | stat.S_IXUSR)
    npm = FakeInstaller(runtime=str(node))
    toolchain = provision.find_toolchain(
        tmp_path / "repo",
        env=_env(tmp_path, {ts_bridge.NODE_ENV: str(node)}),
        which=lambda name: NPM if name == "npm" else None,
        run=npm,
    )
    assert toolchain.problem is not None
    assert "no package installer on PATH" in toolchain.problem.fix
    assert npm.calls == []


def test_zero_does_not_opt_out(tmp_path: Path) -> None:
    assert _find(tmp_path, FakeInstaller(), {provision.NO_AUTO_ENV: "0"}).available


@pytest.fixture
def frontend_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = make_repo(git_init(tmp_path / "repo"), FULL_CONFIG)
    write(repo / "frontend" / "components" / "App.tsx", "export const App = () => <Page />;\n")
    return repo


def _link_script(tmp_path: Path, typescript: Path) -> Path:
    """A ``bin`` directory whose ``npm ci`` links an existing TypeScript instead of downloading one."""
    bin_dir = tmp_path / "bin"
    npm = write(
        bin_dir / "npm",
        '#!/bin/sh\nif [ "$1" = --version ]; then echo 11.6.2; exit; fi\n'
        f'mkdir node_modules && ln -s "{typescript}" node_modules/typescript\n',
    )
    npm.chmod(npm.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def test_the_cli_provisions_on_first_use_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frontend_repo: Path,
    typescript_toolchain: ts_bridge.Toolchain,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With Node.js, the ``npm`` first on PATH links an existing TypeScript. A
    machine with only Bun has no ``node`` to run npm with, so there the install
    is Bun's own, from the registry, like the ``stack-intel setup`` the job runs.
    """
    assert typescript_toolchain.runtime is not None
    assert typescript_toolchain.typescript_dir is not None
    cache = tmp_path / "cache"
    monkeypatch.delenv(provision.NO_AUTO_ENV)
    monkeypatch.delenv(ts_bridge.TS_DIR_ENV, raising=False)
    monkeypatch.delenv(ts_bridge.NODE_ENV, raising=False)
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(cache))
    node_dir = str(Path(typescript_toolchain.runtime).parent)
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            [str(_link_script(tmp_path, typescript_toolchain.typescript_dir)), node_dir, os.environ["PATH"]]
        ),
    )

    assert cli.main(["dump", "jsx", "Page", "--json", "--repo-root", str(frontend_repo)]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["complete"] is True
    assert [row["file"] for row in result["usages"]] == ["frontend/components/App.tsx"]
    assert captured.err == f"{PROGRESS}\n"
    assert ts_bridge.install_dir({ts_bridge.CACHE_ENV: str(cache)}).is_dir()


def test_the_mcp_server_answers_provisioning_and_then_in_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frontend_repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    assert typescript_toolchain.runtime is not None
    assert typescript_toolchain.typescript_dir is not None
    node = typescript_toolchain.runtime
    env = _env(tmp_path)
    npm = FakeInstaller(typescript=typescript_toolchain.typescript_dir)
    release = threading.Event()
    npm.before_exit = lambda cwd: release.wait(30)

    def find(name: str) -> str | None:
        return node if name == "node" else which(name)

    def run(cmd: list[str], **kwargs: Unpack[RunOptions]) -> SimpleNamespace:
        return npm(cmd, **kwargs) if cmd[0] != node else npm([NODE, *cmd[1:]], **kwargs)

    runtime = analysis_runtime.AnalysisRuntime(
        frontend_repo,
        ConfigFile.locate(frontend_repo),
        [],
        find_toolchain=functools.partial(provision.find_toolchain, background=True, env=env, which=find, run=run),
    )
    monkeypatch.setattr(tool_answers, "runtime", runtime)

    waiting = json.loads(mcp_server.jsx_usage("Page", output_format="json"))
    assert (waiting["error"], waiting["problem"]) == ("frontend_unavailable", "frontend_provisioning")
    assert "shortly" in waiting["message"] or "background" in waiting["message"]

    both = json.loads(mcp_server.symbol_resolve("Page", output_format="json"))
    assert [d["problem"] for d in both["diagnostics"]] == ["frontend_provisioning"]
    assert [lim["kind"] for lim in both["analysis_limitations"]] == ["frontend_provisioning"]

    di = json.loads(mcp_server.di_deps("anything", output_format="json"))
    assert "frontend_provisioning" not in json.dumps(di)

    release.set()
    assert provision._attempts[ts_bridge.install_dir(env)].done.wait(60)
    done = json.loads(mcp_server.jsx_usage("Page", output_format="json"))
    assert done["complete"] is True
    assert [row["file"] for row in done["usages"]] == ["frontend/components/App.tsx"]
    assert len(npm.calls) == 1
    assert setup.install(env, which=find, run=run)[1] is False
