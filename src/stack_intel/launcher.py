"""How the lines ``init`` writes run stack-intel: ``uvx [-p N.M] 'stack-intel[locked]@X'``.

``X`` is the release that ran ``init``; its ``locked`` extra pins the dependency
set that release was built and tested with. ``init`` records ``X`` as
``[init] version`` and writes a launcher only when it can stand behind it:

- the running distribution is a release (it has the ``locked`` extra and was
  not installed from a checkout or a git URL, which a ``direct_url.json`` says);
- the repository does not already say how stack-intel runs (``evidence``);
- the launcher starts (``prove``: one ``L --version``, which also fills uv's
  cache, so the hooks work from the first edit).

The line builders give each caller's behaviour when uv is missing, offline
before the first download, or the locked set cannot be installed (a yanked pin,
or the user's own ``UV_CONSTRAINT``): hooks stay silent, git hooks pass with a
note, CI and the MCP server run the same release unlocked.
"""

from __future__ import annotations

import importlib.metadata
import re
import shutil
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import Version

from stack_intel import problems
from stack_intel.config import DEFAULT_LAUNCHER, Config
from stack_intel.file_reads import read_regular_file
from stack_intel.repo_files import RepoFiles
from stack_intel.toolchain_pins import normalized_name

PACKAGE = "stack-intel"
EXTRA = "locked"
# The Python a launcher without `-p` runs: the oldest one the release supports. A backend that
# declares a newer one gets `-p N.M`, so the analyzer can parse its syntax.
BASE_PYTHON = (3, 14)
UPGRADE = f"uvx {PACKAGE}@latest init"

# Every launcher `init` has written: `uvx`, an optional `--offline`, an optional `-p N.M`, then the
# locked or the unlocked spelling of a release. A version starts with a digit, so `stack-intel@latest`
# in a message is not one.
_PATTERN = re.compile(
    r"(?<![\w./-])uvx(?P<offline>[ \t]+--offline)?(?:[ \t]+-p[ \t]+(?P<python>\d+\.\d+))?[ \t]+"
    rf"(?:'{PACKAGE}\[{EXTRA}\]@(?P<locked>\d[^'\s]*)'|{PACKAGE}@(?P<unlocked>\d[\w.!+-]*))"
)
_MISE_FILES = ("mise.toml", ".mise.toml", ".config/mise.toml", ".tool-versions")
_NAMED = re.compile(rf"(?<![\w./-]){PACKAGE}(?![\w/-])")
_REQUIREMENTS_FILE = re.compile(r"(?:^|/)requirements[^/]*\.txt$")


@dataclass(frozen=True)
class Launcher:
    """``uvx [-p python] 'stack-intel[locked]@version'`` and the lines built from it."""

    version: str
    python: str | None = None

    def spelled(self, *, offline: bool = False, locked: bool = True) -> str:
        options = [*(["--offline"] if offline else []), *(["-p", self.python] if self.python else [])]
        package = f"'{PACKAGE}[{EXTRA}]@{self.version}'" if locked else f"{PACKAGE}@{self.version}"
        return " ".join(["uvx", *options, package])

    @property
    def text(self) -> str:
        """``L``: what ``[agents] launcher`` holds."""
        return self.spelled()

    @property
    def offline(self) -> str:
        """``L --offline``: runs only from uv's cache, never downloads."""
        return self.spelled(offline=True)

    @property
    def unlocked(self) -> str:
        """``U``: the same release with current dependencies, for when the locked set cannot be installed."""
        return self.spelled(locked=False)

    @property
    def warm(self) -> str:
        """``WARM``: succeeds when the locked release starts, from the cache or after one download."""
        return f"{self.offline} --version >/dev/null 2>&1 || {self.text} --version >/dev/null 2>&1"

    @property
    def argv(self) -> list[str]:
        return ["uvx", *(["-p", self.python] if self.python else []), f"{PACKAGE}[{EXTRA}]@{self.version}"]

    def hook(self, args: str) -> str:
        """A Claude Code hook (PostToolUse, Stop): silent and exit 0 without uv or before the first download;
        nothing downloads inside a hook."""
        return f"command -v uvx >/dev/null 2>&1 && {self.offline} {args}; exit 0"

    def session_start(self, args: str) -> str:
        """The SessionStart hook: as ``hook``, and on a miss a detached download, so the next hooks run."""
        return (
            f"command -v uvx >/dev/null 2>&1 || exit 0; {self.offline} {args} || "
            f"({self.text} --version </dev/null >/dev/null 2>&1 &); exit 0"
        )

    def mcp(self, args: str = "mcp") -> list[str]:
        """The MCP server's ``sh`` arguments: the locked release from the cache after one download, else the
        unlocked one, since a server that does not start takes the tools from everyone. ``exec`` makes the
        server the process the client holds."""
        return ["-c", f"{self.warm} && exec {self.offline} {args}; exec {self.unlocked} {args}"]

    def git_hook(self, args: str) -> str:
        """A lefthook command: passes with a note when the launcher cannot start, so a uv failure is never
        read as a finding; CI is the gate."""
        return (
            f"{self.warm} || {{ echo 'stack-intel: could not start (no uv, offline before the first download, "
            f"or its locked dependencies cannot be installed: run {UPGRADE}); skipped'; exit 0; }}; "
            f"{self.offline} {args}"
        )

    def ci(self, args: str) -> str:
        """The CI step: the locked release, else the unlocked one with a warning annotation. Only a check
        that cannot start either, or its findings, fail the job."""
        return (
            f"if {self.text} --version >/dev/null 2>&1; then {self.text} {args}; else "
            f'echo "::warning::the locked dependencies of {self.unlocked} cannot be installed, so it runs with '
            f'current ones. Run {UPGRADE} to move to a fixed release."; '
            f"{self.unlocked} {args}; fi"
        )


