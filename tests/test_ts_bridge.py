"""Tests for the TypeScript toolchain bridge: discovery, the helper protocol and the real helper."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Unpack

import pytest
from conftest import FactsRun
from fake_npm import bun_probe, node_probe
from processes import alive
from spawn_options import RunOptions

from stack_intel import ts_bridge


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _env(tmp_path: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """An environment whose cache is private to the test."""
    return {ts_bridge.CACHE_ENV: str(tmp_path / "cache"), **(extra or {})}


def _cached_typescript(tmp_path: Path) -> Path:
    """Where ``stack-intel setup`` would have put the helper's TypeScript."""
    return ts_bridge.install_dir(_env(tmp_path)) / "node_modules" / "typescript"


def _fake_repo(tmp_path: Path, ts_version: str | None = "7.1.2") -> Path:
    repo = tmp_path / "repo"
    (repo / "frontend").mkdir(parents=True)
    if ts_version is not None:
        _write(
            _cached_typescript(tmp_path) / "package.json",
            json.dumps({"name": "typescript", "version": ts_version}),
        )
    return repo


class _FakeRun:
    def __init__(self, stdout: bytes, returncode: int, stderr: bytes, raises: BaseException | None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
        self._raises = raises

    def __call__(self, cmd: list[str], **kwargs: object) -> SimpleNamespace:
        self.calls.append({"cmd": cmd, **kwargs})
        if self._raises is not None:
            raise self._raises
        return self._result


NODE_PROBE = node_probe()
BUN_PROBE = bun_probe()
PROBE_ARGS = [
    "--print",
    (
        "JSON.stringify([process.versions.node, process.versions.bun || null, "
        "process.execPath, process.platform, process.arch])"
    ),
]


def _fake_run(
    stdout: bytes = NODE_PROBE, returncode: int = 0, stderr: bytes = b"", raises: BaseException | None = None
) -> _FakeRun:
    return _FakeRun(stdout, returncode, stderr, raises)


class _ShimRun:
    """A ``run`` whose runtimes answer the probe as Bun only in ``works_in`` (a version manager's
    shim with no global version), or anywhere for a path in ``working``; ``calls`` as ``_FakeRun``.
    """

    def __init__(self, works_in: set[Path], working: frozenset[str] = frozenset()) -> None:
        self.calls: list[dict[str, Any]] = []
        self._works_in = {str(path) for path in works_in}
        self._working = working

    def __call__(self, cmd: list[str], **kwargs: object) -> SimpleNamespace:
        self.calls.append({"cmd": cmd, **kwargs})
        if cmd[0] in self._working or kwargs["cwd"] in self._works_in:
            return SimpleNamespace(returncode=0, stdout=BUN_PROBE, stderr=b"")
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"shim: no version is set here\n")


def _which(path: str | None = "/usr/local/bin/node") -> Callable[[str], str | None]:
    return lambda name: path if name == "node" else None


def test_find_toolchain_ok(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path)
    run = _fake_run()
    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=run)
    assert tc.available
    assert tc.problem is None
    assert (tc.runtime, tc.runtime_kind, tc.runtime_version, tc.runtime_source) == (
        "/usr/local/bin/node",
        "node",
        "24.21.0",
        "path",
    )
    assert tc.typescript_dir == _cached_typescript(tmp_path)
    assert (tc.typescript_version, tc.typescript_source, tc.lockfile_typescript_version) == (
        "7.1.2",
        "helper",
        "7.1.2",
    )
    assert tc.warnings == ()
    assert run.calls[0]["cmd"] == ["/usr/local/bin/node", *PROBE_ARGS]
    assert run.calls[0]["timeout"] == 5.0
    stamp = tc.stamp()
    assert stamp[:3] == ("node", "24.21.0", "/usr/local/bin/node")
    # No "./async" export: the compiler is stamped by its package.json.
    assert tc.compiler_stamp is not None
    assert tc.compiler_stamp
    assert stamp[4:7] == (str(tc.typescript_dir), "7.1.2", tc.compiler_stamp)
    assert len(stamp[7]) == 64


def test_a_node_replaced_in_place_changes_the_stamp(tmp_path: Path) -> None:
    """A reinstall or an upgrade behind the same path, even one that reports
    the same version, changes every cache keyed on the toolchain.
    """
    repo = _fake_repo(tmp_path)
    node = tmp_path / "bin" / "node"
    _write(node, "old\n")
    before = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(str(node)), run=_fake_run())
    node.unlink()
    _write(node, "new build\n")
    after = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(str(node)), run=_fake_run())
    assert before.runtime == after.runtime
    assert before.runtime_version == after.runtime_version
    assert before.runtime_stamp is not None
    assert before.stamp() != after.stamp()
    identity = ts_bridge.runtime_identity(repo, env=_env(tmp_path), which=_which(str(node)))
    assert identity[0] == ((str(node), after.runtime_stamp),)
    node.unlink()
    assert ts_bridge.runtime_identity(repo, env=_env(tmp_path), which=_which(str(node)))[0] == ((str(node), None),)


def test_a_same_version_compiler_replacement_changes_the_stamp(tmp_path: Path) -> None:
    """A reinstall or a patch keeps package.json's version, but the compiler
    entry the helper loads changes, and so must every cache keyed on it.
    """
    repo = _fake_repo(tmp_path)
    ts_dir = _cached_typescript(tmp_path)
    _write(
        ts_dir / "package.json",
        json.dumps({"name": "typescript", "version": "7.1.2", "exports": {"./async": "./dist/api/async/api.js"}}),
    )
    entry = ts_dir / "dist" / "api" / "async" / "api.js"
    _write(entry, "export {};\n")
    before = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run())
    entry.unlink()
    _write(entry, "export const patched = true;\n")
    after = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run())
    assert ts_bridge.typescript_entry(ts_dir) == entry
    assert before.typescript_version == after.typescript_version == "7.1.2"
    assert before.compiler_stamp is not None
    assert before.stamp() != after.stamp()


def test_a_package_without_an_async_export_is_stamped_by_its_package_json(tmp_path: Path) -> None:
    ts_dir = tmp_path / "typescript"
    _write(ts_dir / "package.json", json.dumps({"name": "typescript", "version": "7.0.2"}))
    assert ts_bridge.typescript_entry(ts_dir) == ts_dir / "package.json"
    assert ts_bridge.typescript_entry(tmp_path / "missing") == tmp_path / "missing" / "package.json"


@pytest.mark.parametrize("version", ["6.0.3", "7.0.2", "5.9.3"])
def test_a_typescript_without_the_stable_api_is_unsupported_and_says_how_to_fix_it(
    tmp_path: Path, version: str
) -> None:
    repo = _fake_repo(tmp_path, ts_version=version)
    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run())
    shown = (_cached_typescript(tmp_path) / "package.json").as_posix()
    assert not tc.available
    assert tc.typescript_dir is None
    assert tc.problem == ts_bridge.ToolchainProblem(
        "typescript_unsupported",
        f"{shown}: typescript {version} has no compiler API the helper can use; it needs 7.1 or newer",
        shown,
        ts_bridge.FRONTEND_TS_FIX,
    )
    other = tmp_path / "shared" / "typescript"
    _write(other / "package.json", json.dumps({"name": "typescript", "version": version}))
    via_env = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: str(other)}), which=_which(), run=_fake_run()
    )
    assert via_env.problem is not None
    assert via_env.problem.code == "typescript_unsupported"
    assert via_env.problem.fix == f"set {ts_bridge.TS_DIR_ENV} to a directory holding TypeScript 7.1 or newer"


@pytest.mark.parametrize("version", ["7.1.0-beta", "7.1.1-rc", "7.1.0", "7.2.0-dev.20270101", "8.0.0"])
def test_typescript_7_1_and_newer_is_supported(tmp_path: Path, version: str) -> None:
    repo = _fake_repo(tmp_path, ts_version=version)
    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run())
    assert tc.available
    assert tc.typescript_version == version


def test_a_missing_typescript_install_says_to_run_setup(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path, ts_version=None)
    problem = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run()).problem
    assert problem is not None
    assert problem.fix.startswith('run "stack-intel setup"')
    incomplete = ts_bridge.Toolchain("/usr/bin/node", "node", "24.0.0", "path", None, None, None, None, None, ())
    assert 'run "stack-intel setup"' in ts_bridge.incomplete_toolchain_problem(incomplete).fix


