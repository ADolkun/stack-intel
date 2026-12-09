"""Cargo's files as cargo 1.100 and rustup read them, for the docs check's
``cargo`` commands and the ``status`` pins: ``Cargo.toml`` (packages, their bin
and example targets, workspaces), ``.cargo/config.toml`` aliases, ``Cargo.lock``
package names and the ``rust-toolchain`` pins.

``CargoFile`` is one file's reading; ``CargoProject`` puts a repository's
files together the way cargo does from a working directory. Whatever this
reading cannot settle (a member outside the repository, a ``members`` pattern
it does not expand, a manifest it cannot parse) is a reason string, so what
depends on it is never proven missing.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from stack_intel.code_paths import is_under
from stack_intel.definition_files import Unreadable, toml_from_bytes, unreadable

CARGO_MANIFEST = "Cargo.toml"
CARGO_LOCK = "Cargo.lock"
# Cargo reads `config` when both exist in one directory.
_CONFIG_NAMES = ("config", "config.toml")
_TOOLCHAIN_NAMES = ("rust-toolchain", "rust-toolchain.toml")
_DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")
# The glob forms of `members` expanded here: `*` and `?` inside one path segment.
_MEMBER_GLOB_RE = re.compile(r"[\w.*?-]+(?:/[\w.*?-]+)*")
_CHANNEL_RE = re.compile(r"[\w.+-]+")


@dataclass(frozen=True)
class Targets:
    """A package's declared ``[[bin]]`` or ``[[example]]`` entries: their
    names, the paths they set, whether one has no name, and the
    ``autobins``/``autoexamples`` value (None when unset)."""

    names: frozenset[str] = frozenset()
    paths: frozenset[str] = frozenset()
    unnamed: bool = False
    auto: bool | None = None


@dataclass(frozen=True)
class WorkspaceTable:
    members: tuple[str, ...]
    exclude: tuple[str, ...]
    default_members: tuple[str, ...] | None
    rust_version: str | None


@dataclass(frozen=True)
class Manifest:
    """One ``Cargo.toml``. ``edition`` is None when the manifest inherits it or
    sets none (cargo's 2015). ``workspace_path`` is ``package.workspace``."""

    name: str | None
    edition: str | None
    bins: Targets
    examples: Targets
    path_dependencies: tuple[str, ...]
    workspace_path: str | None
    workspace: WorkspaceTable | None
    rust_version: str | None


@dataclass(frozen=True)
class CargoConfig:
    aliases: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class ToolchainFile:
    channel: str | None


@dataclass(frozen=True)
class Lockfile:
    packages: frozenset[str]


CargoFile = Manifest | CargoConfig | ToolchainFile | Lockfile
CargoReader = Callable[[str], "CargoFile | Unreadable"]


def is_cargo_file(rel: str) -> bool:
    directory, name = posixpath.split(rel)
    if name in (CARGO_MANIFEST, CARGO_LOCK, *_TOOLCHAIN_NAMES):
        return True
    return posixpath.basename(directory) == ".cargo" and name in _CONFIG_NAMES


def cargo_file_from_bytes(rel: str, data: bytes) -> CargoFile | Unreadable:
    """``rel`` read as the Cargo file its name says it is."""
    name = posixpath.basename(rel)
    if name == "rust-toolchain":
        try:
            text = data.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            return unreadable(rel, exc)
        # The legacy file may hold just the channel name.
        if _CHANNEL_RE.fullmatch(text):
            return ToolchainFile(text)
    parsed = toml_from_bytes(rel, data)
    if isinstance(parsed, Unreadable):
        return parsed
    if name in _TOOLCHAIN_NAMES:
        table = parsed.get("toolchain")
        channel = table.get("channel") if isinstance(table, dict) else None
        return ToolchainFile(channel if isinstance(channel, str) else None)
    if name == CARGO_LOCK:
        entries = parsed.get("package")
        return Lockfile(
            frozenset(
                entry["name"]
                for entry in (entries if isinstance(entries, list) else ())
                if isinstance(entry, dict) and isinstance(entry.get("name"), str)
            )
        )
    if name == CARGO_MANIFEST:
        return _manifest(parsed)
    return _config(parsed)


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(item for item in value if isinstance(item, str)) if isinstance(value, list) else ()


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _targets(entries: Any, auto: Any) -> Targets:
    declared = [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
    return Targets(
        frozenset(name for entry in declared if isinstance(name := entry.get("name"), str)),
        frozenset(posixpath.normpath(path) for entry in declared if isinstance(path := entry.get("path"), str)),
        any(not isinstance(entry.get("name"), str) for entry in declared),
        auto if isinstance(auto, bool) else None,
    )


def _path_dependencies(table: Mapping[str, Any]) -> list[str]:
    tables = [table.get(name) for name in _DEPENDENCY_TABLES]
    targets = table.get("target")
    if isinstance(targets, dict):
        tables += [
            platform.get(name)
            for platform in targets.values()
            if isinstance(platform, dict)
            for name in _DEPENDENCY_TABLES
        ]
    return [
        path
        for deps in tables
        if isinstance(deps, dict)
        for dep in deps.values()
        if isinstance(dep, dict) and isinstance(path := dep.get("path"), str)
    ]


def _manifest(parsed: Mapping[str, Any]) -> Manifest:
    package = parsed.get("package")
    package = package if isinstance(package, dict) else {}
    workspace = parsed.get("workspace")
    table: WorkspaceTable | None = None
    if isinstance(workspace, dict):
        shared = workspace.get("package")
        default = workspace.get("default-members")
        table = WorkspaceTable(
            _strings(workspace.get("members")),
            _strings(workspace.get("exclude")),
            _strings(default) if isinstance(default, list) else None,
            _string(shared.get("rust-version")) if isinstance(shared, dict) else None,
        )
    return Manifest(
        name=_string(package.get("name")) if parsed.get("package") is not None else None,
        edition=_string(package.get("edition")),
        bins=_targets(parsed.get("bin"), package.get("autobins")),
        examples=_targets(parsed.get("example"), package.get("autoexamples")),
        path_dependencies=tuple(_path_dependencies(parsed)),
        workspace_path=_string(package.get("workspace")),
        workspace=table,
        rust_version=_string(package.get("rust-version")),
    )


def _config(parsed: Mapping[str, Any]) -> CargoConfig:
    """A config's ``[alias]`` table: a string is split on whitespace, an array taken as is."""
    table = parsed.get("alias")
    aliases: dict[str, tuple[str, ...]] = {}
    for name, value in table.items() if isinstance(table, dict) else ():
        if isinstance(value, str):
            aliases[name] = tuple(value.split())
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            aliases[name] = tuple(value)
    return CargoConfig(MappingProxyType(aliases))


# ── A repository's Cargo files together ─────────────────────────────────


@dataclass(frozen=True)
class Package:
    """A package and its targets. ``sure_*``: names cargo certainly gives a
    target; ``possible_*``: every name it may give one, None when any name may
    be one (a target declared without a name)."""

    directory: str
    manifest: str
    name: str
    sure_bins: frozenset[str]
    possible_bins: frozenset[str] | None
    sure_examples: frozenset[str]
    possible_examples: frozenset[str] | None


@dataclass(frozen=True)
class Workspace:
    """The workspace a manifest belongs to: its root's directory, its member
    directories and the ``default-members`` (cargo's own default when unset)."""

    root: str
    members: tuple[str, ...]
    default_members: tuple[str, ...]


@dataclass(frozen=True)
class Alias:
    words: tuple[str, ...]
    config: str


class CargoProject:
    """A repository's tracked Cargo files, read through ``read``, resolved the
    way cargo does from a working directory. A method returns a reason string
    where cargo's answer depends on something this reading cannot settle."""

    def __init__(self, tracked: Collection[str], read: CargoReader) -> None:
        self._read = read
        self._tracked = frozenset(tracked)
        self.manifests: dict[str, str] = {}
        self.configs: dict[str, str] = {}
        self.toolchains: dict[str, str] = {}
        for rel in sorted(self._tracked):
            directory, name = posixpath.split(rel)
            if name == CARGO_MANIFEST:
                self.manifests[directory] = rel
            elif name in _TOOLCHAIN_NAMES:
                # The legacy `rust-toolchain` wins when both exist, and sorts first.
                self.toolchains.setdefault(directory, rel)
            elif posixpath.basename(directory) == ".cargo" and name in _CONFIG_NAMES:
                self.configs.setdefault(posixpath.dirname(directory), rel)
        self._workspaces: dict[str, Workspace | str] = {}
        self._members: dict[str, tuple[str, ...] | str] = {}

    def manifest(self, directory: str) -> Manifest | str:
        found = self._read(self.manifests[directory])
        if isinstance(found, Unreadable):
            return found.reason
        return found if isinstance(found, Manifest) else f"{self.manifests[directory]} is not a manifest"

    def manifest_dir(self, cwd: str) -> str | None:
        """The directory of the manifest cargo reads from ``cwd``: the nearest at or above it."""
        return next((d for d in (cwd, *_parents(cwd)) if d in self.manifests), None)

    def package(self, directory: str) -> Package | str:
        manifest = self.manifest(directory)
        if isinstance(manifest, str):
            return manifest
        if manifest.name is None:
            return f"{self.manifests[directory]} declares no package name"
        bins = _auto_targets(self._tracked, directory, "src/bin")
        if posixpath.join(directory, "src/main.rs") in self._tracked:
            bins["src/main.rs"] = manifest.name
        examples = _auto_targets(self._tracked, directory, "examples")
        sure_bins, possible_bins = _target_names(manifest.bins, bins, manifest.edition)
        sure_examples, possible_examples = _target_names(manifest.examples, examples, manifest.edition)
        return Package(
            directory,
            self.manifests[directory],
            manifest.name,
            sure_bins,
            possible_bins,
            sure_examples,
            possible_examples,
        )

    def packages(self) -> list[Package] | str:
        """Every package of the repository, or why one cannot be read."""
        out: list[Package] = []
        for directory in sorted(self.manifests):
            manifest = self.manifest(directory)
            if isinstance(manifest, str):
                return manifest
            if manifest.name is not None:
                found = self.package(directory)
                if isinstance(found, str):
                    return found
                out.append(found)
        return out

    def workspace(self, directory: str) -> Workspace | str:
        """The workspace of the manifest in ``directory`` (itself alone when it has none)."""
        if directory not in self._workspaces:
            self._workspaces[directory] = self._find_workspace(directory)
        return self._workspaces[directory]

    def _find_workspace(self, directory: str) -> Workspace | str:
        manifest = self.manifest(directory)
        if isinstance(manifest, str):
            return manifest
        rel = self.manifests[directory]
        if manifest.workspace is not None:
            return self._root(directory, manifest.workspace)
        if manifest.workspace_path is not None:
            root = posixpath.normpath(posixpath.join(directory, manifest.workspace_path))
            root = "" if root == "." else root
            if root.startswith(("..", "/")):
                return f"{rel} names a workspace outside the repository"
            found = self.manifest(root) if root in self.manifests else f"{rel} names a workspace with no Cargo.toml"
            if isinstance(found, str):
                return found
            if found.workspace is None:
                return f"{rel} names a workspace whose Cargo.toml has no [workspace]"
            return self._member_of(directory, root, found.workspace)
        for parent in _parents(directory):
            if parent not in self.manifests:
                continue
            found = self.manifest(parent)
            if isinstance(found, str):
                return found
            if found.workspace is not None:
                return self._member_of(directory, parent, found.workspace)
        return Workspace(directory, (directory,), (directory,))

    def _member_of(self, directory: str, root: str, table: WorkspaceTable) -> Workspace | str:
        workspace = self._root(root, table)
        if isinstance(workspace, str) or directory in workspace.members:
            return workspace
        if any(_at_or_under(directory, _join(root, path)) for path in table.exclude):
            return Workspace(directory, (directory,), (directory,))
        return f"the workspace at {self.manifests[root]} does not list {directory} as a member, so cargo rejects it"

    def _root(self, root: str, table: WorkspaceTable) -> Workspace | str:
        members = self.members(root, table)
        if isinstance(members, str):
            return members
        if table.default_members is not None:
            default = tuple(_join(root, path) for path in table.default_members)
            if (stray := next((d for d in default if d not in members), None)) is not None:
                return f"default-members of {self.manifests[root]} names {stray}, which is no member"
        else:
            manifest = self.manifest(root)
            is_package = not isinstance(manifest, str) and manifest.name is not None
            default = (root,) if is_package else members
        return Workspace(root, members, default)

    def members(self, root: str, table: WorkspaceTable) -> tuple[str, ...] | str:
        """The member directories of the workspace rooted at ``root``: the
        ``members`` entries expanded over the tracked manifests, minus
        ``exclude``, plus the path dependencies inside the workspace, and the
        root itself when it is a package."""
        if root in self._members:
            return self._members[root]
        found = self._expand_members(root, table)
        self._members[root] = found
        return found

    def _expand_members(self, root: str, table: WorkspaceTable) -> tuple[str, ...] | str:
        rel = self.manifests[root]
        excluded = [_join(root, path) for path in table.exclude]
        members: set[str] = set()
        for entry in table.members:
            pattern = _join(root, entry)
            if pattern.startswith(("..", "/")):
                return f"{rel} lists a member outside the repository"
            if not any(ch in entry for ch in "*?[]{}"):
                matched = [pattern]
            elif _MEMBER_GLOB_RE.fullmatch(entry.strip("/")) is None or "**" in entry:
                return f"{rel} lists the members pattern {entry!r}, which the docs check does not expand"
            else:
                matched = [d for d in self._dirs() if _glob_matches(pattern, d)]
            for directory in matched:
                if any(_at_or_under(directory, path) for path in excluded):
                    continue
                if directory not in self.manifests:
                    return f"{rel} lists the member {directory or '.'}, which has no tracked Cargo.toml"
                members.add(directory)
        root_manifest = self.manifest(root)
        if isinstance(root_manifest, str):
            return root_manifest
        if root_manifest.name is not None:
            members.add(root)
        pending = sorted(members)
        while pending:
            directory = pending.pop()
            manifest = self.manifest(directory)
            if isinstance(manifest, str):
                return manifest
            for path in manifest.path_dependencies:
                dependency = _join(directory, path)
                if dependency in members or not _at_or_under(dependency, root):
                    continue
                if any(_at_or_under(dependency, path) for path in excluded):
                    continue
                if dependency not in self.manifests:
                    return f"{self.manifests[directory]} depends on {dependency}, which has no tracked Cargo.toml"
                members.add(dependency)
                pending.append(dependency)
        return tuple(sorted(members))

    def _dirs(self) -> Iterable[str]:
        return {parent for rel in self._tracked for parent in _parents(rel)}

    def default_run(self, cwd: str) -> list[Package] | str | None:
        """The packages ``cargo run --bin`` searches from ``cwd``: the package
        there, else (at the workspace root) the default members. None when
        cargo finds no manifest."""
        directory = self.manifest_dir(cwd)
        if directory is None:
            return None
        workspace = self.workspace(directory)
        if isinstance(workspace, str):
            return workspace
        chosen = workspace.default_members if directory == workspace.root else (directory,)
        out: list[Package] = []
        for member in chosen:
            found = self.package(member)
            if isinstance(found, str):
                return found
            out.append(found)
        return out

    def member_names(self, cwd: str) -> tuple[Workspace, dict[str, str]] | str | None:
        """The workspace cargo uses from ``cwd`` and its members' names (name → manifest)."""
        directory = self.manifest_dir(cwd)
        if directory is None:
            return None
        workspace = self.workspace(directory)
        if isinstance(workspace, str):
            return workspace
        names: dict[str, str] = {}
        for member in workspace.members:
            found = self.package(member)
            if isinstance(found, str):
                return found
            names[found.name] = found.manifest
        return workspace, names

    def locked(self, root: str) -> frozenset[str]:
        """The package names the workspace's tracked ``Cargo.lock`` lists (none when it has none)."""
        rel = posixpath.join(root, CARGO_LOCK)
        found = self._read(rel) if rel in self._tracked else None
        return found.packages if isinstance(found, Lockfile) else frozenset()

    def alias(self, cwd: str, name: str) -> Alias | str | None:
        """The alias ``name`` cargo reads from ``cwd``'s configs (its directory and above)."""
        defined: list[Alias] = []
        for directory in (cwd, *_parents(cwd)):
            rel = self.configs.get(directory)
            if rel is None:
                continue
            found = self._read(rel)
            if isinstance(found, Unreadable):
                return found.reason
            if isinstance(found, CargoConfig) and name in found.aliases:
                defined.append(Alias(found.aliases[name], rel))
        if len(defined) > 1:
            return f"{defined[0].config} and {defined[1].config} both define the alias {name!r}, which cargo merges"
        return defined[0] if defined else None

    def pins(self) -> list[dict[str, str]]:
        """The Rust versions the repository pins: each directory's toolchain
        file (the legacy ``rust-toolchain`` wins over ``rust-toolchain.toml``)
        and each manifest's ``rust-version``."""
        out: list[dict[str, str]] = []
        for rel in sorted(self.toolchains.values()):
            found = self._read(rel)
            if isinstance(found, ToolchainFile) and found.channel is not None:
                out.append({"file": rel, "kind": "toolchain", "value": found.channel})
        for directory in sorted(self.manifests):
            found = self._read(self.manifests[directory])
            if not isinstance(found, Manifest):
                continue
            if found.rust_version is not None:
                out.append({"file": self.manifests[directory], "kind": "rust-version", "value": found.rust_version})
            if found.workspace is not None and found.workspace.rust_version is not None:
                out.append(
                    {
                        "file": self.manifests[directory],
                        "kind": "workspace rust-version",
                        "value": found.workspace.rust_version,
                    }
                )
        return out

    def status(self) -> dict[str, Any] | None:
        """``status``'s Cargo block: the workspace nearest the repository root and the pins."""
        if not self.manifests and not self.toolchains:
            return None
        root: str | None = None
        members: list[str] = []
        reason: str | None = None
        if self.manifests:
            top = min(self.manifests, key=lambda d: (d.count("/") + bool(d), d))
            workspace = self.workspace(top)
            if isinstance(workspace, str):
                root, reason = top, workspace
            else:
                root, members = workspace.root, list(workspace.members)
        return {"root": root, "members": members, "reason": reason, "pins": self.pins()}


def _auto_targets(tracked: Collection[str], package: str, folder: str) -> dict[str, str]:
    """Path (relative to the package) → name of each target cargo discovers in
    ``folder``: ``folder/x.rs`` and ``folder/x/main.rs``."""
    prefix = posixpath.join(package, folder) + "/"
    out: dict[str, str] = {}
    for rel in tracked:
        if not rel.startswith(prefix):
            continue
        inner = rel[len(prefix) :]
        parts = inner.split("/")
        if len(parts) == 1 and parts[0].endswith(".rs"):
            out[posixpath.join(folder, inner)] = parts[0][:-3]
        elif len(parts) == 2 and parts[1] == "main.rs":
            out[posixpath.join(folder, inner)] = parts[0]
    return out


def _target_names(
    declared: Targets, discovered: Mapping[str, str], edition: str | None
) -> tuple[frozenset[str], frozenset[str] | None]:
    """The names cargo certainly gives targets of one kind, and every name it
    may give one. Discovery is certain only when ``auto`` is on, or unset in an
    edition after 2015 or without declared targets (2015 turns it off once any
    is declared); a discovered file a declared target claims by path is that target."""
    possible = None if declared.unnamed else frozenset({*declared.names, *discovered.values()})
    auto = declared.auto
    if auto is None:
        auto = (edition is not None and edition != "2015") or not (declared.names or declared.unnamed)
    sure = set(declared.names)
    if auto:
        sure.update(name for path, name in discovered.items() if path not in declared.paths)
    return frozenset(sure), possible


def _join(base: str, path: str) -> str:
    joined = posixpath.normpath(posixpath.join(base, path))
    return "" if joined == "." else joined


def _at_or_under(directory: str, path: str) -> bool:
    return directory == path or path == "" or is_under(directory, path)


def _glob_matches(pattern: str, directory: str) -> bool:
    parts, names = pattern.split("/"), directory.split("/")
    return len(parts) == len(names) and all(_segment_matches(p, n) for p, n in zip(parts, names, strict=True))


def _segment_matches(pattern: str, name: str) -> bool:
    regex = "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in pattern)
    return re.fullmatch(regex, name) is not None


def _parents(path: str) -> list[str]:
    """``a/b/c`` → ``["a/b", "a", ""]``; ``""`` has none."""
    out: list[str] = []
    while path:
        path = posixpath.dirname(path)
        out.append(path)
    return out