def parse(text: str) -> Launcher | None:
    """``text`` as a launcher ``init`` writes for ``[agents] launcher``; None when it is not one."""
    match = _PATTERN.fullmatch(text)
    if match is None or match["offline"] or match["locked"] is None:
        return None
    return Launcher(match["locked"], match["python"])


def move(text: str, new: Launcher) -> str:
    """``text`` with every launcher in it moved to ``new``: each keeps its ``--offline`` and its locked or
    unlocked form, and takes ``new``'s version and ``-p``."""

    return _PATTERN.sub(lambda m: new.spelled(offline=bool(m["offline"]), locked=m["locked"] is not None), text)


def without_launchers(text: str) -> str:
    """``text`` with every launcher ``init`` writes taken out, so what is left names stack-intel only when
    something else runs it."""
    return _PATTERN.sub("", text)


def newer(recorded: str, running: str) -> bool:
    """Whether the release ``recorded`` is newer than ``running``: ``init`` only moves a repository up."""
    return Version(recorded) > Version(running)


def running_version() -> str:
    """The version of the running stack-intel. Raises ``importlib.metadata.PackageNotFoundError``."""
    return importlib.metadata.version(PACKAGE)


def release_problem(dist: importlib.metadata.Distribution) -> str | None:
    """Why no line can run the release ``dist`` is, or None when it is a release with the locked extra."""
    version = dist.version
    if dist.read_text("direct_url.json") is not None:
        return (
            f"{PACKAGE} {version} was installed from a checkout or a URL, not from a release, so no line can "
            f"run it; run {UPGRADE}"
        )
    if EXTRA not in (dist.metadata.get_all("Provides-Extra") or []):
        return (
            f"{PACKAGE} {version} was built without the {EXTRA} extra, so its dependencies are not fixed; run {UPGRADE}"
        )
    return None


def python_for(root: Path, config: Config | None) -> str | None:
    """``N.M`` for ``-p`` when the backend's ``.python-version`` names a Python newer than ``BASE_PYTHON``."""
    backend = config.backend if config is not None else None
    if backend is None or backend.python_version_file is None:
        return None
    declared = problems.declared_python_version(root / backend.python_version_file, root)
    if declared is None or declared <= BASE_PYTHON:
        return None
    return f"{declared[0]}.{declared[1]}"


