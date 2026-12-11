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
import json
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

from stack_intel import agent_json, problems
from stack_intel.code_paths import is_test_path
from stack_intel.config import DEFAULT_LAUNCHER, Config
from stack_intel.file_reads import read_regular_file
from stack_intel.repo_files import RepoFiles
from stack_intel.toolchain_pins import normalized_name

PACKAGE = "stack-intel"
EXTRA = "locked"
# The Python every launcher asks for with `-p`: the oldest one the release supports, or a newer one the
# backend declares, so the analyzer can parse its syntax. Without `-p`, uvx takes the first interpreter it
# finds, and one older than the release's requires-python makes the tool unresolvable; with it, uv downloads
# a managed Python when none is found (https://docs.astral.sh/uv/concepts/python-versions/).
BASE_PYTHON = (3, 14)
BASE = f"{BASE_PYTHON[0]}.{BASE_PYTHON[1]}"
UPGRADE = f"uvx {PACKAGE}@latest init"
_FALLBACK = f"'stack-intel: the locked release cannot start; serving the unlocked one. Run {UPGRADE}.'"
# The record of the release that set the repository up. A file of its own, not a table of the config: a
# repository that pins an older release would otherwise give that release's parser a key it refuses.
RECORD_REL = ".stack-intel/init.toml"
# The first line of every file ``init`` wholly generates: every launcher in such a file is ``init``'s, on
# whatever line someone's editor or formatter left it.
HEADER = "# Written by stack-intel init"

# Every launcher `init` writes: `uvx`, an optional `--offline`, an optional `-p N.M`, then the locked or the
# unlocked spelling of a release. A version starts with a digit, so `stack-intel@latest` in a message is not
# one, and ends with a letter or digit, so a sentence's period is not part of it. The unlocked spelling is
# `init`'s only on a line that also holds a locked one (a fallback); anywhere else it is someone's own pin.
_VERSION = r"\d(?:[\w.!+-]*\w)?"
_PATTERN = re.compile(
    r"(?<![\w./-])uvx(?P<offline>[ \t]+--offline)?(?:[ \t]+-p[ \t]+(?P<python>\d+\.\d+))?[ \t]+"
    rf"(?:'{PACKAGE}\[{EXTRA}\]@(?P<locked>{_VERSION})'|{PACKAGE}@(?P<unlocked>{_VERSION}))"
)
# A stack-intel release named in a command or a pin: the name (with any extras) followed by a version
# specifier or an `@` version or URL, or the name as the value of uv's `--from`.
_RELEASE_NAMED = re.compile(
    rf"(?<![\w./-]){PACKAGE}(?:\[[^\]\s]*\])?[ \t]*(?:===?|~=|>=|<=|@)[ \t]*['\"]?(?:\d|git\+|https?://|file:)"
    rf"|--from[ \t=]+['\"]?{PACKAGE}(?![\w/-])"
)
_PROSE_SUFFIXES = (".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc")
_MISE_FILES = ("mise.toml", ".mise.toml", ".config/mise.toml", ".tool-versions")
_NAMED = re.compile(rf"(?<![\w./-]){PACKAGE}(?![\w/-])")
_REQUIREMENTS_FILE = re.compile(r"(?:^|/)requirements[^/]*\.txt$")


