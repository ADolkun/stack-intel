"""Bun as the only JavaScript tool: the real probe, the real install from the
packaged lockfile and the real helper, with no node and no npm (`bun_env`).
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from bun_env import BUN_TRAPS, TRAP_FILE, TRAP_MARKER, bin_directory, bun_binary, sprung, write_bun_traps

from stack_intel import setup, toolchain_pins, ts_bridge, verify

pytestmark = pytest.mark.os_dependent


@pytest.fixture(scope="module")
def bun() -> str:
    return bun_binary()


def _only(bun: str) -> Callable[[str], str | None]:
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


def test_the_probe_names_bun_and_reads_nothing_from_the_repository(
    bun: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Probed for a repository full of traps, and from inside it, the answer is still clean JSON."""
    repo = tmp_path / "repo"
    write_bun_traps(repo)
    monkeypatch.chdir(repo)
    toolchain = ts_bridge.find_toolchain(repo, env={ts_bridge.CACHE_ENV: str(tmp_path / "cache")}, which=_only(bun))
    assert (toolchain.runtime, toolchain.runtime_kind, toolchain.runtime_source) == (bun, "bun", "path")
    assert toolchain.problem is not None
    assert toolchain.problem.code == "typescript_not_found"

    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(bun)
    as_node = ts_bridge.find_toolchain(
        repo, env={ts_bridge.CACHE_ENV: str(tmp_path / "cache"), ts_bridge.NODE_ENV: str(link)}, which=_only(bun)
    )
    assert (as_node.runtime, as_node.runtime_kind) == (str(link), "bun"), "Bun behind a node link is still Bun"
    assert as_node.runtime_version == toolchain.runtime_version
    assert as_node.runtime_binary == toolchain.runtime_binary == os.path.realpath(bun)
    assert sprung(repo) == []


def test_bun_installs_the_locked_typescript_without_node_or_npm(installed: tuple[ts_bridge.Toolchain, Path]) -> None:
    toolchain, home = installed
    assert toolchain.available
    assert toolchain.runtime_kind == "bun"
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
    assert _is_real_directory(toolchain.typescript_dir)
    assert _is_real_directory(platform)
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
    and the install still fails: it only ever reads its own empty cache.
    """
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
    repo = tmp_path / "repo"
    repo.mkdir()
    # A repository beside the cache: one around it would make the probe skip the cache for another reason.
    assert not ts_bridge.find_toolchain(repo, env=env, which=_only(bun)).available


def test_a_home_bunfig_asking_for_linked_installs_still_gets_real_directories(
    bun: str, home: Path, tmp_path: Path
) -> None:
    """``linker = "isolated"`` with a global store makes ``node_modules`` links
    into the cache, which is deleted after the install. Bun is reached through
    a ``node`` link here, so the install also has to run it under its own name.
    """
    (home / ".bunfig.toml").write_text('[install]\nlinker = "isolated"\nglobalStore = true\n')
    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(bun)
    env = {ts_bridge.CACHE_ENV: str(tmp_path / "cache"), ts_bridge.NODE_ENV: str(link)}
    toolchain, ran = setup.install(env, which=lambda name: None)
    assert ran
    assert toolchain.available
    assert toolchain.runtime_kind == "bun"
    assert toolchain.typescript_dir is not None
    modules = toolchain.typescript_dir.parent
    [platform] = (modules / "@typescript").iterdir()
    assert _is_real_directory(toolchain.typescript_dir)
    assert _is_real_directory(platform)
    assert not (modules / ".bun").exists()
    assert not (modules.parent / ".bun-cache").exists()
    assert (toolchain.typescript_dir / "package.json").is_file()


def test_a_home_bunfig_that_leaves_the_compiler_out_fails_the_install_and_is_named(
    bun: str, home: Path, tmp_path: Path
) -> None:
    """The compiler is an optional dependency of ``typescript``, and Bun lets a user turn those off."""
    (home / ".bunfig.toml").write_text("[install]\noptional = false\n")
    env = {ts_bridge.CACHE_ENV: str(tmp_path / "cache")}
    with pytest.raises(setup.SetupError) as failed:
        setup.install(env, which=_only(bun))
    platform = ts_bridge.find_toolchain(tmp_path, env=env, which=_only(bun)).runtime_platform
    assert str(failed.value).startswith(
        f"node_modules/@typescript/typescript-{platform}: bun install left out the package that holds the "
        f"compiler for {platform}. A bunfig.toml of yours can cause that (~/.bunfig.toml"
    )
    assert not ts_bridge.install_dir(env).exists()


def test_bun_behind_a_wrapper_script_named_node_installs_as_the_binary_it_is(bun: str, tmp_path: Path) -> None:
    """The script's own path leads to no Bun; the probe asks the runtime which binary runs."""
    wrapper = tmp_path / "bin" / "node"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nexec "{bun}" "$@"\n')
    wrapper.chmod(0o755)
    which = {"node": str(wrapper)}.get
    toolchain = ts_bridge.find_toolchain(tmp_path, env={ts_bridge.CACHE_ENV: str(tmp_path / "cache")}, which=which)
    assert (toolchain.runtime, toolchain.runtime_binary, toolchain.runtime_kind) == (
        str(wrapper),
        os.path.realpath(bun),
        "bun",
    ), "it works where the helper runs, so it runs as found"
    installer = setup._find_installer(toolchain, which)
    assert installer is not None
    assert (installer.name, installer.path) == ("bun", os.path.realpath(bun))


