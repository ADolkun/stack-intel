"""The lines of a repository that name a FastAPI app's file, for a choice between apps that ``init`` leaves open.

A search for the file's own names, not a reading of commands: it says where to look and nothing about what runs.
"""

from __future__ import annotations

import re
import stat
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path

from stack_intel.code_paths import is_test_path, read_file_bytes

_SHOWN = 3
# A lock file repeats names that start nothing.
_LOCK_NAMES = frozenset({"package-lock.json", "pnpm-lock.yaml"})
_MAX_BYTES = 500_000
_RUNS_ITSELF = re.compile(r"\buvicorn\.run\(")
# A commented-out line starts nothing. In Markdown "#" is a heading.
_COMMENT = ("#", "//")


def _suffixes(rel: str) -> tuple[list[str], list[str]]:
    """Every dotted module name and every path that ends ``rel``, a Python file."""
    parts = rel.split("/")
    modules = [*parts[:-1], parts[-1].removesuffix(".py")]
    if modules[-1] == "__init__":
        modules.pop()
    return [".".join(modules[at:]) for at in range(len(modules))], ["/".join(parts[at:]) for at in range(len(parts))]


def _naming(rel: str, shared: Counter[str]) -> re.Pattern[str] | None:
    """What names ``rel`` and no other file: ``module:attribute``, ``-m module`` or the path."""
    dotted, paths = _suffixes(rel)
    modules = "|".join(re.escape(name) for name in dotted if shared[name] == 1)
    files = "|".join(re.escape(path) for path in paths if shared[path] == 1)
    forms = []
    if modules:
        forms.append(rf"(?<![\w./-])(?:{modules}):(?=[A-Za-z_])")
        forms.append(rf"(?<![\w.-])-m[\s\"',=]+(?:{modules})(?![\w.])")
    if files:
        forms.append(rf"(?<![\w.-])(?:{files})(?![\w-]|\.\w)")
    return re.compile("|".join(forms)) if forms else None


def _texts(root: Path, tracked: Iterable[str]) -> Iterator[tuple[str, list[str]]]:
    for rel in sorted(tracked):
        name = rel.rsplit("/", 1)[-1]
        if is_test_path(rel) or name.endswith(".lock") or name in _LOCK_NAMES:
            continue
        try:
            # A link would name its target's lines a second time, or lines outside the repository.
            info = (root / rel).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                continue
            yield rel, read_file_bytes(root / rel).decode("utf-8").splitlines()
        except OSError, UnicodeDecodeError:
            continue


def named_at(root: Path, tracked: Collection[str], apps: Collection[str]) -> list[str]:
    """A line for each file of ``apps`` that the ``tracked`` files name: where, configs before docs, then where the
    file runs itself.
    """
    shared: Counter[str] = Counter()
    for rel in tracked:
        if rel.endswith(".py"):
            dotted, paths = _suffixes(rel)
            shared.update(set(dotted) | set(paths))
    naming = {rel: _naming(rel, shared) for rel in sorted(apps)}
    found: dict[str, list[tuple[bool, bool, str, int]]] = {rel: [] for rel in naming}
    for rel, lines in _texts(root, tracked):
        markdown = rel.endswith(".md")
        for number, line in enumerate(lines, 1):
            if not markdown and line.lstrip().startswith(_COMMENT):
                continue
            for app, pattern in naming.items():
                if rel == app:
                    if _RUNS_ITSELF.search(line):
                        found[app].append((True, False, rel, number))
                elif pattern is not None and pattern.search(line):
                    found[app].append((False, markdown, rel, number))
    said = []
    for app, places in found.items():
        if places:
            shown = ", ".join(f"{rel}:{number}" for _, _, rel, number in sorted(places)[:_SHOWN])
            more = f" and {len(places) - _SHOWN} more" if len(places) > _SHOWN else ""
            said.append(f"{app} is named at {shown}{more}")
    return said
