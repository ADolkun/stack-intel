"""Pinned tool versions read from lockfiles: the consumer's ``uv.lock`` (the
FastAPI that decides the include model) and the TypeScript helper's own
``ts/package-lock.json``.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from stack_intel.file_reads import read_regular_file

BACKEND_PINNED = ("fastapi", "starlette")
HELPER_LOCK = Path(__file__).resolve().parent / "ts" / "package-lock.json"


class PinError(LookupError):
    """A lockfile is unreadable or does not pin a required package."""


def backend_pins(lock_path: Path) -> dict[str, str]:
    """``{"fastapi": ..., "starlette": ...}`` from the backend's ``uv.lock``."""
    return locked_versions(lock_path, BACKEND_PINNED)


def locked_versions(lock_path: Path, names: tuple[str, ...], root: Path | None = None) -> dict[str, str]:
    """The one version a ``uv.lock`` locks for each of ``names``; ``root`` is the
    repository the lock belongs to (``file_reads.read_regular_file``).
    """
    try:
        lock = tomllib.loads(read_regular_file(lock_path, root).decode("utf-8"))
    except RecursionError as exc:
        raise PinError(f"{lock_path}: could not read lockfile (nested too deeply to parse)") from exc
    except (OSError, ValueError) as exc:
        raise PinError(f"{lock_path}: could not read lockfile ({type(exc).__name__}: {exc})") from exc
    versions: dict[str, set[str]] = {}
    packages = lock.get("package", [])
    for package in packages if isinstance(packages, list) else ():
        name = package.get("name") if isinstance(package, dict) else None
        if name in names and isinstance(package.get("version"), str):
            versions.setdefault(name, set()).add(package["version"])
    pins: dict[str, str] = {}
    for name in names:
        found = versions.get(name)
        if not found:
            raise PinError(f"{lock_path}: package {name!r} not found")
        if len(found) > 1:
            raise PinError(f"{lock_path}: package {name!r} is locked at several versions {sorted(found)}")
        pins[name] = next(iter(found))
    return pins


def locked_starlettes(lock_path: Path, root: Path) -> tuple[str, ...]:
    """Every Starlette version ``lock_path`` locks, several in a forked lock; empty when it cannot be read."""
    try:
        packages = lock_packages(read_regular_file(lock_path, root), str(lock_path))
    except OSError, ValueError, PinError:
        return ()
    versions = (package.get("version") for package in packages.get("starlette", []))
    return tuple(sorted({version for version in versions if isinstance(version, str)}))


def normalized_name(name: str) -> str:
    """A distribution name as PEP 503 compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_packages(data: bytes, where: str) -> dict[str, list[dict[str, object]]]:
    """Every ``[[package]]`` table of a ``uv.lock``'s bytes, by normalized name, in lock order: a forked
    lock holds several of one name. ``where`` names the lock in a ``PinError``.
    """
    try:
        lock = tomllib.loads(data.decode("utf-8"))
    except RecursionError as exc:
        raise PinError(f"{where} cannot be read as a lock (nested too deeply to parse)") from exc
    except ValueError as exc:
        raise PinError(f"{where} cannot be read as a lock ({type(exc).__name__}: {exc})") from exc
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise PinError(f"{where} cannot be read as a lock (it has no [[package]] list)")
    found: dict[str, list[dict[str, object]]] = {}
    for package in packages:
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str):
            raise PinError(f"{where} cannot be read as a lock (a [[package]] has no name)")
        found.setdefault(normalized_name(name), []).append(package)
    return found


def helper_typescript_version(lock_path: Path = HELPER_LOCK) -> str | None:
    """``packages["node_modules/typescript"].version`` from the helper's ``ts/package-lock.json``.

    None when the lockfile is missing, unreadable or has no TypeScript entry.
    """
    try:
        with lock_path.open("rb") as fh:
            lock = json.load(fh)
    except OSError, ValueError:
        return None
    entry = lock.get("packages", {}).get("node_modules/typescript") if isinstance(lock, dict) else None
    version = entry.get("version") if isinstance(entry, dict) else None
    return version if isinstance(version, str) else None