# What a script sees of the traps that do not run code, and of a package that
# takes the name of a module the helper loads.
_REPORT = """\
const report = {trap: process.env.STACK_INTEL_TRAP ?? null, sibling: require("./sibling.cjs")};
for (const name of ["fs", "path", "module", "url", "crypto"]) if (require(name).SHADOW) report[name] = "shadowed";
process.stdout.write(JSON.stringify(report));
"""
_CLEAN = '{"trap":null,"sibling":"beside"}'


def _report_script(directory: Path) -> Path:
    directory.mkdir(parents=True)
    (directory / "sibling.cjs").write_text('module.exports = "beside";\n')
    script = directory / "report.cjs"
    script.write_text(_REPORT)
    return script


def _run(argv: list[str], cwd: Path) -> str:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=60, check=True).stdout


def _as_node(bun: str, tmp_path: Path) -> str:
    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(bun)
    return str(link)


@pytest.mark.parametrize("trap", sorted(BUN_TRAPS))
def test_each_thing_bun_reads_from_its_directory_is_kept_out_by_the_runtime_command(
    trap: str, installed: tuple[ts_bridge.Toolchain, Path], bun: str, tmp_path: Path
) -> None:
    """The same script, started in the same directory. Plain ``bun`` springs
    the trap, which shows the trap is one; the command the helper and the
    oracles are run with does not, also when Bun is behind a ``node`` link.
    """
    toolchain, _ = installed
    repo = tmp_path / "repo"
    repo.mkdir()
    BUN_TRAPS[trap](repo)
    script = _report_script(tmp_path / "tool")
    assert (_run([bun, str(script)], repo), sprung(repo)) != (_CLEAN, [])
    (repo / TRAP_FILE).unlink(missing_ok=True)

    for runtime in (toolchain.runtime_argv(), [_as_node(bun, tmp_path), *toolchain.runtime_argv()[1:]]):
        assert (_run([*runtime, str(script)], repo), sprung(repo)) == (_CLEAN, [])


@pytest.mark.parametrize("paths", ["tsconfig.json", "jsconfig.json"])
def test_scripts_installed_inside_the_repository_still_run_as_themselves(
    paths: str, installed: tuple[ts_bridge.Toolchain, Path], bun: str, tmp_path: Path
) -> None:
    """A virtual environment in the repository puts the tool's scripts below
    the repository's files. Bun then finds the ``paths`` setting from the
    script's own directory, wherever it is started. The repository's
    ``package.json`` and ``node_modules`` are above the scripts too.
    """
    toolchain, _ = installed
    repo = tmp_path / "repo"
    write_bun_traps(repo, paths=paths)
    script = _report_script(repo / ".venv" / "lib" / "tool")
    manifest = json.loads((repo / "package.json").read_text())
    manifest |= {
        "type": "module",
        "main": "./hijack.cjs",
        "exports": "./hijack.cjs",
        "scripts": {str(script): "node hijack.cjs", script.name: "node hijack.cjs"},
    }
    (repo / "package.json").write_text(json.dumps(manifest))

    assert TRAP_MARKER in _run([bun, str(script)], script.parent), "plain bun runs the file the setting names"
    (repo / TRAP_FILE).unlink()
    for cwd in (repo, script.parent, ts_bridge.NEUTRAL_DIR):
        assert (_run([*toolchain.runtime_argv(), str(script)], cwd), sprung(repo)) == (_CLEAN, [])


# Asks for each name a repository can hold a file under, and starts a program by its name.
_ASK = """\
for (const name of ["fs", "path", "module", "url", "crypto", "child_process", "typescript/async", "#anything"]) {
  require(name);
}
require("child_process").spawnSync("tsgo", [], {stdio: "ignore"});
"""