def test_the_frontend_root_problem_names_the_configured_directory(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    assert ts_bridge.frontend_not_found_problem(tmp_path, "web") is None
    problem = ts_bridge.frontend_not_found_problem(tmp_path, "client/app")
    assert problem is not None
    assert (problem.code, problem.message, problem.missing) == (
        "frontend_not_found",
        "client/app: frontend root not found",
        "client/app",
    )
    assert "frontend.root" in problem.fix


def test_find_toolchain_node_problems(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path)
    missing = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(None), run=_fake_run())
    assert not missing.available
    assert missing.problem == ts_bridge.ToolchainProblem(
        "runtime_not_found", "neither node nor bun found on PATH", "node or bun", ts_bridge.RUNTIME_FIX
    )

    old = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path), which=_which(), run=_fake_run(stdout=node_probe("16.20.0"))
    )
    assert old.problem is not None
    assert old.problem.code == "runtime_too_old"
    assert old.problem.message == "node 16.20.0 at /usr/local/bin/node is older than the 18 the helper needs"
    assert (old.runtime_kind, old.runtime_version) == ("node", "16.20.0")

    failed = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path), which=_which(), run=_fake_run(returncode=3, stderr=b"boom\n")
    )
    assert failed.problem is not None
    assert failed.problem.code == "runtime_failed"
    assert f"run in {repo}: it exited with code 3: boom)" in failed.problem.message
    assert failed.problem.fix == ts_bridge.RUNTIME_FAILED_FIX

    crashed = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path), which=_which(), run=_fake_run(raises=PermissionError("denied"))
    )
    assert crashed.problem is not None
    assert crashed.problem.code == "runtime_failed"
    assert ": it could not be run: PermissionError: denied)" in crashed.problem.message

    garbage = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run(stdout=b"hello\n"))
    assert garbage.problem is not None
    assert garbage.problem.code == "runtime_failed"
    assert garbage.runtime_kind is None
    assert not garbage.available


@pytest.mark.parametrize("version", ["20.0.0-invalid", "v24.21.0", "24.21", "24.21.0 extra"])
def test_find_toolchain_needs_the_whole_runtime_version_to_be_a_release_version(tmp_path: Path, version: str) -> None:
    """A valid-looking prefix is not enough: the problem names the binary and what it reported."""
    repo = _fake_repo(tmp_path)
    printed = node_probe(version)
    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run(stdout=printed))
    assert not tc.available
    assert tc.problem is not None
    assert tc.problem.code == "runtime_failed"
    assert tc.problem.message == (
        f"/usr/local/bin/node: node reports version {version!r}, and the minimum is only checked against "
        "a release version, exactly MAJOR.MINOR.PATCH"
    )
    assert tc.problem.missing == "/usr/local/bin/node"


def test_find_toolchain_accepts_a_release_node_version_with_surrounding_whitespace(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path)
    tc = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path), which=_which(), run=_fake_run(stdout=b"  " + node_probe("22.11.0").strip() + b"\r\n")
    )
    assert tc.available
    assert tc.problem is None
    assert tc.runtime_version == "22.11.0"


def test_find_toolchain_typescript_not_found_names_path_and_fix(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path, ts_version=None)
    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=_fake_run())
    shown = (_cached_typescript(tmp_path) / "package.json").as_posix()
    assert not tc.available
    assert tc.problem == ts_bridge.ToolchainProblem(
        "typescript_not_found",
        f"{shown} not found",
        shown,
        ts_bridge.FRONTEND_TS_FIX,
    )
    assert tc.typescript_dir is None
    assert tc.runtime_version == "24.21.0"


def test_find_toolchain_env_override(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path, ts_version=None)
    other = tmp_path / "shared" / "typescript"
    _write(other / "package.json", json.dumps({"name": "typescript", "version": "7.1.1"}))
    tc = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: str(other)}), which=_which(), run=_fake_run()
    )
    assert tc.available
    assert (tc.typescript_dir, tc.typescript_source, tc.typescript_version) == (other, "env", "7.1.1")
    assert len(tc.warnings) == 1
    assert "differs from the packaged lockfile (7.1.2)" in tc.warnings[0]

    impostor = tmp_path / "impostor"
    _write(impostor / "package.json", json.dumps({"name": "not-typescript", "version": "1.0.0"}))
    bad = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: str(impostor)}), which=_which(), run=_fake_run()
    )
    assert bad.problem is not None
    assert bad.problem.code == "typescript_unreadable"
    assert "package name is 'not-typescript', expected 'typescript'" in bad.problem.message

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    none = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: str(empty_dir)}), which=_which(), run=_fake_run()
    )
    # A missing package is typescript_not_found wherever the directory came from.
    assert none.problem is not None
    assert none.problem.code == "typescript_not_found"
    assert none.problem.missing == (empty_dir / "package.json").as_posix()
    assert none.problem.message.startswith(f"{ts_bridge.TS_DIR_ENV}={empty_dir}: ")

    # A relative value is read from the repo root; the message quotes both.
    rel = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: "vendor/ts"}), which=_which(), run=_fake_run()
    )
    assert rel.problem is not None
    assert rel.problem.code == "typescript_not_found"
    assert rel.problem.message == (
        f"{ts_bridge.TS_DIR_ENV}=vendor/ts ({repo / 'vendor' / 'ts'}): vendor/ts/package.json not found"
    )
    _write(repo / "vendor" / "ts" / "package.json", json.dumps({"name": "typescript", "version": "7.1.2"}))
    found = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: "vendor/ts"}), which=_which(), run=_fake_run()
    )
    assert found.available
    assert found.typescript_dir == repo / "vendor" / "ts"

    # An empty value counts as unset.
    unset = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: ""}), which=_which(), run=_fake_run()
    )
    assert unset.problem is not None
    assert unset.problem.code == "typescript_not_found"


@pytest.mark.os_dependent
def test_find_toolchain_node_override(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path)
    node = _write(tmp_path / "bin" / "node", "#!/bin/sh\n")
    node.chmod(0o755)
    run = _fake_run()

    def never(name: str) -> None:
        return None

    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: str(node)}), which=never, run=run)
    assert tc.available
    assert (tc.runtime, tc.runtime_source) == (str(node), "env")
    assert run.calls[0]["cmd"] == [str(node), *PROBE_ARGS]

    # A relative path is taken relative to the repo root, not the working
    # directory, and comes back absolute because the helper runs from the repo.
    local = _write(repo / "bin" / "node", "#!/bin/sh\n")
    local.chmod(0o755)
    relative = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: "bin/node"}), which=never, run=_fake_run()
    )
    assert relative.available
    assert relative.runtime == str(local.resolve())
    missing_rel = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: "bin/nope"}), which=never, run=_fake_run()
    )
    assert missing_rel.problem is not None
    assert (
        missing_rel.problem.message
        == f"{ts_bridge.NODE_ENV}=bin/nope ({repo.resolve() / 'bin' / 'nope'}): no such file"
    )

    # A bare command name is looked up on PATH.
    named = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: "node24"}), which=_which_named(), run=_fake_run()
    )
    assert (named.runtime, named.runtime_source) == ("/opt/node24/bin/node24", "env")

    gone = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: str(tmp_path / "nope")}), which=_which(), run=run
    )
    assert gone.problem is not None
    assert gone.problem.code == "runtime_not_found"
    assert gone.problem.message == f"{ts_bridge.NODE_ENV}={tmp_path / 'nope'}: no such file"
    assert gone.problem.fix == ts_bridge.RUNTIME_ENV_FIX
    assert gone.runtime is None

    plain = _write(tmp_path / "bin" / "plain", "x")
    plain.chmod(0o644)
    blocked = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: str(plain)}), which=_which(), run=run
    )
    assert blocked.problem is not None
    assert blocked.problem.message.endswith(": file is not executable")

    missing_cmd = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: "nodez"}), which=never, run=run
    )
    assert missing_cmd.problem is not None
    assert missing_cmd.problem.message == f"{ts_bridge.NODE_ENV}=nodez: command not found on PATH"

    old = ts_bridge.find_toolchain(
        repo,
        env=_env(tmp_path, {ts_bridge.NODE_ENV: str(node)}),
        which=never,
        run=_fake_run(stdout=node_probe("16.20.0")),
    )
    assert old.problem is not None
    assert old.problem.code == "runtime_too_old"
    assert old.problem.message.startswith(f"node 16.20.0 at {ts_bridge.NODE_ENV}={node} is older than ")
    old_rel = ts_bridge.find_toolchain(
        repo,
        env=_env(tmp_path, {ts_bridge.NODE_ENV: "bin/node"}),
        which=never,
        run=_fake_run(stdout=node_probe("16.20.0")),
    )
    assert old_rel.problem is not None
    assert old_rel.problem.message.startswith(f"node 16.20.0 at {ts_bridge.NODE_ENV}=bin/node ({local.resolve()}) is ")
    assert old.problem.fix == ts_bridge.RUNTIME_ENV_FIX


def _which_named() -> Callable[[str], str | None]:
    return lambda name: "/opt/node24/bin/node24" if name == "node24" else None


def test_an_incomplete_toolchain_names_the_missing_piece() -> None:
    tc = ts_bridge.Toolchain("/usr/bin/node", "node", "24.0.0", "path", None, None, None, None, None, ())
    problem = ts_bridge.incomplete_toolchain_problem(tc)
    assert problem.code == "toolchain_incomplete"
    assert problem.message.startswith("toolchain incomplete: typescript directory not resolved")
    assert problem.fix == ts_bridge.FRONTEND_TS_FIX
    with pytest.raises(ts_bridge.ToolchainUnavailable, match="typescript directory not resolved"):
        ts_bridge.run_helper(tc, "facts", {"files": []}, timeout_s=1)