def prove(launcher: Launcher) -> str | None:
    """Run ``L --version`` once; None when it starts, else uv's first error line."""
    if shutil.which("uvx") is None:
        return "uvx is not on PATH (install uv: https://docs.astral.sh/uv/)"
    try:
        out = subprocess.run(
            [*launcher.argv, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
        )
    except OSError as exc:
        return f"uvx could not start ({type(exc).__name__}: {exc})"
    if out.returncode == 0:
        return None
    return _first_error(out.stderr or out.stdout) or f"{launcher.text} --version exited {out.returncode}"


def _first_error(output: str) -> str:
    """uv's first error line; one that ends with a colon (``No solution found when resolving tool
    dependencies:``) is joined with the line that says why."""
    lines = [line.strip(" ×╰─▶│") for line in output.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    if lines[0].endswith(":") and len(lines) > 1:
        return f"{lines[0]} {lines[1]}"
    return lines[0]


@dataclass(frozen=True)
class Evidence:
    """A file that says how stack-intel runs in this repository, other than ``init``'s launcher."""

    rel: str
    what: str


def _text(root: Path, rel: str) -> str | None:
    try:
        return read_regular_file(root / rel, root).decode("utf-8-sig")
    except OSError, UnicodeDecodeError:
        return None


def _names_package(requirement: str) -> bool:
    try:
        return normalized_name(Requirement(requirement).name) == PACKAGE
    except InvalidRequirement:
        return False


def _requirement_lines(text: str) -> Iterator[str]:
    for line in text.splitlines():
        line = line.split(" #", 1)[0].strip()
        if line and not line.startswith(("#", "-")):
            yield line


def _pyproject_requirements(text: str) -> Iterator[object]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return
    project = data.get("project")
    if isinstance(project, dict):
        yield from _list(project.get("dependencies"))
        extras = project.get("optional-dependencies")
        if isinstance(extras, dict):
            for group in extras.values():
                yield from _list(group)
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for group in groups.values():
            yield from _list(group)
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    if isinstance(uv, dict):
        yield from _list(uv.get("dev-dependencies"))


def _list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def evidence(root: Path, files: RepoFiles, config: Config | None) -> list[Evidence]:
    """Each git-visible sign that the repository already runs stack-intel its own way: a pin file, a uv
    project for it, a mise entry, a dependency on it, or an ``[agents] launcher`` not in ``init``'s form."""
    found: list[Evidence] = []
    visible = files.files
    if ".stack-intel/requirements.txt" in visible:
        found.append(Evidence(".stack-intel/requirements.txt", "a requirements file that pins stack-intel"))
    if "tools/stack-intel/pyproject.toml" in visible:
        found.append(Evidence("tools/stack-intel/pyproject.toml", "a uv project that installs stack-intel"))
    for rel in _MISE_FILES:
        if rel in visible and (text := _text(root, rel)) is not None and _NAMED.search(without_launchers(text)):
            found.append(Evidence(rel, "a mise file that names stack-intel"))
    for rel in sorted(visible):
        if rel == ".stack-intel/requirements.txt":
            continue
        if rel == "pyproject.toml" or rel.endswith("/pyproject.toml"):
            text = _text(root, rel)
            requirements = _pyproject_requirements(text) if text is not None else iter(())
            if any(isinstance(r, str) and _names_package(r) for r in requirements):
                found.append(Evidence(rel, "a dependency on stack-intel"))
        elif _REQUIREMENTS_FILE.search(rel):
            text = _text(root, rel)
            if text is not None and any(_names_package(line) for line in _requirement_lines(text)):
                found.append(Evidence(rel, "a requirement on stack-intel"))
    if config is not None and (agents := config.agents) is not None:
        if agents.launcher != DEFAULT_LAUNCHER and parse(agents.launcher) is None:
            found.append(Evidence(config.display, f"[agents] launcher = {agents.launcher!r}"))
    return found


@dataclass(frozen=True)
class Choice:
    """The launcher this run writes, or why it writes none (``reason``), and the notes that explain it."""

    launcher: Launcher | None
    reason: str = ""
    notes: tuple[str, ...] = ()


def choose(root: Path, files: RepoFiles, config: Config | None) -> Choice:
    """The launcher for this repository, proved to start; or None with the reason, when the repository
    runs stack-intel its own way, the running build is not a release, or the launcher does not start."""
    if found := evidence(root, files, config):
        notes = [
            "This repository already says how stack-intel runs, so init wires nothing that starts it:",
            *(f"  {item.rel}: {item.what}" for item in found),
            "Remove that and run init again to switch to init's launcher.",
        ]
        return Choice(None, "the repository runs stack-intel its own way (see Notes)", tuple(notes))
    if (problem := release_problem(importlib.metadata.distribution(PACKAGE))) is not None:
        return Choice(None, problem)
    launcher = Launcher(running_version(), python_for(root, config))
    if (error := prove(launcher)) is not None:
        return Choice(None, f"{launcher.text} does not start: {error}")
    return Choice(launcher)