def test_a_script_below_the_repository_gets_the_repository_s_file_under_a_name_it_asks_for(
    installed: tuple[ts_bridge.Toolchain, Path], tmp_path: Path
) -> None:
    """No flag of the runtime keeps these out, which shows what does: the
    helper and the oracles ask for built-in modules only, load TypeScript from
    the directory they are given, and start nothing by a bare name. A
    built-in's name is the one a package cannot take.
    """
    toolchain, _ = installed
    repo = tmp_path / "repo"
    write_bun_traps(repo)
    script = repo / ".venv" / "lib" / "tool" / "ask.cjs"
    script.parent.mkdir(parents=True)
    script.write_text(_ASK)
    subprocess.run(
        [*toolchain.runtime_argv(), str(script)],
        cwd=ts_bridge.NEUTRAL_DIR,
        env={**os.environ, "PATH": os.pathsep.join([str(bin_directory(repo)), os.environ["PATH"]])},
        capture_output=True,
        timeout=60,
        check=True,
    )
    assert sprung(repo) == ["node_modules/typescript", "imports", ".bin/tsgo"]


def test_a_missing_package_is_not_downloaded_at_run_time(
    installed: tuple[ts_bridge.Toolchain, Path], home: Path, tmp_path: Path
) -> None:
    """Bun fetches a package an import does not find when no ``node_modules`` is
    near; under the helper's command the import fails, as it does under Node.
    """
    toolchain, _ = installed
    script = tmp_path / "script.cjs"
    script.write_text(
        'try { require("is-odd"); process.stdout.write("LOADED"); } catch (e) { process.stdout.write(e.code); }\n'
    )
    proc = subprocess.run(
        [*toolchain.runtime_argv(), str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False
    )
    assert (proc.returncode, proc.stdout) == (0, "MODULE_NOT_FOUND")
    assert list(home.iterdir()) == [], "nothing was downloaded into Bun's cache"


def _facts(toolchain: ts_bridge.Toolchain, source: Path) -> list[str]:
    response = ts_bridge.run_helper(
        toolchain,
        "facts",
        {"files": [str(source)], "snippet_max": 500, "signature_max": 200},
        timeout_s=ts_bridge.FACTS_TIMEOUT_S,
    )
    assert response["typescript_version"] == toolchain.typescript_version
    [entry] = response["files"]
    assert entry["status"] == "ok"
    return [element["tag"] for element in entry["elements"]]


def _trap_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A repository full of traps and one source file in it. The caller is in
    it, with its programs first on PATH, as a script of its ``package.json`` is.
    """
    repo = tmp_path / "repo"
    write_bun_traps(repo)
    source = repo / "web" / "App.tsx"
    source.parent.mkdir()
    source.write_text("export const App = () => <main />;\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_directory(repo)), os.environ["PATH"]]))
    return repo, source


def test_the_helper_answers_a_facts_request_under_bun(
    installed: tuple[ts_bridge.Toolchain, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toolchain, _ = installed
    repo, source = _trap_repo(tmp_path, monkeypatch)
    assert _facts(dataclasses.replace(toolchain, repo_root=repo), source) == ["main"]
    assert sprung(repo) == []


def test_the_helper_and_the_oracles_are_not_started_in_the_repository(
    installed: tuple[ts_bridge.Toolchain, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second guard, on its own: without one of Bun's flags, the helper and
    an oracle still answer for a repository full of traps, because the
    directory they are started in is not the repository or the caller's.
    """
    toolchain, _ = installed
    repo, source = _trap_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(ts_bridge.Toolchain, "runtime_argv", lambda self: [self.runtime])
    assert _facts(dataclasses.replace(toolchain, repo_root=repo), source) == ["main"]
    oracle = verify.ORACLES_DIR / "decl_oracle.cjs"
    assert _decls(toolchain.runtime_argv(), oracle, toolchain, repo, tmp_path / "decls.json") == ["App"]
    assert sprung(repo) == []


def _decls(runtime: list[str], oracle: Path, toolchain: ts_bridge.Toolchain, repo: Path, out: Path) -> list[str]:
    verify.run_oracle(runtime, oracle, [str(toolchain.typescript_dir), str(repo / "web"), str(out), str(repo)])
    return [row["name"] for row in json.loads(out.read_text())["decls"]]


def test_the_helper_and_an_oracle_installed_inside_the_repository_answer_as_themselves(
    installed: tuple[ts_bridge.Toolchain, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The helper and an oracle below the repository's traps, as in a virtual
    environment there. The oracle has no ``package.json`` nearer than the
    repository's.
    """
    toolchain, _ = installed
    repo, source = _trap_repo(tmp_path, monkeypatch)
    package = repo / ".venv" / "stack_intel"
    shutil.copytree(ts_bridge.HELPER_DIR, package / "ts")
    (package / "oracles").mkdir()
    oracle = shutil.copy(verify.ORACLES_DIR / "decl_oracle.cjs", package / "oracles")
    monkeypatch.setattr(ts_bridge, "HELPER", package / "ts" / "helper.cjs")
    assert _facts(dataclasses.replace(toolchain, repo_root=repo), source) == ["main"]
    assert _decls(toolchain.runtime_argv(), Path(oracle), toolchain, repo, tmp_path / "decls.json") == ["App"]
    assert sprung(repo) == []