def test_a_helper_failure_becomes_a_named_problem() -> None:
    exc = ts_bridge.HelperError("routes", "exit", "node exited with code 1: boom")
    problem = exc.problem()
    assert problem.code == "helper_failed"
    assert problem.missing is None
    assert problem.fix == ts_bridge.HELPER_FIX
    assert problem.message == (
        f"{ts_bridge.HELPER.as_posix()}: typescript helper (routes mode) failed at step 'exit': "
        "node exited with code 1: boom"
    )


def test_find_toolchain_reports_the_runtime_before_typescript(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path, ts_version=None)
    tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(None), run=_fake_run())
    assert tc.problem is not None
    assert tc.problem.code == "runtime_not_found"


def test_helper_files_and_digest() -> None:
    names = [p.name for p in ts_bridge.helper_files()]
    for required in ("common.cjs", "decl_facts.cjs", "facts.cjs", "jsx_facts.cjs", "helper.cjs"):
        assert required in names
    assert names == sorted(names)
    assert ts_bridge.helper_digest() == ts_bridge.helper_digest()


def _available_toolchain(tmp_path: Path) -> ts_bridge.Toolchain:
    return ts_bridge.Toolchain(
        runtime="/usr/local/bin/node",
        runtime_kind="node",
        runtime_version="24.21.0",
        runtime_source="path",
        typescript_dir=tmp_path / "typescript",
        typescript_version="7.1.2",
        typescript_source="helper",
        lockfile_typescript_version="7.1.2",
        problem=None,
        warnings=(),
        repo_root=tmp_path,
    )


def _ok_response(mode: str = "facts") -> bytes:
    return json.dumps({"protocol": 1, "mode": mode, "files": []}).encode()


def test_run_helper_sends_request_over_stdin(tmp_path: Path) -> None:
    run = _fake_run(stdout=_ok_response())
    tc = _available_toolchain(tmp_path)
    out = ts_bridge.run_helper(tc, "facts", {"files": ["/x.tsx"], "protocol": 99}, timeout_s=7, run=run)
    assert out == {"protocol": 1, "mode": "facts", "files": []}
    [call] = run.calls
    assert call["cmd"] == ["/usr/local/bin/node", str(ts_bridge.HELPER)]
    assert call["timeout"] == 7
    assert call["cwd"] == str(ts_bridge.NEUTRAL_DIR)
    assert json.loads(call["input"]) == {
        "files": ["/x.tsx"],
        "protocol": 1,
        "mode": "facts",
        "typescript_dir": str(tmp_path / "typescript"),
        "progress": True,
    }
    assert call["creationflags"] == 0


def test_run_helper_uses_create_no_window_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ts_bridge, "_IS_WINDOWS", True)
    run = _fake_run(stdout=_ok_response())
    ts_bridge.run_helper(_available_toolchain(tmp_path), "facts", {}, timeout_s=1, run=run)
    assert run.calls[0]["creationflags"] == 0x08000000


@pytest.mark.parametrize(
    ("run", "step", "detail"),
    [
        (_fake_run(raises=FileNotFoundError(2, "No such file")), "start", "FileNotFoundError"),
        (_fake_run(raises=subprocess.TimeoutExpired(["node"], 3)), "timeout", "no response within 3 s"),
        (_fake_run(returncode=1, stderr=b"\nTypeError: boom\n  at x\n"), "exit", "code 1: TypeError: boom"),
        (
            _fake_run(returncode=1, stderr=b'progress {"doing": "x"}\nTypeError: boom\n'),
            "exit",
            "code 1: TypeError: boom",
        ),
        (_fake_run(returncode=1, stderr=b'progress {"doing": "x"}\n'), "exit", "code 1: (no stderr)"),
        (_fake_run(returncode=2, stdout=b'{"protocol_error": "unsupported protocol 2"}\n'), "protocol", "unsupported"),
        (_fake_run(stdout=b"\xff\xfe"), "decode output", "UnicodeDecodeError"),
        (_fake_run(stdout=b"not json"), "decode output", "JSONDecodeError"),
        (_fake_run(stdout=b"[1]"), "decode output", "expected a JSON object"),
        (_fake_run(stdout=_ok_response("routes")), "protocol", "mode 'routes'"),
    ],
)
def test_run_helper_failures_name_the_step(tmp_path: Path, run: _FakeRun, step: str, detail: str) -> None:
    with pytest.raises(ts_bridge.HelperError) as info:
        ts_bridge.run_helper(_available_toolchain(tmp_path), "facts", {}, timeout_s=3, run=run)
    assert info.value.step == step
    assert info.value.mode == "facts"
    assert detail in info.value.detail
    assert str(info.value).startswith(f"typescript helper (facts mode) failed at step '{step}': ")


def _report(**fields: object) -> bytes:
    """A line of ``ts/progress.cjs``, written 9.9 s into a run that began at 0."""
    line = {"at": 9_900, "doing": "opening the projects", "since": 200, "asked": None, "asked_at": None, **fields}
    return b"progress " + json.dumps(line).encode() + b"\n"


@pytest.mark.parametrize(
    ("stdout", "stderr", "stopped"),
    [
        (b"", b"", "before it had read its request"),
        (b"", _report(), "while opening the projects (for 9.8 s)"),
        (
            b"",
            _report(asked="createSnapshot", asked_at=300, pinged_at=400),
            (
                "while opening the projects (for 9.8 s); "
                "the compiler had not answered createSnapshot for 9.6 s, nor a ping for 9.5 s"
            ),
        ),
        (
            b"",
            _report(asked="createSnapshot", asked_at=900, pinged_at=9_850, ponged_at=9_800),
            (
                "while opening the projects (for 9.8 s); the compiler had not answered createSnapshot for 9.0 s, "
                "but answered pings"
            ),
        ),
        (
            b"",
            # The last ping it answered came before the request: nothing says it answered since.
            _report(asked="createSnapshot", asked_at=9_000, pinged_at=9_850, ponged_at=8_900),
            "while opening the projects (for 9.8 s); the compiler had not answered createSnapshot for 0.9 s",
        ),
        (
            b"",
            _report(asked="createSnapshot", asked_at=9_000, pinged_at=9_850),
            "while opening the projects (for 9.8 s); the compiler had not answered createSnapshot for 0.9 s",
        ),
        (
            b"",
            _report(pinged_at=8_000, ponged_at=7_900),
            "while opening the projects (for 9.8 s); the compiler had not answered a ping for 1.9 s",
        ),
        (
            b"",
            _report(at=6_000),
            "while opening the projects (for 9.8 s); the helper had reported nothing for the last 4.0 s",
        ),
        (
            b'{"protocol": 1',
            _report(doing="writing the answer", since=9_000),
            "while writing the answer (for 1.0 s); it had written 14 bytes of its answer",
        ),
        (
            b"",
            b"\n(node:7) Warning: slow\n" + _report() + b"more\n",
            "while opening the projects (for 9.8 s); its stderr: (node:7) Warning: slow",
        ),
        (
            b"",
            _report(doing="loading TypeScript")
            + _report(doing="finding the definition", since=5_000)
            + b'progress {"at',
            "while finding the definition (for 5.0 s)",
        ),
        (b"", b'progress {"at": 9900}\nprogress [1]\n', "before it had read its request"),
    ],
    ids=[
        "no report",
        "busy itself",
        "a compiler that answers nothing",
        "a compiler busy with the request",
        "pings answered only before the request",
        "no ping sent yet",
        "a compiler that stopped between requests",
        "a helper that stopped reporting",
        "a part of the answer",
        "other stderr",
        "the last whole report",
        "lines that are no reports",
    ],
)
def test_a_helper_stopped_at_its_timeout_is_described_by_its_last_report(
    stdout: bytes, stderr: bytes, stopped: str
) -> None:
    assert ts_bridge._stopped(stdout, stderr, 10_000) == stopped


def test_a_timeout_says_what_the_helper_was_doing_where_the_runner_kept_its_stderr(tmp_path: Path) -> None:
    def detail_of(expired: subprocess.TimeoutExpired) -> tuple[str, str]:
        with pytest.raises(ts_bridge.HelperError) as info:
            ts_bridge.run_helper(_available_toolchain(tmp_path), "nav", {}, timeout_s=3, run=_fake_run(raises=expired))
        return info.value.detail, info.value.stopped

    assert detail_of(subprocess.TimeoutExpired(["node"], 3)) == ("no response within 3 s", "")
    assert detail_of(subprocess.TimeoutExpired(["node"], 3, output=b"", stderr=b"")) == (
        "no response within 3 s: the helper was stopped before it had read its request",
        "before it had read its request",
    )


def test_run_helper_unencodable_request_is_a_write_request_error(tmp_path: Path) -> None:
    with pytest.raises(ts_bridge.HelperError) as info:
        ts_bridge.run_helper(_available_toolchain(tmp_path), "facts", {"files": {1, 2}}, timeout_s=1, run=_fake_run())
    assert info.value.step == "write request"


