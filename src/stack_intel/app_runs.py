"""Where a repository runs an ASGI app by name, read from syntax only.

A reference is a server command (``uvicorn``, ``gunicorn``, ``hypercorn``, ``granian``, ``daphne``) naming
``module:attribute``, a ``fastapi run|dev`` command naming a file, a ``uvicorn.run("module:attribute")``
call, or a ``pyproject.toml`` entry. Commands are read where they run: Dockerfile ``CMD``, ``ENTRYPOINT`` and
``RUN`` instructions, Procfile process lines, compose ``command`` and ``entrypoint``, Makefile and justfile
recipe lines, and ``package.json`` scripts. Comments, docstrings, Markdown and CI workflows never count, nor
do files under examples, docs, benchmarks, vendored code, tests or submodules.

Each reference keeps the directory its spec is resolved from: the file's own, moved by a ``cd`` before the
command, a ``--app-dir`` or ``--chdir`` option, or a compose service's build context.
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from stack_intel import code_paths
from stack_intel.file_reads import read_regular_file

type Kind = Literal["command", "code", "project", "script"]

NOT_RUN_DIRS = frozenset(
    {"examples", "example", "samples", "sample", "demo", "demos", "docs", "doc", "benchmarks", "benchmark"}
    | {"vendor", "third_party"}
)
_SERVERS = frozenset({"uvicorn", "gunicorn", "hypercorn", "granian", "daphne"})
_DIR_OPTIONS = frozenset({"--app-dir", "--chdir"})
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
_SPEC = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*")
_COMPOSE = re.compile(r"(?:docker-)?compose(?:[.-][\w.-]+)?\.ya?ml")
_DOCKER_INSTRUCTION = re.compile(r"(CMD|ENTRYPOINT|RUN)\s+(.*)", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class RunRef:
    """``spec`` is ``module`` (with ``attribute``) or, with ``path``, a ``.py`` file; ``anchor`` is the
    repository directory it is resolved from ("" for the root). ``kind``: a command, a
    ``uvicorn.run`` call in the module ``where`` names (``anchor`` is that module's directory), or a
    ``pyproject.toml`` entry (``anchor`` is the project's directory): ``project`` for ``[tool.fastapi]
    entrypoint``, ``script`` for a ``[project.scripts]`` console script, which names a callable to run
    rather than an app to serve."""

    where: str
    file: str
    anchor: str
    spec: str
    attribute: str
    path: bool = False
    kind: Kind = "command"


def _join(base: str, rel: str) -> str | None:
    """``rel`` under the repository directory ``base``; None for an absolute path, a variable or one above
    the repository."""
    if not rel or rel.startswith("/") or "$" in rel or "~" in rel:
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


def command_refs(command: str, anchor: str, where: str, file: str) -> Iterator[RunRef]:
    """The apps one shell command line runs, resolved from ``anchor``."""
    tokens = _tokens(command)
    current: str | None = anchor
    segment: list[str] = []
    for token in [*tokens, ";"]:
        if token not in _SEPARATORS:
            segment.append(token)
            continue
        if segment[:1] == ["cd"] and len(segment) == 2 and current is not None:
            current = _join(current, segment[1])
        elif current is not None:
            yield from _segment_refs(segment, current, where, file)
        segment = []


def _segment_refs(words: Sequence[str], anchor: str, where: str, file: str) -> Iterator[RunRef]:
    names = [posixpath.basename(word) for word in words]
    for index, word in enumerate(words):
        if word == "-c" and index + 1 < len(words):
            yield from command_refs(words[index + 1], anchor, where, file)
            return
    if any(name in _SERVERS for name in names):
        base: str | None = anchor
        for index, word in enumerate(words):
            option, _, value = word.partition("=")
            if option in _DIR_OPTIONS and base is not None:
                given = value or (words[index + 1] if index + 1 < len(words) else "")
                base = _join(base, given)
        if base is None:
            return
        for word in words:
            if _SPEC.fullmatch(word):
                module, _, attribute = word.partition(":")
                yield RunRef(where, file, base, module, attribute)
        return
    if "fastapi" in names:
        at = names.index("fastapi")
        if words[at + 1 : at + 2] not in (["run"], ["dev"]):
            return
        rest = list(words[at + 2 :])
        attribute = "app"
        for index, word in enumerate(rest):
            option, _, value = word.partition("=")
            if option == "--app":
                attribute = value or (rest[index + 1] if index + 1 < len(rest) else "")
        for word in rest:
            if word.endswith(".py") and (path := _join(anchor, word)) is not None:
                yield RunRef(where, file, "", path, attribute, path=True)


# ── Readers, one per file kind ───────────────────────────────────────────


def _dockerfile(text: str, anchor: str, rel: str) -> Iterator[RunRef]:
    logical: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 0
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#") or (not stripped and pending):
            continue
        if not pending:
            start = number
        if stripped.endswith("\\"):
            pending.append(stripped[:-1])
            continue
        pending.append(stripped)
        logical.append((start, " ".join(pending)))
        pending = []
    for number, line in logical:
        match = _DOCKER_INSTRUCTION.fullmatch(line)
        if match is None:
            continue
        argument = match[2].strip()
        if argument.startswith("["):
            try:
                words = json.loads(argument)
            except ValueError:
                continue
            if isinstance(words, list) and all(isinstance(word, str) for word in words):
                yield from _segment_refs(words, anchor, f"{rel}:{number}", rel)
            continue
        yield from command_refs(argument, anchor, f"{rel}:{number}", rel)


def _procfile(text: str, anchor: str, rel: str) -> Iterator[RunRef]:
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


def _compose(text: str, anchor: str, rel: str) -> Iterator[RunRef]:
    try:
        data = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - PyYAML raises YAMLError, ValueError, RecursionError
        return
    services = data.get("services") if isinstance(data, dict) else None
    for name, service in services.items() if isinstance(services, dict) else ():
        if not isinstance(service, dict):
            continue
        build = service.get("build")
        context = build.get("context") if isinstance(build, dict) else build
        base = _join(anchor, context) if isinstance(context, str) else anchor
        if base is None:
            continue
        for key in ("command", "entrypoint"):
            value = service.get(key)
            where = f"{rel} (services.{name}.{key})"
            if isinstance(value, str):
                yield from command_refs(value, base, where, rel)
            elif isinstance(value, list) and all(isinstance(word, str) for word in value):
                yield from _segment_refs(value, base, where, rel)


def _package_json(text: str, anchor: str, rel: str) -> Iterator[RunRef]:
    try:
        data = json.loads(text)
    except ValueError:
        return
    scripts = data.get("scripts") if isinstance(data, dict) else None
    for name, command in scripts.items() if isinstance(scripts, dict) else ():
        if isinstance(command, str):
            yield from command_refs(command, anchor, f"{rel} (scripts.{name})", rel)


def _pyproject(text: str, anchor: str, rel: str) -> Iterator[RunRef]:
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


def _python(text: str, rel: str) -> Iterator[RunRef]:
    """``uvicorn.run("module:attribute")`` and ``uvicorn.Config("module:attribute")`` calls; a call given the
    app object names no module."""
    if "uvicorn" not in text:
        return
    try:
        tree = code_paths.parse_python(text, rel)
    except code_paths.PARSE_ERRORS:
        return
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
        arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "app"), None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _SPEC.fullmatch(arg.value):
            module, _, attribute = arg.value.partition(":")
            yield RunRef(f"{rel}:{node.lineno}", rel, posixpath.dirname(rel), module, attribute, kind="code")


def _reader(name: str):
    lower = name.lower()
    if lower.startswith(("dockerfile", "containerfile")) or lower.endswith((".dockerfile", ".containerfile")):
        return _dockerfile
    if lower == "procfile" or lower.startswith("procfile."):
        return _procfile
    if lower in ("makefile", "gnumakefile") or lower.endswith(".mk"):
        return lambda text, anchor, rel: _recipes(text, anchor, rel, make=True)
    if lower in ("justfile", ".justfile"):
        return lambda text, anchor, rel: _recipes(text, anchor, rel, make=False)
    if _COMPOSE.fullmatch(lower):
        return _compose
    if lower == "package.json":
        return _package_json
    if lower == "pyproject.toml":
        return _pyproject
    if lower.endswith(".py"):
        return lambda text, anchor, rel: _python(text, rel)
    return None


def run_refs(root: Path, files: frozenset[str], submodules: frozenset[str]) -> list[RunRef]:
    """Every reference in the git-visible ``files`` of the repository at ``root``."""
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
        try:
            text = read_regular_file(root / rel, root).decode("utf-8")
        except OSError, UnicodeDecodeError:
            continue
        found.extend(reader(text, posixpath.dirname(rel), rel))
    return found


__all__ = ["NOT_RUN_DIRS", "RunRef", "command_refs", "run_refs"]
