"""The script names a ``package.json`` defines, its workspace globs, the
console scripts a ``pyproject.toml`` declares, and whether an ``.npmrc`` sets
``if-present``, for the docs check's command references.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass

from stack_intel.definition_files import Target, Unreadable, unreadable


def package_scripts_from_bytes(rel: str, data: bytes) -> frozenset[str] | Unreadable:
    """The keys of the manifest's ``scripts`` object (none when it has none)."""
    try:
        manifest = json.loads(data)
    except (ValueError, RecursionError) as exc:
        return unreadable(rel, exc)
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    return frozenset(scripts if isinstance(scripts, dict) else ())


def ordered_scripts(rel: str, data: bytes) -> list[Target] | Unreadable:
    """The manifest's ``scripts`` in the order it writes them. A manifest holds no
    description or privacy for a script, so each is public with none.
    """
    try:
        manifest = json.loads(data)
    except (ValueError, RecursionError) as exc:
        return unreadable(rel, exc)
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    return [Target(name) for name in scripts] if isinstance(scripts, dict) else []


def package_manager_field(rel: str, data: bytes) -> str | Unreadable | None:
    """The package manager the manifest's ``packageManager`` names (``bun@1.4.5`` is ``bun``), None without one."""
    try:
        manifest = json.loads(data)
    except (ValueError, RecursionError) as exc:
        return unreadable(rel, exc)
    declared = manifest.get("packageManager") if isinstance(manifest, dict) else None
    return declared.partition("@")[0] or None if isinstance(declared, str) else None


def npmrc_sets_if_present(rel: str, data: bytes) -> bool | Unreadable:
    """Whether an ``.npmrc`` sets ``if-present``. In npm's ini format a bare
    key (``if-present``) or an array key (``if-present[]=x``) is true, and only
    ``false`` and ``0`` unset it.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return unreadable(rel, exc)
    for line in text.splitlines():
        key, equals, value = line.strip().partition("=")
        if key.strip().removesuffix("[]") != "if-present":
            continue
        if not equals or value.strip().strip("\"'").lower() not in ("false", "0"):
            return True
    return False


@dataclass(frozen=True)
class Workspaces:
    """A ``package.json``'s ``name`` (None when it has none) and its workspace
    globs: ``globs`` and ``negated`` (the ``!`` entries, without the ``!``), or
    ``globs`` None when the manifest declares no workspaces.
    """

    name: str | None
    globs: tuple[str, ...] | None
    negated: tuple[str, ...]


def workspaces_from_bytes(rel: str, data: bytes) -> Workspaces | Unreadable:
    """``"workspaces"`` as an array or as ``{"packages": [...]}``; an entry
    that is not a string is dropped.
    """
    try:
        manifest = json.loads(data)
    except (ValueError, RecursionError) as exc:
        return unreadable(rel, exc)
    if not isinstance(manifest, dict):
        return Workspaces(None, None, ())
    name = manifest.get("name")
    declared = manifest.get("workspaces")
    if isinstance(declared, dict):
        declared = declared.get("packages")
    if not isinstance(declared, list):
        return Workspaces(name if isinstance(name, str) and name else None, None, ())
    entries = [entry for entry in declared if isinstance(entry, str)]
    return Workspaces(
        name if isinstance(name, str) and name else None,
        tuple(entry for entry in entries if not entry.startswith("!")),
        tuple(entry[1:] for entry in entries if entry.startswith("!")),
    )


def pyproject_scripts_from_bytes(rel: str, data: bytes) -> frozenset[str] | Unreadable:
    """The names under ``[project.scripts]`` and ``[project.gui-scripts]`` that
    ``uv run`` finds installed: none unless the project is packaged, which uv
    decides from ``tool.uv.package`` and else from a ``[build-system]`` table.
    """
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, RecursionError) as exc:
        return unreadable(rel, exc)
    project = document.get("project")
    tool = document.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    package = uv.get("package") if isinstance(uv, dict) else None
    packaged = package if isinstance(package, bool) else "build-system" in document
    if not isinstance(project, dict) or not packaged:
        return frozenset()
    names: set[str] = set()
    for table in ("scripts", "gui-scripts"):
        scripts = project.get(table)
        if isinstance(scripts, dict):
            names.update(scripts)
    return frozenset(names)
