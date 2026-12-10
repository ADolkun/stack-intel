"""Where a repository runs an ASGI app, read from syntax only.

A reference is a server command (``uvicorn``, ``gunicorn``, ``hypercorn``, ``granian``, ``daphne``), a
``fastapi run|dev`` command, a ``uvicorn.run(...)`` or ``uvicorn.Config(...)`` call, or a ``pyproject.toml``
entry. Commands are read where they run: Dockerfile ``RUN`` instructions and the ``ENTRYPOINT`` and ``CMD``
of each stage taken together, Procfile process lines, compose ``command`` and ``entrypoint``, Makefile and
justfile recipe lines, shell scripts, and ``package.json`` scripts. Comments, docstrings, Markdown and CI
workflows never count, nor do files under examples, docs, benchmarks, vendored code, tests or submodules.

Each reference keeps the repository directory its spec is resolved from: the file's own, moved by a ``cd``
(``cd "$(dirname "$0")"`` included), a ``--app-dir`` or ``--chdir`` option, a compose build context, or the
directory a Dockerfile ``WORKDIR`` holds by its ``COPY`` instructions. When that directory cannot be told
(a ``cd`` to a variable, ``PYTHONPATH``, a compose ``working_dir``, a ``WORKDIR`` no ``COPY`` places) or the
command names no app (``gunicorn -c conf.py``), the reference is still kept, with ``anchor`` None or an
empty ``spec``: it runs something, and nobody can say it is not another app.
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from stack_intel import code_paths
from stack_intel.file_reads import read_regular_file

# command: a server or fastapi command naming ``module:attribute`` (``path``: a ``.py`` file); fastapi-default:
# ``fastapi run`` with no path, which serves the ``[tool.fastapi] entrypoint`` of the directory it runs in;
# code: ``uvicorn.run("module:attribute")``; object: ``uvicorn.run(name)`` given an object of its module;
# project: ``[tool.fastapi] entrypoint``; script: a ``[project.scripts]`` console script (a function to call).
type Kind = Literal["command", "fastapi-default", "code", "object", "project", "script"]

NOT_RUN_DIRS = frozenset(
    {"examples", "example", "samples", "sample", "demo", "demos", "docs", "doc", "benchmarks", "benchmark"}
    | {"vendor", "third_party"}
)
_SERVERS = frozenset({"uvicorn", "gunicorn", "hypercorn", "granian", "daphne"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ash"})
_DIR_OPTIONS = frozenset({"--app-dir", "--chdir"})
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
_SPEC = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*")
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
_COMPOSE = re.compile(r"(?:docker-)?compose(?:[.-][\w.-]+)?\.ya?ml")
# ``$(dirname "$0")``, ``$(dirname "${BASH_SOURCE[0]}")``, and ``$(cd "$(dirname ...)" && pwd)`` around it: the
# directory of the script itself, written as _HERE before the line is split into words.
_HERE = "@script-dir@"
_SCRIPT_DIR = re.compile(r'\$\(\s*dirname\s+(?:--\s+)?"?\$(?:0|\{?BASH_SOURCE(?:\[0\])?\}?)"?\s*\)')
_CD_HERE = re.compile(r'\$\(\s*cd\s+(?:--\s+)?"?' + re.escape(_HERE) + r'"?[^)]*&&\s*pwd(?:\s+-P)?\s*\)')

type Reader = Callable[[str, "_Repo", str], Iterator["RunRef"]]


@dataclass(frozen=True)
class RunRef:
    """``spec``: ``module`` (with ``attribute``), a ``.py`` file (``path``), a name (``object``), or "" when the
    command names no app. ``anchor``: the repository directory it is resolved from ("" for the root), None
    when that cannot be told."""

    where: str
    file: str
    anchor: str | None
    spec: str
    attribute: str
    path: bool = False
    kind: Kind = "command"


def _join(base: str | None, rel: str) -> str | None:
    """``rel`` under the repository directory ``base``; None for an absolute path, a variable or one above
    the repository."""
    if base is None or not rel or rel.startswith("/") or "$" in rel or "~" in rel or "*" in rel:
        return None
    joined = posixpath.normpath(posixpath.join(base, rel)) if base else posixpath.normpath(rel)
    if joined == ".":
        return ""
    return None if joined.startswith("..") else joined


def _tokens(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return command.split()


class _Shell:
    """The directory a sequence of shell commands is in, as far as it can be told."""

    def __init__(self, anchor: str | None, file: str) -> None:
        self.anchor = anchor
        self.file = file
        self.script_dirs: set[str] = set()

    def refs(self, command: str, where: str) -> Iterator[RunRef]:
        command = _SCRIPT_DIR.sub(_HERE, command)
        command = _CD_HERE.sub(_HERE, command)
        segment: list[str] = []
        for token in [*_tokens(command), ";"]:
            if token not in _SEPARATORS:
                segment.append(token)
                continue
            if segment:
                yield from self._segment(segment, where)
            segment = []

    def _segment(self, words: list[str], where: str) -> Iterator[RunRef]:
        if len(words) == 1 and (assigned := _ASSIGNMENT.fullmatch(words[0])):
            if assigned[2] == _HERE:
                self.script_dirs.add(assigned[1])
            return
        if words[0] == "cd":
            target = words[1] if len(words) > 1 else ""
            for name in self.script_dirs:
                target = re.sub(rf"^\$(?:{name}\b|\{{{name}\}})", _HERE, target)
            if target == _HERE or target.startswith(f"{_HERE}/"):
                self.anchor = _join(posixpath.dirname(self.file), target.replace(_HERE, ".", 1))
            else:
                self.anchor = _join(self.anchor, target.removesuffix("/") or ".")
            return
        yield from segment_refs(words, self.anchor, where, self.file)


def command_refs(command: str, anchor: str | None, where: str, file: str) -> Iterator[RunRef]:
    """The apps one shell command line runs, resolved from ``anchor``."""
    yield from _Shell(anchor, file).refs(command, where)


def segment_refs(words: Sequence[str], anchor: str | None, where: str, file: str) -> Iterator[RunRef]:
    """The apps one simple command (its words, after any ``cd``) runs."""
    words = list(words)
    while words and (assigned := _ASSIGNMENT.fullmatch(words[0])):
        if assigned[1] == "PYTHONPATH":
            anchor = None
        words = words[1:]
    names = [posixpath.basename(word) for word in words]
    if names and names[0] in _SHELLS and "-c" in words[1:]:
        at = words.index("-c")
        if at + 1 < len(words):
            yield from command_refs(words[at + 1], anchor, where, file)
        return
    if any(name in _SERVERS for name in names):
        base = anchor
        for index, word in enumerate(words):
            option, _, value = word.partition("=")
            if option in _DIR_OPTIONS:
                base = _join(base, value or (words[index + 1] if index + 1 < len(words) else ""))
        specs = [word for word in words if _SPEC.fullmatch(word)]
        for word in specs:
            module, _, attribute = word.partition(":")
            yield RunRef(where, file, base, module, attribute)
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


# ── Readers, one per file kind ───────────────────────────────────────────


def _logical_lines(text: str, comment: str = "#") -> Iterator[tuple[int, str]]:
    """Lines joined over a trailing backslash; comment lines and blank lines dropped."""
    pending: list[str] = []
    start = 0
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(comment) or (not stripped and not pending):
            continue
        if not pending:
            start = number
        if stripped.endswith("\\"):
            pending.append(stripped[:-1])
            continue
        pending.append(stripped)
        yield start, " ".join(pending)
        pending = []
    if pending:
        yield start, " ".join(pending)


class _Image:
    """One Dockerfile stage: its ``WORKDIR`` and the directories its ``COPY`` instructions place."""

    def __init__(self, contexts: Sequence[str], files: frozenset[str], name: str | None = None) -> None:
        self.files = files
        self.contexts = list(dict.fromkeys(contexts))
        self.name = name
        self.workdir = "/"
        self.entry: tuple[int, list[str]] | None = None
        self.cmd: tuple[int, list[str]] | None = None
        self.copies: list[tuple[list[str], str, bool]] = []

    def _is_dir(self, rel: str) -> bool:
        return rel == "" or any(path.startswith(f"{rel}/") for path in self.files)

    def copy(self, words: list[str]) -> None:
        if any(word.startswith("--from") for word in words):
            return
        args = [word for word in words if not word.startswith("--")]
        if len(args) < 2:
            return
        *sources, dest = args
        if not dest.startswith("/"):
            dest = posixpath.join(self.workdir, dest)
        into = dest.endswith("/") or len(sources) > 1
        self.copies.append((sources, posixpath.normpath(dest), into))

    def cwd(self) -> str | None:
        """The repository directory the stage's ``WORKDIR`` holds, when every ``COPY`` that places it agrees."""
        for context in self.contexts:
            pairs: list[tuple[str, str]] = []
            valid = True
            for sources, dest, into in self.copies:
                for source in sources:
                    repo = _join(context, source.removesuffix("/") or ".")
                    if repo is None:
                        valid = False
                    elif repo in self.files:
                        pairs.append((dest if into else posixpath.dirname(dest), posixpath.dirname(repo)))
                    elif self._is_dir(repo):
                        pairs.append((dest, repo))  # COPY puts a directory's contents at dest, never the directory
                    else:
                        valid = False
            if not valid:
                continue
            found = {held for pair in pairs if (held := _holds(pair, self.workdir, self._is_dir)) is not None}
            return found.pop() if len(found) == 1 else None
        return None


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
) -> Iterator[tuple[int, list[str] | None, _Image]]:
    """Each ``RUN`` (line, words, its stage) as it comes, and each finished stage (0, None, the stage)."""
    image = _Image(contexts, files)
    for number, line in _logical_lines(text):
        keyword, _, argument = line.partition(" ")
        keyword, argument = keyword.upper(), argument.strip()
        if keyword == "FROM":
            yield 0, None, image
            words = argument.split()
            name = words[2] if len(words) == 3 and words[1].lower() == "as" else None
            image = _Image(contexts, files, name)
        elif keyword == "WORKDIR":
            image.workdir = posixpath.normpath(posixpath.join(image.workdir, argument)) if "$" not in argument else "$"
        elif keyword in ("COPY", "ADD"):
            image.copy(_tokens(argument))
        elif keyword == "RUN":
            yield number, _exec_words(argument), image
        elif keyword == "ENTRYPOINT":
            image.entry = (number, _exec_words(argument))
        elif keyword == "CMD":
            image.cmd = (number, _exec_words(argument))
    yield 0, None, image


