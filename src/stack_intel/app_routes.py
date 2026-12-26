"""The route table of an app the static analysis cannot assemble (``[backend] source = "capture"``).

``stack-intel capture`` imports the app the way ``runtime-check`` does
(``runner.run_oracle``) and records its routes under the capture file's
``app_routes`` key, with ``inputs``: a digest of everything that can change the
table while the table's own text stays the same:

- every repository file the import read that git lists (tracked, or untracked
  and not ignored; ``input_files``: a module of the package, one reached
  through ``PYTHONPATH``, a data file), read from the work tree, so an unstaged
  edit counts; the names of the package's module files and of what the import
  root and each directory the import read a module from could load
  (``named_paths``),
  so a module added or removed counts while an edit to one the import did not
  read (or to a test) does not; and what else in the repository the import
  read (``Recorded``): the names git lists in each directory it listed
  (``input_dirs``), and, for each repository project whose installed metadata
  it read (``entry_points``, by directory), the entry-point tables its
  ``pyproject.toml`` declares statically, or else the whole of its
  ``pyproject.toml``, ``setup.cfg`` and ``setup.py``. Each file counts by the
  blob id git would store for it (``blob_ids``), so its eol and clean-filter
  attributes and its mode do not. A capture whose import read or listed what
  the digest cannot cover (what git ignores, or what lies outside the
  repository and the places ``import_reads`` leaves out) is refused;
- of ``backend.lock`` (``lock_inputs``): every name it locks, and the entries
  of each counted distribution: the workspace's own projects (an ``editable`` or
  ``virtual`` source) and each installed distribution the import ran a module
  of, opened a file of, read metadata other than ``entry_points.txt`` of, owns a
  ``.pth`` file in a site directory or holds a file in a library directory the
  import listed itself (``input_distributions``, counted by the oracle). An entry
  counts without its requested specifiers (``metadata``) and without the
  ``url``, ``size`` and ``upload-time`` of its artifacts, so a bump of a
  distribution the import never touched leaves the table fresh;
- ``app``, ``package`` and the ``[backend.capture] env`` names and values;
- the capture interpreter's ``major.minor`` version, read from its
  ``pyvenv.cfg`` without starting it;
- `SCHEMA`, this tool's version of the table.

The analysis computes the digest again whenever those inputs change, from the
work tree; ``capture --if-stale`` computes it from the index (``Index``). A missing
table, a table whose digest differs, and a capture file git does not track for
the docs check all give no routes and a ``routes_capture_stale`` limitation that
says why: every route reference is then ``not_checked``, and no list of
unmatched routes or calls is confirmed. A fresh table is the backend side of
route matching and of the docs check. Its library routes (a handler outside the
repository) are never backend-only.
"""

from __future__ import annotations

import configparser
import dataclasses
import fnmatch
import functools
import hashlib
import importlib.machinery
import inspect
import json
import posixpath
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, override

from stack_intel import fact_store, library_capture, problems, toolchain_pins
from stack_intel.backend_model import (
    NO_INCLUDE_MODEL,
    CapturedEndpoint,
    IncludeModel,
    Library,
    LiveRoute,
)
from stack_intel.config import BackendConfig, CaptureConfig
from stack_intel.library_capture import AppRoute, AppRoutes, CaptureFormatError, LibraryCapture
from stack_intel.problems import Problem

# Part of the digest: a change to what the table records or how it is read makes every older table stale.
SCHEMA = 8
STAGE = "captured routes"
FIX = "run stack-intel capture"


def missing_fix(capture_file: str) -> str:
    return f"run stack-intel capture and commit {capture_file}"


def untracked_fix(capture_file: str) -> str:
    return f"run git add {capture_file}"


def ignored_fix(capture_file: str) -> str:
    return f"remove the ignore rule for {capture_file}, or run git add -f {capture_file}"


def untracked_reason(capture_file: str, files: AbstractSet[str]) -> tuple[str, str]:
    """Why git does not track the capture file and what makes it tracked. ``files``: the git-visible
    paths, which leave out an ignored file, so telling the two apart costs no git call.
    """
    if capture_file in files:
        return f"the route capture {capture_file} is not tracked by git", untracked_fix(capture_file)
    return f"the route capture {capture_file} is ignored by git, so it is not tracked", ignored_fix(capture_file)


def is_absent_table(limitation: Mapping[str, Any], capture_file: str) -> bool:
    """Whether ``limitation`` says there is no table a checkout of the commit holds: the capture file is
    missing, has no table, or git does not track it (ignored or not). A stale table is not absent.
    """
    return limitation.get("kind") == problems.ROUTES_CAPTURE_STALE and limitation.get("fix") in (
        missing_fix(capture_file),
        untracked_fix(capture_file),
        ignored_fix(capture_file),
    )


class InputsUnknown(Exception):
    """The digest cannot be computed; the message says why."""


def pyvenv_candidates(python: str) -> tuple[str, str]:
    """Where an interpreter's ``pyvenv.cfg`` may be, beside it or one directory up (PEP 405),
    as repository-relative paths.
    """
    directory = PurePosixPath(python).parent
    return (str(directory / "pyvenv.cfg"), str(directory.parent / "pyvenv.cfg"))


def interpreter_version(python: Path) -> str:
    """The ``major.minor`` version a virtual environment's ``pyvenv.cfg`` records. uv writes
    ``version_info``, ``venv`` writes ``version``; both reduce to the same text, so a capture
    made with one tool is fresh for the other.
    """
    for path in (python.parent / "pyvenv.cfg", python.parent.parent / "pyvenv.cfg"):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError) as exc:
            raise InputsUnknown(f"{path} cannot be read ({type(exc).__name__})") from exc
        values = {}
        for line in text.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
        version = values.get("version_info") or values.get("version")
        parts = (version or "").split(".")
        if len(parts) < 2 or not all(part.isdigit() for part in parts[:2]):
            raise InputsUnknown(f"{path} records no Python version")
        return ".".join(parts[:2])
    raise InputsUnknown(
        f"{python} has no pyvenv.cfg, so its version cannot be read without starting it; "
        "set [backend.capture] python to a virtual environment's interpreter"
    )


