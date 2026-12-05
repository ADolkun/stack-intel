"""Bun as the only JavaScript tool: the real probe, the real install from the
packaged lockfile and the real helper, with no node and no npm (`bun_env`)."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from bun_env import PRELOAD_MARKER, bun_binary, require_async_helper, write_bun_traps

from stack_intel import setup, toolchain_pins, ts_bridge


@pytest.fixture(scope="module")
def bun() -> str:
    return bun_binary()


def _only(bun: str):
    """A PATH with nothing but Bun."""
    return lambda name: bun if name == "bun" else None


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty home, so Bun's shared cache and settings are the test's own."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BUN_INSTALL", "BUN_INSTALL_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture(scope="module")
def installed(bun: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[ts_bridge.Toolchain, Path]]:
    """One real install shared by the module: (toolchain, the home it ran under)."""
    root = tmp_path_factory.mktemp("bun-install")
    home = root / "home"
    home.mkdir()
    env = {ts_bridge.CACHE_ENV: str(root / "cache"), ts_bridge.NODE_ENV: bun}
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(home))
        for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BUN_INSTALL", "BUN_INSTALL_CACHE_DIR"):
            patch.delenv(name, raising=False)
        toolchain, ran = setup.install(env, which=_only(bun))
        assert ran
        yield toolchain, home


def _is_real_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def test_the_probe_names_bun_and_reads_nothing_from_the_repository(bun: str, tmp_path: Path, monkeypatch) -> None:
    """Probed from a directory whose preload prints, the answer is still clean JSON."""
    repo = tmp_path / "repo"
    write_bun_traps(repo)
    monkeypatch.chdir(repo)
    toolchain = ts_bridge.find_toolchain(repo, env={ts_bridge.CACHE_ENV: str(tmp_path / "cache")}, which=_only(bun))
    assert (toolchain.runtime, toolchain.runtime_kind, toolchain.runtime_source) == (bun, "bun", "path")
    assert toolchain.problem is not None and toolchain.problem.code == "typescript_not_found"

    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(bun)
    as_node = ts_bridge.find_toolchain(
        repo, env={ts_bridge.CACHE_ENV: str(tmp_path / "cache"), ts_bridge.NODE_ENV: str(link)}, which=_only(bun)
    )
    assert (as_node.runtime, as_node.runtime_kind) == (str(link), "bun"), "Bun behind a node link is still Bun"
    assert as_node.runtime_version == toolchain.runtime_version


def test_bun_installs_the_locked_typescript_without_node_or_npm(installed: tuple[ts_bridge.Toolchain, Path]) -> None:
    toolchain, home = installed
    assert toolchain.available and toolchain.runtime_kind == "bun"
    assert toolchain.typescript_version == toolchain_pins.helper_typescript_version()
    assert toolchain.typescript_dir is not None
    target = toolchain.typescript_dir.parent.parent
    lock = toolchain_pins.HELPER_LOCK.read_bytes()
    assert toolchain.install == ts_bridge.InstallRecord(
        "bun", str(toolchain.runtime_version), hashlib.sha256(lock).hexdigest()
    )
    assert sorted(p.name for p in target.iterdir()) == [
        "install.json",
        "node_modules",
        "package-lock.json",
        "package.json",
    ]
    assert (target / "package-lock.json").read_bytes() == lock
    [platform] = (target / "node_modules" / "@typescript").iterdir()
    assert _is_real_directory(toolchain.typescript_dir) and _is_real_directory(platform)
    assert sorted(p.name for p in target.parent.iterdir() if not p.name.endswith(".lock")) == [target.name]
    assert list(home.iterdir()) == [], "the install used its own cache, not the one in the home directory"


def _tampered_packaged_files(directory: Path) -> Path:
    """Copies of the packaged files, with a hash for TypeScript that its tarball does not have."""
    directory.mkdir()
    shutil.copyfile(ts_bridge.HELPER_DIR / "package.json", directory / "package.json")
    lock = json.loads(toolchain_pins.HELPER_LOCK.read_bytes())
    wrong = base64.b64encode(hashlib.sha512(b"not the tarball").digest()).decode()
    lock["packages"]["node_modules/typescript"]["integrity"] = f"sha512-{wrong}"
    (directory / "package-lock.json").write_text(json.dumps(lock, indent=2))
    return directory


def test_a_lock_whose_hash_does_not_match_fails_even_with_the_package_in_bun_s_cache(
    bun: str, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bun installs a cached package without checking its hash, so a shared
    cache that already holds TypeScript would let any lockfile hash through.
    Here the shared cache is warm, by the environment and by the home bunfig,
    and the install still fails: it only ever reads its own empty cache."""
    warm = tmp_path / "warm-cache"
    project = tmp_path / "warm-project"
    project.mkdir()
    for name in setup.PACKAGED_FILES:
        shutil.copyfile(ts_bridge.HELPER_DIR / name, project / name)
    subprocess.run(
        [bun, "install", "--frozen-lockfile", "--ignore-scripts", "--no-progress", f"--cache-dir={warm}"],
        cwd=project,
        env={**os.environ, "BUN_INSTALL_CACHE_DIR": str(warm)},
        check=True,
        capture_output=True,
        timeout=600,
    )
    assert any(warm.iterdir())
    monkeypatch.setenv("BUN_INSTALL_CACHE_DIR", str(warm))
    (home / ".bunfig.toml").write_text(f'[install.cache]\ndir = "{warm}"\n')

    tampered = _tampered_packaged_files(tmp_path / "tampered")
    monkeypatch.setattr(ts_bridge, "HELPER_DIR", tampered)
    monkeypatch.setattr(toolchain_pins, "HELPER_LOCK", tampered / "package-lock.json")
    cache = tmp_path / "cache"
    env = {ts_bridge.CACHE_ENV: str(cache), ts_bridge.NODE_ENV: bun}
    with pytest.raises(setup.SetupError) as failed:
        setup.install(env, which=_only(bun))
    assert "Integrity check failed for tarball: typescript" in str(failed.value)
    assert "IntegrityCheckFailed" in str(failed.value)
    assert failed.value.summary.startswith("bun install exited with code 1 (error: Integrity check failed")
    assert not ts_bridge.install_dir(env).exists(), "nothing is renamed into place"
    assert [p for p in cache.rglob("*") if p.name == "typescript"] == [], "no TypeScript is left in the cache"
    assert not ts_bridge.find_toolchain(tmp_path, env=env, which=_only(bun)).available


