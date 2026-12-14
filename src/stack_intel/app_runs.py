"""Where a repository runs an ASGI app, read from syntax only.

A reference is a server command (``uvicorn``, ``gunicorn``, ``hypercorn``, ``granian``, ``daphne``), a
``fastapi run|dev`` command, a ``uvicorn.run(...)``, ``uvicorn.Config(...)`` or hypercorn ``serve(...)`` call,
or a ``pyproject.toml`` entry. Commands are parsed where they run: Dockerfile ``RUN`` instructions and the
``ENTRYPOINT`` and ``CMD`` of each stage taken together, Procfile process lines, compose ``command`` and
``entrypoint``, Makefile and justfile recipe lines, shell scripts, ``package.json`` scripts, and the poe, pdm
and hatch tasks of a ``pyproject.toml`` that run a command line.

Each parsed reference keeps the repository directory its spec is resolved from: the file's own, moved by a
``cd`` (``cd "$(dirname "$0")"`` included), a ``--app-dir`` or ``--chdir`` option, or the directory a
Dockerfile ``WORKDIR`` holds by its ``COPY`` instructions (a compose service's through its build). When that
directory cannot be told (a ``cd`` to a variable or one that may not run, ``PYTHONPATH``, a compose
``working_dir``, a task's own directory or environment, a ``WORKDIR`` no ``COPY`` places, a shell script that
does not move to its own directory) or the command names no app
(``gunicorn -c conf.py``), the reference is still kept, with ``anchor`` None or an empty ``spec``.

A command whose environment is shown to install a project also gets the ``src`` directory that project gives
it (``installed``, see `installed_root`): one run by ``uv run``, ``pdm run`` or ``hatch run`` from the
project's directory, a task of the project's ``pyproject.toml``, a ``[tool.fastapi]`` or ``[project.scripts]``
entry, and an image's command run with the venv an earlier stage installed the project into, non-editable,
and copied to the same path.

Every other tracked text file that is not prose is scanned for a server command line by line (``mention``):
CI workflows, ``render.yaml``, ``fly.toml``, manifests, units, argv lists in code. A mention, a reference
in a test, an example, docs or a CI workflow, and a source that cannot be parsed but names a server
(``unreadable``) may only contradict an app, never prove one (``evidence`` False).
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
import sys
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, NamedTuple

import yaml

from stack_intel import code_paths
from stack_intel.file_reads import read_regular_file
from stack_intel.toolchain_pins import PinError, lock_packages, normalized_name

# command: a server or fastapi command naming ``module:attribute`` (``path``: a ``.py`` file); fastapi-default:
# ``fastapi run`` with no path, which serves the ``[tool.fastapi] entrypoint`` of the directory it runs in;
# code: ``uvicorn.run("module:attribute")``; object: ``uvicorn.run(name)`` given an object of its module;
# project: ``[tool.fastapi] entrypoint``; script: a ``[project.scripts]`` console script (a function to call).
# mention: a server command found by the line scan, not parsed where it runs; unreadable: a run source that
# names a server but does not parse.
type Kind = Literal["command", "fastapi-default", "code", "object", "project", "script", "mention", "unreadable"]

NOT_RUN_DIRS = frozenset(
    {"examples", "example", "samples", "sample", "demo", "demos", "docs", "doc", "benchmarks", "benchmark"}
    | {"vendor", "third_party"}
)
_SERVERS = frozenset({"uvicorn", "gunicorn", "hypercorn", "granian", "daphne"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ash"})
_DIR_OPTIONS = frozenset({"--app-dir", "--chdir"})
# Options that put a directory on a server's import path (gunicorn's --pythonpath, granian's --working-dir).
_PATH_OPTIONS = _DIR_OPTIONS | {"--pythonpath", "--working-dir"}
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
_PUNCTUATION = re.compile(r"[();<>|&]+")
_OPERATOR = re.compile(r"&&|\|\||;;|&>>?|[<>]+&?|[();|&]")
_SPEC = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*")
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
_SERVER_WORD = r"(?:uvicorn|gunicorn|hypercorn|granian|daphne)"
_NAMES_A_SERVER = re.compile(rf"\b(?:{_SERVER_WORD}|fastapi)\b")
# A server run as a shell command, not imported, installed or written about: ``uvicorn main:app``,
# ``.venv/bin/gunicorn -c conf.py``, ``python -m uvicorn "$APP"``, ``hypercorn src/app.py``; ``fastapi run|dev``.
_SHELL_SERVER = re.compile(
    rf"(?<![\w.\-]){_SERVER_WORD}"
    r"(?=\s+(?:-|\$|[\"'{]|[A-Za-z_][\w.]*:[A-Za-z_]|[\w./-]+\.py\b|[\w.-]*/))"
    r"|(?<![\w.\-])fastapi\s+(?:run|dev)\b"
)
_NOT_RUN_BEFORE = re.compile(
    r"(?:\b(?:import|from)\s+$)|\b(?:pip3?|uv|poetry|pipx|conda|mamba|pdm|hatch|rye|apk|apt(?:-get)?|brew|npm|yarn|"
    r"pnpm)\b.*\b(?:install|add|remove|uninstall|show|freeze|lock)\b"
)
# An argv list: the server's name quoted, then an option, an app spec, a variable or an f-string (a dependency
# list names packages); or the server alone in a list, its arguments in an ``args:`` list beside it.
_ARGV_SERVER = re.compile(
    rf"[\"']{_SERVER_WORD}[\"']\s*,\s*(?:[\"'](?:-|\$|\{{|[A-Za-z_][\w.]*:[A-Za-z_])|f[\"']|[A-Za-z_][\w.]*\s*[,\])])"
    rf"|[\"']fastapi[\"']\s*,\s*[\"'](?:run|dev)[\"']"
)
# A server alone, or last after ``python -m``, as the whole value of a command key; its arguments are in an
# ``args`` beside it. A server named alone anywhere else is a package (a dependency list, a pattern).
_COMMAND_KEYS = frozenset({"command", "entrypoint", "cmd", "script"})
_COMMAND_KEY = r"^\s*(?:-\s+)?[\"']?(?:command|entrypoint|cmd|script)[\"']?\s*:\s*"
_ALONE_IN_LIST = re.compile(_COMMAND_KEY + rf"\[[^\]]*?[\"'](?:[^\"']*/)?{_SERVER_WORD}[\"']\s*\]", re.IGNORECASE)
_ALONE_SCALAR = re.compile(_COMMAND_KEY + rf"[\"']?(?:[\w./-]*/)?{_SERVER_WORD}[\"']?\s*$", re.IGNORECASE)
_KEY_LINE = re.compile(r"^\s*(?:-\s+)?[\"']?([\w.-]+)[\"']?\s*:\s*$")
_SEGMENT = re.compile(r"&&|\|\||;|\|")
_FOLDED = re.compile(r"^(\s*)(?:-\s+)?(?:[\w.\-\"']+:\s*)?>[+-]?\d*\s*$")
_ARGS_KEY = re.compile(r"^(\s*)(?:-\s+)?args:")
# Values of these keys are prose about the project, not commands it runs.
_PROSE_KEYS = frozenset(
    {"description", "summary", "title", "help", "about", "keywords", "readme", "message", "comment", "label"}
    | {"detail", "details", "text", "doc", "docs", "documentation", "name", "displayname", "author", "authors"}
)
_YAML_ITEM = re.compile(r"^(\s*)-\s+[\"']?([^\s\"']+)[\"']?\s*$")
_SPEC_TOKEN = re.compile(r"(?<![\w.:/@$-])([A-Za-z_][\w.]*):([A-Za-z_]\w*)(?![\w.:/@(-])")
_PY_PATH = re.compile(r"(?<![\w./-])([\w./-]+\.py)\b")
_PROSE = (".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc", ".org", ".ipynb", ".html", ".htm", ".svg")
_LOCKS = frozenset({"uv.lock", "poetry.lock", "pdm.lock", "pipfile.lock", "package-lock.json", "yarn.lock"})
_COMMENT = ("#", "//", "--", ";", "<!--", "rem ")
_SCAN_LIMIT = 2_000_000
_COMPOSE = re.compile(r"(?:docker-)?compose(?:[.-][\w.-]+)?\.ya?ml")
# ``$(dirname "$0")``, ``$(dirname "${BASH_SOURCE[0]}")``, and ``$(cd "$(dirname ...)" && pwd)`` around it: the
# directory of the script itself, written as _HERE before the line is split into words.
_HERE = "@script-dir@"
_SCRIPT_DIR = re.compile(r'\$\(\s*dirname\s+(?:--\s+)?"?\$(?:0|\{?BASH_SOURCE(?:\[0\])?\}?)"?\s*\)')
# ``$(cd "<script dir>/.." && pwd)``: the script's directory and the path after it, quoted either way.
_CD_HERE = re.compile(
    r'\$\(\s*cd\s+(?:--\s+)?"?(' + re.escape(_HERE) + r')"?((?:/[^"\s)&;|]*)?)"?\s*&&\s*pwd(?:\s+-P)?\s*\)'
)

type Reader = Callable[[str, "_Repo", str], Iterator["RunRef"]]


@dataclass(frozen=True)
class RunRef:
    """``spec``: ``module`` (with ``attribute``), a ``.py`` file (``path``), a name (``object``), or "" when the
    command names no app. ``anchor``: the repository directory it is resolved from ("" for the root), None
    when that cannot be told. ``installed``: the repository directory (``<project>/src``) an installed
    project gives it (see `installed_root`), None unless proven; ``not_installed``: why not, when it runs in
    an environment that installs a project."""

    where: str
    file: str
    anchor: str | None
    spec: str
    attribute: str
    path: bool = False
    kind: Kind = "command"
    lines: tuple[int, ...] = ()  # the lines of ``file`` it was read from
    evidence: bool = True  # whether it may prove an app, not only contradict one
    installed: str | None = None
    not_installed: str | None = None


def _join(base: str | None, rel: str) -> str | None:
    """``rel`` under the repository directory ``base``; None for an absolute path, a variable or one above
    the repository."""
    if base is None or not rel or rel.startswith("/") or "$" in rel or "~" in rel or "*" in rel:
        return None
    joined = posixpath.normpath(posixpath.join(base, rel)) if base else posixpath.normpath(rel)
    if joined == ".":
        return ""
    return None if joined.startswith("..") else joined


# ── Installed projects ───────────────────────────────────────────────────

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
class _Env:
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


def _refused(env: _Env | None, why: str) -> _Env | None:
    return replace(env, root=None, why=why) if env is not None and env.why is None else env


def _dotted(data: object, path: str) -> object:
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


def _project_package(repo: _Repo, project: str) -> tuple[str, str] | str:
    """``(<project>/src, P)`` when building the project at ``project`` ships exactly the package ``src/P``
    and nothing else can be imported as ``P`` instead; else why not."""
    rel = posixpath.join(project, "pyproject.toml") if project else "pyproject.toml"
    text = repo.read(rel)
    if text is None:
        return f"{project or '.'} has no pyproject.toml"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return f"{rel} does not parse"
    if _dotted(data, "build-system.build-backend") not in _BUILD_BACKENDS:
        return f"{rel} names no build backend known to ship src/ by default"
    for path, keys in _DISCOVERY:
        table = _dotted(data, path)
        if isinstance(table, dict) and (keys is None or any(key in table for key in keys)):
            key = "" if keys is None else f"{next(key for key in keys if key in table)} in "
            return f"{rel} sets {key}[{path}], which moves what the build ships"
    for name in ("setup.py", "setup.cfg"):
        if (posixpath.join(project, name) if project else name) in repo.files:
            return f"{rel} has a {name} beside it"
    if _dotted(data, "tool.uv.package") is False or _dotted(data, "tool.pdm.distribution") is False:
        return f"{rel} says its project is not installed"
    if _dotted(data, "tool.uv.workspace") is not None:
        return f"{rel} is a uv workspace root"
    src = posixpath.join(project, "src") if project else "src"
    packages: set[str] = set()
    tops: set[str] = set()
    for path in repo.files:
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
    if f"{beside}.py" in repo.files or any(path.startswith(f"{beside}/") for path in repo.files):
        return f"{beside} beside {src}/{package} is imported first from {project or '.'}"
    if normalized_name(package) in importable_elsewhere(repo.root, repo.files, project):
        return f"{package} is also the name of a standard-library module or a package the lock installs"
    return src, package


def installed_root(
    repo: _Repo, project: str, lands: Callable[[str], bool] | None = None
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
    found = repo.projects.get(project)
    if found is None:
        found = repo.projects[project] = _project_package(repo, project)
    if isinstance(found, str):
        return None, found
    root, package = found
    if lands is not None and lands(package):
        return None, f"its working directory may hold {package}"
    return root, None


def _tokens(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return command.split()
    # shlex joins a run of punctuation into one token (`);`, `)&&`); a separator is each operator in it.
    return [
        part for token in tokens for part in (_OPERATOR.findall(token) if _PUNCTUATION.fullmatch(token) else [token])
    ]


@dataclass
class _List:
    """The and-or list being read (commands joined by ``&&`` and ``||``) and the pipeline in it."""

    start: str | None  # the directory it started in
    pipe_start: str | None
    ran: bool = False  # a command that may fail ran in it
    unsure: bool = False  # a cd in it holds only for the commands chained after it by &&
    piped: bool = False


class _Shell:
    """The directory a sequence of shell commands is in, as far as it can be told.

    A ``cd`` holds for the commands after it when it surely ran: first in its list, or after another ``cd``.
    After a command that may fail (``a && cd x``) it holds only for the commands chained after it by ``&&``.
    One in a subshell (``( )``, a list run in the background with ``&``, a stage of a pipeline) ends with it.
    The directory is unknown after a ``cd`` that may not run (after ``||``), that may fail into an ``||``
    branch that does not exit, inside an ``if``, ``case``, loop or ``{ }`` body or behind a keyword
    (``! cd x``), and after ``pushd``, ``popd``, ``builtin cd``, a bare ``cd`` or one with options. Heredoc
    bodies are skipped. A command in a function body runs where the function is called, so it has no
    directory, and a call of a function that may change directory leaves it unknown, as do ``eval`` and a
    ``source`` or ``.`` of anything but a virtualenv's ``bin/activate``. Not modelled: aliases, and a ``case``
    pattern written over several lines."""

    def __init__(self, anchor: str | None, file: str, repo: _Repo | None = None, env: _Env | None = None) -> None:
        self.anchor = anchor
        self.file = file
        self.repo = repo
        self.env = env
        self.script_dirs: dict[str, str] = {}
        self.functions: dict[str, bool] = {}  # each function defined, and whether it may change directory
        self.function: tuple[str, int] | None = None  # the function whose body is open, and its body depth
        self.defining: str | None = None  # a function whose header was read and whose body comes next
        self.subshells: list[tuple[str | None, _List]] = []
        self.list = _List(anchor, anchor)
        self.bodies = 0  # the if, loop, case and { } bodies open
        self.cases = 0
        self.heredoc: str | None = None

    def refs(self, command: str, where: str) -> Iterator[RunRef]:
        if self.heredoc is not None:
            if command.strip() == self.heredoc:
                self.heredoc = None
            return
        command = _SCRIPT_DIR.sub(_HERE, command)
        command = _CD_HERE.sub(r"\1\2", command)
        tokens = _tokens(command)
        heredoc = next((i for i, token in enumerate(tokens[:-1]) if token in ("<<", "<<-")), None)
        if heredoc is not None:
            self.heredoc = tokens[heredoc + 1].lstrip("-")
            tokens = tokens[:heredoc] + tokens[heredoc + 2 :]
        items: list[list[str] | str] = []
        for token in tokens:
            if token in _SEPARATORS or token == ";;":
                items.append(token)
            elif items and isinstance(items[-1], list):
                items[-1].append(token)
            else:
                items.append([token])
        skip = 0
        for index, item in enumerate(items):
            if skip:
                skip -= 1
                continue
            before = _operator(items, index - 1)
            if (
                isinstance(item, list)
                and items[index + 1 : index + 3] == ["(", ")"]
                and not item[-1].endswith("=")
                and (len(item) == 1 or (len(item) == 2 and item[0] == "function"))
            ):
                self.defining, skip = item[-1], 2
                continue
            if self.defining is not None and item == "(":
                self._unknown_body()
            if isinstance(item, list):
                after = _operator(items, index + 1)
                yield from self._command(item, where, before, after, items[index + 2 :])
            elif self.cases:
                if item in (";", ";;", "&"):
                    self._end_list(background=item == "&")
            elif item == "(":
                self._begin(before)
                self.subshells.append((self.anchor, self.list))
                self.list = _List(self.anchor, self.anchor)
            elif item == ")":
                if self.subshells:
                    self.anchor, self.list = self.subshells.pop()
                    self.list.ran = True
            elif item == "|":
                self.list.piped = True
                self.anchor = self.list.pipe_start
            elif item in ("&&", "||"):
                self._end_pipeline()
            else:
                self._end_list(background=item == "&")
        self._end_list(background=False)

    def _unknown_body(self) -> None:
        """A function body that is not a ``{ }`` group: what it runs cannot be placed."""
        self.anchor = None
        self.defining = None

    def _begin(self, before: str | None) -> None:
        if before != "|":
            self.list.pipe_start = self.anchor

    def _end_pipeline(self) -> None:
        if self.list.piped:
            self.anchor = self.list.pipe_start
            self.list.piped = False

    def _end_list(self, *, background: bool) -> None:
        self._end_pipeline()
        if background:
            self.anchor = self.list.start
        elif self.list.unsure:
            self.anchor = None
        self.list = _List(self.anchor, self.anchor)

    def _command(
        self, words: list[str], where: str, before: str | None, after: str | None, rest: Sequence[list[str] | str]
    ) -> Iterator[RunRef]:
        self._begin(before)
        if self.defining is not None and words[:1] != ["{"]:
            self._unknown_body()
        keyword = False
        while words and words[0] in _KEYWORDS:
            word, words = words[0], words[1:]
            keyword = keyword or word in ("!", "time")
            if word == "function" and words:
                self.defining, words = words[0], words[1:]
                continue
            if word in ("if", "while", "until", "{", "for", "select", "case"):
                self.bodies += 1
                if word == "{" and self.defining is not None:
                    self.functions[self.defining] = False
                    self.function, self.defining = (self.defining, self.bodies), None
            elif word in ("fi", "done", "}", "esac"):
                self.bodies = max(self.bodies - 1, 0)
                if self.function is not None and self.bodies < self.function[1]:
                    self.function = None
            if word == "case":
                self.cases += 1
            elif word == "esac":
                self.cases = max(self.cases - 1, 0)
            if word in ("for", "select", "case"):
                return  # the words up to ``do`` or ``in`` name a variable and values, not a command
        if not words:
            return
        if len(words) == 1 and (assigned := _ASSIGNMENT.fullmatch(words[0])):
            if assigned[2] == _HERE or assigned[2].startswith(f"{_HERE}/"):
                self.script_dirs[assigned[1]] = assigned[2]
            return
        moves = _moves(words) or self.functions.get(words[0], False)
        if self.function is not None:
            if moves:
                self.functions[self.function[0]] = True
            else:
                refs = segment_refs(words, None, where, self.file, repo=self.repo, env=self.env)
                yield from (replace(ref, anchor=None) for ref in refs)
            return
        if moves and words[0] != "cd":
            self.anchor = None
            return
        if words[0] != "cd":
            yield from segment_refs(words, self.anchor, where, self.file, repo=self.repo, env=self.env)
            self.list.ran = True
            return
        plain = len(words) == 2 and not words[1].startswith("-")
        if not plain or keyword or self.bodies or before == "||" or (after == "||" and not _exits(rest)):
            self.anchor = None
            return
        target = words[1]
        for name, value in self.script_dirs.items():
            if found := re.match(rf"\$(?:{name}\b|\{{{name}\}})", target):
                target = value + target[found.end() :]
        if target == _HERE or target.startswith(f"{_HERE}/"):
            moved = _join(posixpath.dirname(self.file), target.replace(_HERE, ".", 1))
        else:
            moved = _join(self.anchor, target.removesuffix("/") or ".")
        if before == "&&" and self.list.ran:
            self.list.unsure = True
        self.anchor = moved


def _moves(words: Sequence[str]) -> bool:
    """Whether a simple command may change the shell's directory: ``cd``, ``pushd``, ``popd``, ``builtin cd``,
    ``eval``, or a ``source`` or ``.`` of anything but a virtualenv's ``bin/activate``."""
    head = words[0] if words else ""
    if head in ("cd", "pushd", "popd", "eval") or (head in ("builtin", "command") and words[1:2] == ["cd"]):
        return True
    activate = len(words) > 1 and posixpath.basename(words[1]) == "activate" and words[1].endswith("bin/activate")
    return head in ("source", ".") and not activate