def test_run_helper_refuses_an_unavailable_toolchain(tmp_path: Path) -> None:
    problem = ts_bridge.ToolchainProblem("runtime_not_found", "nothing on PATH", "node or bun", ts_bridge.RUNTIME_FIX)
    tc = ts_bridge.Toolchain(None, None, None, None, None, None, None, None, problem, ())
    with pytest.raises(ts_bridge.ToolchainUnavailable) as info:
        ts_bridge.run_helper(tc, "facts", {}, timeout_s=1, run=_fake_run())
    assert info.value.problem is problem
    assert str(info.value) == f"nothing on PATH. Fix: {ts_bridge.RUNTIME_FIX}"


def _node_raw(toolchain: ts_bridge.Toolchain, body: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [*toolchain.runtime_argv(), str(ts_bridge.HELPER)], input=body, capture_output=True, timeout=60, check=False
    )


def test_helper_answers_a_facts_request(
    facts_helper: Callable[..., FactsRun], typescript_toolchain: ts_bridge.Toolchain
) -> None:
    run = facts_helper(
        {
            "components/Table.tsx": "export function Table() {\r\n  return <div />;\r\n}\r\n",
            "lib/broken.ts": "const x = ;\nexport {};\n",
            "lib/plain.mjs": "export const a = 1;\n",
            "lib/bom.ts": "\ufeffexport const b = 2;\n",
        }
    )
    response = run.response
    assert (response["protocol"], response["mode"], response["facts_schema"]) == (1, "facts", 1)
    assert response["typescript_version"] == typescript_toolchain.typescript_version
    table = run.by_rel["components/Table.tsx"]
    assert table == {
        "path": str(run.root / "components" / "Table.tsx"),
        "status": "ok",
        "error": None,
        "syntax_errors": 0,
        "first_syntax_error": None,
        "elements": [
            {
                "tag": "div",
                "line": 2,
                "column": 10,
                "kind": "self_close",
                "parent": "Table",
                "snippet": "return <div />;",
            }
        ],
        "decls": [
            {
                "name": "Table",
                "kind": "component",
                "line": 1,
                "end_line": 3,
                "column": 17,
                "scope": "module",
                "container": None,
                "exported": True,
                "signature": "export function Table()",
            }
        ],
    }
    broken = run.by_rel["lib/broken.ts"]
    assert broken["status"] == "ok"
    assert broken["syntax_errors"] >= 1
    assert broken["first_syntax_error"]["line"] == 1
    assert broken["first_syntax_error"]["column"] == 11
    assert broken["first_syntax_error"]["message"]
    assert run.by_rel["lib/plain.mjs"]["status"] == "ok"
    assert run.by_rel["lib/bom.ts"]["syntax_errors"] == 0


def test_helper_reports_unreadable_files_per_file(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path) -> None:
    ok = _write(tmp_path / "ok.tsx", "export const A = () => <b />;\n")
    missing = tmp_path / "missing.tsx"
    directory = tmp_path / "dir.ts"
    directory.mkdir()
    response = ts_bridge.run_helper(
        typescript_toolchain,
        "facts",
        {"files": [str(ok), str(missing), str(directory)], "snippet_max": 500, "signature_max": 200},
        timeout_s=ts_bridge.FACTS_TIMEOUT_S,
    )
    statuses = [(f["status"], (f["error"] or "")[:6]) for f in response["files"]]
    assert statuses == [("ok", ""), ("read_failed", "ENOENT"), ("read_failed", "EISDIR")]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"{not json", "request is not valid JSON"),
        (b"[]", "request must be a JSON object"),
        (b'{"protocol": 2, "mode": "facts"}', "unsupported protocol 2, expected 1"),
        (b'{"protocol": 1, "mode": "lint"}', 'unknown mode "lint"'),
        (b'{"protocol": 1, "mode": "facts", "typescript_dir": ""}', "typescript_dir must be a non-empty string"),
    ],
)
def test_helper_protocol_errors_exit_2_with_one_json_line(
    typescript_toolchain: ts_bridge.Toolchain, body: bytes, reason: str
) -> None:
    proc = _node_raw(typescript_toolchain, body)
    assert proc.returncode == 2
    lines = proc.stdout.decode().splitlines()
    assert len(lines) == 1
    assert reason in json.loads(lines[0])["protocol_error"]


def test_the_vite_mode_rejects_a_request_without_text(typescript_toolchain: ts_bridge.Toolchain) -> None:
    with pytest.raises(ts_bridge.HelperError) as caught:
        ts_bridge.run_helper(typescript_toolchain, "vite", {"name": "vite.config.ts"}, timeout_s=30)
    assert caught.value.step == "protocol"
    assert "name and text must be strings" in str(caught.value)


def test_the_vite_mode_answers_with_its_schema(typescript_toolchain: ts_bridge.Toolchain) -> None:
    text = 'export default { build: { outDir: "../out", emptyOutDir: true } };\n'
    response = ts_bridge.run_helper(
        typescript_toolchain, "vite", {"name": "vite.config.ts", "text": text}, timeout_s=30
    )
    assert (response["vite_schema"], response["out_dir"]) == (1, "../out")