def _package_path(backend: BackendConfig) -> str:
    """``backend.root``/the package's directory: ``[backend] package``, else the top of ``app``'s module."""
    package = backend.package or backend.app.partition(":")[0].split(".")[0]
    return posixpath.normpath(posixpath.join(backend.root, *package.split(".")))


# What the import system loads as a module: source, sourceless bytecode and extension modules.
MODULE_SUFFIXES = (".py", ".pyc", *importlib.machinery.EXTENSION_SUFFIXES)


def is_module_file(rel: str) -> bool:
    return rel.endswith(MODULE_SUFFIXES) and "__pycache__" not in rel.split("/")


def _in_package(rel: str, backend: BackendConfig) -> bool:
    package = _package_path(backend)
    return is_module_file(rel) and (rel.startswith(package + "/") or posixpath.splitext(rel)[0] == package)


def package_modules(backend: BackendConfig, visible: AbstractSet[str]) -> list[str]:
    """The git-visible module files of the backend package, sorted: those under its directory, or the
    module file itself. The digest reads their names, so a module added or removed makes the table
    stale; their content counts only for the modules the import read.
    """
    package = _package_path(backend)
    inside = sorted(rel for rel in visible if is_module_file(rel) and rel.startswith(package + "/"))
    return inside or sorted(rel for rel in visible if is_module_file(rel) and posixpath.splitext(rel)[0] == package)


def module_dirs(backend: BackendConfig, read: Iterable[str]) -> list[str]:
    """The directories whose module names the digest reads besides the package's: the import root and
    each directory the import read a module from (a sibling package, one on ``PYTHONPATH``), where a
    module added later (an optional import, one shadowing a library) would be found.
    """
    package = _package_path(backend)
    found = {posixpath.normpath(backend.root), *(posixpath.dirname(rel) or "." for rel in read if is_module_file(rel))}
    return sorted(d for d in found if d != package and not d.startswith(package + "/"))


def module_names(files: AbstractSet[str], dirs: Sequence[str]) -> list[str]:
    """What each of ``dirs`` holds that the import system could load: module files, and directories
    whose name is an identifier (a namespace package needs no ``__init__.py``), as ``dir/``.
    """
    wanted = set(dirs)
    found: set[str] = set()
    for rel in files:
        parts = rel.split("/")
        for depth in range(len(parts)):
            directory = "/".join(parts[:depth]) or "."
            if directory not in wanted:
                continue
            name, prefix = parts[depth], "" if directory == "." else directory + "/"
            if depth == len(parts) - 1:
                if is_module_file(rel):
                    found.add(rel)
            elif name.isidentifier() and name != "__pycache__":
                found.add(f"{prefix}{name}/")
    return sorted(found)


def named_paths(backend: BackendConfig, files: AbstractSet[str], read: Iterable[str]) -> list[str]:
    """Every path the digest reads by name: the package's modules and ``module_names`` of ``module_dirs``."""
    return sorted({*package_modules(backend, files), *module_names(files, module_dirs(backend, read))})


@dataclass(frozen=True)
class Recorded:
    """What else the import read that a table's digest covers (``input_files``, ``input_dirs`` with
    ``input_module_dirs``, those of them listed only to discover modules, ``entry_points``, and
    ``input_distributions``, the installed distributions whose lock entries count).
    """

    files: tuple[str, ...] = ()
    dirs: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    module_dirs: tuple[str, ...] = ()
    distributions: tuple[str, ...] = ()

    @property
    def project_files(self) -> tuple[str, ...]:
        """Every file a recorded project's metadata may come from, whether it exists or not."""
        return tuple(rel for project in self.projects for rel in metadata_sources(project))

    @classmethod
    def of(cls, table: AppRoutes) -> Recorded:
        return cls(
            tuple(table.get("input_files", ())),
            tuple(table.get("input_dirs", ())),
            tuple(table.get("entry_points", ())),
            tuple(table.get("input_module_dirs", ())),
            tuple(table.get("input_distributions", ())),
        )


def _under(rel: str, directory: str) -> bool:
    return directory == "." or rel.startswith(directory + "/")


def is_input(rel: str, backend: BackendConfig, recorded: Recorded = Recorded()) -> bool:
    """Whether a change to ``rel`` can make the table stale or replace it: a module file of the
    package, a file the table records reading or in a directory it records listing, or the capture file.
    Not the lock: a lock change that matters makes the table stale, and one that does not leaves it fresh.
    """
    capture = backend.capture
    return (
        _in_package(rel, backend)
        or rel in recorded.files
        or rel in recorded.project_files
        or any(_under(rel, directory) for directory in recorded.dirs)
        or (capture is not None and rel == capture.file)
    )


def recorded_inputs(repo_root: Path, backend: BackendConfig) -> Recorded:
    """What the committed table records reading; nothing when there is no readable table."""
    capture = backend.capture
    if capture is None:
        return Recorded()
    path = repo_root / capture.file
    try:
        stat = path.stat()
    except OSError:
        return Recorded()
    return _recorded_inputs(path, repo_root, stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=8)
def _recorded_inputs(path: Path, repo_root: Path, _mtime_ns: int, _size: int) -> Recorded:
    try:
        data = library_capture.read(path, repo_root)
    except OSError, UnicodeDecodeError, CaptureFormatError:
        return Recorded()
    return Recorded.of(data["app_routes"]) if "app_routes" in data else Recorded()


# What the operating system, the interpreter and editors leave in a directory: never an input of a listing.
LISTING_JUNK = (
    "__pycache__",
    ".DS_Store",
    "._*",
    "Thumbs.db",
    "desktop.ini",
    ".*.swp",
    ".*.swo",
    ".*.swx",
    "*~",
    ".#*",
    "#*#",
)


def counts_in_listing(name: str, *, is_dir: bool, modules: bool) -> bool:
    """Whether a name a listing returns is an input: not junk, and, in a listing made to discover
    modules (``modules``), one that could be a module or package.
    """
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in LISTING_JUNK):
        return False
    return not modules or inspect.getmodulename(name) is not None or (is_dir and name.isidentifier())