def _dockerfile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    for number, words, image in _stages(text, (posixpath.dirname(rel), ""), repo.files):
        if words is not None:
            yield from segment_refs(words, image.cwd(), f"{rel}:{number}", rel)
            continue
        line = (image.cmd or image.entry or (0, None))[0]
        command = _command(image.entry[1] if image.entry else None, image.cmd[1] if image.cmd else None)
        if command is not None:
            yield from segment_refs(command, image.cwd(), f"{rel}:{line}", rel)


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
    if target is None:
        return stages[-1]
    return next((image for image in stages if image.name == target), None)


def _procfile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    anchor = posixpath.dirname(rel)
    for number, line in enumerate(text.splitlines(), 1):
        name, colon, command = line.partition(":")
        if colon and not name.lstrip().startswith("#") and re.fullmatch(r"[\w-]+", name.strip()):
            yield from command_refs(command, anchor, f"{rel}:{number}", rel)


def _recipes(text: str, anchor: str, rel: str, *, make: bool) -> Iterator[RunRef]:
    for number, line in enumerate(text.splitlines(), 1):
        if not (line.startswith("\t") if make else line[:1] in (" ", "\t")):
            continue
        command = line.strip().lstrip("@-+").strip()
        if command and not command.startswith("#"):
            yield from command_refs(command, anchor, f"{rel}:{number}", rel)