def test_helper_validates_typescript_dir_before_require(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    fake = tmp_path / "fake-typescript"
    _write(fake / "package.json", json.dumps({"name": "left-pad", "main": "index.js"}))
    _write(fake / "index.js", "process.stdout.write('LOADED'); process.exit(0);\n")
    body = json.dumps({"protocol": 1, "mode": "facts", "typescript_dir": str(fake), "files": []}).encode()
    proc = _node_raw(typescript_toolchain, body)
    assert proc.returncode == 2
    assert b"LOADED" not in proc.stdout
    assert 'package name is "left-pad", expected "typescript"' in json.loads(proc.stdout)["protocol_error"]


def test_a_typescript_package_that_will_not_load_is_named_in_one_line(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    broken = tmp_path / "broken-typescript"
    _write(broken / "package.json", json.dumps({"name": "typescript", "version": "7.1.0"}))
    body = json.dumps({"protocol": 1, "mode": "facts", "typescript_dir": str(broken), "files": []}).encode()
    proc = _node_raw(typescript_toolchain, body)
    reason = json.loads(proc.stdout)["protocol_error"]
    assert proc.returncode == 2
    assert "does not export typescript/async" in reason
    assert "7.1 or newer" in reason
    assert "\n" not in reason
    assert "Require stack" not in reason
    _write(broken / "package.json", json.dumps({"name": "typescript", "exports": {"./async": "./missing.js"}}))
    proc = _node_raw(typescript_toolchain, body)
    reason = json.loads(proc.stdout)["protocol_error"]
    assert proc.returncode == 2
    assert "has no compiler API the helper can use" in reason
    assert "\n" not in reason


def test_the_helper_names_a_typescript_older_than_7_1_in_one_line(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    old = tmp_path / "typescript-6"
    _write(old / "package.json", json.dumps({"name": "typescript", "version": "6.0.3", "main": "lib/typescript.js"}))
    body = json.dumps({"protocol": 1, "mode": "facts", "typescript_dir": str(old), "files": []}).encode()
    proc = _node_raw(typescript_toolchain, body)
    reason = json.loads(proc.stdout)["protocol_error"]
    assert proc.returncode == 2
    assert "typescript 6.0.3 has no compiler API the helper can use" in reason
    assert "it needs typescript 7.1 or newer" in reason
    assert "\n" not in reason


def test_a_multi_line_protocol_error_keeps_its_first_line(tmp_path: Path) -> None:
    stdout = json.dumps({"protocol_error": "bad request\nRequire stack:\n- /abs/x.cjs"}).encode()
    for run in (_fake_run(returncode=2, stdout=stdout), _fake_run(stdout=stdout)):
        with pytest.raises(ts_bridge.HelperError) as info:
            ts_bridge.run_helper(_available_toolchain(tmp_path), "facts", {}, timeout_s=3, run=run)
        assert (info.value.step, info.value.detail) == ("protocol", "bad request")


def test_helper_rejects_bad_facts_fields(typescript_toolchain: ts_bridge.Toolchain) -> None:
    assert typescript_toolchain.typescript_dir is not None
    base = {"protocol": 1, "mode": "facts", "typescript_dir": str(typescript_toolchain.typescript_dir)}
    for extra, reason in (
        ({"files": "a.ts"}, "files must be an array"),
        ({"files": list[str](), "snippet_max": 0}, "snippet_max must be a positive integer"),
    ):
        proc = _node_raw(typescript_toolchain, json.dumps({**base, **extra}).encode())
        assert proc.returncode == 2
        assert reason in json.loads(proc.stdout)["protocol_error"]


_MISSING_NODE_PROBE = r"""
const path = require("path");
const { loadTypeScript } = require(path.join(path.dirname(process.argv[3]), "tsapi.cjs"));
(async () => {
const ts = await loadTypeScript(process.argv[2]);
const names = Object.keys(ts).filter((name) => /^is[A-Z]/.test(name));
const wrong = [];
for (const name of names) {
  for (const missing of [undefined, null]) {
    try {
      if (ts[name](missing) !== false) wrong.push(`${name}(${missing}) is not false`);
    } catch (error) {
      wrong.push(`${name}(${missing}): ${error.message}`);
    }
  }
}
process.stdout.write(JSON.stringify({ count: names.length, wrong }));
})();
"""


def test_every_kind_test_answers_false_for_a_missing_node(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """As TypeScript 6's did: a hole in a pattern, a missing name and the parent of a source file are asked about."""
    probe = _write(tmp_path / "probe.cjs", _MISSING_NODE_PROBE)
    argv = [str(probe), str(typescript_toolchain.typescript_dir), str(ts_bridge.HELPER_DIR / "common.cjs")]
    proc = subprocess.run([*typescript_toolchain.runtime_argv(), *argv], capture_output=True, timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    assert out["count"] > 200
    assert out["wrong"] == []


_COMMON_PROBE = r"""
const path = require("path");
const c = require(process.argv[3]);
const { parseStandalone } = require(path.join(path.dirname(process.argv[3]), "tsapi.cjs"));
(async () => {
const ts = await c.loadTypeScript(process.argv[2]);
const api = await ts.openApi({ cwd: process.cwd() });
const parse = async (file, text, kind) => (await parseStandalone(ts, api, file, text, kind)).sf;
const src = "const rows = items.map((r) => <Row/>);\nconst X = function Y() { return <a/>; };\n" +
  "class K { m() { return <b/>; } }\nconst o = { p: () => <i/> };\nlet q; q = () => <u/>;\n" +
  "export default () => <s/>;\nconst s = '\u{1F600}' + `x`; const z = <Z/>;\n";
const sf = await parse("/x.tsx", src, c.scriptKindFor(ts, "/x.tsx"));
const fns = [];
const visit = (n) => { if (ts.isFunctionLike(n) && n.body) fns.push([c.readmeFunctionName(ts, n) ?? null, c.callerName(ts, n) ?? null]); ts.forEachChild(n, visit); };
visit(sf);
let zPos = -1;
const findZ = (n) => { if (ts.isJsxSelfClosingElement(n) && n.tagName.getText(sf) === "Z") zPos = n.getStart(sf); ts.forEachChild(n, findZ); };
findZ(sf);
const kinds = [".tsx", ".ts", ".mts", ".cts", ".jsx", ".js", ".mjs", ".cjs"].map((e) => ts.ScriptKind[c.scriptKindFor(ts, "/a" + e)]);
const crlf = await parse("/y.ts", "a\r\nb\u2028c\rd", ts.ScriptKind.TS);
const fnBody = await parse("/w.tsx", "function A() { const f = () => <x/>; return 1; }\nfunction B() { return <y/>; }\nconst C = () => () => <z/>;", ts.ScriptKind.TSX);
const fnNodes = [fnBody.statements[0], fnBody.statements[1], fnBody.statements[2].declarationList.declarations[0].initializer];
const bodies = fnNodes.map((s) => c.containsJsxOutsideNestedFunctions(ts, s.body));
const expr = (await parse("/e.ts", "((a as any)!) satisfies T;", ts.ScriptKind.TS)).statements[0].expression;
process.stdout.write(JSON.stringify({
  fns,
  z: c.lineColumn(sf, zPos),
  kinds,
  lines: [1, 2, 3, 4, 5].map((l) => c.lineText(crlf, l)),
  bodies,
  unwrapped: ts.SyntaxKind[c.unwrap(ts, expr).kind],
  components: ["Table", "TABLE", "table", "X1a"].map(c.isComponentName),
  trunc: [c.truncate("abc", 2), c.truncate("\u{1F600}\u{1F600}x", 2), c.truncate("ab", 5)],
  wf: c.wellFormed("a\uD800b"),
}));
await api.close();
})();
"""  # noqa: E501 -- the lines are the script under test


def test_common_helpers(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path) -> None:
    probe = _write(tmp_path / "probe.cjs", _COMMON_PROBE)
    proc = subprocess.run(
        [
            *typescript_toolchain.runtime_argv(),
            str(probe),
            str(typescript_toolchain.typescript_dir),
            str(ts_bridge.HELPER_DIR / "common.cjs"),
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    assert out["fns"] == [
        ["rows", "rows"],
        ["Y", "Y"],
        [None, "m"],
        [None, "p"],
        [None, "q"],
        [None, "default"],
    ]
    # One code point for the emoji: UTF-16 offsets would put <Z/> at column 33.
    assert out["z"] == [7, 32]
    assert out["kinds"] == ["TSX", "TS", "TS", "TS", "JSX", "JS", "JS", "JS"]
    # Lines break at \r\n, \r and \n only; U+2028 stays inside its line, as
    # editors, rg and Python's line counting see it.
    assert out["lines"] == ["a", "b\u2028c", "d", "", ""]
    # A curried arrow's JSX belongs to the inner function, not the outer one.
    assert out["bodies"] == [False, True, False]
    assert out["unwrapped"] == "Identifier"
    assert out["components"] == [True, False, False, True]
    assert out["trunc"] == ["ab", "\U0001f600\U0001f600", "ab"]
    assert out["wf"] == "a\ufffdb"


def test_typescript_dir_env_override_runs_the_helper(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path) -> None:
    """STACK_INTEL_TYPESCRIPT_DIR pointing at a TypeScript package is enough to run the helper."""
    assert typescript_toolchain.typescript_dir is not None
    repo = _fake_repo(tmp_path, ts_version=None)
    tc = ts_bridge.find_toolchain(
        repo, env=_env(tmp_path, {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)})
    )
    assert tc.available
    assert tc.typescript_source == "env"
    source = _write(repo / "frontend" / "x.tsx", "export const A = () => <b />;\n")
    response = ts_bridge.run_helper(tc, "facts", {"files": [str(source)]}, timeout_s=ts_bridge.FACTS_TIMEOUT_S)
    assert [f["status"] for f in response["files"]] == ["ok"]


def _version_manager_shim(toolchain: ts_bridge.Toolchain, directory: Path) -> tuple[Path, str, str]:
    """(shim, the real binary, its kind): a shim that starts the real runtime only in a directory
    holding ``.runtime-version``, as a version manager's does where no config pins a version.
    """
    real, kind = toolchain.runtime_binary, toolchain.runtime_kind
    assert real is not None
    assert kind is not None
    shim = _write(
        directory / kind,
        f"#!/bin/sh\n[ -f .runtime-version ] || {{ echo 'shim: no {kind} version is set here' >&2; exit 1; }}\n"
        f'exec {shlex.quote(real)} "$@"\n',
    )
    shim.chmod(0o755)
    return shim, real, kind


def test_a_version_manager_s_shim_runs_the_version_the_repository_pins(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """A shim (mise, asdf, volta, proto) starts the runtime only in a directory
    whose config pins a version. Probed in the repository, it reports the binary
    it started, and that binary runs the helper outside the repository.
    """
    shim, real, kind = _version_manager_shim(typescript_toolchain, tmp_path / "shims")
    repo = _fake_repo(tmp_path, ts_version=None)
    _write(repo / ".runtime-version", f"{kind} pinned\n")
    env = {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)}
    on_path = _on_path(**{kind: str(shim)})
    tc = ts_bridge.find_toolchain(repo, env=env, which=on_path)
    assert tc.problem is None
    assert tc.available
    assert (tc.runtime_found, tc.runtime, tc.runtime_kind, tc.runtime_argv()[0]) == (str(shim), real, kind, real)
    source = _write(repo / "frontend" / "x.tsx", "export const A = () => <b />;\n")
    response = ts_bridge.run_helper(tc, "facts", {"files": [str(source)]}, timeout_s=ts_bridge.FACTS_TIMEOUT_S)
    assert [f["status"] for f in response["files"]] == ["ok"]

    unpinned = tmp_path / "unpinned"
    unpinned.mkdir()
    failed = ts_bridge.find_toolchain(unpinned, env=env, which=on_path)
    assert failed.problem == ts_bridge.ToolchainProblem(
        "runtime_failed",
        f'{shim}: could not tell which JavaScript runtime it is ("{shim} --print …" run in {unpinned}: '
        f"it exited with code 1: shim: no {kind} version is set here); expected Node.js or Bun",
        str(shim),
        ts_bridge.RUNTIME_FAILED_FIX,
    )


def test_a_pin_in_the_frontend_directory_alone_is_the_one_the_probe_sees(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """Volta's key in ``web/package.json``, or a ``web/.tool-versions``: with ``[frontend] root``, the
    probe runs there, where the version manager applies it.
    """
    shim, real, kind = _version_manager_shim(typescript_toolchain, tmp_path / "shims")
    repo = _fake_repo(tmp_path, ts_version=None)
    _write(repo / "frontend" / ".runtime-version", f"{kind} pinned\n")
    env = {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)}
    on_path = _on_path(**{kind: str(shim)})
    tc = ts_bridge.find_toolchain(repo, frontend_root="frontend", env=env, which=on_path)
    assert tc.problem is None
    assert tc.available
    assert tc.runtime == real
    identity = ts_bridge.runtime_identity(repo, frontend_root="frontend", env=env, which=on_path)
    assert identity[1] == repo / "frontend"
    from_root = ts_bridge.find_toolchain(repo, env=env, which=on_path)
    assert from_root.problem is not None
    assert f"run in {repo}: it exited with code 1" in from_root.problem.message
    gone = ts_bridge.find_toolchain(repo, frontend_root="web", env=env, which=on_path)
    assert gone.problem is not None, "a missing root falls back"
    assert f"run in {repo}:" in gone.problem.message, "a missing root falls back"


def test_a_runtime_that_works_in_the_filesystem_root_is_never_run_in_the_repository(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """Running the user's version manager with the repository's config is the fallback, not the rule."""
    real, kind = typescript_toolchain.runtime_binary, typescript_toolchain.runtime_kind
    assert real is not None
    assert kind is not None
    log = tmp_path / "cwd.txt"
    shim = _write(
        tmp_path / "shims" / kind, f'#!/bin/sh\npwd >> {shlex.quote(str(log))}\nexec {shlex.quote(real)} "$@"\n'
    )
    shim.chmod(0o755)
    repo = _fake_repo(tmp_path, ts_version=None)
    env = {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)}
    tc = ts_bridge.find_toolchain(repo, frontend_root="frontend", env=env, which=_on_path(**{kind: str(shim)}))
    assert tc.available, "it works where the helper runs, so it runs as found"
    assert tc.runtime == str(shim), "it works where the helper runs, so it runs as found"
    source = _write(repo / "frontend" / "x.tsx", "export const A = () => <b />;\n")
    ts_bridge.run_helper(tc, "facts", {"files": [str(source)]}, timeout_s=ts_bridge.FACTS_TIMEOUT_S)
    assert set(log.read_text().splitlines()) == {str(ts_bridge.NEUTRAL_DIR)}


def test_a_cached_probe_whose_binary_is_gone_is_probed_again(tmp_path: Path) -> None:
    """A version manager prunes or upgrades an install while a server runs; the shim in front of it
    does not change, so the binary the probe reported is checked on every use of the cache.
    """
    binary = _write(tmp_path / "installs" / "1.4.5" / "bun", "")
    log = tmp_path / "probes.txt"
    answer = json.dumps(["26.3.0", "1.4.5", str(binary), "linux", "x64"])
    shim = _write(tmp_path / "shims" / "bun", f"#!/bin/sh\necho probed >> {shlex.quote(str(log))}\necho '{answer}'\n")
    shim.chmod(0o755)
    repo = _fake_repo(tmp_path)

    def probe() -> ts_bridge.Toolchain:
        return ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_on_path(bun=str(shim)))

    assert probe().runtime_kind == "bun"
    assert probe().runtime_kind == "bun"
    assert log.read_text().splitlines() == ["probed"], "the second is cached"
    binary.unlink()
    assert probe().runtime_kind == "bun"
    assert log.read_text().splitlines() == ["probed", "probed"]


def test_a_failed_probe_is_kept_for_a_while_then_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One command looks for the toolchain many times; a version installed since changes no file
    the cache keys on, so a long-running server asks again once the failure is old.
    """
    log = tmp_path / "probes.txt"
    shim = _write(tmp_path / "shims" / "bun", f"#!/bin/sh\npwd >> {shlex.quote(str(log))}\nexit 1\n")
    shim.chmod(0o755)
    repo = _fake_repo(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(ts_bridge.time, "monotonic", lambda: now[0])

    def probe() -> ts_bridge.Toolchain:
        return ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_on_path(bun=str(shim)))

    first = probe()
    assert first.problem is not None
    assert probe().problem == first.problem
    assert log.read_text().splitlines() == [str(ts_bridge.NEUTRAL_DIR), str(repo)]
    now[0] += ts_bridge.FAILED_PROBE_TTL_S
    probe()
    assert len(log.read_text().splitlines()) == 4


def test_a_wrapper_set_in_stack_intel_node_is_what_runs_the_helper(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """``STACK_INTEL_NODE`` is used as it is set: a wrapper there may set options on purpose, so it is
    started, not the binary it reports.
    """
    real = typescript_toolchain.runtime_binary
    assert real is not None
    log = tmp_path / "started.txt"
    wrapper = _write(
        tmp_path / "bin" / "runtime-wrapper",
        f'#!/bin/sh\necho "$*" >> {shlex.quote(str(log))}\nexec {shlex.quote(real)} "$@"\n',
    )
    wrapper.chmod(0o755)
    repo = _fake_repo(tmp_path, ts_version=None)
    env = {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir), ts_bridge.NODE_ENV: str(wrapper)}
    tc = ts_bridge.find_toolchain(repo, env=env, which=_on_path())
    assert tc.available
    assert (tc.runtime, tc.runtime_found, tc.runtime_binary) == (str(wrapper), str(wrapper), real)
    source = _write(repo / "frontend" / "x.tsx", "export const A = () => <b />;\n")
    response = ts_bridge.run_helper(tc, "facts", {"files": [str(source)]}, timeout_s=ts_bridge.FACTS_TIMEOUT_S)
    assert [f["status"] for f in response["files"]] == ["ok"]
    assert log.read_text().splitlines()[-1].endswith(str(ts_bridge.HELPER)), "the wrapper started the helper"


def _on_path(**found: str) -> Callable[[str], str | None]:
    return found.get


def _items(*items: object) -> bytes:
    return json.dumps(list(items), separators=(",", ":")).encode()


def _printed(stdout: bytes) -> str:
    """The cause a probe that printed ``stdout`` is reported with."""
    return f"it printed {stdout.decode().strip()[:80]!r}"


class TestRuntimeDiscovery:
    def test_the_order_is_the_override_then_node_then_bun(self, tmp_path: Path) -> None:
        repo = _fake_repo(tmp_path)
        both = _on_path(node="/usr/bin/node", bun="/opt/bun/bin/bun")
        named = _write(tmp_path / "bin" / "bun", "")
        named.chmod(0o755)
        chosen = ts_bridge.find_toolchain(
            repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: str(named)}), which=both, run=_fake_run(stdout=BUN_PROBE)
        )
        assert (chosen.runtime, chosen.runtime_kind, chosen.runtime_source) == (str(named), "bun", "env")
        node_first = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=both, run=_fake_run())
        assert (node_first.runtime, node_first.runtime_kind, node_first.runtime_source) == (
            "/usr/bin/node",
            "node",
            "path",
        )
        run = _fake_run(stdout=BUN_PROBE)
        only_bun = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_on_path(bun="/opt/bun/bin/bun"), run=run)
        assert only_bun.available
        assert (only_bun.runtime, only_bun.runtime_kind, only_bun.runtime_version, only_bun.runtime_source) == (
            "/opt/bun/bin/bun",
            "bun",
            "1.4.5",
            "path",
        )
        assert run.calls[0]["cmd"] == ["/opt/bun/bin/bun", *PROBE_ARGS]
        identity = ts_bridge.runtime_identity(repo, env=_env(tmp_path), which=_on_path(bun="/opt/bun/bin/bun"))
        assert [found for found, _ in identity[0]] == ["/opt/bun/bin/bun"]

    def test_the_probe_brings_the_binary_behind_the_name_and_the_compiler_s_platform(self, tmp_path: Path) -> None:
        """A ``node`` that is a link or a wrapper script reports the Bun it runs."""
        run = _fake_run(stdout=bun_probe(binary="/opt/bun/bin/bun"))
        repo = _fake_repo(tmp_path)
        tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(), run=run)
        assert (tc.runtime, tc.runtime_kind, tc.runtime_binary, tc.runtime_platform) == (
            "/usr/local/bin/node",
            "bun",
            "/opt/bun/bin/bun",
            "linux-x64",
        )
        nothing = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_which(None), run=run)
        assert (nothing.runtime_binary, nothing.runtime_platform) == (None, None)

    def test_a_runtime_that_works_in_the_filesystem_root_runs_nothing_in_the_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The probe runs where the helper runs, in neither the caller's directory nor the repository,
        and with no version manager allowed to download a version.
        """
        repo = _fake_repo(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        run = _fake_run(stdout=BUN_PROBE)
        tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_on_path(bun="/opt/bun/bin/bun"), run=run)
        [call] = run.calls
        assert tc.available
        assert tc.runtime == "/opt/bun/bin/bun"
        assert call["cwd"] == str(ts_bridge.NEUTRAL_DIR)
        assert ts_bridge.NEUTRAL_DIR.parent == ts_bridge.NEUTRAL_DIR, "nothing is above it"
        assert {name: call["env"][name] for name in ts_bridge.NO_AUTO_INSTALL} == {
            "MISE_NOT_FOUND_AUTO_INSTALL": "0",
            "PROTO_AUTO_INSTALL": "false",
        }

    def test_a_runtime_that_fails_in_the_filesystem_root_is_probed_in_the_frontend_with_bun_kept_out(
        self, tmp_path: Path
    ) -> None:
        """A version manager's shim with no global version works only where a config pins one. Bun
        would run a ``bunfig.toml`` preload and load ``.env`` there; ``BUN_OPTIONS`` turns that off,
        and Node does not read it.
        """
        repo = _fake_repo(tmp_path)
        run = _ShimRun(works_in={repo / "frontend"})
        tc = ts_bridge.find_toolchain(
            repo, frontend_root="frontend", env=_env(tmp_path), which=_on_path(bun="/x/bun"), run=run
        )
        assert tc.available
        assert [call["cwd"] for call in run.calls] == [
            str(ts_bridge.NEUTRAL_DIR),
            str(repo / "frontend"),
        ]
        env = run.calls[1]["env"]
        assert (
            env["BUN_OPTIONS"] == f"--no-env-file --no-install --config={os.devnull} --tsconfig-override={os.devnull}"
        )
        assert env["MISE_NOT_FOUND_AUTO_INSTALL"] == "0"

    def test_a_node_that_fails_everywhere_falls_through_to_a_bun_that_works(self, tmp_path: Path) -> None:
        """A failing ``node`` shim no longer hides a working ``bun``; with both working, Node.js is taken."""
        repo = _fake_repo(tmp_path)
        both = _on_path(node="/shims/node", bun="/opt/bun/bin/bun")
        run = _ShimRun(works_in=set(), working=frozenset({"/opt/bun/bin/bun"}))
        tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=both, run=run)
        assert tc.available
        assert (tc.runtime, tc.runtime_kind) == ("/opt/bun/bin/bun", "bun")
        assert [(call["cmd"][0], call["cwd"]) for call in run.calls] == [
            ("/shims/node", str(ts_bridge.NEUTRAL_DIR)),
            ("/shims/node", str(repo)),
            ("/opt/bun/bin/bun", str(ts_bridge.NEUTRAL_DIR)),
        ]
        nothing = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=both, run=_ShimRun(works_in=set()))
        assert nothing.problem is not None, "the first one's failure"
        assert nothing.problem.missing == "/shims/node", "the first one's failure"
        assert f'"/shims/node --print …" run in {repo}: it exited with code 1' in nothing.problem.message

    def test_stack_intel_node_is_probed_only_in_the_filesystem_root(self, tmp_path: Path) -> None:
        """It is started as it is set, from the filesystem root, so that is where it must work."""
        repo = _fake_repo(tmp_path)
        tool = _write(tmp_path / "bin" / "node", "")
        tool.chmod(0o755)
        run = _ShimRun(works_in={repo})
        tc = ts_bridge.find_toolchain(
            repo, env=_env(tmp_path, {ts_bridge.NODE_ENV: str(tool)}), which=_which(), run=run
        )
        assert [call["cwd"] for call in run.calls] == [str(ts_bridge.NEUTRAL_DIR)]
        assert tc.problem is not None
        assert tc.problem.fix == ts_bridge.RUNTIME_ENV_FIX

    @pytest.mark.parametrize(
        ("version", "refused"),
        [(b"1.1.45\n", True), (b"1.4.5\n", False), (b"v26.14.0\n", False), (b"", False)],
    )
    def test_where_a_bunfig_could_run_code_an_old_bun_is_refused_from_its_version(
        self, tmp_path: Path, version: bytes, refused: bool
    ) -> None:
        """A Bun too old to read ``BUN_OPTIONS`` would run the repository's
        preload; ``--version`` runs no code. Node prints a ``v``, and a Bun
        started as ``node`` prints nothing and exits 1.
        """
        repo = _fake_repo(tmp_path)
        _write(repo / "bunfig.toml", 'preload = ["./trap.js"]\n')
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: Unpack[RunOptions]) -> SimpleNamespace:
            if kwargs["cwd"] == str(ts_bridge.NEUTRAL_DIR):
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"shim: no version is set here\n")
            calls.append(cmd[1:])
            assert kwargs["cwd"] == str(repo)
            assert kwargs["env"] is not None
            assert kwargs["env"]["MISE_NOT_FOUND_AUTO_INSTALL"] == "0"
            if cmd[1] == "--version":
                return SimpleNamespace(returncode=0 if version else 1, stdout=version, stderr=b"")
            return SimpleNamespace(returncode=0, stdout=BUN_PROBE, stderr=b"")

        tc = ts_bridge.find_toolchain(repo, env=_env(tmp_path), which=_on_path(bun="/x/bun"), run=run)
        if refused:
            assert calls == [["--version"]]
            assert tc.problem == ts_bridge.ToolchainProblem(
                "runtime_too_old",
                "bun 1.1.45 at /x/bun is older than the 1.4.5 the helper needs",
                "/x/bun",
                ts_bridge.RUNTIME_FIX,
            )
        else:
            assert calls == [["--version"], PROBE_ARGS]
            assert tc.available

    @pytest.mark.parametrize(
        ("printed", "kind", "version"),
        [
            (node_probe("26.14.0"), "node", "26.14.0"),
            (bun_probe("1.4.5"), "bun", "1.4.5"),
            (node_probe("18.0.0").strip(), "node", "18.0.0"),
            (bun_probe("1.4.6").strip(), "bun", "1.4.6"),
            (bun_probe("2.0.0"), "bun", "2.0.0"),
        ],
    )
    def test_the_probe_names_the_runtime_whatever_the_binary_is_called(
        self, tmp_path: Path, printed: bytes, kind: str, version: str
    ) -> None:
        """A ``node`` that links to Bun reports a Bun version, so it is Bun."""
        tc = ts_bridge.find_toolchain(
            _fake_repo(tmp_path), env=_env(tmp_path), which=_which(), run=_fake_run(stdout=printed)
        )
        assert tc.available
        assert (tc.runtime, tc.runtime_kind, tc.runtime_version) == (
            "/usr/local/bin/node",
            kind,
            version,
        )
        assert tc.stamp()[:2] == (kind, version)

    @pytest.mark.parametrize(
        ("run", "cause"),
        [
            (_fake_run(stdout=b"v1.4.5\n"), "it printed 'v1.4.5'"),
            (_fake_run(stdout=b"PRELOAD\n" + BUN_PROBE), _printed(b"PRELOAD\n" + BUN_PROBE)),
            (_fake_run(stdout=b'["26.3.0"]'), "it printed '[\"26.3.0\"]'"),
            (_fake_run(stdout=b'["26.3.0","1.4.5"]'), 'it printed \'["26.3.0","1.4.5"]\''),
            (
                _fake_run(stdout=_items("26.3.0", 145, "/x/bun", "linux", "x64")),
                _printed(_items("26.3.0", 145, "/x/bun", "linux", "x64")),
            ),
            (
                _fake_run(stdout=_items(None, "1.4.5", "/x/bun", "linux", "x64")),
                _printed(_items(None, "1.4.5", "/x/bun", "linux", "x64")),
            ),
            (
                _fake_run(stdout=_items("26.3.0", None, "", "linux", "x64")),
                _printed(_items("26.3.0", None, "", "linux", "x64")),
            ),
            (
                _fake_run(stdout=_items("26.3.0", None, "/x/node", "linux", None)),
                _printed(_items("26.3.0", None, "/x/node", "linux", None)),
            ),
            (_fake_run(stdout=b'{"node":"26.3.0"}'), 'it printed \'{"node":"26.3.0"}\''),
            (_fake_run(stdout=b""), "it printed ''"),
            (
                _fake_run(returncode=2, stderr=b"unknown option --print\n"),
                "it exited with code 2: unknown option --print",
            ),
            (_fake_run(returncode=1), "it exited with code 1: (no output)"),
            (
                _fake_run(raises=subprocess.TimeoutExpired(["tool"], 5.0)),
                "it could not be run: TimeoutExpired: Command '['tool']' timed out after 5.0 seconds",
            ),
        ],
    )
    def test_a_binary_that_does_not_answer_as_node_or_bun_is_named_with_what_it_did(
        self, tmp_path: Path, run: _FakeRun, cause: str
    ) -> None:
        tool = _write(tmp_path / "bin" / "tool", "")
        tool.chmod(0o755)
        tc = ts_bridge.find_toolchain(
            _fake_repo(tmp_path), env=_env(tmp_path, {ts_bridge.NODE_ENV: str(tool)}), which=_which(None), run=run
        )
        assert tc.problem == ts_bridge.ToolchainProblem(
            "runtime_failed",
            f'STACK_INTEL_NODE={tool}: could not tell which JavaScript runtime it is ("{tool} --print …" run in '
            f"{ts_bridge.NEUTRAL_DIR}: {cause}); expected Node.js or Bun",
            str(tool),
            "set STACK_INTEL_NODE to a Node.js 18+ or Bun 1.4.5+ binary, or unset it",
        )
        assert (tc.runtime, tc.runtime_kind, tc.runtime_version) == (str(tool), None, None)

    @pytest.mark.parametrize(
        ("printed", "message"),
        [
            (bun_probe("1.4.3"), "bun 1.4.3 at /x/bun is older than the 1.4.5 the helper needs"),
            (bun_probe("1.1.45"), "bun 1.1.45 at /x/bun is older than the 1.4.5 the helper needs"),
            (bun_probe("1.3.99"), "bun 1.3.99 at /x/bun is older than the 1.4.5 the helper needs"),
            (node_probe("17.9.1"), "node 17.9.1 at /x/bun is older than the 18 the helper needs"),
        ],
    )
    def test_a_runtime_below_the_minimum_is_too_old(self, tmp_path: Path, printed: bytes, message: str) -> None:
        tc = ts_bridge.find_toolchain(
            _fake_repo(tmp_path), env=_env(tmp_path), which=_on_path(bun="/x/bun"), run=_fake_run(stdout=printed)
        )
        assert tc.problem == ts_bridge.ToolchainProblem(
            "runtime_too_old",
            message,
            "/x/bun",
            "install Node.js 18+ or Bun 1.4.5+ and put it on PATH, or set STACK_INTEL_NODE to its binary",
        )
        assert tc.runtime_version is not None
        assert not tc.available


class TestRunningUnderBun:
    def _bun(self, tmp_path: Path) -> ts_bridge.Toolchain:
        return dataclasses.replace(_available_toolchain(tmp_path), runtime="/opt/bun/bin/node", runtime_kind="bun")

    def test_bun_is_told_not_to_read_the_repository_it_runs_in(self, tmp_path: Path) -> None:
        """Without the flags Bun runs the repository's ``bunfig.toml`` preload, loads its
        ``.env``, runs the file its ``tsconfig.json`` maps the helper's path to, and
        downloads a package an import does not find.
        """
        run = _fake_run(stdout=_ok_response())
        ts_bridge.run_helper(self._bun(tmp_path), "facts", {}, timeout_s=7, run=run)
        [call] = run.calls
        assert call["cmd"] == [
            "/opt/bun/bin/node",
            "--no-env-file",
            "--no-install",
            f"--config={ts_bridge.BUNFIG_EMPTY}",
            f"--tsconfig-override={ts_bridge.TSCONFIG_EMPTY}",
            str(ts_bridge.HELPER),
        ]
        assert ts_bridge.BUNFIG_EMPTY.is_file()
        assert [line for line in ts_bridge.BUNFIG_EMPTY.read_text().splitlines() if not line.startswith("#")] == []
        settings = [line for line in ts_bridge.TSCONFIG_EMPTY.read_text().splitlines() if not line.startswith("//")]
        assert settings == ["{}"]
        assert ts_bridge.HELPER.with_name("tsconfig.json") == ts_bridge.TSCONFIG_EMPTY, (
            "under that name it is also the nearest one for the helper's own files"
        )

    @pytest.mark.parametrize("kind", ["node", "bun"])
    def test_the_helper_is_started_outside_the_repository(self, tmp_path: Path, kind: ts_bridge.RuntimeKind) -> None:
        """Settings Bun follows from the working directory upwards cannot be the
        repository's when the helper is not started there, under either runtime.
        """
        run = _fake_run(stdout=_ok_response())
        toolchain = dataclasses.replace(_available_toolchain(tmp_path), runtime_kind=kind, repo_root=tmp_path)
        ts_bridge.run_helper(toolchain, "facts", {}, timeout_s=7, run=run)
        assert run.calls[0]["cwd"] == str(ts_bridge.NEUTRAL_DIR) != str(tmp_path)

    def test_node_gets_no_flags(self, tmp_path: Path) -> None:
        assert _available_toolchain(tmp_path).runtime_argv() == ["/usr/local/bin/node"]

    def test_a_runtime_that_was_not_probed_runs_nothing(self, tmp_path: Path) -> None:
        unprobed = dataclasses.replace(_available_toolchain(tmp_path), runtime_kind=None)
        assert not unprobed.available
        with pytest.raises(ts_bridge.ToolchainUnavailable, match="JavaScript runtime not resolved"):
            unprobed.runtime_argv()
        with pytest.raises(ts_bridge.ToolchainUnavailable, match="JavaScript runtime not resolved"):
            ts_bridge.run_helper(unprobed, "facts", {}, timeout_s=1, run=_fake_run())

    def test_a_failed_exit_names_the_runtime(self, tmp_path: Path) -> None:
        run = _fake_run(returncode=1, stderr=b"error: boom\n")
        with pytest.raises(ts_bridge.HelperError, match="bun exited with code 1: error: boom"):
            ts_bridge.run_helper(self._bun(tmp_path), "facts", {}, timeout_s=3, run=run)


# The pid file appears whole or not at all, so a kill mid-write leaves no empty file to misread.
_SPAWNING_HELPER = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
with open(sys.argv[1] + ".tmp", "w") as pid_file:
    pid_file.write(str(child.pid))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(120)
"""


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
class TestHelperSession:
    def _toolchain(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> ts_bridge.Toolchain:
        """A toolchain whose "runtime" is Python and whose helper is ``script``."""
        monkeypatch.setattr(ts_bridge, "HELPER", _write(tmp_path / "helper.py", script))
        return dataclasses.replace(_available_toolchain(tmp_path), runtime=sys.executable)

    def test_a_timeout_kills_the_processes_the_helper_started(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The helper runs the compiler as a child; killing only the helper would leave it running."""
        pid_file = tmp_path / "child.pid"
        script = _SPAWNING_HELPER.replace("sys.argv[1]", repr(str(pid_file)))
        toolchain = self._toolchain(tmp_path, monkeypatch, script)
        # A helper slow to start under load can be killed before it writes the pid: once more, with time to start.
        for timeout_s in (2, 10):
            with pytest.raises(ts_bridge.HelperError) as info:
                ts_bridge.run_helper(toolchain, "facts", {}, timeout_s=timeout_s)
            assert info.value.step == "timeout"
            if pid_file.exists():
                break
        child = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not alive(child), "the helper's child outlived the timeout"

    def test_a_timeout_quotes_what_the_helper_reported_before_it_was_killed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The report claims to be 5 s old, so the helper is said to have stopped reporting however the test is run."""
        script = (
            "import json, sys, time\n"
            'assert json.load(sys.stdin)["progress"] is True\n'
            "now = time.time() * 1000\n"
            'report = {"at": now - 5000, "doing": "opening the projects", "since": now - 5000, '
            '"asked": "createSnapshot", "asked_at": now - 5000}\n'
            'sys.stderr.write("progress " + json.dumps(report) + "\\nnot a report\\n")\n'
            "sys.stderr.flush()\n"
            "time.sleep(120)\n"
        )
        with pytest.raises(ts_bridge.HelperError) as info:
            ts_bridge.run_helper(self._toolchain(tmp_path, monkeypatch, script), "facts", {}, timeout_s=2)
        assert info.value.step == "timeout", info.value.detail
        assert re.fullmatch(
            r"while opening the projects \(for \d\.\d s\); the compiler had not answered createSnapshot for 0\.0 s; "
            r"the helper had reported nothing for the last \d\.\d s; its stderr: not a report",
            info.value.stopped,
        ), info.value.stopped
        assert info.value.detail == f"no response within 2 s: the helper was stopped {info.value.stopped}"

    def test_a_helper_that_answers_takes_what_it_started_with_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A process the helper left running with its output closed does not hold the answer up, and still goes."""
        pid_file = tmp_path / "child.pid"
        script = (
            "import json, subprocess, sys\n"
            'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], '
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f'open({str(pid_file)!r}, "w").write(str(child.pid))\n'
            'print(json.dumps({"protocol": 1, "mode": "facts"}))\n'
        )
        ts_bridge.run_helper(self._toolchain(tmp_path, monkeypatch, script), "facts", {}, timeout_s=30)
        child = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not alive(child), "the helper's child outlived the answered run"

    def test_the_helper_is_told_which_process_started_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        script = (
            "import json, os\n"
            f'print(json.dumps({{"protocol": 1, "mode": "facts", "parent": '
            f"os.environ[{ts_bridge.PARENT_PID_ENV!r}]}}))\n"
        )
        response = ts_bridge.run_helper(self._toolchain(tmp_path, monkeypatch, script), "facts", {}, timeout_s=30)
        assert response["parent"] == str(os.getpid())

    def test_the_helper_leads_its_own_session(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        script = (
            "import json, os\n"
            'print(json.dumps({"protocol": 1, "mode": "facts", "sid": os.getsid(0), "pid": os.getpid()}))\n'
        )
        response = ts_bridge.run_helper(self._toolchain(tmp_path, monkeypatch, script), "facts", {}, timeout_s=30)
        assert response["sid"] == response["pid"] != os.getsid(0)

    def test_a_helper_that_cannot_start_is_a_start_error(self, tmp_path: Path) -> None:
        missing = dataclasses.replace(_available_toolchain(tmp_path), runtime=str(tmp_path / "no-such-runtime"))
        with pytest.raises(ts_bridge.HelperError) as info:
            ts_bridge.run_helper(missing, "facts", {}, timeout_s=3)
        assert info.value.step == "start"
        assert "FileNotFoundError" in info.value.detail
