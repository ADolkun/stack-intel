import hashlib
import importlib.util
import io
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

CHECKOUT = Path(__file__).resolve().parent.parent
SCRIPT = CHECKOUT / "scripts" / "build_locked.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_locked", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build_locked = _load()


def _runtime_closure(lock: dict[str, Any]) -> dict[str, set[str]]:
    """Name to versions of every package stack-intel needs at runtime, walked from uv.lock's graph."""
    packages: dict[str, list[dict[str, Any]]] = {}
    for package in lock["package"]:
        packages.setdefault(package["name"], []).append(package)
    (root,) = packages["stack-intel"]
    closure: dict[str, set[str]] = {}
    pending = list(root["dependencies"])
    while pending:
        dependency = pending.pop()
        candidates = packages[dependency["name"]]
        if "version" in dependency:
            candidates = [p for p in candidates if p["version"] == dependency["version"]]
        (package,) = candidates
        seen = closure.setdefault(package["name"], set())
        extras = dependency.get("extra", [])
        if package["version"] in seen and not extras:
            continue
        seen.add(package["version"])
        pending.extend(package.get("dependencies", []))
        for extra in extras:
            pending.extend(package.get("optional-dependencies", {}).get(extra, []))
    return closure


def _split(requirement: str) -> tuple[str, str, str]:
    pin, _, marker = requirement.partition(";")
    name, _, version = pin.partition("==")
    return name.strip(), version.strip(), marker.strip()


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("project")
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy2(CHECKOUT / name, root / name)
    return root


@pytest.fixture(scope="module")
def requirements(project: Path) -> list[str]:
    return build_locked.locked_requirements(project)


def test_table_pins_each_runtime_package_once_per_marker_at_the_locked_version(
    project: Path, requirements: list[str]
) -> None:
    pyproject = (project / "pyproject.toml").read_text(encoding="utf-8")
    locked = tomllib.loads(build_locked.with_locked_extra(pyproject, requirements))["project"]["optional-dependencies"][
        "locked"
    ]
    assert locked == requirements
    pins = [_split(requirement) for requirement in locked]
    assert all(version for _, version, _ in pins)
    assert len({(name, marker) for name, _, marker in pins}) == len(pins)
    closure = _runtime_closure(tomllib.loads((project / "uv.lock").read_text(encoding="utf-8")))
    assert closure.keys() == {name for name, _, _ in pins}
    for name, version, _ in pins:
        assert version in closure[name], name


def test_every_other_byte_of_pyproject_is_unchanged(project: Path, requirements: list[str]) -> None:
    pyproject = (project / "pyproject.toml").read_text(encoding="utf-8")
    written = build_locked.with_locked_extra(pyproject, requirements)
    assert written.startswith(pyproject)
    added = written[len(pyproject) :]
    assert tomllib.loads(added) == {"project": {"optional-dependencies": {"locked": requirements}}}


def test_existing_extras_table_gains_the_locked_key() -> None:
    pyproject = '[project]\nname = "x"\n\n[project.optional-dependencies]\nfast = ["orjson"]\n\n[tool.x]\na = 1\n'
    written = build_locked.with_locked_extra(pyproject, ["anyio==4.16.0", "pywin32==312 ; sys_platform == 'win32'"])
    assert tomllib.loads(written)["project"]["optional-dependencies"] == {
        "fast": ["orjson"],
        "locked": ["anyio==4.16.0", "pywin32==312 ; sys_platform == 'win32'"],
    }
    inserted = 'locked = [\n    "anyio==4.16.0",\n    "pywin32==312 ; sys_platform == \'win32\'",\n]\n'
    assert written.replace(inserted, "", 1) == pyproject


@pytest.fixture(scope="module")
def head_archive() -> bytes:
    return subprocess.run(
        ["git", "archive", "--format=tar", "HEAD"], cwd=CHECKOUT, capture_output=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, head_archive: bytes) -> Path:
    """A committed copy of this checkout's HEAD, so the tests hold whatever the checkout's own state."""
    root = tmp_path / "repo"
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(head_archive)) as tar:
        tar.extractall(root, filter="data")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "head"]):
        subprocess.run([*git, *args], cwd=root, check=True)
    return root


def _state(checkout: Path) -> tuple[bytes, dict[str, str]]:
    status = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=checkout,
        capture_output=True,
        check=True,
    ).stdout
    digests = {
        name: hashlib.sha256((checkout / name).read_bytes()).hexdigest() for name in ("pyproject.toml", "uv.lock")
    }
    return status, digests


def test_build_ships_head_with_the_extra_and_leaves_the_checkout_unchanged(
    repo: Path, tmp_path: Path, requirements: list[str]
) -> None:
    (repo / "src/stack_intel/untracked_stray.py").write_text("", encoding="utf-8")
    out = tmp_path / "dist"
    before = _state(repo)
    build_locked.build(repo, out)
    assert _state(repo) == before
    (wheel,) = out.glob("*.whl")
    assert len(list(out.glob("*.tar.gz"))) == 1
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        (name,) = [n for n in names if n.endswith(".dist-info/METADATA")]
        metadata = archive.read(name).decode()
    assert "stack_intel/untracked_stray.py" not in names
    assert "Provides-Extra: locked" in metadata.splitlines()
    shipped = [
        line for line in metadata.splitlines() if line.startswith("Requires-Dist:") and "extra == 'locked'" in line
    ]
    assert len(shipped) == len(requirements)


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_build_refuses_tracked_changes(repo: Path, tmp_path: Path, change: str) -> None:
    module = repo / "src/stack_intel/cli.py"
    if change == "edit":
        module.write_text(module.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    else:
        module.unlink()
    with pytest.raises(build_locked.BuildError, match=r"src/stack_intel/cli\.py"):
        build_locked.build(repo, tmp_path / "dist")
    assert not (tmp_path / "dist").exists()


def test_build_refuses_a_lock_that_does_not_match_pyproject(repo: Path, tmp_path: Path) -> None:
    pyproject = repo / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(text.replace('"PyYAML>=6.0.4",', '"PyYAML>=6.0.4",\n    "idna>=3",', 1), encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-qam", "new dependency"], cwd=repo, check=True)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        build_locked.build(repo, tmp_path / "dist")
    assert "uv export" in " ".join(map(str, raised.value.cmd))
    assert not (tmp_path / "dist").exists()