def listings(
    files: AbstractSet[str], dirs: Sequence[str], modules: AbstractSet[str] = frozenset()
) -> dict[str, tuple[str, ...]]:
    """The sorted names each of ``dirs`` holds among ``files`` that count (``counts_in_listing``, with
    ``modules`` the directories listed to discover modules): its files and the directories on the way
    to one.
    """
    names: dict[str, set[str]] = {directory: set() for directory in dirs}
    for rel in files:
        parts = rel.split("/")
        for depth in range(len(parts)):
            directory = "/".join(parts[:depth]) or "."
            name = parts[depth]
            if (
                directory in names
                and name not in names[directory]
                and counts_in_listing(name, is_dir=depth < len(parts) - 1, modules=directory in modules)
            ):
                names[directory].add(name)
    return {directory: tuple(sorted(found)) for directory, found in names.items()}


_ENTRY_POINT_TABLES = ("entry-points", "scripts", "gui-scripts")
_SCRIPT_GROUPS = {"scripts": "console_scripts", "gui-scripts": "gui_scripts"}
_METADATA_SOURCES = ("pyproject.toml", "setup.cfg", "setup.py")


def own_project(backend: BackendConfig, tree: Snapshot) -> str | None:
    """The backend's own project: the nearest directory at or above ``backend.root`` that is a project
    (``entry_point_source``). Its entry points always count, since whether the import finds its installed
    metadata or an ignored ``.egg-info`` left by a build is a matter of the machine.
    """
    directory = posixpath.normpath(backend.root)
    while True:
        if entry_point_source(directory, tree) is not None:
            return directory
        if directory == ".":
            return None
        directory = posixpath.dirname(directory) or "."


def metadata_sources(project: str) -> tuple[str, ...]:
    """The files of the project in the repository directory ``project`` its metadata may come from."""
    return tuple(posixpath.normpath(posixpath.join(project, name)) for name in _METADATA_SOURCES)


EntryPoints = dict[str, dict[str, str]]


@dataclass(frozen=True)
class EntryPointSource:
    """Where the entry points of a repository project come from: ``tables``, the canonical text of what
    its sources declare, where they declare it in a form read here, and ``whole``, the files digested
    whole instead. ``declared``, by group, and ``name`` when they are static ``[project]`` tables, which
    the installed metadata must match.
    """

    tables: str | None
    whole: tuple[str, ...] = ()
    declared: EntryPoints | None = None
    name: str = ""


def entry_point_source(project: str, tree: Snapshot) -> EntryPointSource | None:
    """The entry points of the repository directory ``project`` as ``tree`` holds it; None when it is no
    project: a ``pyproject.toml`` with neither ``[project]`` nor ``[build-system]`` (tool settings of an
    app installed from a requirements file) and no ``setup.cfg`` or ``setup.py``. Static ``[project]``
    tables count, each falling back to Poetry's ``scripts`` and ``plugins`` as poetry-core does; then, for entry points
    listed in ``dynamic``, ``setup.cfg``'s ``[options.entry_points]`` and the whole ``setup.py``; else
    every metadata file whole.
    """
    pyproject_rel, cfg_rel, setup_rel = metadata_sources(project)
    found = tuple(rel for rel in metadata_sources(project) if rel in tree.files)
    if not found:
        return None
    content = tree.read([rel for rel in (pyproject_rel, cfg_rel) if rel in found])
    try:
        pyproject = tomllib.loads(content[pyproject_rel].decode("utf-8")) if pyproject_rel in content else {}
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return EntryPointSource(None, found)
    meta, tool = pyproject.get("project"), pyproject.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if not isinstance(meta, dict) and "build-system" not in pyproject and found == (pyproject_rel,):
        return None
    if isinstance(meta, dict) and set(meta.get("dynamic", ())) & set(_ENTRY_POINT_TABLES):
        if found == (pyproject_rel,):
            return EntryPointSource(None, found)
        section = _setup_cfg_entry_points(content[cfg_rel]) if cfg_rel in content else {}
        if section is None:
            return EntryPointSource(None, found)
        return EntryPointSource(_canonical({"setup.cfg": section}), tuple(rel for rel in found if rel == setup_rel))
    declared = meta if isinstance(meta, dict) else {}
    # poetry-core takes each table from [project] where it is declared there, else from [tool.poetry].
    fallback = (
        {"scripts": poetry.get("scripts", {}), "entry-points": poetry.get("plugins", {})}
        if isinstance(poetry, dict)
        else {}
    )
    tables = {name: declared[name] if name in declared else fallback.get(name, {}) for name in _ENTRY_POINT_TABLES}
    if isinstance(meta, dict):
        return EntryPointSource(_canonical({"project": tables}), (), _groups(tables), str(meta.get("name", project)))
    if isinstance(poetry, dict):
        return EntryPointSource(_canonical({"tool.poetry": tables}))
    return EntryPointSource(None, found)


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True)


def _value(text: object) -> str:
    return "".join(str(text).split())


def _groups(tables: Mapping[str, Any]) -> EntryPoints | None:
    """Entry-point tables as ``entry_points.txt`` groups them; None when one is malformed or not a string."""
    named = {_SCRIPT_GROUPS[name]: tables[name] for name in _SCRIPT_GROUPS}
    groups = tables["entry-points"]
    every = [*groups.values(), *named.values()] if isinstance(groups, dict) else [None]
    # Poetry also writes a script as a table (a file script, or one with extras): left unchecked.
    if not all(isinstance(points, dict) and all(isinstance(t, str) for t in points.values()) for points in every):
        return None
    return {
        group: {name: _value(target) for name, target in points.items()}
        for group, points in {**groups, **named}.items()
        if points
    }


class _CaseKept(configparser.ConfigParser):
    @override
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _ini(text: str) -> configparser.ConfigParser | None:
    parser = _CaseKept(interpolation=None, delimiters=("=",))
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    return parser