def _makefile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    return _recipes(text, posixpath.dirname(rel), rel, make=True)


def _justfile(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    return _recipes(text, posixpath.dirname(rel), rel, make=False)


def _shell_script(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    # A script runs in its caller's directory unless it moves to its own.
    shell = _Shell(None, rel)
    for number, line in _logical_lines(text):
        yield from shell.refs(line, f"{rel}:{number}")


def _compose(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    try:
        data = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - PyYAML raises YAMLError, ValueError, RecursionError
        return
    services = data.get("services") if isinstance(data, dict) else None
    for name, service in services.items() if isinstance(services, dict) else ():
        if not isinstance(service, dict):
            continue
        image = _image(repo, posixpath.dirname(rel), service["build"]) if "build" in service else None
        base = None if image is None or "working_dir" in service else image.cwd()
        given = {key: _service_words(service.get(key)) for key in ("entrypoint", "command")}
        if given["entrypoint"] is None and given["command"] is None:
            continue
        entry = given["entrypoint"] if "entrypoint" in service else image.entry[1] if image and image.entry else None
        cmd = given["command"] if "command" in service or "entrypoint" in service else None
        command = _command(entry, cmd)
        key = "command" if "command" in service else "entrypoint"
        if command is not None:
            yield from segment_refs(command, base, f"{rel} (services.{name}.{key})", rel)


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
        return
    scripts = data.get("scripts") if isinstance(data, dict) else None
    for name, command in scripts.items() if isinstance(scripts, dict) else ():
        if isinstance(command, str):
            yield from command_refs(command, anchor, f"{rel} (scripts.{name})", rel)


def _pyproject(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    anchor = posixpath.dirname(rel)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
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
            yield RunRef(f"{rel} {where}", rel, anchor, module, attribute, kind=kind)
        elif kind == "project" and value is not None:
            yield RunRef(f"{rel} {where}", rel, None, "", "", kind=kind)


def _python(text: str, repo: _Repo, rel: str) -> Iterator[RunRef]:
    """``uvicorn.run(...)`` and ``uvicorn.Config(...)`` calls: given ``"module:attribute"``, a name imported
    from an absolute module (taken as that module's attribute), another name (``object``, a name of this
    file), or anything else (an empty spec)."""
    if "uvicorn" not in text:
        return
    anchor = posixpath.dirname(rel)
    try:
        tree = code_paths.parse_python(text, rel)
    except code_paths.PARSE_ERRORS:
        return
    imported = {
        alias.asname or alias.name: (node.module, alias.name)
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module and not node.level
        for alias in node.names
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr in ("run", "Config")
            and isinstance(func.value, ast.Name)
            and func.value.id == "uvicorn"
        ):
            continue
        where = f"{rel}:{node.lineno}"
        arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "app"), None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _SPEC.fullmatch(arg.value):
            module, _, attribute = arg.value.partition(":")
            yield RunRef(where, rel, anchor, module, attribute, kind="code")
        elif isinstance(arg, ast.Name) and arg.id in imported:
            module, attribute = imported[arg.id]
            yield RunRef(where, rel, anchor, module, attribute, kind="code")
        elif isinstance(arg, ast.Name):
            yield RunRef(where, rel, anchor, arg.id, arg.id, kind="object")
        else:
            yield RunRef(where, rel, None, "", "", kind="code")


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

    def read(self, rel: str) -> str | None:
        if rel not in self.files:
            return None
        try:
            return read_regular_file(self.root / rel, self.root).decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None


def run_refs(root: Path, files: frozenset[str], submodules: frozenset[str]) -> list[RunRef]:
    """Every reference in the git-visible ``files`` of the repository at ``root``."""
    repo = _Repo(root, files)
    skipped = tuple(f"{path}/" for path in submodules)
    found: list[RunRef] = []
    for rel in sorted(files):
        parts = rel.split("/")
        if any(part.lower() in NOT_RUN_DIRS for part in parts[:-1]) or rel.startswith(skipped):
            continue
        if code_paths.is_test_path(rel) or rel.startswith(".github/"):
            continue
        reader = _reader(parts[-1])
        if reader is None:
            continue
        text = repo.read(rel)
        if text is not None:
            found.extend(reader(text, repo, rel))
    return found


__all__ = ["NOT_RUN_DIRS", "RunRef", "command_refs", "run_refs", "segment_refs"]