_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "for", "select", "do", "done", "case", "esac"}
    | {"function"}
    | {"{", "}", "!", "time"}
)


def _operator(items: Sequence[list[str] | str], index: int) -> str | None:
    item = items[index] if 0 <= index < len(items) else None
    return item if isinstance(item, str) else None


def _exits(items: Sequence[list[str] | str]) -> bool:
    """Whether the command that starts ``items`` ends the script: ``exit`` or ``return``, alone or in a
    ``{ ...; }`` group."""
    first = items[0] if items and isinstance(items[0], list) else []
    if first[:1] != ["{"]:
        return first[:1] in (["exit"], ["return"])
    group: list[list[str]] = [first[1:]]
    for item in items[1:]:
        if group[-1][-1:] == ["}"]:
            break
        if isinstance(item, list):
            group.append(item)
    return group[-1][-1:] == ["}"] and any(words[:1] in (["exit"], ["return"]) for words in group)


def command_refs(
    command: str, anchor: str | None, where: str, file: str, *, repo: _Repo | None = None, env: _Env | None = None
) -> Iterator[RunRef]:
    """The apps one shell command line runs, resolved from ``anchor``. With ``repo``, a runner from a project's
    directory (``uv run``) gives a command that project's installed root; ``env`` is the environment the line
    already runs in (a task's, an image's)."""
    yield from _Shell(anchor, file, repo, env).refs(command, where)


