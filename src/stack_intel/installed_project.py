"""An installed project as an import root: the ``src`` directory a command imports its app from when the
environment it runs in installs the project, and the names an import may get from outside the repository."""

from __future__ import annotations

import posixpath
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from stack_intel.file_reads import read_regular_file
from stack_intel.toolchain_pins import PinError, lock_packages, normalized_name

# The build backends that, with no setting of their own, ship the package under ``src/`` or fail the build.
_BUILD_BACKENDS = frozenset(
    {"hatchling.build", "setuptools.build_meta", "uv_build", "pdm.backend", "poetry.core.masonry.api"}
    | {"flit_core.buildapi"}
)
_HATCH_DISCOVERY = ("packages", "only-include", "include", "sources", "force-include", "dev-mode-dirs")
# The tables that move what a build ships away from its default, and the keys in each that do (None: any).
_DISCOVERY: tuple[tuple[str, tuple[str, ...] | None], ...] = (
    ("tool.setuptools", ("packages", "package-dir", "py-modules")),
    ("tool.hatch.build", _HATCH_DISCOVERY),
    ("tool.hatch.build.targets.wheel", _HATCH_DISCOVERY),
    ("tool.uv.build-backend", ("module-name", "module-root")),
    ("tool.poetry", ("packages",)),
    ("tool.pdm.build", ("includes", "package-dir")),
    ("tool.flit.module", None),
)
_STDLIB_NAMES = frozenset(map(normalized_name, (*sys.stdlib_module_names, *sys.builtin_module_names)))
_OWN_SOURCES = frozenset({"editable", "virtual"})


@dataclass(frozen=True)
class Checkout:
    """The git-visible ``files`` of the repository at ``root``, with each project's ``pyproject.toml`` and
    installed root read at most once."""

    root: Path
    files: frozenset[str]
    pyprojects: dict[str, dict[str, object] | str] = field(default_factory=dict, compare=False)
    packages: dict[str, tuple[str, str] | str] = field(default_factory=dict, compare=False)

    def read(self, rel: str) -> str | None:
        if rel not in self.files:
            return None
        try:
            return read_regular_file(self.root / rel, self.root).decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None

    def pyproject(self, project: str) -> dict[str, object] | str:
        """The parsed ``pyproject.toml`` of the project at ``project``, or why there is none."""
        if project not in self.pyprojects:
            rel = posixpath.join(project, "pyproject.toml") if project else "pyproject.toml"
            text = self.read(rel)
            if text is None:
                self.pyprojects[project] = f"{project or '.'} has no pyproject.toml"
            else:
                try:
                    self.pyprojects[project] = tomllib.loads(text)
                except tomllib.TOMLDecodeError:
                    self.pyprojects[project] = f"{rel} does not parse"
        return self.pyprojects[project]


@dataclass(frozen=True)
class Env:
    """The Python environment a command runs in, when it installs a project: ``root``, the repository
    directory that project gives the command, else ``why`` not. ``project``: the directory the command must
    run from (a task's, a runner's); None when the caller placed its working directory (an image). ``bin``:
    the venv's ``bin`` directory, from which a command named by path must start; ``on_path``: it is first on
    ``PATH``, so a bare name runs from it."""

    root: str | None
    why: str | None = None
    project: str | None = None
    bin: str | None = None
    on_path: bool = True


def refused(env: Env | None, why: str) -> Env | None:
    return replace(env, root=None, why=why) if env is not None and env.why is None else env


def dotted(data: object, path: str) -> object:
    for key in path.split("."):
        data = data.get(key) if isinstance(data, dict) else None
    return data