def test_a_home_bunfig_asking_for_linked_installs_still_gets_real_directories(
    bun: str, home: Path, tmp_path: Path
) -> None:
    """``linker = "isolated"`` with a global store makes ``node_modules`` links
    into the cache, which is deleted after the install. Bun is reached through
    a ``node`` link here, so the install also has to run it under its own name."""
    (home / ".bunfig.toml").write_text('[install]\nlinker = "isolated"\nglobalStore = true\n')
    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(bun)
    env = {ts_bridge.CACHE_ENV: str(tmp_path / "cache"), ts_bridge.NODE_ENV: str(link)}
    toolchain, ran = setup.install(env, which=lambda name: None)
    assert ran and toolchain.available and toolchain.runtime_kind == "bun"
    assert toolchain.typescript_dir is not None
    modules = toolchain.typescript_dir.parent
    [platform] = (modules / "@typescript").iterdir()
    assert _is_real_directory(toolchain.typescript_dir) and _is_real_directory(platform)
    assert not (modules / ".bun").exists() and not (modules.parent / ".bun-cache").exists()
    assert (toolchain.typescript_dir / "package.json").is_file()


_ENV_SCRIPT = "process.stdout.write(JSON.stringify({trap: process.env.STACK_INTEL_TRAP ?? null}));\n"


def test_the_runtime_command_keeps_the_repository_s_preload_and_env_out(
    installed: tuple[ts_bridge.Toolchain, Path], bun: str, tmp_path: Path
) -> None:
    """The same script, in the same directory: plain ``bun`` runs the preload and
    loads ``.env``; the command the helper and the oracles run with does neither."""
    toolchain, _ = installed
    repo = tmp_path / "repo"
    write_bun_traps(repo)
    script = tmp_path / "script.cjs"
    script.write_text(_ENV_SCRIPT)
    plain = subprocess.run([bun, str(script)], cwd=repo, capture_output=True, text=True, timeout=60, check=True)
    assert plain.stdout == f'{PRELOAD_MARKER}\n{{"trap":"from-dotenv"}}'

    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(bun)
    for runtime in (toolchain.runtime_argv(), [str(link), *toolchain.runtime_argv()[1:]]):
        sandboxed = subprocess.run(
            [*runtime, str(script)], cwd=repo, capture_output=True, text=True, timeout=60, check=True
        )
        assert sandboxed.stdout == '{"trap":null}'


def test_a_missing_package_is_not_downloaded_at_run_time(
    installed: tuple[ts_bridge.Toolchain, Path], home: Path, tmp_path: Path
) -> None:
    """Bun fetches a package an import does not find when no ``node_modules`` is
    near; under the helper's command the import fails, as it does under Node."""
    toolchain, _ = installed
    script = tmp_path / "script.cjs"
    script.write_text(
        'try { require("is-odd"); process.stdout.write("LOADED"); } catch (e) { process.stdout.write(e.code); }\n'
    )
    proc = subprocess.run(
        [*toolchain.runtime_argv(), str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert (proc.returncode, proc.stdout) == (0, "MODULE_NOT_FOUND")
    assert list(home.iterdir()) == [], "nothing was downloaded into Bun's cache"


def test_the_helper_answers_a_facts_request_under_bun(
    installed: tuple[ts_bridge.Toolchain, Path], tmp_path: Path
) -> None:
    require_async_helper()
    toolchain, _ = installed
    repo = tmp_path / "repo"
    write_bun_traps(repo)
    source = repo / "web" / "App.tsx"
    source.parent.mkdir()
    source.write_text("export const App = () => <main />;\n")
    response = ts_bridge.run_helper(
        dataclasses.replace(toolchain, repo_root=repo),
        "facts",
        {"files": [str(source)], "snippet_max": 500, "signature_max": 200},
        timeout_s=ts_bridge.FACTS_TIMEOUT_S,
    )
    assert response["typescript_version"] == toolchain.typescript_version
    [entry] = response["files"]
    assert entry["status"] == "ok" and [element["tag"] for element in entry["elements"]] == ["main"]
    assert PRELOAD_MARKER not in json.dumps(response)