def segment_refs(
    words: Sequence[str],
    anchor: str | None,
    where: str,
    file: str,
    *,
    repo: _Repo | None = None,
    env: _Env | None = None,
) -> Iterator[RunRef]:
    """The apps one simple command (its words, after any ``cd``) runs."""
    words = list(words)
    cwd = anchor
    pythonpath = False
    while words and (assigned := _ASSIGNMENT.fullmatch(words[0])):
        if assigned[1] == "PYTHONPATH":
            anchor = None
            pythonpath = True
        words = words[1:]
    names = [posixpath.basename(word) for word in words]
    at = next((index for index, name in enumerate(names) if name in _SERVERS or name == "fastapi"), None)
    if at is not None and _NOT_RUN_BEFORE.search(" ".join(words[:at])):
        return  # installs the server, does not run it
    if at is not None:
        env = _environment(words[:at], words[at], cwd, repo, env)
        if not _keeps_directory(words[:at]):
            anchor = None
    if pythonpath:
        env = _refused(env, "it sets PYTHONPATH")
    if names and names[0] in _SHELLS and "-c" in words[1:]:
        at = words.index("-c")
        if at + 1 < len(words):
            yield from command_refs(words[at + 1], anchor, where, file, repo=repo, env=env)
        return
    if any(name in _SERVERS for name in names):
        base = anchor
        for index, word in enumerate(words):
            option, _, value = word.partition("=")
            if option in _DIR_OPTIONS:
                base = _join(base, value or (words[index + 1] if index + 1 < len(words) else ""))
            if option in _PATH_OPTIONS:
                env = _refused(env, f"{option} sets its import path")
        if env is not None and env.project is not None and cwd != env.project:
            env = _refused(env, f"it does not run from {env.project or '.'}")
        installed = (env.root, env.why) if env is not None else (None, None)
        specs = [word for word in words if _SPEC.fullmatch(word)]
        for word in specs:
            module, _, attribute = word.partition(":")
            yield RunRef(where, file, base, module, attribute, installed=installed[0], not_installed=installed[1])
        if not specs:
            yield RunRef(where, file, None, "", "")
        return
    if "fastapi" in names:
        at = names.index("fastapi")
        if words[at + 1 : at + 2] not in (["run"], ["dev"]):
            return
        rest = words[at + 2 :]
        attribute = "app"
        for index, word in enumerate(rest):
            option, _, value = word.partition("=")
            if option == "--app":
                attribute = value or (rest[index + 1] if index + 1 < len(rest) else "")
        paths = [word for word in rest if not word.startswith("-") and (word.endswith(".py") or "/" in word)]
        if not paths:
            yield RunRef(where, file, anchor, "", attribute, kind="fastapi-default")
        for word in paths:
            path = _join(anchor, word) if word.endswith(".py") else None
            yield RunRef(where, file, None if path is None else "", path or "", attribute, path=True)


# The runners whose ``run`` gives a command the environment of the project in its directory, with the options
# that keep that so (from ``uv run --help``); pdm and hatch are taken without options.
_ENV_RUNNERS: dict[str, dict[str, int]] = {
    "uv": {
        **dict.fromkeys(("--frozen", "--locked", "--offline", "--no-dev", "--dev", "--all-extras"), 0),
        **dict.fromkeys(("--extra", "--group"), 1),
    },
    "pdm": {},
    "hatch": {},
}


def _environment(
    prefix: Sequence[str], server: str, cwd: str | None, repo: _Repo | None, env: _Env | None
) -> _Env | None:
    """The environment the server word ``server`` runs in after the words ``prefix``: a runner's, from the
    project at ``cwd``; else ``env`` when ``prefix`` only wraps the server (``exec``, ``python -m``) and the
    words that start it are the environment's own."""
    words = list(prefix)
    while words and posixpath.basename(words[0]) in ("exec", "nohup"):
        words = words[1:]
    name = posixpath.basename(words[0]) if words else ""
    if name in _ENV_RUNNERS and words[1:2] == ["run"]:
        at = 2
        while at < len(words) and words[at].startswith("-"):
            option, equals, _ = words[at].partition("=")
            values = _ENV_RUNNERS[name].get(option)
            if values is None or (equals and not values):
                return _Env(None, f"{name} run {option} may run another project or environment", cwd)
            at += 1 + (values if not equals else 0)
        rest = words[at:]
        if (rest and not _python_m(rest)) or repo is None or cwd is None:
            return None
        if "/" in (rest[0] if rest else server):
            return None
        root, why = installed_root(repo, cwd)
        if why is None and name == "hatch":
            why = _hatch_skips_install(repo, cwd, "default")
        return _Env(None if why else root, why, cwd)
    if env is None or any(posixpath.basename(word) in _RUNNERS for word in words) or not _keeps_directory(words):
        return None
    start = words[0] if words else server
    if "/" in start:
        ran = env.bin is not None and posixpath.dirname(start) == env.bin
    else:
        ran = env.bin is None or env.on_path
    return env if ran else _refused(env, f"{start} is not the one in {env.bin}")


def _python_m(words: Sequence[str]) -> bool:
    return len(words) == 2 and _PYTHON.fullmatch(posixpath.basename(words[0])) is not None and words[1] == "-m"


def _options(flags: str, valued: str) -> dict[str, int]:
    return {**dict.fromkeys(flags.split(), 0), **dict.fromkeys(valued.split(), 1)}


# The options of each runner's ``run`` that keep the caller's directory, import path and environment, with
# the number of values each takes (from ``uv run --help`` of uv 0.13, the poetry 2 and pdm 2 CLI references).
# Any other option (uv's --directory, --project, --env-file; poetry's -C and -P; pdm's -p, -g, --env,
# --env-file, --working-dir) may move one of them, and so does an option before ``run``. pipenv's are not
# listed, so ``pipenv run`` keeps the directory only without options.
_RUNNERS: dict[str, dict[str, int]] = {
    "uv": _options(
        "--frozen --locked --no-sync --isolated --active --exact --no-dev --only-dev --all-extras --all-groups "
        "--no-default-groups --no-editable --no-env-file -m --module --no-project --all-packages --offline "
        "-n --no-cache --refresh --reinstall --upgrade -U --compile-bytecode --no-sources --no-index --no-build "
        "--no-binary --no-build-isolation --managed-python --no-managed-python --no-python-downloads "
        "-q --quiet -qq -v --verbose -vv --no-progress --no-config",
        "--extra --no-extra --group --no-group --only-group -w --with --with-editable --with-requirements "
        "--package -p --python --index --default-index -i --index-url --extra-index-url -f --find-links "
        "--index-strategy --keyring-provider --resolution --prerelease --exclude-newer --cache-dir --color "
        "--python-platform -P --upgrade-package --reinstall-package --refresh-package --link-mode",
    ),
    "poetry": _options(
        "-q --quiet -v -vv -vvv --verbose --ansi --no-ansi -n --no-interaction --no-plugins --no-cache", ""
    ),
    "pdm": _options("-q --quiet -v -vv --verbose -s --site-packages", "-k --skip --venv"),
    "pipenv": {},
}
# The runners whose docs say a ``--`` ends their options before the command (uv's ``uv run --python 3.12 --
# python``); poetry documents it only for ``config`` and pdm not at all, so for them it is an unknown option.
_ENDS_OPTIONS = frozenset({"uv"})
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")


def _keeps_directory(prefix: Sequence[str]) -> bool:
    """Whether the words before a server word only wrap it in commands known to keep the directory and import
    path it runs from: ``uv run``, ``poetry run``, ``pdm run`` and ``pipenv run`` without an option that moves
    either, ``env`` with only assignments (no ``PYTHONPATH``) and ``-i``, ``nohup``, ``exec``, ``time`` and
    ``python -m``. Any other wrapper (``docker run``, ``env -C``, a runner's option before ``run``) is not."""
    words = list(prefix)
    at = 0
    while at < len(words):
        name = posixpath.basename(words[at])
        if name in ("nohup", "exec"):
            at += 1
        elif name == "time":
            at += 2 if words[at + 1 : at + 2] == ["-p"] else 1
        elif name == "env":
            at += 1
            while at < len(words) and (words[at] in ("-i", "--ignore-environment") or _ASSIGNMENT.fullmatch(words[at])):
                if words[at].startswith("PYTHONPATH="):
                    return False
                at += 1
        elif _PYTHON.fullmatch(name):
            return words[at + 1 :] == ["-m"]
        elif name in _RUNNERS and words[at + 1 : at + 2] == ["run"]:
            at += 2
            while at < len(words) and words[at].startswith("-"):
                if words[at] == "--" and name in _ENDS_OPTIONS:
                    at += 1
                    break
                option, equals, _ = words[at].partition("=")
                values = _RUNNERS[name].get(option)
                if values is None or (equals and not values):
                    return False
                at += 1 + (values if not equals else 0)
        else:
            return False
    return True