def _setup_cfg_entry_points(content: bytes) -> EntryPoints | None:
    try:
        parser = _ini(content.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    if parser is None:
        return None
    if not parser.has_section("options.entry_points"):
        return {}
    found: EntryPoints = {}
    for group, lines in parser.items("options.entry_points", raw=True):
        points = dict(line.split("=", 1) for line in lines.splitlines() if "=" in line)
        if points:
            found[group] = {name.strip(): _value(target) for name, target in points.items()}
    return found


def installed_entry_points(text: str) -> EntryPoints | None:
    """The groups of an installed ``entry_points.txt``; None when it does not parse."""
    parser = _ini(text)
    if parser is None:
        return None
    return {
        group: {name: _value(target) for name, target in parser.items(group, raw=True)}
        for group in parser.sections()
        if parser.items(group, raw=True)
    }


def blob_ids(repo_root: Path, rels: Sequence[str]) -> dict[str, str]:
    """The blob id git would store for each of ``rels`` that is a file in the work tree, followed through
    symlinks as the import reads it, after the path's attributes (eol, clean filters, LFS) apply: one
    ``git hash-object`` process. Raises ``InputsUnknown``.
    """
    from stack_intel import git_history

    present = [rel for rel in rels if (repo_root / rel).is_file()]
    if not present:
        return {}
    if odd := [rel for rel in present if "\n" in rel]:
        raise InputsUnknown(f"{odd[0]!r} holds a newline, which git hash-object cannot be given")
    # git C-unquotes a line that starts with a double quote; `./` keeps each path literal.
    paths = "".join(f"./{rel}\n" for rel in present).encode("utf-8", "surrogateescape")
    code, out = git_history.git_bytes(repo_root, "hash-object", "--stdin-paths", stdin=paths)
    ids = out.decode("ascii", "replace").split()
    if code != 0 or len(ids) != len(present):
        raise InputsUnknown("git hash-object could not hash the work tree's inputs")
    return dict(zip(present, ids, strict=True))


class Snapshot:
    """The files a digest reads: those of the work tree git lists (``WorkTree``) or the staged ones (``Index``),
    each by the blob id git stores for it, so a clean file has the same id on both sides and in a clone.
    """

    repo_root: Path
    files: frozenset[str]

    def ids(self, rels: Sequence[str]) -> dict[str, str]:
        """The blob id of each of ``rels`` this snapshot holds. Raises ``InputsUnknown``."""
        raise NotImplementedError

    def read(self, rels: Sequence[str]) -> dict[str, bytes]:
        """The content of each of ``rels`` this snapshot holds. Raises ``InputsUnknown``."""
        raise NotImplementedError

    def untracked(self, rels: Sequence[str]) -> frozenset[str]:  # noqa: ARG002 -- the overrides read them
        """Which of ``rels`` git does not track."""
        return frozenset()

    def blob(self, rel: str, blob: str) -> bytes:
        """The content of ``rel``, whose blob id ``ids`` gave as ``blob``. Raises ``InputsUnknown`` when it
        cannot be read, or no longer has that id.
        """
        raise NotImplementedError


class WorkTree(Snapshot):
    def __init__(self, repo_root: Path, files: AbstractSet[str]) -> None:
        self.repo_root = repo_root
        self.files = frozenset(files)

    @override
    def ids(self, rels: Sequence[str]) -> dict[str, str]:
        return blob_ids(self.repo_root, rels)

    @override
    def read(self, rels: Sequence[str]) -> dict[str, bytes]:
        found: dict[str, bytes] = {}
        for rel in rels:
            try:
                found[rel] = (self.repo_root / rel).read_bytes()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise InputsUnknown(f"{rel} cannot be read ({type(exc).__name__})") from exc
        return found

    @override
    def blob(self, rel: str, blob: str) -> bytes:
        from stack_intel import git_history

        data = self.read([rel]).get(rel)
        if data is None:
            raise InputsUnknown(f"{rel} cannot be read (there is no such file)")
        # Hashed as git hashes the path, its attributes applied, so the id compares with `ids`.
        code, out = git_history.git_bytes(self.repo_root, "hash-object", f"--path={rel}", "--stdin", stdin=data)
        if code != 0 or out.decode("ascii", "replace").strip() != blob:
            raise InputsUnknown(f"{rel} changed while it was read; run again")
        return data

    @override
    def untracked(self, rels: Sequence[str]) -> frozenset[str]:
        from stack_intel import git_history

        code, out = git_history.git_bytes(self.repo_root, "ls-files", "-z", "--", *rels)
        tracked = {item.decode("utf-8", "surrogateescape") for item in out.split(b"\0") if item}
        return frozenset(rel for rel in rels if rel not in tracked) if code == 0 else frozenset()


class Index(Snapshot):
    """The staged files of the repository (not of its submodules: ``gitlinks``), by the blob ids
    ``git ls-files -s`` gives.
    """

    def __init__(self, repo_root: Path) -> None:
        from stack_intel import git_history

        self.repo_root = repo_root
        code, out = git_history.git_bytes(repo_root, "ls-files", "-s", "-z")
        if code != 0:
            raise InputsUnknown("git could not list the index")
        blobs: dict[str, str] = {}
        gitlinks: set[str] = set()
        self.links: set[str] = set()
        self.unmerged: set[str] = set()
        for record in out.split(b"\0"):
            meta, _, name = record.partition(b"\t")
            if not name:
                continue
            mode, blob, stage = meta.decode("ascii").split(" ")
            rel = name.decode("utf-8", "surrogateescape")
            if mode == "160000":
                gitlinks.add(rel)
                continue
            blobs[rel] = blob
            if mode == "120000":
                self.links.add(rel)
            if stage != "0":
                self.unmerged.add(rel)
        self.blobs = blobs
        self.files = frozenset(blobs)
        self.gitlinks = frozenset(gitlinks)

    def submodule_of(self, rel: str) -> str | None:
        return next((link for link in sorted(self.gitlinks) if rel.startswith(link + "/")), None)

    def _staged(self, rels: Sequence[str]) -> list[str]:
        staged = [rel for rel in rels if rel in self.files]
        for rel in staged:
            if rel in self.links:
                raise InputsUnknown(f"{rel} is a symbolic link, whose target the index does not hold")
            if rel in self.unmerged:
                raise InputsUnknown(f"{rel} is unmerged")
        return staged

    @override
    def ids(self, rels: Sequence[str]) -> dict[str, str]:
        return {rel: self.blobs[rel] for rel in self._staged(rels)}

    @override
    def read(self, rels: Sequence[str]) -> dict[str, bytes]:
        from stack_intel import git_history

        staged = self._staged(rels)
        found = git_history.blob_contents(self.repo_root, "", staged)
        if lost := [rel for rel in staged if rel not in found]:
            raise InputsUnknown(f"git could not read the staged {lost[0]}")
        return found

    @override
    def blob(self, rel: str, blob: str) -> bytes:
        from stack_intel import git_history

        self._staged([rel])
        code, out = git_history.git_bytes(self.repo_root, "cat-file", "blob", blob)
        if code != 0:
            raise InputsUnknown(f"git could not read the staged {rel}")
        return out

    def differing(self, rels: Iterable[str]) -> frozenset[str]:
        """Which of ``rels``, staged, the work tree holds otherwise: edited or deleted. A change of mode
        alone is not one.
        """
        staged = sorted({rel for rel in rels if rel in self.blobs})
        work = blob_ids(self.repo_root, staged)
        return frozenset(rel for rel in staged if work.get(rel) != self.blobs[rel])


_DYNAMIC = "(dynamic)"
# What an artifact entry holds that says where it was fetched from, not what it is.
_ARTIFACT_PLACE = ("url", "size", "upload-time")


@dataclass(frozen=True)
class LockInputs:
    """What the digest reads of a lock: ``names``, every name it locks (normalized, whatever the markers
    or group), ``members``, the workspace's own projects (an ``editable`` or ``virtual`` source), and for
    each name the versions of its entries ("" for one without a version) with ``hashes``, a hash of the
    entries without what does not change what is installed (``_projection``).
    """

    names: tuple[str, ...]
    members: tuple[str, ...]
    versions: dict[str, tuple[str, ...]]
    hashes: dict[str, str]

    def entry(self, name: str, digits: int = 16) -> str:
        """The name's entries as ``input_parts`` records them: their versions and the hash, or ``absent``."""
        if name not in self.hashes:
            return "absent"
        return f"{self.versions_text(name)} {self.hashes[name][:digits]}"

    def versions_text(self, name: str, separator: str = ", ") -> str:
        return separator.join(version or _DYNAMIC for version in self.versions[name])


LOCK_INPUTS = fact_store.Fact("app_routes.lock_inputs", LockInputs)


def _projection(package: Mapping[str, Any]) -> dict[str, Any]:
    """A ``[[package]]`` table without its requested specifiers and where its artifacts were fetched from.
    The version, the source (a git commit, a url, an editable path), the artifact hashes, the dependency
    edges with their markers and extras, and any field a later uv adds all count. An artifact without a
    hash keeps its url, which is then all that says what it is.
    """
    kept = {key: value for key, value in package.items() if key != "metadata"}

    def artifact(value: object) -> object:
        if not isinstance(value, dict):
            return value
        place = _ARTIFACT_PLACE if "hash" in value else tuple(k for k in _ARTIFACT_PLACE if k != "url")
        return {k: v for k, v in value.items() if k not in place}

    if "sdist" in kept:
        kept["sdist"] = artifact(kept["sdist"])
    if isinstance(kept.get("wheels"), list):
        kept["wheels"] = [artifact(wheel) for wheel in kept["wheels"]]
    return kept


def lock_inputs(data: bytes, where: str) -> LockInputs:
    """``LockInputs`` of a ``uv.lock``'s bytes. Raises ``InputsUnknown`` when it does not parse."""
    try:
        packages = toolchain_pins.lock_packages(data, where)
    except toolchain_pins.PinError as exc:
        raise InputsUnknown(str(exc)) from exc
    members: list[str] = []
    versions: dict[str, tuple[str, ...]] = {}
    hashes: dict[str, str] = {}
    for name, entries in sorted(packages.items()):
        sources = [entry.get("source") for entry in entries]
        if any(isinstance(source, dict) and ("editable" in source or "virtual" in source) for source in sources):
            members.append(name)
        found = {entry.get("version") for entry in entries}
        versions[name] = tuple(sorted(v if isinstance(v, str) else "" for v in found))
        projected = sorted(json.dumps(_projection(entry), sort_keys=True, default=str) for entry in entries)
        hashes[name] = hashlib.sha256(json.dumps(projected).encode(), usedforsecurity=False).hexdigest()
    return LockInputs(tuple(sorted(packages)), tuple(members), versions, hashes)


def locked(tree: Snapshot, lock: str, blob: str | None = None) -> LockInputs:
    """``lock_inputs`` of the lock ``lock`` as ``tree`` holds it, kept in the fact store by ``blob``, its blob
    id (``tree.ids``), so a run that finds the row reads no byte of it. Raises ``InputsUnknown``.
    """
    if blob is None:
        blob = tree.ids([lock]).get(lock)
    if blob is None:
        raise InputsUnknown(f"{lock} cannot be read as a lock (there is no such file)")
    store = fact_store.shared(tree.repo_root)
    found = LOCK_INPUTS.load(store, blob)
    if found is None:
        found = lock_inputs(tree.blob(lock, blob), lock)
        LOCK_INPUTS.save(store, blob, found)
    return found


@dataclass(frozen=True)
class Inputs:
    """``digest``, of everything that can change the table; ``ids``, the blob id of each file it reads
    whole and ``name`` for each other path it reads by name (``named_paths``); and ``parts``, what else it is built
    from (``schema``, ``app``, ``package``, ``python``, ``env:NAME`` by a hash of the value,
    ``listing:DIR`` by the names joined with ``/``, ``entry points:PROJECT`` by a hash of the tables,
    ``lock``, the lock's path, ``locked``, the names it locks joined with ``/``, and ``locked:NAME``,
    each counted distribution's entries by ``LockInputs.entry``), so that a stale table can say what
    changed (``what_changed``).
    """

    digest: str
    ids: dict[str, str]
    parts: dict[str, str]


def inputs_digest(
    backend: BackendConfig, capture: CaptureConfig, python: Path, tree: Snapshot, recorded: Recorded = Recorded()
) -> Inputs:
    """What can change the table, with ``python`` as the capture interpreter, the files read from ``tree``
    and ``recorded`` what else the import read. Raises ``InputsUnknown``.
    """
    digest = hashlib.sha256(usedforsecurity=False)

    def add(*parts: str | bytes) -> None:
        for part in parts:
            data = part if isinstance(part, bytes) else part.encode("utf-8", "surrogateescape")
            digest.update(f"{len(data)}:".encode())
            digest.update(data)

    modules = named_paths(backend, tree.files, recorded.files)
    for rel in recorded.files:
        if rel not in tree.files:
            raise InputsUnknown(f"{rel}, which the import read, is no longer a file git lists")
    own = own_project(backend, tree)
    sources: dict[str, EntryPointSource] = {}
    for project in sorted({*recorded.projects, *([own] if own is not None else [])}):
        found = tuple(rel for rel in metadata_sources(project) if rel in tree.files)
        if not found:
            raise InputsUnknown(
                f"the installed project {project}, whose metadata the import read, has no file git lists"
            )
        # A project the import read the metadata of, though its sources no longer make one.
        sources[project] = entry_point_source(project, tree) or EntryPointSource(None, found)
    whole = [rel for source in sources.values() for rel in source.whole]
    ids = tree.ids([*([backend.lock] if backend.lock is not None else []), *recorded.files, *whole])
    if lost := [rel for rel in (*recorded.files, *whole) if rel not in ids]:
        raise InputsUnknown(f"{lost[0]} is listed by git but does not exist")

    python_version = interpreter_version(python)
    parts = {"schema": str(SCHEMA), "app": backend.app, "package": backend.package or "", "python": python_version}
    add("schema", str(SCHEMA), "app", backend.app, "package", backend.package or "")
    for name, value in capture.env:
        add("env", name, value)
        parts[f"env:{name}"] = _short_hash(value)
    add("python", python_version)
    if backend.lock is not None:
        locks = locked(tree, backend.lock, ids.get(backend.lock))
        add("lock", backend.lock)
        add("locked", *locks.names)
        parts["lock"] = backend.lock
        parts["locked"] = "/".join(locks.names)
        for name in sorted({*locks.members, *recorded.distributions}):
            add("locked entry", name, locks.entry(name, digits=64))
            parts[f"locked:{name}"] = locks.entry(name)
    add("modules", *modules)
    for rel in recorded.files:
        add("read", rel, ids[rel])
    for directory, names in listings(tree.files, recorded.dirs, set(recorded.module_dirs)).items():
        add("listing", directory, *names)
        parts[f"listing:{directory}"] = "/".join(names)
    for project, source in sources.items():
        if source.tables is not None:
            add("entry points", project, source.tables)
            parts[f"entry points:{project}"] = _short_hash(source.tables)
        for rel in source.whole:
            add("metadata", rel, ids[rel])
    # A module the import did not read counts by its name alone, so the stale reason can say it came or went.
    named = {rel: "name" for rel in modules if rel not in ids}
    read = {rel: blob for rel, blob in ids.items() if rel != backend.lock or rel in recorded.files}
    return Inputs(digest.hexdigest(), dict(sorted({**read, **named}.items())), dict(sorted(parts.items())))


def _short_hash(text: str) -> str:
    # A hash, not the value: an env value may be a token.
    return hashlib.sha256(text.encode("utf-8", "surrogateescape"), usedforsecurity=False).hexdigest()[:16]


_PART_LABELS = {"schema": "the table's schema", "app": "app", "package": "package", "python": "the interpreter"}


def what_changed(table: AppRoutes, now: Inputs, tree: Snapshot) -> str:
    """What differs between the inputs ``table`` was captured from and ``now``, as the user knows it. A
    new schema is all it says then: the rest of an older table is recorded differently, if at all.
    """
    if (old_schema := _schema_of(table)) != now.parts["schema"]:
        return f"the table's schema changed ({old_schema} -> {now.parts['schema']})"
    causes: list[str] = []
    if files := changed_inputs(table.get("input_ids", {}), now.ids, tree):
        causes.append(f"{files} changed")
    before = table.get("input_parts", {})
    lock = now.parts.get("lock") or before.get("lock", "the lock")
    entries: list[str] = []
    for key in sorted({*before, *now.parts}):
        old, new = before.get(key), now.parts.get(key)
        if old == new:
            continue
        kind, _, name = key.partition(":")
        if kind == "listing":
            causes.append(f"the names in {name}/ changed ({', '.join(_moved(old, new))})")
        elif key == "lock":
            causes.append(f"the lock changed ({old or 'none'} -> {new or 'none'})")
        elif key == "locked":
            causes.append(f"{lock}: the distributions it locks changed ({', '.join(_moved(old, new))})")
        elif kind == "locked":
            entries.append(_locked_change(lock, name, old, new))
        elif kind == "env":
            state = "was added" if old is None else "was removed" if new is None else "changed"
            causes.append(f"the capture env {name} {state}")
        elif kind == "entry points":
            causes.append(f"the entry points of {name} changed")
        else:
            causes.append(f"{_PART_LABELS.get(kind, kind)} changed ({old or 'none'} -> {new or 'none'})")
    if entries:
        causes.append(", ".join(entries[:3]) + (f" and {len(entries) - 3} more" if len(entries) > 3 else ""))
    return "; ".join(causes) or "the code, lock, config or interpreter changed"


def _moved(old: str | None, new: str | None) -> list[str]:
    """The names added to and removed from a ``/``-joined list."""
    was, is_ = set((old or "").split("/")) - {""}, set((new or "").split("/")) - {""}
    return [f"+{n}" for n in sorted(is_ - was)] + [f"-{n}" for n in sorted(was - is_)]


def _locked_change(lock: str, name: str, old: str | None, new: str | None) -> str:
    """How the entries of ``name`` changed, from two ``LockInputs.entry`` texts (None: not counted then)."""
    if new in (None, "absent"):
        return f"{lock} no longer locks {name}"
    if old in (None, "absent"):
        return f"{lock}: {name} {new.rpartition(' ')[0]} is now locked"
    was, is_ = old.rpartition(" ")[0], new.rpartition(" ")[0]
    if was != is_:
        return f"{lock}: {name} {was} -> {is_}"
    return f"{lock}: {name} {was} changed its source, artifacts or dependencies"


def _schema_of(table: AppRoutes) -> str:
    """The schema a table was written with: recorded since 6, and told by the keys it added before."""
    if "input_parts" in table:
        return table["input_parts"].get("schema", "?")
    added = (("input_module_dirs", 5), ("input_ids", 4), ("input_dirs", 3), ("input_files", 2))
    return str(next((schema for key, schema in added if key in table), 1))


def changed_inputs(before: Mapping[str, str], now: Mapping[str, str], tree: Snapshot) -> str:
    """The files whose blob id differs between ``before`` and ``now``: the first three, then how many more."""
    changed = sorted(rel for rel in {*before, *now} if before.get(rel) != now.get(rel))
    shown = changed[:3]
    untracked = tree.untracked([rel for rel in shown if rel in now]) if shown else frozenset()
    named = [
        f"{rel} (untracked)" if rel in untracked else f"{rel} (removed)" if rel not in now else rel for rel in shown
    ]
    more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
    return ", ".join(named) + more


# The operating system's own files (a platform version, the MIME types table, the time zones) are the machine's.
SYSTEM_DIRS = ("/etc", "/private/etc", "/System", "/usr/share", "/usr/lib", "/dev")
_METADATA_DIRS = (".dist-info", ".egg-info")


@dataclass(frozen=True)
class ImportReads:
    """What the import read that the digest covers, as repository paths: ``files``, git-visible files
    with the sha256 the oracle saw when it first read each; ``dirs``, the directories it listed, and
    ``module_dirs``, those it listed only to discover modules;
    ``projects``, the directory of each repository project whose installed metadata it read, and
    ``installed``, the entry points each copy of that metadata holds (empty without an
    ``entry_points.txt``, None when it does not parse). ``refused``: what the digest cannot cover, as the
    user knows it. ``distributions``: the installed distributions whose lock entries count, with their
    installed versions, as the oracle counted them.
    """

    files: dict[str, str | None]
    dirs: tuple[str, ...]
    projects: tuple[str, ...]
    refused: tuple[str, ...]
    module_dirs: tuple[str, ...] = ()
    installed: Mapping[str, tuple[EntryPoints | None, ...]] = dataclasses.field(default_factory=dict)
    distributions: Mapping[str, str] = dataclasses.field(default_factory=dict)


def import_reads(
    repo_root: Path,
    reads: Mapping[str, Any],
    visible: AbstractSet[str],
    ignored: Callable[[Iterable[str]], AbstractSet[str]],
) -> ImportReads:
    """Sorts the oracle's ``reads``. Whether a path is the repository's is told by its realpath, so a
    link in the repository to a file outside is outside; one inside an interpreter directory that lies
    in the repository (a project's ``.venv``) is the interpreter's. Outside the repository, only the
    interpreter's library directories, the private directories and the operating system's are not
    inputs, whether the path as opened or its realpath lies in one. A listed repository directory
    holding a name git ignores (``ignored`` answers which) is refused, since the digest of its listing
    cannot see that name come or go; ``__pycache__``, which Python writes, is not one.
    """
    root = PurePosixPath(repo_root.resolve())
    excluded = [PurePosixPath(p) for p in (*reads["libraries"], *reads["private"], *SYSTEM_DIRS)]
    interpreters = [PurePosixPath(p) for p in reads["interpreters"] if PurePosixPath(p).is_relative_to(root)]
    files: dict[str, str | None] = {}
    dirs: set[str] = set()
    installed: dict[str, list[EntryPoints | None]] = {}
    refused: list[str] = []

    def repository_path(real: PurePosixPath, opened: PurePosixPath, what: str) -> str | None:
        if real.is_relative_to(root):
            if any(real.is_relative_to(base) for base in interpreters):
                return None
            return real.relative_to(root).as_posix() or "."
        if not any(path.is_relative_to(base) for path in (opened, real) for base in excluded):
            link = "" if opened == real else f", a link to {real}"
            refused.append(f"{opened} ({what}{link}, outside the repository)")
        return None

    for item in reads["files"]:
        rel = repository_path(PurePosixPath(item["path"]), PurePosixPath(item["opened"]), "read")
        # The root project's own metadata (an .egg-info) records what the lock pins.
        if rel is None or any(part.endswith(_METADATA_DIRS) for part in rel.split("/")[:-1]):
            continue
        if rel in visible:
            files[rel] = item["sha256"]
        else:
            refused.append(f"{rel} (git ignores it)")
    unlisted: list[str] = []
    generic: set[str] = set()
    for item in reads["dirs"]:
        rel = repository_path(PurePosixPath(item["path"]), PurePosixPath(item["opened"]), "listed")
        if rel is None:
            continue
        dirs.add(rel)
        modules = bool(item.get("discovery"))
        if not modules:
            generic.add(rel)
        held = set(listings(visible, [rel])[rel])
        for name in item.get("names") or ():
            is_dir = (Path(item["path"]) / name).is_dir()
            if name not in held and counts_in_listing(name, is_dir=is_dir, modules=modules):
                # A trailing slash asks git about a directory pattern (`build/`).
                unlisted.append((name if rel == "." else f"{rel}/{name}") + ("/" if is_dir else ""))
    refused += [
        f"{path.rstrip('/')} (in a listed directory, and git ignores it; move it out or stop ignoring it)"
        for path in sorted(ignored(unlisted))
    ]
    # A project outside the repository is installed code like any other: the lock pins it.
    for item in reads["projects"]:
        project = PurePosixPath(item["path"])
        if project.is_relative_to(root):
            rel = project.relative_to(root).as_posix()
            if any(source in visible for source in metadata_sources(rel)):
                text = item["entry_points"]
                installed.setdefault(rel, []).append({} if text is None else installed_entry_points(text))
            else:
                refused.append(f"{rel}/ (an installed project whose metadata files git does not list)")
    return ImportReads(
        files,
        tuple(sorted(dirs)),
        tuple(sorted(installed)),
        tuple(dict.fromkeys(refused)),
        tuple(sorted(dirs - generic)),
        {rel: tuple(found) for rel, found in sorted(installed.items())},
        dict(sorted(reads["distributions"].items())),
    )


@dataclass(frozen=True)
class CapturedApp:
    """The route side of a captured app: what `route_map.build_routes` and the docs check read of a
    `BackendModel`. ``stale`` says why there are no routes; None when the table is fresh.
    """

    app_id: str
    redirect_slashes: bool
    routes: tuple[LiveRoute, ...]
    limitations: tuple[Problem, ...]
    stale: str | None = None
    include_model: IncludeModel = NO_INCLUDE_MODEL
    unmounted_routes: tuple[LiveRoute, ...] = ()
    diagnostics: tuple[Problem, ...] = ()
    starlette: tuple[str, ...] = ()


def stale_limitation(reason: str, fix: str = FIX) -> Problem:
    # No file: the docs check drops a problem of an untracked file, and this one must never be dropped.
    return problems.limitation(
        problems.ROUTES_CAPTURE_STALE, stage=STAGE, file=None, line=None, message=f"{reason}: {fix}", fix=fix
    )


def stale(backend: BackendConfig, reason: str, fix: str = FIX) -> CapturedApp:
    return CapturedApp(
        backend.app,
        redirect_slashes=True,
        routes=(),
        limitations=(stale_limitation(reason, fix),),
        stale=f"{reason}: {fix}",
    )


def _library(route: AppRoute, versions: dict[str, str]) -> Library:
    if "library" in route:
        where = route["library"]
        return Library(where["dist"], versions.get(where["dist"], ""), where["file"], where["line"])
    # Outside the repository and in no installed distribution: the handler's module is all that is known.
    return Library("no distribution", "", route["handler"].partition(":")[0], 1)


def _live_routes(table: AppRoutes, versions: dict[str, str], capture_file: str) -> tuple[LiveRoute, ...]:
    routes: list[LiveRoute] = []
    for order, route in enumerate(table["routes"]):
        file, line = route["file"], route["line"]
        inside = file is not None and line is not None
        library = None if inside else _library(route, versions)
        # A handler outside the repository is located at the capture file, the place that records it.
        where, at = (file, line) if file is not None and line is not None else (capture_file, 1)
        routes.append(
            LiveRoute(
                method=route["method"],
                path=route["path"],
                kind="websocket" if route["method"] == "WS" else "http",
                handler=route["name"],
                handler_id=route["handler"],
                file=where,
                line=at,
                registered_file=where,
                registered_line=at,
                chain=(),
                mount="static",
                layers=(),
                order=order,
                endpoint=CapturedEndpoint(route["handler"], library, ()),
            )
        )
    return tuple(routes)


def _mount_limitations(table: AppRoutes) -> tuple[Problem, ...]:
    found: list[Problem] = []
    for mount in table["mounts"]:
        problem = problems.limitation(
            "asgi_mount",
            stage=STAGE,
            file=None,
            line=None,
            message=(
                f"the captured app mounts {mount['app']} at {mount['path'] or '/'}, an application that is not a "
                "FastAPI app; its routes are not in the captured table"
            ),
        )
        found.append(
            dataclasses.replace(
                problem, prefix=mount["path"].rstrip("/"), static_files=mount.get("static_files", False)
            )
        )
    return tuple(found)


@dataclass(frozen=True)
class NoTable:
    """Why the capture file gives no table, and what makes one."""

    reason: str
    fix: str


def read_capture(repo_root: Path, capture: CaptureConfig) -> LibraryCapture | NoTable:
    """The capture file, or why there is no table to read."""
    try:
        data = library_capture.read(repo_root / capture.file, repo_root)
    except FileNotFoundError:
        return NoTable(f"there is no route capture ({capture.file} does not exist)", missing_fix(capture.file))
    except (OSError, UnicodeDecodeError) as exc:
        return NoTable(f"the route capture {capture.file} cannot be read ({type(exc).__name__})", FIX)
    except CaptureFormatError as exc:
        return NoTable(f"the route capture {capture.file} is not valid ({exc})", FIX)
    if "app_routes" not in data:
        return NoTable(f"there is no route capture ({capture.file} has no app_routes)", missing_fix(capture.file))
    return data


def load(repo_root: Path, backend: BackendConfig, tree: Snapshot) -> CapturedApp:
    """The captured routes of the app, or none with the reason when the table is missing or stale
    against ``tree``.
    """
    capture = backend.capture
    if capture is None:
        return stale(backend, 'source = "capture" needs [backend.capture]')
    data = read_capture(repo_root, capture)
    if isinstance(data, NoTable):
        return stale(backend, data.reason, data.fix)
    assert "app_routes" in data
    table = data["app_routes"]
    if not any((repo_root / candidate).is_file() for candidate in pyvenv_candidates(capture.python)):
        return stale(
            backend,
            f"the capture interpreter {capture.python} does not exist here (no pyvenv.cfg beside it), so the "
            "table cannot be shown fresh",
            "run `uv sync` (in CI, before the docs check)",
        )
    try:
        current = inputs_digest(backend, capture, repo_root / capture.python, tree, Recorded.of(table))
        locked_versions = locked(tree, backend.lock).versions if backend.lock else {}
    except InputsUnknown as exc:
        return stale(backend, f"the route capture cannot be shown fresh: {exc}")
    if table["inputs"] != current.digest:
        what = what_changed(table, current, tree)
        return stale(backend, f"the route capture is stale (since {capture.file} was written: {what})")
    versions = data["distributions"]
    return CapturedApp(
        backend.app,
        table["redirect_slashes"],
        _live_routes(table, versions, capture.file),
        _mount_limitations(table),
        include_model=IncludeModel(
            "unknown", versions.get("fastapi"), capture.file, "the routes come from the captured table"
        ),
        starlette=tuple(version for version in locked_versions.get("starlette", ()) if version),
    )


def fingerprint_files(repo_root: Path, backend: BackendConfig, visible: AbstractSet[str]) -> list[str]:
    """Every file whose change can make the table stale, for a cache to watch."""
    capture = backend.capture
    recorded = recorded_inputs(repo_root, backend)
    listed = [rel for rel in visible if any(_under(rel, directory) for directory in recorded.dirs)]
    extras = [
        *([backend.lock] if backend.lock else []),
        *(rel.rstrip("/") for rel in named_paths(backend, visible, recorded.files)),
        *recorded.files,
        *recorded.project_files,
        *listed,
    ]
    if capture is not None:
        extras += [capture.file, *pyvenv_candidates(capture.python)]
    return extras