def importable_elsewhere(root: Path, files: frozenset[str], directory: str) -> frozenset[str]:
    """The top-level names, normalized, an import may get from elsewhere than the repository: the standard
    library and the packages the nearest ``uv.lock`` at or above ``directory`` installs from an index (its
    own projects are the repository's)."""
    names = set(_STDLIB_NAMES)
    while True:
        rel = posixpath.join(directory, "uv.lock") if directory else "uv.lock"
        if rel in files:
            try:
                packages = lock_packages(read_regular_file(root / rel, root), rel)
            except OSError, PinError:
                packages = None
            if packages is not None:
                names.update(
                    name
                    for name, entries in packages.items()
                    if not any(isinstance(e.get("source"), dict) and e["source"].keys() & _OWN_SOURCES for e in entries)
                )
                break
        if not directory:
            break
        directory = posixpath.dirname(directory)
    return frozenset(names)


def _project_package(checkout: Checkout, project: str) -> tuple[str, str] | str:
    """``(<project>/src, P)`` when building the project at ``project`` ships exactly the package ``src/P``
    and nothing else can be imported as ``P`` instead; else why not."""
    rel = posixpath.join(project, "pyproject.toml") if project else "pyproject.toml"
    data = checkout.pyproject(project)
    if isinstance(data, str):
        return data
    if dotted(data, "build-system.build-backend") not in _BUILD_BACKENDS:
        return f"{rel} names no build backend known to ship src/ by default"
    for path, keys in _DISCOVERY:
        table = dotted(data, path)
        if isinstance(table, dict) and (keys is None or any(key in table for key in keys)):
            key = "" if keys is None else f"{next(key for key in keys if key in table)} in "
            return f"{rel} sets {key}[{path}], which moves what the build ships"
    for name in ("setup.py", "setup.cfg"):
        if (posixpath.join(project, name) if project else name) in checkout.files:
            return f"{rel} has a {name} beside it"
    if dotted(data, "tool.uv.package") is False or dotted(data, "tool.pdm.distribution") is False:
        return f"{rel} says its project is not installed"
    if dotted(data, "tool.uv.workspace") is not None:
        return f"{rel} is a uv workspace root"
    src = posixpath.join(project, "src") if project else "src"
    packages: set[str] = set()
    tops: set[str] = set()
    for path in checkout.files:
        if not path.startswith(f"{src}/"):
            continue
        head, slash, tail = path[len(src) + 1 :].partition("/")
        if not slash and head.endswith(".py"):
            return f"{src}/ holds a module of its own, {head}"
        if tail == "__init__.py":
            packages.add(head)
        if slash and tail.endswith(".py"):
            tops.add(head)
    if len(packages) != 1 or tops - packages:
        return f"{src}/ holds {len(packages | tops)} top-level packages, not one"
    package = packages.pop()
    beside = posixpath.join(project, package) if project else package
    if f"{beside}.py" in checkout.files or any(path.startswith(f"{beside}/") for path in checkout.files):
        return f"{beside} beside {src}/{package} is imported first from {project or '.'}"
    if normalized_name(package) in importable_elsewhere(checkout.root, checkout.files, project):
        return f"{package} is also the name of a standard-library module or a package the lock installs"
    return src, package


def installed_root(
    checkout: Checkout, project: str, lands: Callable[[str], bool] | None = None
) -> tuple[str | None, str | None]:
    """The repository directory, ``<project>/src``, from which a command imports its app when the
    environment it runs in installs the project at ``project`` and its working directory holds no package of
    that name; else None and why not.

    From the directory a server runs in, ``P`` imports through the working directory first (uvicorn's
    ``--app-dir .``, ``sys.path[0]`` of gunicorn and ``python -m``), then through site-packages. When the
    working directory holds no ``P`` and the project installs exactly ``P`` from ``<project>/src``, an
    editable install points there and a non-editable one is a copy built from it; had the build failed, the
    command could not have run. ``lands(P)`` says whether the working directory may hold ``P``; without it,
    the working directory is ``project``, whose ``P`` the project's own conditions already exclude."""
    found = checkout.packages.get(project)
    if found is None:
        found = checkout.packages[project] = _project_package(checkout, project)
    if isinstance(found, str):
        return None, found
    root, package = found
    if lands is not None and lands(package):
        return None, f"its working directory may hold {package}"
    return root, None