# ── Readers, one per file kind ───────────────────────────────────────────


def _logical_lines(text: str, comment: tuple[str, ...] = ("#",)) -> Iterator[tuple[tuple[int, ...], str]]:
    """Lines joined over a trailing backslash, each with the lines it spans; comment and blank lines dropped."""
    pending: list[str] = []
    numbers: list[int] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.lower().startswith(comment) or (not stripped and not pending):
            continue
        numbers.append(number)
        if stripped.endswith("\\"):
            pending.append(stripped[:-1])
            continue
        pending.append(stripped)
        yield tuple(numbers), " ".join(pending)
        pending, numbers = [], []
    if pending:
        yield tuple(numbers), " ".join(pending)


def _at(refs: Iterable[RunRef], lines: tuple[int, ...]) -> Iterator[RunRef]:
    for ref in refs:
        yield replace(ref, lines=lines)


class _Install(NamedTuple):
    """A ``RUN`` that installs the project WORKDIR holds (``project``, None when that cannot be told) into the
    venv at ``venv`` (None when that cannot be told)."""

    project: str | None
    venv: str | None
    editable: bool


# The options of ``uv sync`` that install the project into the project's environment, from ``uv sync --help``.
_UV_SYNC = _options(
    "--locked --frozen --no-dev --dev --no-editable --compile-bytecode --no-cache --all-extras --offline "
    "--inexact --exact -q --quiet -v --verbose --no-progress --no-python-downloads",
    "--extra --group --no-group --python -p --link-mode --cache-dir",
)
# Options with which ``uv sync`` installs the dependencies and not the project.
_UV_SYNC_DEPENDENCIES = frozenset({"--no-install-project", "--only-dev", "--only-group", "--no-install-workspace"})
# The uv settings an image may set without changing which project uv sync installs, or where.
_UV_ENV = frozenset(
    {"UV_PROJECT_ENVIRONMENT", "UV_NO_EDITABLE", "UV_COMPILE_BYTECODE", "UV_LINK_MODE", "UV_PYTHON_DOWNLOADS"}
    | {"UV_PYTHON", "UV_PYTHON_PREFERENCE", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_NO_CACHE", "UV_FROZEN"}
    | {"UV_LOCKED", "UV_NO_DEV", "UV_TOOL_BIN_DIR", "UV_SYSTEM_PYTHON", "UV_NO_PROGRESS", "UV_CONCURRENT_DOWNLOADS"}
)
_PIP_ELSEWHERE = ("-t", "--target", "--prefix", "--user", "--root")
_TRUE = frozenset({"1", "true", "yes", "on"})


def _under(path: str, directory: str) -> bool:
    return path == directory or path.startswith(f"{directory.rstrip('/')}/")


class _Image:
    """One Dockerfile stage: its ``WORKDIR``, the directories its ``COPY`` instructions place, its ``ENV``,
    what it copies from other stages and images, and the ``RUN`` instructions that install a project."""

    def __init__(
        self,
        contexts: Sequence[str],
        files: frozenset[str],
        name: str | None = None,
        base: str | None = None,
        earlier: tuple[_Image, ...] = (),
    ) -> None:
        self.files = files
        self.contexts = list(dict.fromkeys(contexts))
        self.name = name
        self.base = base  # the image or stage FROM names
        self.earlier = earlier  # the stages before it, in order
        self.workdir = "/"
        self.entry: tuple[tuple[int, ...], list[str]] | None = None
        self.cmd: tuple[tuple[int, ...], list[str]] | None = None
        self.copies: list[tuple[list[str], str, bool]] = []
        self.stage_copies: list[tuple[str, str, str]] = []  # COPY --from: (stage or image, source, destination)
        self.env: dict[str, str] = {}
        self.env_unread = False  # an ENV or ARG that may set what an install or an import reads
        self.installs: list[_Install | None] = []  # None: a RUN that installs in a way init cannot read

    def _is_dir(self, rel: str) -> bool:
        return rel == "" or any(path.startswith(f"{rel}/") for path in self.files)

    def copy(self, words: list[str]) -> None:
        stage = next((word.partition("=")[2] for word in words if word.startswith("--from=")), None)
        args = [word for word in words if not word.startswith("--")]
        if len(args) < 2:
            return
        *sources, dest = args
        # A destination ending in "/", ".", or naming the WORKDIR itself is a directory the sources go into.
        into = dest.endswith(("/", "/.")) or dest in (".", "./") or len(sources) > 1
        if not dest.startswith("/"):
            dest = posixpath.join(self.workdir, dest)
        if stage is not None:
            self.stage_copies.extend(
                (stage.lower(), posixpath.normpath(source), posixpath.normpath(dest)) for source in sources
            )
            return
        if any(word.startswith("--from") for word in words):
            return
        into = into or posixpath.normpath(dest) == posixpath.normpath(self.workdir)
        self.copies.append((sources, posixpath.normpath(dest), into))

    def set_env(self, argument: str, *, arg: bool = False) -> None:
        try:
            words = shlex.split(argument)
        except ValueError:
            self.env_unread = True
            return
        if not arg and words and "=" not in words[0]:
            words = [f"{words[0]}={' '.join(words[1:])}"]  # the legacy form, ENV KEY value
        for word in words:
            key = word.partition("=")[0]
            if arg:
                # A build argument is in the environment of every RUN after it, with a value init cannot see.
                self.env_unread = self.env_unread or key.startswith("UV_") or key in ("PATH", "PYTHONPATH")
            else:
                self.env[key] = word.partition("=")[2]

    def run(self, words: list[str], *, bind: bool) -> None:
        commands = _simple_commands(words)
        if commands is None:
            if any(posixpath.basename(word) in _INSTALLERS for word in _flat(words)):
                self.installs.append(None)
            return
        for command in commands:
            found = self._install(command)
            self.installs.extend(None if bind else install for install in found)

    def _install(self, command: list[str]) -> list[_Install | None]:
        """What one simple command of a ``RUN`` installs: the project, nothing (``[]``), or a package in a
        way init cannot read (``[None]``)."""
        names = [posixpath.basename(word) for word in command]
        if names[:2] == ["uv", "sync"]:
            return self._uv_sync(command[2:])
        pip = 0 if names[:1] in (["pip"], ["pip3"]) else 2 if _python_m(command[:2]) and names[2:3] == ["pip"] else None
        if pip is not None and command[pip + 1 : pip + 2] == ["install"]:
            args = command[pip + 2 :]
            if "." not in args and "./" not in args:
                return []
            if any(arg.partition("=")[0] in _PIP_ELSEWHERE for arg in args) or "$" in self.workdir:
                return [None]
            editable = any(arg in ("-e", "--editable") or arg.startswith("--editable=") for arg in args)
            return [_Install(self.cwd(), self._venv_of(command[0]), editable)]
        if names[:1] in (["poetry"], ["pdm"], ["pipenv"]) or names[:2] == ["uv", "pip"]:
            return [None] if any(word in ("install", "sync") for word in command[1:3]) else []
        return []

    def _uv_sync(self, options: list[str]) -> list[_Install | None]:
        at = 0
        flags: set[str] = set()
        while at < len(options):
            option, equals, _ = options[at].partition("=")
            if option in _UV_SYNC_DEPENDENCIES:
                return []
            values = _UV_SYNC.get(option)
            if values is None or (equals and not values):
                return [None]
            flags.add(option)
            at += 1 + (values if not equals else 0)
        if any(key.startswith("UV_") and key not in _UV_ENV for key in self.env) or "$" in self.workdir:
            return [None]
        venv = self.env.get("UV_PROJECT_ENVIRONMENT", ".venv")
        editable = "--no-editable" not in flags and self.env.get("UV_NO_EDITABLE", "").lower() not in _TRUE
        path = None if "$" in venv else posixpath.normpath(posixpath.join(self.workdir, venv))
        return [_Install(self.cwd(), path, editable)]

    def _venv_of(self, launcher: str) -> str | None:
        """The venv a ``pip`` or ``python`` runs from: the one its path names, else the one whose ``bin`` is
        first on ``PATH``."""
        bin_dir = posixpath.dirname(launcher) if "/" in launcher else self.env.get("PATH", "").split(":")[0]
        if not bin_dir or "$" in bin_dir or posixpath.basename(bin_dir) != "bin":
            return None
        return posixpath.dirname(posixpath.normpath(posixpath.join(self.workdir, bin_dir)))

    def installed(self, repo: _Repo) -> _Env | None:
        """The environment of the venv this stage copies from an earlier stage at the same path, for the
        command it runs from its ``WORKDIR``; None when it copies nothing from an earlier stage."""
        stages = {str(index): stage for index, stage in enumerate(self.earlier)}
        stages.update((stage.name.lower(), stage) for stage in self.earlier if stage.name)
        copied = [(stages[name], source, dest) for name, source, dest in self.stage_copies if name in stages]
        if not copied:
            return None
        venvs = [
            (stage, dest)
            for stage, source, dest in copied
            if source == dest and any(install is None or install.venv == dest for install in stage.installs)
        ]
        if len(venvs) != 1:
            return _Env(None, "it copies no one venv an earlier stage installs the project into, at the same path")
        stage, venv = venvs[0]
        bin_dir = f"{venv}/bin"
        env = _Env(None, None, None, bin_dir, self.env.get("PATH", "").split(":")[0] == bin_dir)
        why = self._not_installed(stage, venv)
        if why is not None:
            return replace(env, why=why)
        project = next(install.project for install in reversed(stage.installs) if install and install.venv == venv)
        root, why = installed_root(repo, project or "", self._lands)
        return replace(env, root=root, why=why)

    def _not_installed(self, stage: _Image, venv: str) -> str | None:
        names = {str(index) for index in range(len(self.earlier))} | {s.name.lower() for s in self.earlier if s.name}
        into = [install for install in stage.installs if install is not None and install.venv == venv]
        others = [dest for name, source, dest in self.stage_copies if (source, dest) != (venv, venv)]
        if (self.base or "").lower() in names or (stage.base or "").lower() in names:
            return "a stage it uses builds on another stage, whose files init does not follow"
        if None in stage.installs or stage.env_unread or self.env_unread:
            return "a RUN, ENV or ARG of the image installs or configures in a way init cannot read"
        if into[-1].editable:
            return f"{venv} holds the project installed editable, from a source the runtime stage does not hold"
        if len({install.project for install in into}) != 1 or into[-1].project is None:
            return f"the project installed into {venv} is not one init can place"
        if "PYTHONPATH" in self.env:
            return "the runtime stage sets PYTHONPATH"
        if "$" in self.workdir or self._resolved() is None:
            return "init cannot tell what the runtime stage's WORKDIR holds"
        if any(_under(dest, self.workdir) or _under(self.workdir, dest) for dest in others):
            return "a COPY --from of something else than the venv places files in its WORKDIR"
        return None

    def _resolved(self) -> list[tuple[str, str, bool]] | None:
        """Each repository ``COPY`` source as (its repository path, where it lands, whether it is a file),
        from the first build context in which every source exists."""
        for context in self.contexts:
            placed: list[tuple[str, str, bool]] = []
            valid = True
            for sources, dest, into in self.copies:
                for source in sources:
                    repo = _join(context, source.removesuffix("/") or ".")
                    if repo is None:
                        valid = False
                    elif repo in self.files:
                        placed.append((repo, posixpath.join(dest, posixpath.basename(repo)) if into else dest, True))
                    elif self._is_dir(repo):
                        placed.append((repo, dest, False))  # COPY puts a directory's contents at dest
                    else:
                        valid = False
            if valid:
                return placed
        return None

    def _lands(self, package: str) -> bool:
        """Whether a repository ``COPY`` places a ``package/`` or ``package.py`` in the ``WORKDIR``."""
        workdir = self.workdir
        for repo, at, is_file in self._resolved() or ():
            if is_file:
                if at == posixpath.join(workdir, f"{package}.py") or _under(at, posixpath.join(workdir, package)):
                    return True
            elif at != workdir and _under(at, workdir):
                if at[len(workdir.rstrip("/")) + 1 :].split("/")[0] in (package, f"{package}.py"):
                    return True
            elif _under(workdir, at):
                held = _join(repo, workdir[len(at.rstrip("/")) + 1 :] if workdir != at else ".")
                if held is not None and (
                    (posixpath.join(held, f"{package}.py") if held else f"{package}.py") in self.files
                    or self._is_dir(posixpath.join(held, package) if held else package)
                ):
                    return True
        return False

    def cwd(self) -> str | None:
        """The repository directory the stage's ``WORKDIR`` holds, when every ``COPY`` that places it agrees."""
        placed = self._resolved()
        if placed is None:
            return None
        pairs = [(posixpath.dirname(at), posixpath.dirname(repo)) if file else (at, repo) for repo, at, file in placed]
        found = {held for pair in pairs if (held := _holds(pair, self.workdir, self._is_dir)) is not None}
        return found.pop() if len(found) == 1 else None


_INSTALLERS = frozenset({"pip", "pip3", "uv", "poetry", "pdm", "pipenv", "conda", "mamba", "micromamba", "pipx"})


def _flat(words: Sequence[str]) -> list[str]:
    return _tokens(words[2]) if list(words[:2]) == ["sh", "-c"] and len(words) == 3 else list(words)


def _simple_commands(words: Sequence[str]) -> list[list[str]] | None:
    """The simple commands of a ``RUN``; None when one may change its directory or runs under a keyword."""
    commands: list[list[str]] = [[]]
    for token in _flat(words):
        if token in _SEPARATORS or token == ";;":
            commands.append([])
        else:
            commands[-1].append(token)
    commands = [command for command in commands if command]
    if any(_moves(command) or command[0] in _KEYWORDS for command in commands):
        return None
    return commands


def _holds(pair: tuple[str, str], workdir: str, is_dir: Callable[[str], bool]) -> str | None:
    container, repo = pair
    workdir = posixpath.normpath(workdir)
    if container == workdir:
        return repo
    if container.startswith(f"{workdir.rstrip('/')}/"):
        suffix = container[len(workdir.rstrip("/")) + 1 :]
        if repo == suffix:
            return ""
        if repo.endswith(f"/{suffix}"):
            return repo[: -len(suffix) - 1]
        return None
    if workdir.startswith(f"{container.rstrip('/')}/"):
        inside = (
            posixpath.join(repo, workdir[len(container.rstrip("/")) + 1 :])
            if repo
            else workdir[len(container.rstrip("/")) + 1 :]
        )
        return inside if is_dir(inside) else None
    return None


def _exec_words(argument: str) -> list[str]:
    """An instruction's exec form as its words, or its shell form as ``sh -c``."""
    if argument.startswith("["):
        try:
            words = json.loads(argument)
        except ValueError:
            return ["sh", "-c", argument]
        if isinstance(words, list) and all(isinstance(word, str) for word in words):
            return words
    return ["sh", "-c", argument]


def _command(entry: list[str] | None, cmd: list[str] | None) -> list[str] | None:
    """The one command an ``ENTRYPOINT`` and a ``CMD`` make; a shell-form ``ENTRYPOINT`` ignores ``CMD``."""
    if entry is not None and (cmd is None or entry[:2] == ["sh", "-c"]):
        return entry
    if entry is not None and cmd is not None:
        return [*entry, *cmd]
    return cmd


def _stages(
    text: str, contexts: Sequence[str], files: frozenset[str]
) -> Iterator[tuple[tuple[int, ...], list[str] | None, _Image]]:
    """Each ``RUN`` (lines, words, its stage) as it comes, and each finished stage ((), None, the stage)."""
    image = _Image(contexts, files)
    built: list[_Image] = []
    started = False
    for number, line in _logical_lines(text):
        keyword, _, argument = line.partition(" ")
        keyword, argument = keyword.upper(), argument.strip()
        if keyword == "FROM":
            yield (), None, image
            if started:
                built.append(image)
            started = True
            words = [word for word in argument.split() if not word.startswith("--")]
            name = words[2] if len(words) == 3 and words[1].lower() == "as" else None
            image = _Image(contexts, files, name, words[0] if words else None, tuple(built))
        elif keyword == "WORKDIR":
            image.workdir = posixpath.normpath(posixpath.join(image.workdir, argument)) if "$" not in argument else "$"
        elif keyword in ("COPY", "ADD"):
            image.copy(_tokens(argument))
        elif keyword in ("ENV", "ARG"):
            image.set_env(argument, arg=keyword == "ARG")
        elif keyword == "RUN":
            flags = re.match(r"(?:--\S+\s+)*", argument)
            words = _exec_words(argument[flags.end() :] if flags else argument)
            image.run(words, bind=flags is not None and "type=bind" in flags[0])
            yield number, words, image
        elif keyword == "ENTRYPOINT":
            image.entry = (number, _exec_words(argument))
        elif keyword == "CMD":
            image.cmd = (number, _exec_words(argument))
    yield (), None, image


def _dockerfile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    for lines, words, image in _stages(text, (posixpath.dirname(rel), ""), repo.files):
        if words is not None:
            yield from _at(segment_refs(words, image.cwd(), f"{rel}:{lines[0]}", rel), lines)
            continue
        command = _command(image.entry[1] if image.entry else None, image.cmd[1] if image.cmd else None)
        if command is None:
            continue
        spans = (*(image.entry[0] if image.entry else ()), *(image.cmd[0] if image.cmd else ()))
        line = (image.cmd or image.entry or ((0,), None))[0][0]
        env = image.installed(repo)
        yield from _at(segment_refs(command, image.cwd(), f"{rel}:{line}", rel, env=env), spans)


def _image(repo: _Repo, compose_dir: str, build: object) -> _Image | None:
    """The stage a compose ``build`` makes: its ``target``, else the Dockerfile's last."""
    context, dockerfile, target = build, "Dockerfile", None
    if isinstance(build, dict):
        context, target = build.get("context", "."), build.get("target")
        dockerfile = build.get("dockerfile", "Dockerfile")
    if not isinstance(context, str) or not isinstance(dockerfile, str):
        return None
    base = _join(compose_dir, context)
    path = _join(base, dockerfile) if base is not None else None
    text = repo.read(path) if path is not None else None
    if base is None or text is None:
        return None
    stages = [image for _, words, image in _stages(text, (base,), repo.files) if words is None]
    stages = stages[1:]  # the first is what comes before any FROM
    if not stages:
        return None
    if target is None:
        return stages[-1]
    return next((image for image in stages if image.name == target), None)


def _procfile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    anchor = posixpath.dirname(rel)
    for number, line in enumerate(text.splitlines(), 1):
        name, colon, command = line.partition(":")
        if colon and not name.lstrip().startswith("#") and re.fullmatch(r"[\w-]+", name.strip()):
            yield from _at(command_refs(command, anchor, f"{rel}:{number}", rel, repo=repo), (number,))


def _recipes(text: str, repo: _Repo, rel: str, *, make: bool) -> Iterator[RunRef]:
    anchor = posixpath.dirname(rel)
    for number, line in enumerate(text.splitlines(), 1):
        if not (line.startswith("\t") if make else line[:1] in (" ", "\t")):
            continue
        command = line.strip().lstrip("@-+").strip()
        if command and not command.startswith("#"):
            yield from _at(command_refs(command, anchor, f"{rel}:{number}", rel, repo=repo), (number,))


def _makefile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    return _recipes(text, repo, rel, make=True)


def _justfile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    return _recipes(text, repo, rel, make=False)


def _shell_script(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    # A script runs in its caller's directory unless it moves to its own.
    shell = _Shell(None, rel, repo)
    for lines, line in _logical_lines(text):
        yield from _at(shell.refs(line, f"{rel}:{lines[0]}"), lines)


class _Unreadable(Exception):
    """A run source that names a server but does not parse."""


def _parse_failed(text: str) -> Iterator[RunRef]:
    if _NAMES_A_SERVER.search(text):
        raise _Unreadable
    return iter(())


def _node_lines(node: yaml.Node) -> tuple[int, ...]:
    return tuple(range(node.start_mark.line + 1, node.end_mark.line + 2))


def _compose_lines(text: str) -> dict[tuple[str, str], tuple[int, ...]]:
    """The lines of each service's ``command`` and ``entrypoint``, by (service, key)."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    lines: dict[tuple[str, str], tuple[int, ...]] = {}
    if not isinstance(root, yaml.MappingNode):
        return lines
    for key, value in root.value:
        if key.value != "services" or not isinstance(value, yaml.MappingNode):
            continue
        for name, service in value.value:
            if isinstance(service, yaml.MappingNode):
                for field, node in service.value:
                    lines[(str(name.value), str(field.value))] = _node_lines(node)
    return lines


def _compose(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    try:
        data = yaml.safe_load(text)
        lines = _compose_lines(text)
    except Exception:  # noqa: BLE001 - PyYAML raises YAMLError, ValueError, RecursionError
        yield from _parse_failed(text)
        return
    services = data.get("services") if isinstance(data, dict) else None
    for name, service in services.items() if isinstance(services, dict) else ():
        if not isinstance(service, dict):
            continue
        image = _image(repo, posixpath.dirname(rel), service["build"]) if "build" in service else None
        base = None if image is None or "working_dir" in service else image.cwd()
        env = image.installed(repo) if image is not None else None
        if _moves_service(service):
            env = _refused(env, f"the compose service {name} sets its working directory, volumes or import path")
        given = {key: _service_words(service.get(key)) for key in ("entrypoint", "command")}
        if given["entrypoint"] is None and given["command"] is None:
            continue
        entry = given["entrypoint"] if "entrypoint" in service else image.entry[1] if image and image.entry else None
        cmd = given["command"] if "command" in service or "entrypoint" in service else None
        command = _command(entry, cmd)
        key = "command" if "command" in service else "entrypoint"
        span = (*lines.get((str(name), "entrypoint"), ()), *lines.get((str(name), "command"), ()))
        if command is not None:
            yield from _at(segment_refs(command, base, f"{rel} (services.{name}.{key})", rel, env=env), span)


def _moves_service(service: dict[str, object]) -> bool:
    """Whether a compose service may change what its image's command imports: a ``working_dir``,
    ``volumes``, an ``env_file``, or an ``environment`` that sets ``PATH`` or ``PYTHONPATH``."""
    if any(key in service for key in ("working_dir", "volumes", "env_file")):
        return True
    environment = service.get("environment")
    keys = environment if isinstance(environment, dict) else environment if isinstance(environment, list) else []
    return any(str(key).partition("=")[0] in ("PATH", "PYTHONPATH") for key in keys)


def _service_words(value: object) -> list[str] | None:
    """A compose ``command`` or ``entrypoint``: a list as it is, a string as ``sh -c`` would split it."""
    if isinstance(value, str):
        return ["sh", "-c", value]
    if isinstance(value, list) and all(isinstance(word, str) for word in value):
        return value
    return None


def _package_json(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    anchor = posixpath.dirname(rel)
    try:
        data = json.loads(text)
    except ValueError:
        yield from _parse_failed(text)
        return
    scripts = data.get("scripts") if isinstance(data, dict) else None
    numbered = list(enumerate(text.splitlines(), 1))
    for name, command in scripts.items() if isinstance(scripts, dict) else ():
        if isinstance(command, str):
            written = json.dumps(command)
            span = tuple(number for number, line in numbered if written in line or command in line)
            yield from _at(command_refs(command, anchor, f"{rel} (scripts.{name})", rel, repo=repo), span)


def _pyproject(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    anchor = posixpath.dirname(rel)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        yield from _parse_failed(text)
        return
    tool = data.get("tool")
    fastapi = tool.get("fastapi") if isinstance(tool, dict) else None
    entries: list[tuple[str, object, Kind]] = []
    if isinstance(fastapi, dict):
        entries.append(("[tool.fastapi] entrypoint", fastapi.get("entrypoint"), "project"))
    project = data.get("project")
    scripts = project.get("scripts") if isinstance(project, dict) else None
    if isinstance(scripts, dict):
        entries.extend((f"[project.scripts] {name}", value, "script") for name, value in scripts.items())
    for where, value, kind in entries:
        if isinstance(value, str) and _SPEC.fullmatch(value):
            module, _, attribute = value.partition(":")
            # A console script exists only where the project is installed, and `fastapi run` reads the
            # entrypoint from the project's directory.
            root, why = installed_root(repo, anchor)
            yield RunRef(f"{rel} {where}", rel, anchor, module, attribute, kind=kind, installed=root, not_installed=why)
        elif kind == "project" and value is not None:
            yield RunRef(f"{rel} {where}", rel, None, "", "", kind=kind)
    if isinstance(tool, dict):
        tasks = (*_poe_tasks(tool, repo, rel), *_pdm_scripts(tool), *_hatch_scripts(tool, repo, rel))
        for task in tasks:
            # The line scan locates a list by its first string; a parsed task covers the lines it would.
            held = [task.value[0]] if isinstance(task.value, list) else []
            held.append(task.command if isinstance(task.command, str) else task.command[0])
            lines = tuple(sorted({line for string in held for line in _lines_holding(text, string)}))
            where = f"{rel} {task.where}"
            task_anchor = anchor if task.anchored else None
            line = task.command if isinstance(task.command, str) else ""
            env = _task_env(repo, anchor, task)
            if task.run == "shell":
                refs = command_refs(line, task_anchor, where, rel, repo=repo, env=env)
            elif task.run == "hatch":
                # It runs from the directory hatch was called in; only a cd to {root} (the project's) anchors it.
                refs = command_refs(line.replace("{root}", _HERE), None, where, rel, repo=repo, env=env)
                if not task.anchored:
                    refs = (replace(ref, anchor=None) for ref in refs)
            elif (words := _argv_of(task.command)) is not None:
                refs = segment_refs(words, task_anchor, where, rel, repo=repo, env=env)
            else:
                refs = iter(())
            yield from _at(refs, lines)


class _Task(NamedTuple):
    """A task's name, its command (a line, or argv words) and how it runs it: ``argv`` without a shell,
    ``shell`` by a POSIX shell from the ``pyproject.toml`` directory, ``hatch`` by a shell from wherever hatch
    was called. ``anchored``: nothing the task or a task calling it sets moves its directory or import path.
    ``not_installed``: why the environment it runs in may not install the project, None when it does."""

    where: str
    command: str | list[str]
    run: Literal["argv", "shell", "hatch"]
    anchored: bool
    value: object
    not_installed: str | None = None


def _task_env(repo: _Repo, project: str, task: _Task) -> _Env:
    """The environment a task of the project at ``project`` runs in: the project's, which its tool installs
    the project into."""
    why = task.not_installed or (None if task.anchored else "the task sets its directory or environment")
    root, project_why = installed_root(repo, project) if why is None else (None, why)
    return _Env(root, project_why, project)


_POSIX_SHELLS = frozenset({"posix", "sh", "bash", "zsh"})
_POE_OPTIONS = ("cwd", "env", "envfile")
_PDM_OPTIONS = ("env", "env_file", "working_dir")
# Shell syntax a runner without a shell passes on as an argument, or refuses.
_SHELL_SYNTAX = re.compile(r"[;&|<>()`]")


def _argv_of(command: str | list[str]) -> list[str] | None:
    """The words a runner without a shell runs; None when they hold shell syntax it would not interpret."""
    try:
        words = shlex.split(command) if isinstance(command, str) else command
    except ValueError:
        return None
    return None if not words or any(_SHELL_SYNTAX.search(word) for word in words) else words


def _table(parent: object, key: str) -> dict[str, object]:
    value = parent.get(key) if isinstance(parent, dict) else None
    return value if isinstance(value, dict) else {}


def _argv(value: object) -> list[str] | None:
    return value if isinstance(value, list) and value and all(isinstance(word, str) for word in value) else None


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _inherited(tasks: dict[str, object], options: Sequence[str], *, hooks: bool = False) -> set[str]:
    """The tasks that set one of ``options``, and every task one of those calls by name, directly or through
    another: each runs with the options of the task that called it. With ``hooks``, a task's ``pre_`` and
    ``post_`` tasks run with its options too (pdm)."""
    moved = {name for name, task in tasks.items() if isinstance(task, dict) and any(key in task for key in options)}
    pending = list(moved)
    while pending:
        caller = pending.pop()
        called = [string.split(maxsplit=1)[0] for string in _strings(tasks.get(caller)) if string.strip()]
        if hooks:
            called += [f"pre_{caller}", f"post_{caller}"]
        for name in called:
            if name in tasks and name not in moved:
                moved.add(name)
                pending.append(name)
    return moved


def _poe_tasks(tool: dict[str, object], repo: _Repo, rel: str) -> Iterator[_Task]:
    """``[tool.poe.tasks]``: a string (a ``cmd`` task, unless ``default_task_type`` says otherwise), a ``cmd``
    and a ``shell`` task whose interpreter is a POSIX shell. Script, expression, reference and orchestration
    tasks run no command line."""
    poe = _table(tool, "poe")
    tasks = _table(poe, "tasks")
    moved_all = any(key in poe for key in ("env", "envfile")) or _poe_included(repo, rel)
    moved = _inherited(tasks, _POE_OPTIONS)
    default = poe.get("default_task_type", "cmd")
    interpreter = poe.get("shell_interpreter", "posix")
    for name, task in tasks.items():
        where = f"[tool.poe.tasks] {name}"
        anchored = not moved_all and name not in moved
        executor = task.get("executor", poe.get("executor")) if isinstance(task, dict) else poe.get("executor")
        env = _poe_executor(executor)
        if isinstance(task, str) and default == "cmd":
            yield _Task(where, task, "argv", anchored, task, env)
        elif isinstance(task, str) and default == "shell" and _posix(interpreter):
            yield _Task(where, task, "shell", anchored, task, env)
        elif isinstance(task, dict) and isinstance(task.get("cmd"), str):
            yield _Task(where, task["cmd"], "argv", anchored, task["cmd"], env)
        elif (
            isinstance(task, dict)
            and isinstance(task.get("shell"), str)
            and _posix(task.get("interpreter", interpreter))
        ):
            yield _Task(where, task["shell"], "shell", anchored, task["shell"], env)


def _poe_executor(executor: object) -> str | None:
    """Why a poe executor may run a task outside the project's environment: one of another type than
    ``auto``, ``uv`` or ``poetry`` (``simple`` takes whatever Python is on ``PATH``), or one with options."""
    kind = executor.get("type") if isinstance(executor, dict) else executor
    options = set(executor) - {"type"} if isinstance(executor, dict) else set()
    if kind in (None, "auto", "uv", "poetry") and not options:
        return None
    return f"its poe executor ({kind}) may not be the project's environment"


def _poe_included(repo: _Repo, rel: str) -> bool:
    """Whether another poe config includes this one without a ``cwd`` naming its directory: its tasks then
    run from the including project's directory, or one init cannot tell."""
    here = posixpath.dirname(rel)
    for other in sorted(repo.files):
        if other == rel or posixpath.basename(other) not in ("pyproject.toml", "poe_tasks.toml"):
            continue
        text = repo.read(other)
        try:
            config = tomllib.loads(text) if text is not None and "include" in text else {}
        except tomllib.TOMLDecodeError:
            continue
        poe = _table(_table(config, "tool"), "poe") if posixpath.basename(other) == "pyproject.toml" else config
        include = poe.get("include")
        base = posixpath.dirname(other)
        for entry in include if isinstance(include, list) else [include] if include is not None else []:
            path = entry if isinstance(entry, str) else entry.get("path") if isinstance(entry, dict) else None
            cwd = entry.get("cwd") if isinstance(entry, dict) else None
            target = _poe_path(path, base)
            if target is not None and target != rel:
                continue
            if not (isinstance(cwd, str) and _poe_path(cwd, base) == here):
                return True
    return False


def _poe_path(path: object, base: str) -> str | None:
    """A poe include path or ``cwd`` as a repository path; None when it cannot be told."""
    if not isinstance(path, str):
        return None
    for name, value in (("POE_ROOT", base), ("POE_CONF_DIR", base), ("POE_GIT_DIR", ""), ("POE_GIT_ROOT", "")):
        if path.startswith(f"${{{name}}}"):
            return _join(value, path[len(name) + 3 :].lstrip("/") or ".")
    return _join(base, path)


def _posix(interpreter: object) -> bool:
    first = interpreter[0] if isinstance(interpreter, list) and interpreter else interpreter
    return first in _POSIX_SHELLS


def _pdm_scripts(tool: dict[str, object]) -> Iterator[_Task]:
    """``[tool.pdm.scripts]``: a string or a ``cmd`` (a string or argv) run without a shell, and a ``shell``
    script, each from the project root. ``call`` and ``composite`` scripts run no command line of their own,
    and a composite passes its options to the scripts it calls; ``_`` holds options every script shares."""
    scripts = _table(_table(tool, "pdm"), "scripts")
    moved_all = any(key in _table(scripts, "_") for key in _PDM_OPTIONS)
    moved = _inherited(scripts, _PDM_OPTIONS, hooks=True)
    for name, script in scripts.items():
        where = f"[tool.pdm.scripts] {name}"
        anchored = not moved_all and name not in moved
        if isinstance(script, str):
            yield _Task(where, script, "argv", anchored, script)
            continue
        if name == "_" or not isinstance(script, dict):
            continue
        command = script.get("cmd")
        argv = _argv(command)
        if isinstance(command, str):
            yield _Task(where, command, "argv", anchored, command)
        elif argv is not None:
            yield _Task(where, argv, "argv", anchored, argv)
        elif isinstance(script.get("shell"), str):
            yield _Task(where, script["shell"], "shell", anchored, script["shell"])


def _hatch_scripts(tool: dict[str, object], repo: _Repo, rel: str) -> Iterator[_Task]:
    """``[tool.hatch.envs.<env>.scripts]`` and ``extra-scripts``: a string or a list of them, each run by a
    shell from the directory hatch is called in (a leading ``-`` only ignores its exit code). A script is
    anchored only when no environment that inherits it, through ``template`` (``default`` unless set or
    ``detached``), has ``env-vars`` or ``overrides`` along its chain, and no ``hatch.toml`` beside it can add
    them."""
    envs = _table(_table(tool, "hatch"), "envs")
    hatch_toml = _join(posixpath.dirname(rel), "hatch.toml") in repo.files
    chains = {env: _hatch_chain(envs, env) for env in {*envs, "default"}}
    sets_env = {
        env
        for env, names in chains.items()
        if any(key in _table(envs, name) for name in names for key in ("env-vars", "overrides"))
    }
    for env, settings in envs.items():
        anchored = not hatch_toml and not any(env in chains[other] for other in sets_env)
        installs = "a hatch.toml beside it may set the environment" if hatch_toml else _hatch_skip(envs, env)
        for key in ("scripts", "extra-scripts"):
            for name, script in _table(settings, key).items():
                commands = [script] if isinstance(script, str) else _argv(script) or []
                for command in commands:
                    where = f"[tool.hatch.envs.{env}.{key}] {name}"
                    yield _Task(where, command.removeprefix("-").lstrip(), "hatch", anchored, script, installs)


def _hatch_chain(envs: dict[str, object], env: str) -> list[str]:
    """``env`` and the environments it inherits from through ``template`` (``default`` unless set or
    ``detached``)."""
    found = [env]
    while True:
        settings = _table(envs, found[-1])
        template = found[-1] if settings.get("detached") else settings.get("template", "default")
        if not isinstance(template, str) or template in found or (template == "default" and found[-1] == "default"):
            return found
        found.append(template)


def _hatch_skip(envs: dict[str, object], env: str) -> str | None:
    """Why the hatch environment ``env`` may not install the project: it is ``detached`` (which implies
    ``skip-install``), or it or one it inherits from sets ``skip-install`` or a ``type`` other than
    ``virtual``."""
    for name in _hatch_chain(envs, env):
        settings = _table(envs, name)
        if settings.get("detached") or settings.get("skip-install") or settings.get("type", "virtual") != "virtual":
            return f"the hatch environment {env} may not install the project"
    return None


def _hatch_skips_install(repo: _Repo, project: str, env: str) -> str | None:
    """`_hatch_skip` for the project at ``project``, read from its ``pyproject.toml``."""
    if (posixpath.join(project, "hatch.toml") if project else "hatch.toml") in repo.files:
        return "a hatch.toml beside it may set the environment"
    text = repo.read(posixpath.join(project, "pyproject.toml") if project else "pyproject.toml") or ""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return "its pyproject.toml does not parse"
    return _hatch_skip(_table(_table(_table(data, "tool"), "hatch"), "envs"), env)


def _python(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    """``uvicorn.run(...)``, ``uvicorn.Config(...)`` and hypercorn ``serve(...)`` calls: given
    ``"module:attribute"``, a name imported from an absolute module (taken as that module's attribute), another
    name (``object``, a name of this file), or anything else (an empty spec)."""
    if "uvicorn" not in text and "hypercorn" not in text:
        return
    anchor = posixpath.dirname(rel)
    try:
        tree = code_paths.parse_python(text, rel)
    except code_paths.PARSE_ERRORS:
        yield from _parse_failed(text)
        return
    imported = {
        alias.asname or alias.name: (node.module, alias.name)
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module and not node.level
        for alias in node.names
    }
    serves = {name for name, (module, attr) in imported.items() if module.startswith("hypercorn") and attr == "serve"}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _runs_app(node.func, serves)):
            continue
        where = f"{rel}:{node.lineno}"
        lines = tuple(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "app"), None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _SPEC.fullmatch(arg.value):
            module, _, attribute = arg.value.partition(":")
            yield RunRef(where, rel, anchor, module, attribute, kind="code", lines=lines)
        elif isinstance(arg, ast.Name) and arg.id in imported:
            module, attribute = imported[arg.id]
            yield RunRef(where, rel, anchor, module, attribute, kind="code", lines=lines)
        elif isinstance(arg, ast.Name):
            yield RunRef(where, rel, anchor, arg.id, arg.id, kind="object", lines=lines)
        else:
            yield RunRef(where, rel, None, "", "", kind="code", lines=lines)


def _runs_app(func: ast.expr, serves: set[str]) -> bool:
    if isinstance(func, ast.Name):
        return func.id in serves
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        return False
    owner = func.value.id
    return (owner == "uvicorn" and func.attr in ("run", "Config")) or (
        func.attr == "serve" and owner in ("asyncio", "trio") and bool(serves)
    )


# ── The line scan ────────────────────────────────────────────────────────


class _Unit(NamedTuple):
    """A line, or what is read as one: a folded YAML scalar, a JSON or TOML string. ``command``: the value of
    a command key, where a server named alone runs."""

    text: str
    lines: tuple[int, ...]
    command: bool = False


type _Units = list[_Unit]


def _region(units: _Units, index: int, start: int) -> tuple[str, tuple[int, ...]]:
    """The text a match at ``units[index][start:]`` runs: through the closing bracket of an argv list, or the
    line with its backslash continuations."""
    line = units[index][0]
    text, numbers = line[start:], list(units[index][1])
    closing = "]" if "[" in line[:start] else ")" if "(" in line[:start] else None
    while index + 1 < len(units) and (
        text.rstrip().endswith("\\") or (closing is not None and closing not in text and len(numbers) < 20)
    ):
        index += 1
        text += "\n" + units[index][0]
        numbers.extend(units[index][1])
    if closing is not None and closing in text:
        text = text[: text.index(closing)]
    return text, tuple(numbers)


def _under_command_key(units: _Units, index: int, indent: str) -> bool:
    """Whether the YAML list item at ``units[index]`` is in the list of a command key."""
    for at in range(index - 1, -1, -1):
        line = units[at].text
        item = _YAML_ITEM.match(line)
        if not line.strip() or (item is not None and item[1] == indent):
            continue
        key = _KEY_LINE.match(line)
        # A container's ``args`` list is its command when the image has no entrypoint.
        keys = (*_COMMAND_KEYS, "args")
        return key is not None and key[1].lower() in keys and len(line) - len(line.lstrip()) <= len(indent)
    return False


def _continued(units: _Units, index: int) -> _Units:
    """``units`` from ``index`` on, with the unit there joined to the lines its trailing backslashes continue
    onto."""
    text, numbers, at = units[index].text, list(units[index].lines), index
    while text.rstrip().endswith("\\") and at + 1 < len(units):
        at += 1
        text = f"{text.rstrip()[:-1]} {units[at].text.strip()}"
        numbers.extend(units[at].lines)
    return [_Unit(text, tuple(numbers), units[index].command), *units[at + 1 :]]


def _alone(unit: _Unit) -> bool:
    """A command key's value that is a server named alone, or after ``python -m``."""
    words = unit.text.split()
    if words[:1] and words[0].lower().startswith("python") and words[1:2] == ["-m"]:
        words = words[2:]
    return bool(words) and posixpath.basename(words[0]) in _SERVERS


def _yaml_items(units: _Units, index: int, indent: str) -> tuple[str, tuple[int, ...], int]:
    words, numbers, count = [], [], 0
    while index < len(units) and (item := _YAML_ITEM.match(units[index][0])) and item[1] == indent:
        words.append(item[2])
        numbers.extend(units[index][1])
        index += 1
        count += 1
    return " ".join(words), tuple(numbers), count


def _args_beside(units: _Units, index: int) -> tuple[str, tuple[int, ...]]:
    """A YAML ``args:`` list within the few lines after ``units[index]``: a container's arguments."""
    for at in range(index, min(index + 8, len(units))):
        key = _ARGS_KEY.match(units[at][0])
        if key is None:
            continue
        indent = len(key[1])
        text, numbers = [units[at][0].split("args:", 1)[1]], list(units[at][1])
        for line, lines, _ in units[at + 1 :]:
            stripped = line.lstrip()
            if stripped and len(line) - len(stripped) <= indent and not stripped.startswith("-"):
                break
            text.append(stripped.removeprefix("-").strip())
            numbers.extend(lines)
        return " ".join(text), tuple(numbers)
    return "", ()


def _mention_refs(region: str, rel: str, lines: tuple[int, ...]) -> Iterator[RunRef]:
    where = f"{rel}:{lines[0]}"
    fastapi = re.search(r"\bfastapi\W+(?:run|dev)\b", region)
    found = False
    for match in _SPEC_TOKEN.finditer(region):
        found = True
        yield RunRef(where, rel, None, match[1], match[2], kind="mention", lines=lines, evidence=False)
    if fastapi is not None:
        app = re.search(r"--app\W+(\w+)", region)
        for match in _PY_PATH.finditer(region[fastapi.end() :]):
            found = True
            path = posixpath.normpath(match[1])
            attribute = app[1] if app else "app"
            yield RunRef(where, rel, None, path, attribute, path=True, kind="mention", lines=lines, evidence=False)
    if not found:
        yield RunRef(where, rel, None, "", "", kind="mention", lines=lines, evidence=False)


def _yaml_units(text: str) -> _Units:
    """The lines of a YAML file, each folded block scalar (``key: >``) joined into one."""
    lines = text.splitlines()
    units: _Units = []
    index = 0
    while index < len(lines):
        folded = _FOLDED.match(lines[index])
        units.append(_Unit(lines[index], (index + 1,)))
        index += 1
        if folded is None:
            continue
        words, numbers = [], []
        while index < len(lines) and (
            not lines[index].strip() or len(lines[index]) - len(lines[index].lstrip()) > len(folded[1])
        ):
            words.append(lines[index].strip())
            numbers.append(index + 1)
            index += 1
        if numbers:
            units.append(_Unit(" ".join(word for word in words if word), tuple(numbers)))
    return units


def _value_units(data: object, text: str, key: str = "") -> Iterator[_Unit]:
    """The strings of parsed JSON or TOML not held by a prose key, each with the lines that hold it. A
    command key's value is read with the ``args`` beside it (a PM2 app)."""
    if key.lower() in _PROSE_KEYS:
        return
    if isinstance(data, dict):
        command = next((name for name in data if str(name).lower() in _COMMAND_KEYS), None)
        value = data.get(command) if command is not None else None
        if isinstance(value, str):
            args = data.get("args")
            words = [value, *([args] if isinstance(args, str) else args if isinstance(args, list) else [])]
            yield _Unit(" ".join(map(str, words)), _lines_holding(text, value), command=True)
        for name, item in data.items():
            if not (isinstance(value, str) and name in (command, "args")):
                yield from _value_units(item, text, str(name))
    elif isinstance(data, list) and data and all(isinstance(item, str) for item in data):
        yield _Unit(json.dumps(data), _lines_holding(text, data[0]), command=key.lower() in _COMMAND_KEYS)
    elif isinstance(data, list):
        for item in data:
            yield from _value_units(item, text, key)
    elif isinstance(data, str):
        yield _Unit(data, _lines_holding(text, data), command=key.lower() in _COMMAND_KEYS)


def _lines_holding(text: str, value: str) -> tuple[int, ...]:
    first = value.splitlines()[0] if value.strip() else value
    found = tuple(number for number, line in enumerate(text.splitlines(), 1) if first and first in line)
    return found or (1,)


def _units(text: str, rel: str) -> _Units:
    name = rel.lower()
    try:
        if name.endswith(".json"):
            return list(_value_units(json.loads(text), text))
        if name.endswith(".toml"):
            return list(_value_units(tomllib.loads(text), text))
    except ValueError:
        pass  # a file that does not parse is scanned line by line
    if name.endswith((".yaml", ".yml")):
        return _yaml_units(text)
    return [_Unit(line, (number,)) for number, line in enumerate(text.splitlines(), 1)]


def _mentions(text: str, rel: str) -> Iterator[RunRef]:
    """Every server command a line of ``text`` holds, read with no knowledge of the file's format beyond
    folded YAML scalars, a container's ``args:``, command keys, and the prose keys of JSON and TOML."""
    units = _units(text, rel)
    yaml_file = rel.lower().endswith((".yaml", ".yml"))
    skip_until = 0
    for index, unit in enumerate(units):
        line = unit.text
        if index < skip_until or line.strip().lower().startswith(_COMMENT):
            continue
        item = _YAML_ITEM.match(line)
        if item and posixpath.basename(item[2]) in (*_SERVERS, "fastapi", "python", "python3"):
            region, numbers, count = _yaml_items(units, index, item[1])
            command = _under_command_key(units, index, item[1])
            fastapi = re.match(r"\S*fastapi (?:run|dev)\b", region)
            if command and (_alone(_Unit(region, numbers)) or fastapi):
                skip_until = index + count
                if not _SPEC_TOKEN.search(region):
                    args, more = _args_beside(units, index + count)
                    region, numbers = f"{region} {args}", (*numbers, *more)
                yield from _mention_refs(region, rel, numbers)
                continue
        if unit.command and _alone(unit):
            yield from _mention_refs(line, rel, unit.lines)
            continue
        if yaml_file and (_ALONE_SCALAR.match(line) or _ALONE_IN_LIST.match(line)):
            args, more = _args_beside(units, index + 1)
            yield from _mention_refs(f"{line.split(':', 1)[1]} {args}", rel, (*unit.lines, *more))
            continue
        # A command continued with a backslash is one command: the install check and the server match read
        # all of it (`pip install \` then `uvicorn \` installs, `gunicorn \` then `svc.main:app` runs).
        joined = _continued(units, index)
        line, rest = joined[0].text, joined
        for pattern in (_ARGV_SERVER, _SHELL_SERVER):
            match = next(
                (
                    m
                    for m in pattern.finditer(line)
                    if not _NOT_RUN_BEFORE.search(_SEGMENT.split(line[: m.start()])[-1])
                ),
                None,
            )
            if match is None:
                continue
            region, numbers = _region(rest, 0, match.start())
            skip_until = index + 1 + sum(1 for later in units[index + 1 :] if set(later.lines) & set(numbers))
            if yaml_file and not _SPEC_TOKEN.search(region):
                args, more = _args_beside(units, index + 1)
                region, numbers = f"{region} {args}", (*numbers, *more)
            yield from _mention_refs(region, rel, numbers)
            break


def _reader(name: str) -> Reader | None:
    lower = name.lower()
    readers: list[tuple[bool, Reader]] = [
        (
            lower.startswith(("dockerfile", "containerfile")) or lower.endswith((".dockerfile", ".containerfile")),
            _dockerfile,
        ),
        (lower == "procfile" or lower.startswith("procfile."), _procfile),
        (lower in ("makefile", "gnumakefile") or lower.endswith(".mk"), _makefile),
        (lower in ("justfile", ".justfile"), _justfile),
        (lower.endswith((".sh", ".bash")), _shell_script),
        (_COMPOSE.fullmatch(lower) is not None, _compose),
        (lower == "package.json", _package_json),
        (lower == "pyproject.toml", _pyproject),
        (lower.endswith(".py"), _python),
    ]
    return next((reader for matches, reader in readers if matches), None)


@dataclass(frozen=True)
class _Repo:
    root: Path
    files: frozenset[str]
    projects: dict[str, tuple[str, str] | str] = field(default_factory=dict, compare=False)

    def read(self, rel: str) -> str | None:
        if rel not in self.files:
            return None
        try:
            return read_regular_file(self.root / rel, self.root).decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None


def _scanned(rel: str) -> bool:
    name = posixpath.basename(rel).lower()
    return not name.endswith(_PROSE) and name not in _LOCKS


def run_refs(root: Path, files: frozenset[str], submodules: frozenset[str]) -> list[RunRef]:
    """Every reference in the git-visible ``files`` of the repository at ``root``: what each run source runs,
    and each server command the line scan finds that no parsed reference covers."""
    repo = _Repo(root, files)
    skipped = tuple(f"{path}/" for path in submodules)
    found: list[RunRef] = []
    for rel in sorted(files):
        parts = rel.split("/")
        reader = _reader(parts[-1])
        if rel.startswith(skipped) or (reader is None and not _scanned(rel)):
            continue
        try:
            raw = read_regular_file(root / rel, root)
        except OSError:
            continue
        if len(raw) > _SCAN_LIMIT or b"\0" in raw[:8192] or not _NAMES_A_SERVER.search(raw.decode("utf-8", "replace")):
            continue
        text = raw.decode("utf-8", "replace")
        aside = (
            any(part.lower() in NOT_RUN_DIRS for part in parts[:-1])
            or code_paths.is_test_path(rel)
            or rel.startswith(".github/")
        )
        parsed: list[RunRef] = []
        if reader is not None:
            try:
                parsed = list(reader(text, repo, rel))
            except _Unreadable:
                parsed = [RunRef(rel, rel, None, "", "", kind="unreadable", evidence=False)]
        if aside:
            parsed = [replace(ref, evidence=False) for ref in parsed]
        covered = {line for ref in parsed for line in ref.lines}
        found.extend(parsed)
        found.extend(ref for ref in _mentions(text, rel) if not covered.intersection(ref.lines))
    return found


__all__ = ["NOT_RUN_DIRS", "RunRef", "command_refs", "run_refs", "segment_refs"]
