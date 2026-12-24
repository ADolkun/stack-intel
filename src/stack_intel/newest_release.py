"""The note a stack-intel command prints when a newer release is known than the one running.

The lines ``init`` writes record, per Python, the newest release a background fetch found and how it runs
(``latest-3.14`` in stack-intel's user cache, holding ``0.3.0 locked`` or ``0.3.0 unlocked``). A release that
uvx started from its cache some other way (an agent's shell, an old ``uvx`` cache) reads that record when it
starts, at the cost of one small file read, and says when a newer one is known. A project's virtual
environment, a pip install or a checkout says nothing: that repository runs stack-intel its own way.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from packaging.version import Version

RECORD_PREFIX = "latest-"
PACKAGE = "stack-intel"
CACHE_ENV = "STACK_INTEL_CACHE_DIR"


def cache_dir(env: Mapping[str, str] = os.environ) -> Path:
    """``$STACK_INTEL_CACHE_DIR``, else ``~/.cache/stack-intel``: ``ts_bridge.cache_dir``, without its imports.
    Raises ``RuntimeError`` when there is no home directory.
    """
    override = env.get(CACHE_ENV, "")
    return Path(override).expanduser().absolute() if override else Path.home() / ".cache" / "stack-intel"


def uv_cache_dirs(env: Mapping[str, str] = os.environ) -> list[Path]:
    """Where uv keeps its cache: ``$UV_CACHE_DIR``, else ``$XDG_CACHE_HOME/uv``, ``~/.cache/uv`` or, on Windows,
    ``%LOCALAPPDATA%\\uv\\cache`` (https://docs.astral.sh/uv/concepts/cache/#cache-directory). A
    ``cache-dir`` in ``uv.toml`` is not read. Raises ``RuntimeError`` when there is no home directory.
    """
    if override := env.get("UV_CACHE_DIR"):
        return [Path(override).expanduser().absolute()]
    found = [Path.home() / ".cache" / "uv"]
    if (xdg := env.get("XDG_CACHE_HOME")) and Path(xdg).is_absolute():
        found.insert(0, Path(xdg) / "uv")
    if local := env.get("LOCALAPPDATA"):
        found.append(Path(local) / "uv" / "cache")
    return found


def running_python() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def note(running: str, python: str, cache: Path) -> str | None:
    """The line to print when the record for ``python`` names a release newer than ``running``; None when
    there is no such record, it cannot be read, it is not newer, or ``running`` is a local or dev build.
    """
    try:
        newest, how = (cache / f"{RECORD_PREFIX}{python}").read_text(encoding="utf-8").split()
        if Version(newest) <= (current := Version(running)):
            return None
    except OSError, UnicodeDecodeError, ValueError:
        return None
    if current.local is not None or current.is_devrelease or how not in ("locked", "unlocked"):
        return None
    spelled = f"'{PACKAGE}[locked]=={newest}'" if how == "locked" else f"{PACKAGE}=={newest}"
    return f"{PACKAGE} {running} is running; the newest release is {newest}: uvx -p {python} {spelled}"


def for_this_run(prefix: Path, env: Mapping[str, str] = os.environ) -> str | None:
    """``note`` for this interpreter when uvx started it from uv's cache (``prefix`` is ``sys.prefix``)."""
    try:
        cache, uv_caches = cache_dir(env), uv_cache_dirs(env)
    except RuntimeError:
        return None
    python = running_python()
    if not any(prefix.is_relative_to(uv) for uv in uv_caches):
        return None
    if not (cache / f"{RECORD_PREFIX}{python}").is_file():
        return None
    # Imported only when there is a record to compare with: it is the dearest step.
    import importlib.metadata

    try:
        running = importlib.metadata.version(PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return None
    return note(running, python, cache)