@dataclass(frozen=True)
class Launcher:
    """``uvx -p python 'stack-intel[locked]@version'`` and the lines built from it. ``python`` is None only
    for a launcher an earlier release wrote without ``-p``, which ``parse`` reads and ``move`` gives one."""

    version: str
    python: str | None = BASE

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
        unlocked one with a warning on standard error, since a server that does not start takes the tools
        from everyone. ``exec`` makes the
        server the process the client holds."""
        return ["-c", f"{self.warm} && exec {self.offline} {args}; echo {_FALLBACK} >&2; exec {self.unlocked} {args}"]

    def git_hook(self, args: str, *, quiet: bool = False) -> str:
        """A lefthook command: passes with a note when the launcher cannot start, so a uv failure is never
        read as a finding; CI is the gate. ``quiet``: the check's output is printed only when it fails, for
        a command that prints a summary even when clean (``doc-check``)."""
        check = f"{self.offline} {args}"
        if quiet:
            check = f"out=$({check} 2>&1) || {{ printf '%s\\n' \"$out\"; exit 1; }}"
        return (
            f"{self.warm} || {{ echo 'stack-intel: could not start (no uv, offline before the first download, "
            f"or its locked dependencies cannot be installed: run {UPGRADE}); skipped'; exit 0; }}; {check}"
        )

    def ci(self, args: str) -> str:
        """The CI step, as lines of a script: the locked release, else the unlocked one with a warning
        annotation. Only a check that cannot start either, or its findings, fail the job. The unlocked launcher
        shares its line with the warning, which names the locked one, so the line reads as ``init``'s."""
        return (
            f"if {self.text} --version >/dev/null; then\n"
            f"  {self.text} {args}\n"
            "else\n"
            f'  echo "::warning::could not start the locked launcher {self.text}; running {self.unlocked} with '
            f"current dependencies. If its locked dependencies cannot be installed, run {UPGRADE} to move to a "
            f'fixed release."; {self.unlocked} {args}\n'
            "fi"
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

    return _on_inits_lines(text, lambda m: new.spelled(offline=bool(m["offline"]), locked=m["locked"] is not None))


def without_launchers(text: str) -> str:
    """``text`` with every launcher ``init`` writes taken out, so what is left names stack-intel only when
    something else runs it."""
    return _on_inits_lines(text, lambda m: "")


def _on_inits_lines(text: str, replacement: Callable[[re.Match[str]], str]) -> str:
    """``text`` with each launcher replaced, in the units that hold a locked one: each string of a JSON (or
    JSONC) file, each line of any other file; in a file that starts with ``HEADER``, everywhere. Elsewhere
    every line ``init`` generates (each caller's line, with its fallback) must stay in one unit: an unlocked
    launcher wrapped onto a line of its own would read as someone else's pin, and would not move. In a JSON
    file a unit is one value, so a pin of the user's on the same physical line as ``init``'s entry (a one-line
    file) stays theirs."""
    if text.removeprefix("\ufeff").startswith(HEADER):
        return _PATTERN.sub(replacement, text)
    out: list[str] = []
    done = 0
    for start, end in _units(text):
        unit = text[start:end]
        if any(match["locked"] for match in _PATTERN.finditer(unit)):
            out.append(text[done:start] + _PATTERN.sub(replacement, unit))
            done = end
    return "".join(out) + text[done:]


def _units(text: str) -> list[tuple[int, int]]:
    """The spans the launchers of ``text`` are judged in: its string literals when it is JSON or JSONC, else
    its lines."""
    if text.lstrip("\ufeff \t\r\n")[:1] in ("{", "["):
        stripped = agent_json.strip_jsonc(text)
        try:
            json.loads(stripped.removeprefix("\ufeff"))
        except ValueError, RecursionError:
            pass
        else:
            spans: list[tuple[int, int]] = []
            i = 0
            while (i := stripped.find('"', i)) >= 0:
                end = agent_json.string_end(stripped, i)
                spans.append((i, end))
                i = end
            return spans
    spans, start = [], 0
    for line in text.splitlines(keepends=True):
        spans.append((start, start + len(line)))
        start += len(line)
    return spans


def newer(recorded: str, running: str) -> bool:
    """Whether the release ``recorded`` is newer than ``running``: ``init`` only moves a repository up."""
    return Version(recorded) > Version(running)


class RecordError(ValueError):
    """The record exists but does not hold a version."""


def record_text(version: str) -> str:
    return f'{HEADER}: the release that set this repository up.\nversion = "{version}"\n'


def read_record(root: Path) -> str | None:
    """The release ``init`` recorded for the repository at ``root``; None when there is no record.
    Raises ``RecordError``."""
    try:
        data = read_regular_file(root / RECORD_REL, root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecordError(f"{RECORD_REL} cannot be read ({type(exc).__name__}: {exc})") from exc
    problem = f'{RECORD_REL} does not hold a version = "X.Y.Z" line'
    try:
        version = tomllib.loads(data.decode("utf-8-sig")).get("version")
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        raise RecordError(problem) from None
    if not isinstance(version, str):
        raise RecordError(problem)
    try:
        Version(version)
    except InvalidVersion:
        raise RecordError(problem) from None
    return version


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


def python_for(root: Path, config: Config | None) -> str:
    """``N.M`` for ``-p``: the backend's ``.python-version`` when it names a Python newer than ``BASE_PYTHON``,
    else ``BASE_PYTHON``."""
    backend = config.backend if config is not None else None
    if backend is None or backend.python_version_file is None:
        return BASE
    declared = problems.declared_python_version(root / backend.python_version_file, root)
    if declared is None or declared <= BASE_PYTHON:
        return BASE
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
    """uv's first error line, past its ``warning:`` lines; one that ends with a colon (``No solution found
    when resolving tool dependencies:``) is joined with the line that says why."""
    lines = [line.strip(" ×╰─▶│") for line in output.splitlines()]
    lines = [line for line in lines if line and not line.startswith("warning:")]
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
    """Each requirement of a requirements file, without the options, hashes, comment and line
    continuation a lock tool writes after it."""
    for line in text.splitlines():
        line = re.split(r"\s#|\s--|\\$", line, maxsplit=1)[0].strip()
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
    """Each git-visible sign that the repository already runs stack-intel its own way, one per file: a pin
    file, a uv project for it, a mise entry, a dependency on it, an ``[agents] launcher`` not in ``init``'s
    form, an MCP server or Claude Code hook that runs stack-intel without ``init``'s launcher, or a tracked
    text file outside the docs and tests that names a release outside ``init``'s own lines (a Makefile
    variable, a script, an MCP entry, a hook, a workflow)."""
    # Imported here: wiring_json builds its lines from this module's Launcher.
    from stack_intel import wiring_json

    found: dict[str, str] = {}
    visible = files.files
    if ".stack-intel/requirements.txt" in visible:
        found[".stack-intel/requirements.txt"] = "a requirements file that pins stack-intel"
    if "tools/stack-intel/pyproject.toml" in visible:
        found["tools/stack-intel/pyproject.toml"] = "a uv project that installs stack-intel"
    for rel in _MISE_FILES:
        if rel in visible and (text := _text(root, rel)) is not None and _NAMED.search(without_launchers(text)):
            found.setdefault(rel, "a mise file that names stack-intel")
    for rel in sorted(visible):
        if rel == "pyproject.toml" or rel.endswith("/pyproject.toml"):
            text = _text(root, rel)
            requirements = _pyproject_requirements(text) if text is not None else iter(())
            if any(isinstance(r, str) and _names_package(r) for r in requirements):
                found.setdefault(rel, "a dependency on stack-intel")
        elif _REQUIREMENTS_FILE.search(rel):
            text = _text(root, rel)
            if text is not None and any(_names_package(line) for line in _requirement_lines(text)):
                found.setdefault(rel, "a requirement on stack-intel")
    if config is not None and (agents := config.agents) is not None:
        if agents.launcher != DEFAULT_LAUNCHER and parse(agents.launcher) is None:
            found.setdefault(config.display, f"[agents] launcher = {agents.launcher!r}")
    # The files init writes its own entries into, tracked or not: init asks for them to be committed, so a
    # foreign entry there would end up beside init's. One git ignores is one person's and says nothing.
    for rel in wiring_json.ENTRY_FILES:
        if rel in visible and (text := _text(root, rel)) is not None:
            if (entry := wiring_json.foreign_entry(rel, text)) is not None:
                found.setdefault(rel, entry)
    # Tracked only: one person's untracked scratch file must not switch the launch-wired pieces off for everyone.
    for rel in sorted(files.tracked):
        if rel in found or rel.lower().endswith(_PROSE_SUFFIXES) or is_test_path(rel):
            continue
        if (text := _text(root, rel)) is not None and PACKAGE in text:
            rest = without_launchers(text)
            if match := _RELEASE_NAMED.search(rest):
                number = rest.count("\n", 0, match.start()) + 1
                line = rest.splitlines()[number - 1].strip()
                found[rel] = f"line {number} names a stack-intel release: {line[:100]}"
    return [Evidence(rel, what) for rel, what in found.items()]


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
