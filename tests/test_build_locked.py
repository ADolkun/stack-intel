import hashlib
import importlib.util
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parent.parent
SCRIPT = CHECKOUT / "scripts" / "build_locked.py"


def _load():
    spec = importlib.util.spec_from_file_location("build_locked", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build_locked = _load()


def _runtime_closure(lock: dict) -> dict[str, set[str]]:
    """Name to versions of every package stack-intel needs at runtime, walked from uv.lock's graph."""
    packages: dict[str, list[dict]] = {}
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


def test_build_ships_the_extra_and_leaves_the_checkout_unchanged(tmp_path: Path, requirements: list[str]) -> None:
    before = _state(CHECKOUT)
    build_locked.build(CHECKOUT, tmp_path)
    assert _state(CHECKOUT) == before
    (wheel,) = tmp_path.glob("*.whl")
    assert len(list(tmp_path.glob("*.tar.gz"))) == 1
    with zipfile.ZipFile(wheel) as archive:
        (name,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        metadata = archive.read(name).decode()
    assert "Provides-Extra: locked" in metadata.splitlines()
    shipped = [
        line for line in metadata.splitlines() if line.startswith("Requires-Dist:") and "extra == 'locked'" in line
    ]
    assert len(shipped) == len(requirements)
