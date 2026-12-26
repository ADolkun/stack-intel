"""The lines of a repository that name a FastAPI app's file, for a choice between apps that ``init`` leaves open.

A search for the file's own names, not a reading of commands: it says where to look and nothing about what runs.
"""

from __future__ import annotations

import ast
import re
import stat
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from stack_intel.code_paths import PARSE_ERRORS, is_test_path, parse_python, read_file_bytes

_SHOWN = 3
# A line for each of dozens of apps helps nobody choose, and each app is another search of every line.
_MOST_APPS = 10
# A lock file repeats names that start nothing.
_LOCK_NAMES = frozenset({"package-lock.json", "pnpm-lock.yaml"})
_MAX_BYTES = 500_000
_DOC_SUFFIXES = (".md", ".mdx", ".rst")
# A commented-out line starts nothing. In a doc "#" is a heading.
_COMMENT = ("#", "//", "::", "<!--")
_RUNS_ITSELF = re.compile(r"\buvicorn\.run\(")
# A path as a command writes it, variables and all. A URL's starts with "//".
_PATH = re.compile(r"(?<![\w./~$@+\\{}<>-])[\w./~$@+\\{}<>-]*\.py(?![\w-]|\.\w)")
# `main:main` is also what git pushes.
_GIT = re.compile(r"\bgit\b")
# `app:app` is also a user and group, the usual owner of a container's files.
_ACCOUNT = re.compile(
    r"""(?:\b(?:chown|gosu|su-exec)(?:[\s"',]+-[^\s"',]+)*|\bUSER|--chown|--user|\buser:)[\s"',=]*$"""
)
# One word after `-m`, as in `pytest -m api`, is a module only for a Python that runs it.
_PYTHON = r"""(?:\bpython[\d.]*|\buv[\s"',]+run)(?:[\s"',]+-[A-Za-ln-z]+)*[\s"',]+"""
_MODULE_START = r"(?<![\w./-])"


def _suffixes(rel: str) -> tuple[dict[str, str], dict[str, str]]:
    """Every dotted module name and every path that ends ``rel``, a Python file, each with the folder it starts in."""
    parts = rel.split("/")
    modules = [*parts[:-1], parts[-1].removesuffix(".py")]
    if modules[-1] == "__init__":
        modules.pop()
    folders = ["".join(f"{part}/" for part in parts[:at]) for at in range(len(parts))]
    return (
        {".".join(modules[at:]): folders[at] for at in range(len(modules))},
        {"/".join(parts[at:]): folders[at] for at in range(len(parts))},
    )


@dataclass(frozen=True)
class _App:
    rel: str
    # What the file is called, and for each name the folders of every file called that.
    modules: Mapping[str, str]
    paths: Mapping[str, str]
    folders: Mapping[str, Collection[str]]
    forms: re.Pattern[str] | None
    # What the file binds that a server can be given. `api:latest` names a module of one word, and no such thing.
    launchable: Collection[str]

    def _owns(self, name: str, folder: str, mentioner: str) -> bool:
        """Whether ``name`` in ``mentioner`` is this file: no other has it, or ``mentioner`` is in the folder this one
        is named from, as a service's own Dockerfile is, and no other is named from a folder below that one.
        """
        folders = self.folders[name]
        below = any(other != folder and other.startswith(folder) for other in folders)
        return len(folders) == 1 or (mentioner.startswith(folder) and not below)

    def may_be_in(self, text: str) -> bool:
        """A cheap test that spares most files the search of their lines: every form holds one of these."""
        stems = {path.removesuffix(".py").rsplit("/", 1)[-1] for path in self.paths}
        stems.update(name.rsplit(".", 1)[-1] for name in self.modules)
        return any(f"{stem}.py" in text or f"{stem}:" in text or ("-m" in text and stem in text) for stem in stems)

    def named_in(self, line: str, mentioner: str) -> bool:
        if self.forms is not None:
            for found in self.forms.finditer(line):
                kind = found.lastgroup or ""
                if kind == "attribute":
                    name = found["word"]
                    if (
                        found["attribute"] not in self.launchable
                        or _GIT.search(line)
                        or _ACCOUNT.search(line, 0, found.start())
                    ):
                        continue
                else:
                    name = found[kind]
                if self._owns(name, self.modules[name], mentioner):
                    return True
        for found in _PATH.finditer(line):
            written = found[0]
            if written.startswith("//"):
                continue
            # From the root, the home folder or a variable, the start of the path is another system's.
            anywhere = written.startswith(("/", "~", "$"))
            while written.startswith(("./", "../")):
                written = written.partition("/")[2]
            for path, folder in self.paths.items():
                if (written.endswith(f"/{path}") if anywhere else written == path) and self._owns(
                    path, folder, mentioner
                ):
                    return True
        return False


