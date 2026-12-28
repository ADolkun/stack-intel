r"""``@path`` imports in the instruction files Claude Code and Copilot CLI expand.

Files: every git-visible ``CLAUDE.md`` and ``AGENTS.md``, ``.claude/CLAUDE.md``,
``.github/copilot-instructions.md``, the ``.claude/rules`` files and every file
Claude Code loads through their imports.

Followed, as Claude Code 2.1.358 was seen to do it (its InstructionsLoaded hook): up to
``MAX_HOPS`` imports deep, depth first, each file once; tokens from Markdown text and
table cells (not code spans or fences); relative to the folder of the importing file
after its symlinks, ``~/`` and absolute paths too; only into the text files in
``_FOLLOWED``. Nothing outside the repository is read.

Reported as missing: a narrower grammar, ``@`` at the start of a text run or after
whitespace, not escaped as ``\@``, then a path whose last segment ends in ``.md``,
or that starts with ``./`` or ``../`` and names a Markdown or text file or has no
extension. A ``#fragment`` is dropped. Quoted, absolute and ``~`` paths, table cells
and every other ``@word`` (``@types/node``, mentions) are not imports this check can
prove. A target resolves when it is a git-visible file or directory relative to the
importing file (Claude Code) or to the repository root (Copilot's base is
unconfirmed, so either counts). A target outside the repository, in an
uninitialized submodule, or one git ignores is not checked: it may exist on the
reader's machine.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from stack_intel.agent_frontmatter import after_frontmatter, finding, read_text
from stack_intel.code_paths import split_source_lines
from stack_intel.doc_report import Finding
from stack_intel.file_reads import read_regular_text
from stack_intel.markdown_facts import doc_facts_from_text, html_blocks
from stack_intel.repo_files import RepoFiles

_FIXED_FILES = (".claude/CLAUDE.md", ".github/copilot-instructions.md")
_ANY_DEPTH = ("CLAUDE.md", "AGENTS.md")
_TOKEN = re.compile(r"(?:^|(?<=\s))@((?:\\ |\S)+)")
_NAME_END = re.compile(r"[\w/-]$")
_TEXT_SUFFIXES = frozenset({"", ".md", ".mdx", ".markdown", ".txt"})
MAX_HOPS = 4
# The extensions Claude Code 2.1.358 was seen to import, of 143 tried.
_EXTENSIONS = """
adoc astro bash bat c cc cfg cjs clj cmake cmd conf cpp cs css csv cts dart diff env erl ex exs fish go gql gradle
graphql h hpp hs htm html ini java js json jsx kt kts less lock log lua make md mjs ml mts org patch php pl properties
proto ps1 py pyi r rb rs rst sass scala scss sh sql svelte swift tex text toml ts tsx txt vue xml yaml yml zsh
"""
_FOLLOWED = frozenset(["", *(f".{name}" for name in _EXTENSIONS.split())])
# Claude Code 2.1.358 takes no other ``@`` word for a path: not ``@{name}``, ``@(app)/x`` or ``@中.md``.
_PATH_START = re.compile(r"~/|[A-Za-z0-9._/-]")
_TRAILING = ".,;:!?)]}"


def import_files(visible: Collection[str]) -> list[str]:
    return sorted(rel for rel in visible if rel in _FIXED_FILES or posixpath.basename(rel) in _ANY_DEPTH)


def import_path(token: str) -> str | None:
    """The path ``token`` (the text after ``@``) imports, or None when it is not
    an import this check can prove.
    """
    path = token.replace("\\ ", " ").partition("#")[0]
    if path[:1] in ("/", "~") or not _PATH_START.match(path):
        return None
    if posixpath.basename(path).lower().endswith(".md"):
        return path
    suffix = posixpath.splitext(posixpath.basename(path))[1].lower()
    if path.startswith(("./", "../")) and _NAME_END.search(path) and suffix in _TEXT_SUFFIXES:
        return path
    return None


@dataclass(frozen=True)
class _Import:
    rel: str
    line: int
    token: str
    candidates: tuple[str, ...]


def _candidates(rel: str, path: str) -> tuple[str, ...]:
    out = []
    for base in (posixpath.dirname(rel), ""):
        target = posixpath.normpath(posixpath.join(base, path))
        if target != ".." and not target.startswith("../") and target not in out:
            out.append(target)
    return tuple(out)


def _imports(rel: str, text: str) -> list[_Import]:
    found = []
    for line, token, table in _tokens(rel, text):
        path = import_path(token)
        if table or path is None:
            continue
        candidates = _candidates(rel, path)
        if candidates:
            found.append(_Import(rel, line, "@" + token, candidates))
    return found


def _tokens(rel: str, text: str) -> list[tuple[int, str, bool]]:
    """``(line, the text after @, in a table)`` of each unescaped ``@`` word, in order; frontmatter has none."""
    text = _blank_frontmatter(text)
    facts, _ = doc_facts_from_text(rel, text)
    if facts is None:
        return []
    found = []
    source_lines = split_source_lines(text)
    for run in facts.text_runs:
        raw = source_lines[run.line - 1] if run.line <= len(source_lines) else ""
        tokens = (match.group(1) for match in _TOKEN.finditer(run.text))
        found.extend((run.line, token, run.context == "table") for token in tokens if "\\@" + token not in raw)
    return found


def _blank_frontmatter(text: str) -> str:
    """``text`` with empty lines in place of its frontmatter, so what follows keeps its line."""
    text = text.removeprefix("\ufeff")
    body = after_frontmatter(text)
    return "\n" * text[: len(text) - len(body)].count("\n") + body


def _without_comments(html: str) -> str:
    kept: list[str] = []
    at = 0
    while (start := html.find("<!--", at)) >= 0 and (end := html.find("-->", start + 4)) >= 0:
        kept.append(html[at:start])
        at = end + 3
    return "".join((*kept, html[at:]))


def _claude_paths(rel: str, text: str) -> list[str]:
    """The paths Claude Code imports from ``text``, in order. In an HTML block that starts with a comment it
    also reads what is left after the comments, as written: no Markdown applies there.
    """
    tokens = [(line, token) for line, token, _ in _tokens(rel, text)]
    if "<!--" in text:
        for line, html in html_blocks(_blank_frontmatter(text)):
            # An unclosed comment hides the rest of the file from Claude Code too.
            if html.lstrip().startswith("<!--") and "-->" in html:
                tokens.extend((line, match.group(1)) for match in _TOKEN.finditer(_without_comments(html)))
        tokens.sort(key=lambda found: found[0])
    return list(dict.fromkeys(path for _, token in tokens if (path := _claude_path(token)) is not None))


def _claude_path(token: str) -> str | None:
    path = token.replace("\\ ", " ").partition("#")[0]
    trimmed = path.rstrip(_TRAILING)
    if trimmed.lower().endswith(".md"):
        path = trimmed
    return path if _PATH_START.match(path) else None


def imported_paths(rel: str, text: str) -> list[str]:
    """Every repository path an import in ``text`` (the file ``rel``) may name, from its folder or the root."""
    return [path for item in _imports(rel, text) for path in item.candidates]


class Tree(NamedTuple):
    """The repository the imports are followed in: the work tree, or a commit."""

    root: str  # its real absolute path
    real: Callable[[str], str | None]  # a repository path with its symlinks resolved, None when that leaves it
    is_file: Callable[[str], bool]
    read: Callable[[str], str | None]


def worktree(repo_root: Path, is_file: Callable[[str], bool]) -> Tree:
    root = os.path.realpath(repo_root)

    def real(rel: str) -> str | None:
        return _inside(root, os.path.realpath(f"{root}/{rel}"))

    def read(rel: str) -> str | None:
        try:
            return read_regular_text(repo_root / rel, repo_root, encoding="utf-8-sig", errors="replace")
        except OSError:
            return None

    return Tree(root, real, is_file, read)


def _inside(root: str, path: str) -> str | None:
    rel = posixpath.relpath(path, root)
    return None if rel == ".." or rel.startswith("../") else rel


def committed(
    repo_root: Path, paths: Collection[str], links: Mapping[str, str], blob: Callable[[str], str | None]
) -> Tree:
    """A commit's tree: ``paths`` its files, ``links`` its symlinks with their targets, ``blob`` a file's text."""

    def real(rel: str) -> str | None:
        done, parts, followed = "", rel.split("/"), 0
        while parts:
            done = posixpath.join(done, parts.pop(0))
            if (target := links.get(done)) is not None:
                joined = posixpath.normpath(posixpath.join(posixpath.dirname(done), target))
                followed += 1
                # 40 is the kernel's own limit on a chain of links.
                if followed > 40 or joined == ".." or joined.startswith(("/", "../")):
                    return None
                done, parts = "", [*joined.split("/"), *parts]
        return done

    def read(rel: str) -> str | None:
        target = real(rel)
        return None if target is None else blob(target)

    return Tree(os.path.realpath(repo_root), real, paths.__contains__, read)


def _resolve(tree: Tree, importer: str, path: str) -> tuple[str, str] | None:
    """The file Claude Code loads for ``path`` written in ``importer`` (a real path), as ``(name, real path)``."""
    if path.startswith("~/"):
        path = Path(path).expanduser().as_posix()
    if path.startswith("/"):
        target = _inside(tree.root, os.path.realpath(path))
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(importer), path))
    if target is None or target == ".." or target.startswith("../"):
        return None
    real = tree.real(target)
    if real is None or not tree.is_file(real) or posixpath.splitext(real)[1].lower() not in _FOLLOWED:
        return None
    return (target if tree.is_file(target) else real), real


def session_roots(visible: Collection[str]) -> tuple[list[str], list[list[str]]]:
    """The instruction files Claude Code reads imports from: those of a session's start at the root, in its
    order, and those it reads later, folder by folder. Copilot's file is not one, nor is an ``AGENTS.md``
    with a Claude file in its own folder or at the root.
    """
    claude = [rel for rel in visible if posixpath.basename(rel) in ("CLAUDE.md", "CLAUDE.local.md")]

    def folder(rel: str) -> str:
        return posixpath.dirname(rel).removesuffix(".claude").rstrip("/")

    guarded = {folder(rel) for rel in claude}
    agents = [
        rel
        for rel in import_files(visible)
        if posixpath.basename(rel) == "AGENTS.md" and not guarded.intersection(("", folder(rel)))
    ]
    start = [rel for rel in ("CLAUDE.md", ".claude/CLAUDE.md") if rel in visible]
    start = start or [rel for rel in agents if rel == "AGENTS.md"]
    later: dict[str, list[str]] = {}
    # ``pkg/CLAUDE.md`` sorts before ``pkg/.claude/CLAUDE.md`` by depth, the order they are read in.
    for rel in sorted({*claude, *agents}.difference(start), key=lambda rel: (rel.count("/"), rel)):
        if posixpath.basename(rel) != "CLAUDE.local.md":
            later.setdefault(folder(rel), []).append(rel)
    return start, list(later.values())


def loaded(
    tree: Tree, start: Iterable[str], rules: Iterable[str] = (), later: Iterable[Iterable[str]] = ()
) -> dict[str, int]:
    """The files Claude Code loads by import, each with the fewest hops it is read at; a file read at
    ``MAX_HOPS`` has its own imports left alone. The ``start`` files share what they have read, each rule
    goes on from there, and each group of ``later`` starts afresh.
    """
    reached: dict[str, int] = {}
    imports: dict[str, list[tuple[str, str]]] = {}

    def children(rel: str, real: str) -> list[tuple[str, str]]:
        if real not in imports:
            text = tree.read(rel)
            paths = () if text is None else _claude_paths(rel, text)
            imports[real] = [found for path in paths if (found := _resolve(tree, real, path)) is not None]
        return imports[real]

    def follow(rel: str, real: str, hops: int, seen: set[str]) -> None:
        if real in seen:
            return
        seen.add(real)
        if hops:
            reached[rel] = min(hops, reached.get(rel, hops))
        if hops == MAX_HOPS:
            return
        for target, its_real in children(rel, real):
            follow(target, its_real, hops + 1, seen)

    def walk(root: str, seen: set[str]) -> None:
        if (real := tree.real(root)) is not None:
            follow(root, real, 0, seen)

    shared: set[str] = set()
    for root in start:
        walk(root, shared)
    # Rules load side by side: in a real run the shorter of two chains to one file won.
    for root in rules:
        walk(root, set(shared))
    for group in later:
        seen: set[str] = set()
        for root in group:
            walk(root, seen)
    return reached


class Imports(NamedTuple):
    read: list[str]  # the files whose imports were read
    targets: list[str]  # the Markdown files they import, each a git-visible file


def _markdown_target(files: RepoFiles, found: _Import) -> str | None:
    return next((c for c in found.candidates if c in files.files and c.lower().endswith(".md")), None)


def _markdown(reached: Iterable[str]) -> set[str]:
    return {rel for rel in reached if rel.lower().endswith(".md")}


def targets(repo_root: Path, files: RepoFiles, rules: Collection[str]) -> list[str]:
    """The Markdown files the imports of ``import_files`` and ``rules`` lead to."""
    tree = worktree(repo_root, files.files.__contains__)
    start, later = session_roots(files.files)
    found = _markdown(loaded(tree, start, rules, later))
    # One import deep from every instruction file, whichever tool reads it.
    for rel in import_files(files.files):
        text = tree.read(rel)
        for item in _imports(rel, text) if text is not None else ():
            if (target := _markdown_target(files, item)) is not None:
                found.add(target)
    return sorted(found)


def check(repo_root: Path, files: RepoFiles, rules: Collection[str], findings: list[Finding]) -> Imports:
    """Report each import whose target does not exist."""
    read = import_files(files.files)
    roots = sorted({*read, *rules})
    tree = worktree(repo_root, files.files.__contains__)
    start, later = session_roots(files.files)
    reached = loaded(tree, start, rules, later)
    nested = sorted(rel for rel in _markdown(reached) - set(roots) if reached[rel] < MAX_HOPS)
    unresolved: list[_Import] = []
    imported = _markdown(reached)
    for rel in [*roots, *nested]:
        # The rules check already reports a rule that cannot be read.
        text = read_text(repo_root, rel, [] if rel in rules and rel not in read else findings)
        if text is None:
            continue
        real = tree.real(rel)
        for found in _imports(rel, text):
            if rel in read and (target := _markdown_target(files, found)) is not None:
                imported.add(target)
            candidates = found.candidates
            if real is not None and real != rel:
                candidates = (*candidates, *_candidates(real, import_path(found.token[1:]) or ""))
            if any(files.exists(c) or files.uninitialized_submodule_of(c) for c in candidates):
                continue
            unresolved.append(replace(found, candidates=candidates))
    asked = {c for found in unresolved for c in found.candidates}
    present = {c for c in asked if (repo_root / c).exists()}
    answered = files.ignored(asked) | (present - files.users_own(present))
    findings.extend(
        finding(found.rel, found.line, found.token, f"{found.token} imports a file that does not exist")
        for found in unresolved
        if not answered.intersection(found.candidates)
    )
    return Imports(read, sorted(imported))