def _forms(modules: Iterable[str]) -> re.Pattern[str] | None:
    """``module:attribute`` and ``-m module``, the module in the one group that matches."""
    one = "|".join(re.escape(name) for name in modules if "." not in name)
    dotted = "|".join(re.escape(name) for name in modules if "." in name)
    forms = []
    if one:
        forms.append(rf"{_MODULE_START}(?P<word>{one}):(?P<attribute>[A-Za-z_]\w*)")
        forms.append(rf"""{_PYTHON}-m[\s"',=]*(?P<run>{one})(?![\w.])""")
    if dotted:
        forms.append(rf"{_MODULE_START}(?P<object>{dotted}):(?=[A-Za-z_])")
        forms.append(rf"""(?<![\w.-])-m[\s"',=]*(?P<module>{dotted})(?![\w.])""")
    return re.compile("|".join(forms)) if forms else None


def _launchable(path: Path) -> set[str]:
    """The names ``path`` binds at its top level with a def or an assignment, and imports that no class would be."""
    try:
        pending: list[ast.AST] = list(parse_python(read_file_bytes(path).decode("utf-8")).body)
    except (OSError, *PARSE_ERRORS):
        return set()
    names: set[str] = set()
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            names.update(bound for alias in node.names if (bound := alias.asname or alias.name)[:1].islower())
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
        elif not isinstance(node, ast.ClassDef | ast.expr):
            pending.extend(ast.iter_child_nodes(node))
    return names


def _apps(root: Path, tracked: Collection[str], apps: Collection[str]) -> list[_App]:
    folders: dict[str, set[str]] = {}
    for rel in tracked:
        if rel.endswith(".py"):
            for names in _suffixes(rel):
                for name, folder in names.items():
                    folders.setdefault(name, set()).add(folder)
    found = []
    for rel in sorted(apps):
        modules, paths = _suffixes(rel)
        found.append(_App(rel, modules, paths, folders, _forms(modules), _launchable(root / rel)))
    return found


def _texts(root: Path, tracked: Iterable[str]) -> Iterator[tuple[str, str]]:
    for rel in sorted(tracked):
        name = rel.rsplit("/", 1)[-1]
        if is_test_path(rel) or name.endswith(".lock") or name in _LOCK_NAMES:
            continue
        try:
            # A link would name its target's lines a second time, or lines outside the repository.
            info = (root / rel).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                continue
            yield rel, read_file_bytes(root / rel).decode("utf-8")
        except OSError, UnicodeDecodeError:
            continue


def named_at(root: Path, tracked: Collection[str], apps: Collection[str]) -> list[str]:
    """A line for each file of ``apps`` that the ``tracked`` files name: where, configs before docs, then where the
    file runs itself. None at all for more apps than a reader would compare.
    """
    if len(apps) > _MOST_APPS:
        return []
    sought = _apps(root, tracked, apps)
    found: dict[str, list[tuple[bool, bool, str, int]]] = {app.rel: [] for app in sought}
    for rel, text in _texts(root, tracked):
        here = [app for app in sought if rel == app.rel or app.may_be_in(text)]
        if not here:
            continue
        doc = rel.endswith(_DOC_SUFFIXES)
        for number, line in enumerate(text.splitlines(), 1):
            if not doc and line.lstrip().startswith(_COMMENT):
                continue
            for app in here:
                if rel == app.rel:
                    if _RUNS_ITSELF.search(line):
                        found[rel].append((True, False, rel, number))
                elif app.named_in(line, rel):
                    found[app.rel].append((False, doc, rel, number))
    said = []
    for app, places in found.items():
        if places:
            shown = ", ".join(f"{rel}:{number}" for _, _, rel, number in sorted(places)[:_SHOWN])
            more = f" and {len(places) - _SHOWN} more" if len(places) > _SHOWN else ""
            said.append(f"{app} is named at {shown}{more}")
    return said
