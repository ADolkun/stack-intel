"""Pure rules of the docs check: its settings from the config's ``[docs]`` table, globs, and how a code span,
fence line or prose run names a route, a repository path or a code symbol.

Nothing here reads Markdown or touches git: the regexes run over text that
``markdown_facts`` already extracted (a code span, one fence line, one prose
run), and route/path/symbol matching works on plain strings and sets, so
``doc_refs`` can resolve the results against injected inputs.
"""

from __future__ import annotations

import contextlib
import functools
import json
import posixpath
import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol

from stack_intel import agent_card
from stack_intel.agent_globs import path_glob
from stack_intel.code_paths import SKIP_DIRS, rel_posix
from stack_intel.config import (
    CONFIG_REL,
    DOC_CHECKS,
    Config,
    DocIgnore,
    DocRule,
    DocsConfig,
    PageKind,
    Reachability,
)
from stack_intel.doc_regions import Generated
from stack_intel.file_reads import read_regular_text
from stack_intel.problems import Problem, limitation
from stack_intel.route_paths import PARAM_RE

# The stage every docs-check problem carries, whichever module finds it.
STAGE = "doc refs"

# A failing status fails the check; every other status passes. Orphans and
# unused ignore entries are file-level findings, not reference statuses.
BROKEN_STATUSES = frozenset(
    {
        "missing",
        "anchor_missing",
        "method_differs",
        "weak_param",
        "unmounted",
        "ambiguous",
        "wrong_file",
        "stale",
        "invalid_region",
    }
)


# Rules for docs no user rule covers; ``default_rule_for`` says which doc gets
# which. ADRs and decision logs get none: they are checked in full.
CHANGELOG_RULE = DocRule(
    paths=(),
    checks=("links",),
    reason="a changelog describes past releases; the names in it need not exist now",
)
DEFAULT_RULES: tuple[DocRule, ...] = (CHANGELOG_RULE,)

_CHANGELOG_STEM_RE = re.compile(r"(?:changelog|changes|releases|release-?notes)(?:[-_.]v?\d[\w.-]*)?", re.IGNORECASE)
# The older names are plain words, so only their upper-case convention counts.
_NEWS_STEM_RE = re.compile(r"(?:HISTORY|NEWS)(?:[-_.]v?\d[\w.-]*)?")
_CHANGELOG_DIRS = frozenset({"release-notes", "releasenotes"})
_AGENT_DIRS = frozenset({".claude", ".agents", ".github"})
_AGENT_FILES = frozenset({"skill.md", "agents.md", "claude.md", "copilot-instructions.md"})


def _in_skill(parts: list[str]) -> bool:
    """Whether the path lies inside a skill of a conventional skill root (``.claude/skills/<name>/...``)."""
    return any(
        part in _AGENT_DIRS and parts[index + 1 : index + 2] == ["skills"] and len(parts) > index + 3
        for index, part in enumerate(parts)
    )


def is_instruction_file(rel: str) -> bool:
    """An agent's instruction file by its name or folder; a file inside a skill goes by its name like any doc."""
    parts = rel.split("/")
    name = parts[-1].lower()
    return (
        bool(_AGENT_DIRS.intersection(parts) and not _in_skill(parts))
        or name in _AGENT_FILES
        or name.endswith(".instructions.md")
    )


def default_rule_for(rel: str) -> DocRule | None:
    """The built-in rule for a doc: a changelog (its file name is exactly
    ``changelog``, ``changes``, ``releases`` or ``release-notes`` in any letter
    case, ``HISTORY`` or ``NEWS`` in capitals, each with an optional version
    or date suffix such as ``-2.1``, or it sits under a ``release-notes``
    directory). A file inside a skill gets one by its name like any doc; the other agent
    and instruction files never do.
    """
    parts = rel.split("/")
    name = parts[-1]
    if is_instruction_file(rel):
        return None
    stem, dot, suffix = name.rpartition(".")
    if not dot or suffix.lower() != "md":
        return None
    if _CHANGELOG_STEM_RE.fullmatch(stem) or _NEWS_STEM_RE.fullmatch(stem):
        return CHANGELOG_RULE
    return CHANGELOG_RULE if _CHANGELOG_DIRS.intersection(part.lower() for part in parts[:-1]) else None


_IGNORE_HEADER_RE = re.compile(r"^[ \t]*\[\[[ \t]*docs\.ignore[ \t]*\]\]", re.MULTILINE)


@dataclass(frozen=True)
class PathRoot:
    """A directory docs write repository paths relative to, and the class a path found there gets."""

    prefix: str  # with a trailing slash
    name: str


def _directory_prefix(directory: str) -> str:
    """``backend`` -> ``backend/``; the repository root (``.``) -> ``""``."""
    normalized = posixpath.normpath(directory)
    return "" if normalized == "." else normalized + "/"


@dataclass(frozen=True)
class DocRefsConfig:
    """The ``[docs]`` table with the layout facts the checks resolve against.

    ``path``: the consumer's config file as the report names it; it is not code,
    so its text never counts as a use of a symbol (an ignore entry's text would
    resolve itself). ``ignore_lines``: the line of each ignore entry in it.
    ``path_roots``: the directories a doc may write a path relative to, besides
    the repository root and the doc's own directory. ``frontend_root``: where an
    npm script named without a directory is looked up, besides the repository
    root; None without ``[frontend]``. ``backend_configured``: False without
    ``[backend]``, so no route mention can fail on the backend's routes.
    ``agent_files``: the agent instruction files (``agent_files.instruction_files``),
    in scope whatever ``scope`` says; the files they import and the skill files
    only join the scope, so a changelog among them keeps its default rule.
    ``skill_roots``: the skill roots, where a file inside a skill directory
    may name a path relative to it. ``docs_configured``: False for a config
    without ``[docs]`` or whose ``[docs]`` has no scope, which checks the agent files only.
    ``generated``: what stack-intel generates for this config (``agent_card``), which
    the regions and the card files are compared with. ``frontend_pages``: the
    ``[frontend.pages] kind``, None without ``[frontend]``. ``home_paths``: the ``[docs.home_paths]``
    entries, the longest key first.
    """

    scope: tuple[str, ...]
    route_prefixes: tuple[str, ...]
    reachability: Reachability | None
    rules: tuple[DocRule, ...] = ()
    ignore: tuple[DocIgnore, ...] = ()
    path_roots: tuple[PathRoot, ...] = ()
    ignore_lines: tuple[int, ...] = ()
    path: str = CONFIG_REL
    frontend_root: str | None = "."
    backend_configured: bool = True
    agent_files: frozenset[str] = frozenset()
    skill_roots: tuple[str, ...] = ()
    docs_configured: bool = True
    generated: Generated = field(default_factory=Generated)
    frontend_pages: PageKind | None = None
    home_paths: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_config(
        cls,
        config: Config,
        repo_root: Path,
        agent_files: frozenset[str] = frozenset(),
        skill_roots: tuple[str, ...] = (),
    ) -> DocRefsConfig:
        """The docs settings of a loaded config. Raises ``NotConfigured`` without a ``[docs]`` table."""
        return cls._of(config, repo_root, config.require_docs(), agent_files, skill_roots)

    @classmethod
    def agents_only(
        cls, config: Config, repo_root: Path, agent_files: frozenset[str], skill_roots: tuple[str, ...]
    ) -> DocRefsConfig:
        """The settings of a config without ``[docs]``: only ``agent_files``
        are in scope, with every check, no route prefixes and no orphan check.
        """
        return cls._of(config, repo_root, None, agent_files, skill_roots)

    @classmethod
    def _of(
        cls,
        config: Config,
        repo_root: Path,
        docs: DocsConfig | None,
        agent_files: frozenset[str],
        skill_roots: tuple[str, ...],
    ) -> DocRefsConfig:
        from stack_intel.repo_files import has_protocols, has_python  # repo_files imports this module

        path = rel_posix(config.path, repo_root)
        backend, frontend = config.backend, config.frontend
        candidates: list[PathRoot] = []
        if backend is not None:
            candidates.append(PathRoot(_directory_prefix(backend.root), "backend-rel"))
        if frontend is not None:
            candidates.append(PathRoot(_directory_prefix(frontend.root), "frontend-rel"))
        if backend is not None and backend.package is not None:
            candidates.append(PathRoot(_directory_prefix(backend.source_dir), "pkg-rel"))
        roots = tuple(root for index, root in enumerate(candidates) if root.prefix and root not in candidates[:index])
        text = ""
        if docs is not None:
            with contextlib.suppress(OSError, UnicodeDecodeError):
                text = read_regular_text(config.path, encoding="utf-8-sig")
        return cls(
            scope=docs.scope if docs is not None else (),
            route_prefixes=docs.route_prefixes if docs is not None else (),
            reachability=docs.reachability if docs is not None else None,
            rules=docs.rules if docs is not None else (),
            ignore=docs.ignore if docs is not None else (),
            path_roots=roots,
            ignore_lines=tuple(text.count("\n", 0, m.start()) + 1 for m in _IGNORE_HEADER_RE.finditer(text)),
            path=path,
            frontend_root=None if frontend is None else posixpath.normpath(frontend.root),
            backend_configured=backend is not None,
            agent_files=agent_files,
            skill_roots=skill_roots,
            docs_configured=docs is not None and bool(docs.scope),
            generated=agent_card.generated(config, python=has_python(repo_root), protocols=has_protocols(repo_root)),
            frontend_pages=None if frontend is None else frontend.pages.kind,
            home_paths=tuple(sorted(docs.home_paths, key=lambda entry: -len(entry[0]))) if docs is not None else (),
        )

    def home_key(self, text: str) -> tuple[str, str] | None:
        """The ``home_paths`` entry (key, directory) a ``~/`` mention reads through, the longest key first."""
        return next((entry for entry in self.home_paths if text.startswith(entry[0] + "/")), None)

    def in_scope(self, rel: str) -> bool:
        return rel in self.agent_files or matches_any(rel, self.scope)

    def rule_for(self, rel: str) -> DocRule | None:
        """The first user rule that matches ``rel``, else its default rule."""
        return self.user_rule(rel) or default_rule_for(rel)

    def user_rule(self, rel: str) -> DocRule | None:
        return next((rule for rule in self.rules if matches_any(rel, rule.paths)), None)

    def skill_dir(self, rel: str) -> str | None:
        """The skill directory (``<root>/<name>``) an agent file lies in."""
        if rel not in self.agent_files:
            return None
        for root in self.skill_roots:
            below = rel.removeprefix(root + "/")
            if below != rel and "/" in below:
                return f"{root}/{below.split('/', 1)[0]}"
        return None

    def describes_other_project(self, rel: str) -> bool:
        """Whether ``rel`` is a skill file no user rule covers: a skill is written
        to be used in any project, so only its links and its own files are proven.
        """
        return self.skill_dir(rel) is not None and self.user_rule(rel) is None

    def checks_for(self, rel: str) -> tuple[str, ...]:
        rule = self.rule_for(rel)
        return rule.checks if rule is not None else DOC_CHECKS

    def checks_off(self, rel: str) -> bool:
        """Whether a rule turns every check off for ``rel``: its references, the agent-file checks
        and the orphan check.
        """
        return not self.checks_for(rel)

    def in_orphan_scope(self, rel: str) -> bool:
        reachability = self.reachability
        return (
            reachability is not None
            and matches_any(rel, reachability.include)
            and not matches_any(rel, reachability.exclude)
            and not self.checks_off(rel)
        )

    def is_config_file(self, rel: str) -> bool:
        """The config in use, or the repository's default one when ``--config`` names another file.

        Its ignore entries quote the very names they ignore, so scanning it as code would resolve them.
        """
        return rel in (self.path, CONFIG_REL)

    def ignore_line(self, index: int) -> int:
        """The config line of ``ignore[index]``, 1 when the file's text did not say."""
        return self.ignore_lines[index] if index < len(self.ignore_lines) else 1


def glob_match(path: str, pattern: str) -> bool:
    return path_glob(pattern).matches(path)


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_match(path, pattern) for pattern in patterns)


def has_glob(path: str) -> bool:
    return "*" in path or "?" in path


ROUTE_METHODS: tuple[str, ...] = (
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
    "TRACE",
    "WS",
    "WebSocket",
)
_CANONICAL_METHODS = {m.upper(): ("WS" if m == "WebSocket" else m) for m in ROUTE_METHODS}
_METHOD_ALT = "|".join([*ROUTE_METHODS, "WEBSOCKET"])
# R1 in a span, a fence line or a prose run: a method word, whitespace, then a
# path, which may open with an ellipsis (`POST .../approve`, a route tail). The
# path runs to whitespace, a backtick, a quote, `|`, `,` or `;`;
# `_trim_route_path` then cuts it at an unbalanced closer.
_R1_RE = re.compile(rf"(?<![\w/.-])({_METHOD_ALT})[ \t]+((?:\.\.\.|…)?/[^\s`'\"|,;]*)")
# Code (a span or a fence line) also writes the method in lower case
# (`get /appointments`, an HTTP client call); prose does not, and English
# words there ("Cloud Trace / Logging") would read as routes.
_R1_CODE_RE = re.compile(_R1_RE.pattern, re.IGNORECASE)
# Not before a path of its own: `GET / POST /items` lists two routes.
_NO_PATH_NEXT = r"(?![\w/]|[ \t]+(?:\.\.\.|…)?/(?:\S|\s*\Z))"
_NEXT_METHOD_RE = re.compile(rf"[ \t]+({_METHOD_ALT}){_NO_PATH_NEXT}")
_NEXT_ACRONYM_RE = re.compile(rf"[ \t]+[A-Z]{{2,}}{_NO_PATH_NEXT}")
_METHOD_SLASH_RE = re.compile(rf"`({_METHOD_ALT})`\s*/\s*\Z")
# Longer than any method in backticks with its slash.
_METHOD_SLASH = 20
_ROUTE_TEXT_RE = re.compile(r"(?:([A-Za-z]+)\s+)?(/\S*)")
_CLOSERS = {")": "(", "]": "[", ">": "<", "}": "{"}
_SENTENCE_END = ".:!?"
ROUTE_PLACEHOLDERS: tuple[str, ...] = ("${", "{{", "...", "…")
ROUTE_ELLIPSES: tuple[str, ...] = ("...", "…")
FRAMEWORK_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})


def _trim_route_path(raw: str) -> str:
    depth = dict.fromkeys(_CLOSERS.values(), 0)
    end = len(raw)
    for index, ch in enumerate(raw):
        if ch in depth:
            depth[ch] += 1
        elif ch in _CLOSERS:
            opener = _CLOSERS[ch]
            if depth[opener] == 0:
                end = index
                break
            depth[opener] -= 1
    path = raw[:end]
    # `/api/...` is a placeholder, not a sentence end: keep it for the placeholder check.
    while len(path) > 1 and path[-1] in _SENTENCE_END and not path.endswith(("...", "…")):
        path = path[:-1]
    return path


def canonical_method(word: str) -> str | None:
    """``GET``/``get`` → ``GET``; ``WebSocket``/``WS`` → ``WS``; None for anything else."""
    return _CANONICAL_METHODS.get(word.upper())


def parse_route_text(text: str) -> tuple[str | None, str] | None:
    """``"METHOD /path"`` or ``"/path"`` → ``(method or None, path)``, else None.

    The method is case-insensitive and canonical in the result (``WebSocket`` →
    ``WS``); the path is cut at an unbalanced closer and trailing sentence
    punctuation, and keeps its query, which matching drops.
    """
    match = _ROUTE_TEXT_RE.fullmatch(text.strip())
    if match is None:
        return None
    method = None
    if match.group(1) is not None:
        method = canonical_method(match.group(1))
        if method is None:
            return None
    path = _trim_route_path(match.group(2))
    if not path.startswith("/") or path.startswith("//"):
        return None
    return method, path


@dataclass(frozen=True)
class RouteMention:
    """``text`` is the mention as written (method word kept), ``method`` canonical.
    ``gated``: the path must start under a route root to be checked, as a bare
    ``/path`` must (R2). ``gone``: its sentence says the route is not there.
    """

    text: str
    method: str | None
    path: str
    gated: bool = False
    gone: bool = False
    # The methods written before a slash that share this mention's path (`POST`/`PATCH /items`).
    also: tuple[str, ...] = ()


def _between_names(method: str, text: str, end: int) -> bool:
    return bool(
        _NEXT_METHOD_RE.match(text, end) or (canonical_method(method) == "WS" and _NEXT_ACRONYM_RE.match(text, end))
    )


def method_route_mentions(text: str, *, code: bool = False) -> list[RouteMention]:
    """Every ``METHOD /path`` or ``METHOD .../tail`` (R1) in one span, fence line (``code``) or prose
    run. In code the method word is case-insensitive; in prose it must be upper
    case or ``WebSocket``. A method written any other way is gated: shell and
    client commands (``head /var/log/x``, ``redis-cli get /cache/key``) put a
    file or key path there, not a route.
    """
    out: list[RouteMention] = []
    for match in (_R1_CODE_RE if code else _R1_RE).finditer(text):
        path = _trim_route_path(match.group(2))
        if (route_tail(path) or path).startswith("//"):
            continue
        word = match.group(1)
        # `GET / POST` and `WS / SS` in prose are two names either side of a slash, not the root route.
        # So is the method glued into a name (`BOLT&WS / 0.04`).
        glued = match.start() > 0 and text[match.start() - 1] in "&+"
        if not code and match.group(2) == "/" and (glued or _between_names(word, text, match.end())):
            continue
        gated = word not in ROUTE_METHODS and not word.isupper()
        out.append(RouteMention(f"{word} {path}", canonical_method(word), path, gated))
    return out


def shared_methods(sentence: str, written: str) -> tuple[str, ...]:
    """The methods a sentence writes before a slash for the path of the code span ``written``."""
    at = sentence.find(f"`{written}`")
    found: list[str] = []
    while at >= 0 and (before := _METHOD_SLASH_RE.search(sentence, max(0, at - _METHOD_SLASH), at)):
        found.append(_CANONICAL_METHODS[before[1].upper()])
        at = before.start()
    return tuple(found)


def bare_route_mention(span: str) -> RouteMention | None:
    """A code span that is entirely ``/path`` (R2)."""
    text = span.strip()
    parsed = parse_route_text(text)
    if parsed is None or parsed[0] is not None or parsed[1] != text:
        return None
    return RouteMention(text, None, text)


def has_route_placeholder(path: str) -> bool:
    return any(marker in path for marker in ROUTE_PLACEHOLDERS)


def route_tail(path: str) -> str | None:
    """``/approve`` for a ``.../approve`` (or ``…/approve``) mention, which
    names the end of a route; None for any other path.
    """
    for ellipsis in ROUTE_ELLIPSES:
        if path.startswith(ellipsis + "/"):
            return path[len(ellipsis) :]
    return None


# Segment markers. A literal segment is its own text; these never occur in a
# real path segment.
PARAM = "\0param"
CATCH = "\0catch"  # one or more segments
CATCH_OPT = "\0catch?"  # zero or more segments (Next.js `[[...x]]`)
WILD = "\0wild"  # a trailing `*`/`**` in a mention: everything below
_CATCHES = frozenset({CATCH, CATCH_OPT})

_COLON_PARAM_RE = re.compile(r":[A-Za-z_][A-Za-z0-9_]*([*+]?)")
_ANGLE_PARAM_RE = re.compile(r"<[^<>/]+>")
_BRACKET_PARAM_RE = re.compile(r"\[(\[)?(\.\.\.)?[A-Za-z_][A-Za-z0-9_]*\]?\]")


def _strip_route_extras(path: str) -> str:
    return path.split("?", 1)[0].split("#", 1)[0]


def _brace_segment(seg: str) -> str | None:
    """A Starlette-style segment: ``{x:path}`` → CATCH; ``{x}``, ``{x:int}`` or a
    segment that only contains a parameter (``{name}.csv``) → PARAM; else None.
    Docs and backend routes go through this one rule, so a route written in a
    doc exactly as it is defined always matches it.
    """
    whole = PARAM_RE.fullmatch(seg)
    if whole is not None:
        return CATCH if whole.group(2) == "path" else PARAM
    return PARAM if PARAM_RE.search(seg) else None


def _mention_segment(seg: str, *, last: bool) -> str:
    if last and seg in ("*", "**"):
        return WILD
    brace = _brace_segment(seg)
    if brace is not None:
        return brace
    colon = _COLON_PARAM_RE.fullmatch(seg)
    if colon is not None:
        return CATCH if colon.group(1) else PARAM
    if _ANGLE_PARAM_RE.fullmatch(seg):
        return PARAM
    bracket = _BRACKET_PARAM_RE.fullmatch(seg)
    if bracket is not None:
        if bracket.group(2):
            return CATCH_OPT if bracket.group(1) else CATCH
        return PARAM
    return seg


def mention_segments(path: str) -> tuple[str, ...]:
    """A doc's route path as segments, every parameter syntax unified
    (``{x}``, ``{x:conv}``, ``:x``, ``<x>``, ``[x]`` → PARAM; ``[...x]``,
    ``:x*``, ``{x:path}`` → CATCH). The query and fragment are dropped; a
    trailing slash stays as an empty last segment because it is significant.
    """
    parts = _strip_route_extras(path).split("/")[1:]
    segments = tuple(_mention_segment(seg, last=index == len(parts) - 1) for index, seg in enumerate(parts))
    if has_segment_glob(path):
        # `/actions*` names `/actions` and the routes under it, as `/actions/*` does.
        return (*segments[:-1], parts[-1].rstrip("*"), WILD)
    return segments


_SEGMENT_GLOB_RE = re.compile(r"[^*{}<>\[\]:]+\*{1,2}")


def has_segment_glob(path: str) -> bool:
    """The last segment is a word with a wildcard glued to it (``/actions*``)."""
    return _SEGMENT_GLOB_RE.fullmatch(_strip_route_extras(path).rsplit("/", 1)[-1]) is not None


def backend_route_segments(path: str) -> tuple[str, ...]:
    """A backend route path (Starlette syntax) as segments. A segment that only
    contains a parameter (``{id}.csv``) counts as a parameter.
    """
    return tuple(_brace_segment(seg) or seg for seg in _strip_route_extras(path).split("/")[1:])


def _has_prefix(path: str, prefix: str) -> bool:
    bare = _strip_route_extras(path)
    return bare == prefix or bare.startswith(prefix + "/")


def omitted_prefix_variants(path: str, prefixes: Iterable[str]) -> tuple[str, ...]:
    """``path`` without each configured prefix it starts with: a doc names
    ``/api/appointments/{id}`` for the route the app serves at
    ``/appointments/{id}`` (a proxy adds the prefix). The prefix alone stays.
    """
    return tuple(path[len(prefix) :] for prefix in prefixes if _strip_route_extras(path).startswith(prefix + "/"))


def added_prefix_variants(path: str, prefixes: Iterable[str]) -> tuple[str, ...]:
    """``path`` under each configured prefix it does not already start with: a
    doc names ``/appointments/{id}`` for the route served at
    ``/api/appointments/{id}``.
    """
    return tuple(prefix + path for prefix in prefixes if not _has_prefix(path, prefix))


def route_path_variants(path: str, prefixes: Iterable[str]) -> tuple[str, ...]:
    """A route path as a doc writes it, then without a prefix it starts with,
    then under the prefixes it lacks.
    """
    prefixes = tuple(prefixes)
    return (path, *omitted_prefix_variants(path, prefixes), *added_prefix_variants(path, prefixes))


def page_route_segments(segments: Sequence[str]) -> tuple[str, ...] | None:
    """Next.js app-router directory segments → URL segments. Route groups
    ``(x)`` and parallel slots ``@x`` drop out; a private ``_x`` folder is not
    routable (None).
    """
    out: list[str] = []
    for seg in segments:
        if seg.startswith("_"):
            return None
        if (seg.startswith("(") and seg.endswith(")")) or seg.startswith("@"):
            continue
        bracket = _BRACKET_PARAM_RE.fullmatch(seg)
        if bracket is not None:
            out.append((CATCH_OPT if bracket.group(1) else CATCH) if bracket.group(2) else PARAM)
        else:
            out.append(seg)
    return tuple(out)


@dataclass(frozen=True)
class FrontendPage:
    """A URL the frontend serves: a page, a route handler or a public file.
    ``display`` is the URL as the frontend's source spells it.
    """

    segments: tuple[str, ...]
    display: str
    file: str
    line: int = 1


@dataclass(frozen=True)
class PageSet:
    """What a ``PageProvider`` found. ``available`` is False when the pages
    could not be read at all (for example the TypeScript toolchain is missing):
    a method-less path that only a page could satisfy is then ``not_checked``
    instead of ``missing``. ``problems`` are carried into the report. ``skipped`` says, in a
    sentence each, what the provider read but could not make a page of; a page list that
    is meant to be complete (a generated table) must not be written while it is not empty.
    """

    pages: tuple[FrontendPage, ...] = ()
    available: bool = True
    problems: tuple[Problem, ...] = field(default=())
    skipped: tuple[str, ...] = ()


NO_PAGES = PageSet()


class PageProvider(Protocol):
    """How a frontend's pages are found; ``[frontend.pages] kind`` picks one.

    ``tracked`` is the set of git-tracked files, so a provider that needs no
    parser (``NextAppPages``, ``NoPages``) works from paths alone; ``submodules``
    are the repository's gitlink paths (``RepoFiles.submodules``).
    """

    def pages(self, tracked: frozenset[str], submodules: frozenset[str] = frozenset()) -> PageSet: ...


_PAGE_FILE_NAMES = frozenset(f"{stem}.{ext}" for stem in ("page", "route") for ext in ("tsx", "ts", "jsx", "js"))


def public_pages(tracked: Iterable[str], public_dir: str | None) -> list[FrontendPage]:
    """Every file under ``public_dir`` is served at its path below it."""
    if public_dir is None:
        return []
    prefix = _directory_prefix(public_dir)
    pages: list[FrontendPage] = []
    for rel in sorted(tracked):
        if rel.startswith(prefix):
            rest = rel[len(prefix) :]
            pages.append(FrontendPage(tuple(rest.split("/")), "/" + rest, rel))
    return pages


@dataclass(frozen=True)
class NoPages:
    """A frontend with no router the check reads (``kind = "none"``): only public files."""

    public_dir: str | None = None

    def pages(self, tracked: frozenset[str], submodules: frozenset[str] = frozenset()) -> PageSet:  # noqa: ARG002 -- the page providers' signature
        return PageSet(tuple(public_pages(tracked, self.public_dir)))


# The limitation of Next.js pages behind an app directory git keeps as one entry; it lasts as long as that layout.
NEXT_APP_UNREAD = "next_app_unread"


def next_app_dir(root: str, files: Iterable[str]) -> str | None:
    """The directory Next.js reads app-router pages from: ``<root>/app``, or ``<root>/src/app``
    when there is no ``app`` (``findDir`` in Next.js's ``find-pages-dir.ts``). A directory
    exists here when a file is under it, as git keeps no empty one, or when ``app`` is itself
    an entry (a symlink or a submodule, which Next.js follows). None when neither exists.
    """
    app, src_app = (posixpath.normpath(posixpath.join(root, *parts)) for parts in (("app",), ("src", "app")))
    app_prefix, src_prefix = _directory_prefix(app), _directory_prefix(src_app)
    found_src = False
    for rel in files:
        if rel == app or rel.startswith(app_prefix):
            return app
        found_src = found_src or rel.startswith(src_prefix)
    return src_app if found_src else None


@dataclass(frozen=True)
class NextAppPages:
    """Next.js app-router pages from repository paths alone: ``<app>/**/(page|route).*`` under
    the directory ``next_app_dir`` picks below the frontend ``root``, and the public files.
    """

    root: str
    public_dir: str | None = None

    def pages(self, tracked: frozenset[str], submodules: frozenset[str] = frozenset()) -> PageSet:
        app_dir = next_app_dir(self.root, (*tracked, *submodules))
        public = tuple(public_pages(tracked, self.public_dir))
        if app_dir is None:
            return PageSet(public)
        # A submodule counts whether or not it is checked out, as CI's checkout may not have it.
        if app_dir in tracked or app_dir in submodules:
            message = f"{app_dir} is a symlink or a submodule, so the Next.js pages behind it were not read"
            problem = limitation(NEXT_APP_UNREAD, stage=STAGE, file=app_dir, line=None, message=message)
            return PageSet(public, available=False, problems=(problem,))
        prefix = _directory_prefix(app_dir)
        found: list[FrontendPage] = []
        for rel in sorted(tracked):
            if rel.startswith(prefix) and posixpath.basename(rel) in _PAGE_FILE_NAMES:
                dirs = rel[len(prefix) :].split("/")[:-1]
                segments = page_route_segments(dirs)
                if segments is not None:
                    display = "/" + "/".join(seg for seg in dirs if not (seg.startswith(("(", "@"))))
                    found.append(FrontendPage(segments, display, rel))
        return PageSet((*found, *public))


def route_root(segments: Sequence[str], prefixes: Iterable[str] = ()) -> str | None:
    """The first segment after one optional configured prefix (the longest that
    fits), used by the bare-path gate.
    """
    if not segments:
        return None
    head = segments[0]
    for prefix in sorted(prefixes, key=len, reverse=True):
        parts = tuple(prefix.strip("/").split("/"))
        if len(segments) > len(parts) and tuple(segments[: len(parts)]) == parts:
            head = segments[len(parts)]
            break
    return head if head and not head.startswith("\0") else None


MatchKind = Literal["exact", "weak", "catch_all"]


def match_segments(mention: Sequence[str], route: Sequence[str], *, root: bool = True) -> MatchKind | None:
    """How a mention's segments fit a route's: ``exact`` when every literal
    equals a literal or fills a parameter with a value that contains a digit
    (``/articles/42``), ``weak`` when a parameter can only be filled with a
    word (``/articles/camo-types`` against ``/articles/{article_id}``),
    ``catch_all`` when a catch-all that starts the route (``/{path:path}``)
    absorbs one or more literal segments, so the route would take almost any
    path and proves nothing about this one; None otherwise. A mention
    parameter never matches a route literal. Catch-alls on either side absorb
    segments; a mention wildcard never matches here (it is a prefix, decided
    separately). ``root=False`` says ``route`` is the end of a longer route,
    so a catch-all at its start is not the route's first segment.
    """
    if WILD in mention:
        return None
    if not any(seg in _CATCHES for seg in mention) and not any(seg in _CATCHES for seg in route):
        # Without catch-alls segments pair one to one; this is nearly every
        # route, and the search below costs a cache per call.
        if len(mention) != len(route):
            return None
        weak_fill = False
        for m, r in zip(mention, route, strict=True):
            if m == r:
                continue
            if r != PARAM or m in ("", PARAM):
                return None
            weak_fill = weak_fill or not any(ch.isdigit() for ch in m)
        return "weak" if weak_fill else "exact"

    @functools.cache
    def go(i: int, j: int, *, weak: bool) -> MatchKind | None:
        if i == len(mention) and j == len(route):
            return "weak" if weak else "exact"
        found: MatchKind | None = None
        if j < len(route) and route[j] in (CATCH, CATCH_OPT):
            start = i if route[j] == CATCH_OPT else i + 1
            for end in range(start, len(mention) + 1):
                fit = go(end, j + 1, weak=weak)
                if fit is not None and root and j == 0 and any(_is_literal(seg) for seg in mention[i:end]):
                    fit = "catch_all"
                found = _better(found, fit)
            return found
        if i < len(mention) and mention[i] in (CATCH, CATCH_OPT):
            start = j if mention[i] == CATCH_OPT else j + 1
            for end in range(start, len(route) + 1):
                found = _better(found, go(i + 1, end, weak=weak))
            return found
        if i == len(mention) or j == len(route):
            return None
        m, r = mention[i], route[j]
        if m == r:
            return go(i + 1, j + 1, weak=weak)
        if r == PARAM and m not in (PARAM, ""):
            return go(i + 1, j + 1, weak=weak or not any(ch.isdigit() for ch in m))
        return None

    best = go(0, 0, weak=False)
    go.cache_clear()
    return best


def _is_literal(segment: str) -> bool:
    return segment != "" and not segment.startswith("\0")


_FIT_RANK = {"exact": 3, "weak": 2, "catch_all": 1, None: 0}


def _better(a: MatchKind | None, b: MatchKind | None) -> MatchKind | None:
    return a if _FIT_RANK[a] >= _FIT_RANK[b] else b


def is_root_catch_all(segments: Sequence[str], prefixes: Iterable[str] = ()) -> bool:
    """Whether a backend route takes almost any path: after one optional
    configured prefix (the longest that fits, as ``route_root`` reads it) its
    first segment is a catch-all, or a parameter followed only by catch-alls.
    A literal before the catch-all (``/files/{p:path}``) is not.
    """
    rest = tuple(segments)
    for prefix in sorted(prefixes, key=len, reverse=True):
        parts = tuple(prefix.strip("/").split("/"))
        if len(rest) > len(parts) and rest[: len(parts)] == parts:
            rest = rest[len(parts) :]
            break
    if not rest:
        return False
    return rest[0] in _CATCHES or (rest[0] == PARAM and len(rest) > 1 and all(seg in _CATCHES for seg in rest[1:]))


def serves_whole(mentions: Iterable[Sequence[str]], route: Sequence[str], prefixes: Sequence[str]) -> bool:
    """Whether a second app's route serves one of ``mentions`` (segments of one written path) as a whole.
    Its catch-all at the root takes any path, so only a doc that writes it as declared names it.
    """
    catches_all = is_root_catch_all(route, prefixes)
    return any(
        tuple(mention) == tuple(route) or (not catches_all and match_segments(mention, route) == "exact")
        for mention in mentions
    )


def strict_prefix(mention: Sequence[str], route: Sequence[str]) -> bool:
    """The mention's segments (wildcard and trailing slash dropped) are the
    first segments of the route, literal for literal and parameter for
    parameter. A bare wildcard mention also covers the route equal to its stem.
    """
    stem = list(mention)
    wild = bool(stem) and stem[-1] == WILD
    if wild or (stem and stem[-1] == ""):
        stem.pop()
    if len(route) < len(stem) or (not wild and len(route) == len(stem)):
        return False
    return all(_strict_equal(m, r) for m, r in zip(stem, route, strict=False))


def strict_window(mention: Sequence[str], route: Sequence[str]) -> bool:
    """A ``.../tail/*`` mention: the tail's segments (wildcard dropped) are consecutive segments of
    the route, literal for literal and parameter for parameter.
    """
    stem = [seg for seg in mention if seg != WILD]
    n = len(stem)
    return n > 0 and any(
        all(_strict_equal(m, r) for m, r in zip(stem, route[start : start + n], strict=True))
        for start in range(len(route) - n + 1)
    )


def glob_could_fit(mention: Sequence[str], route: Sequence[str], *, anywhere: bool) -> bool:
    """Whether a route could be what a wildcard glued to the last segment names (``/item*``,
    ``(…, "item", WILD)``): its segments up to there fit as ``strict_prefix`` fits them, and its next
    segment starts with the glued text, or is a parameter the text could fill (it holds a digit, as a
    filled parameter must), or a catch-all. ``anywhere``: the mention is a ``.../tail``, which may
    start at any segment of the route.
    """
    *before, partial = [seg for seg in mention if seg != WILD]
    for start in range(len(route)) if anywhere else (0,):
        window = route[start:]
        for index, m in enumerate(before):
            if index >= len(window) or window[index] in _CATCHES or not _strict_equal(m, window[index]):
                break
        else:
            index = len(before)
        if index < len(window) and window[index] in _CATCHES:
            return True  # a catch-all from here on takes whatever the mention goes on with
        if index < len(before) or index >= len(window):
            continue
        nxt = window[index]
        if nxt.startswith(partial) or (nxt == PARAM and any(ch.isdigit() for ch in partial)):
            return True
    return False


def strict_suffix(mention: Sequence[str], route: Sequence[str]) -> bool:
    """The mention's segments are the last segments of a longer route
    (a parameter literal must contain a digit).
    """
    if len(route) <= len(mention) or WILD in mention:
        return False
    return all(_strict_equal(m, r) for m, r in zip(mention, route[len(route) - len(mention) :], strict=True))


def match_suffix(tail: Sequence[str], route: Sequence[str], *, in_catch_all: bool = True) -> MatchKind | None:
    """How a route tail's segments fit the end of a route: the best
    ``match_segments`` fit against the route or the route without some of its
    leading segments. The whole route counts, because the ellipsis may stand
    for the ``/api`` prefix a doc leaves out. Without ``in_catch_all`` the
    tail may not start at a catch-all segment, which every tail fits.
    """
    best: MatchKind | None = None
    for start in range(len(route)):
        if not in_catch_all and route[start] in _CATCHES:
            continue
        best = _better(best, match_segments(tail, route[start:], root=start == 0))
        if best == "exact":
            break
    return best


def _strict_equal(m: str, r: str) -> bool:
    if m == r:
        return True
    if m == PARAM:
        return r in (PARAM, CATCH, CATCH_OPT)
    return r == PARAM and m != "" and not m.startswith("\0") and any(ch.isdigit() for ch in m)


def methods_compatible(mention: str | None, route: str) -> bool:
    """No mention method matches any route; ``WS`` matches WebSocket routes
    only; ``HEAD`` is served by GET routes; a route method ``ANY`` takes all.
    """
    if mention is None or route == "ANY":
        return True
    if mention == "HEAD":
        return route in ("GET", "HEAD")
    return mention == route


PathForm = Literal["span", "command", "fence"]

KNOWN_EXTENSIONS = frozenset(
    {
        "py",
        "pyi",
        "ts",
        "tsx",
        "mts",
        "cts",
        "js",
        "jsx",
        "cjs",
        "mjs",
        "md",
        "json",
        "yml",
        "yaml",
        "toml",
        "ini",
        "sql",
        "sh",
        "proto",
        "css",
        "cfg",
        "txt",
        "csv",
        "lock",
        "env",
        "html",
        "png",
        "svg",
        "ico",
        "jpg",
        "jpeg",
        "gif",
        "webp",
    }
)
# Names that are paths without a slash or a known extension: a bare mention of one is checked
# like a path, found anywhere in the repository.
# Version files other tools read from the reader's project; a doc names them for that project.
VERSION_FILE_NAMES = frozenset(
    {
        ".nvmrc",
        ".node-version",
        ".python-version",
        ".python-versions",
        ".ruby-version",
        ".tool-versions",
        ".java-version",
        ".go-version",
        ".terraform-version",
        ".sdkmanrc",
    }
)
KNOWN_FILE_NAMES = frozenset({"Makefile", "GNUmakefile"}) | VERSION_FILE_NAMES
# Checked the same way only in a repository that tracks code of that language: elsewhere a doc
# names them for another project.
RUST_FILE_NAMES = frozenset({"Cargo.toml", "Cargo.lock", "rust-toolchain", "rust-toolchain.toml"})
GO_FILE_NAMES = frozenset({"go.mod", "go.work", "go.sum"})
# A doc may name one for a crate, module or project the repository does not hold at its root,
# so one that is not tracked is not_checked, not missing.
OPTIONAL_MANIFESTS = RUST_FILE_NAMES | GO_FILE_NAMES | VERSION_FILE_NAMES
# File extensions that make a path, like `KNOWN_EXTENSIONS`, only in a repository that tracks
# code of that language: elsewhere `web/x.go` is an attribute `go` of a module `web/x`.
RUST_EXTENSIONS = frozenset({"rs"})
GO_EXTENSIONS = frozenset({"go"})
# For reading back the text of a path reference, which any repository's sets may have made.
ALL_EXTENSIONS = KNOWN_EXTENSIONS | RUST_EXTENSIONS | GO_EXTENSIONS
ALL_FILE_NAMES = KNOWN_FILE_NAMES | RUST_FILE_NAMES | GO_FILE_NAMES
# `:12`, `:12-30`, `:12–30`, `:12:4`, `#L12`, `#L12-L30`, `#symbol`, `::node`,
# `::Class.{test_a,test_b}`, each reversed and matched once at the start of the
# reversed token: an end-anchored pattern tried from every position is quadratic
# on a long token of colons or digits, and the greedy reversed match is the longest.
_REVERSED_PATH_SUFFIXES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:\d+[-–:,])*\d+:",
        r"(?:\d+L?-)?\d+L#",
        r"[\w.-]*[A-Za-z_]#",
        r"[\w:\[\]./{},-]+::",
    )
)
# A git ref after a file path (`.github/workflows/ci.yml@refs/heads/main`), as attestations and
# reusable workflow calls write it.
_REF_SUFFIX_RE = re.compile(r"@(?:refs/[^\s@]+|[0-9a-f]{40}|v\d[^\s@/]*)$")
_URL_PREFIXES: tuple[str, ...] = ("http:", "https:", "mailto:", "gs:", "s3:", "git@", "data:", "blob:", "file:")
_PLACEHOLDER_RE = re.compile(r"<[^<>]*>|\{[^{},]*\}|\.\.\.|…|\$\{?[A-Za-z_]|YYYY|NNN|XXX|Xxx")
# `xxx`, or a bracketed word joined to the rest of a name (`prd-[slug].md`; alone it is a route folder).
# A real file may be named either way, so these count only for a path the repository never had.
_WRITTEN_PATTERN_RE = re.compile(
    r"(?<![A-Za-z0-9])xxx(?![A-Za-z0-9])"
    r"|[-_]\[[A-Za-z]{2}[A-Za-z_-]*\]|\[[A-Za-z]{2}[A-Za-z_-]*\][-_]"
)
_BRACES_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")
_QUOTES = "\"'`"
_UNESCAPED_SPACE_RE = re.compile(r"(?<!\\)\s+")
_LEAD_OPENERS = "([{"
_TRAIL_CLOSERS = {")": "(", "]": "[", "}": "{"}


def _balanced_trim(token: str) -> str:
    previous = None
    while token and token != previous:
        previous = token
        token = token.strip(_QUOTES)
        token = token.rstrip(",;")
        if len(token) > 1 and token[0] in _LEAD_OPENERS and token[-1] == _closer(token[0]):
            token = token[1:-1]
            continue
        if token and token[0] in _LEAD_OPENERS and token.count(token[0]) > token.count(_closer(token[0])):
            token = token[1:]
        if token and token[-1] in _TRAIL_CLOSERS and token.count(token[-1]) > token.count(_TRAIL_CLOSERS[token[-1]]):
            token = token[:-1]
        if len(token) > 1 and token[-1] in ".:" and token[-2] not in "./":
            token = token[:-1]
    return token


def _closer(opener: str) -> str:
    return {"(": ")", "[": "]", "{": "}"}[opener]


def path_tokens(text: str, form: PathForm) -> list[str]:
    """Candidate path tokens of a whole span (``span``), a span with spaces
    (``command``) or one fence line (``fence``), trimmed of quotes, unbalanced
    brackets, a ``key=`` or ``call(`` head and sentence punctuation. Whether a
    token is a path is decided later by ``split_path_token``.
    """
    # A backslash before a space keeps the space in the word, as the shell reads it.
    raw = [text.strip()] if form == "span" else [w.replace("\\ ", " ") for w in _UNESCAPED_SPACE_RE.split(text) if w]
    out: list[str] = []
    for token in raw:
        for word in _literal_words(token):
            out += _token_parts(word)
    return out


def _token_parts(token: str) -> list[str]:
    if "=" in token:
        token = token.rsplit("=", 1)[1]
    if "(" in token[1:]:
        token = token[token.rindex("(") + 1 :]
    parts = token.split(",") if "{" not in token else [token]
    return [trimmed for part in parts if (trimmed := _balanced_trim(part))]


# A string literal of code opens a token or follows one of these, and is closed by its own quote before
# the token ends or before one of `_LITERAL_FOLLOWERS`: `open(".github/mcp.json")["servers"]`,
# `Path('src/a.py').read_text()`, `{"path":"docs/x.md"}`, `"src/*.py"|head`. A quote with any other
# character right after it (`"$dir"/x.py`) joins shell words, so the token is read whole.
_LITERAL_OPENERS = "([{,=:"
_LITERAL_FOLLOWERS = ")]},;:.|&<>"


def _subscript(token: str, quote: int) -> bool:
    """Whether the literal at ``quote`` is a subscript's key (``labels["app/menu.title"]``,
    ``load(f)["servers"]``): a key, not a path, though it may be spelled like one. A list literal
    (``["src/a.py"][0]``, ``(["cat","src/a.py"])``) is not one.
    """
    return (
        quote >= 2
        and token[quote - 1] == "["
        and (token[quote - 2] in ")]" or token[quote - 2].isalnum() or token[quote - 2] == "_")
    )


def _literal_words(token: str) -> list[str]:
    """``token`` cut at the string literals it holds, as code writes them: each literal's contents and
    the text between them, in order. The path a literal holds ends with it, so the brackets and quotes
    after it are not read as a glob, while a path written unquoted beside one (``ls src/a.py,"b.py"``)
    is still read.
    """
    words: list[str] = []
    start = index = 0
    while index < len(token):
        quote = token[index]
        if quote in _QUOTES and (index == 0 or token[index - 1] in _LITERAL_OPENERS):
            close = token.find(quote, index + 1)
            if close > 0 and (close + 1 == len(token) or token[close + 1] in _LITERAL_FOLLOWERS):
                words.append(token[start:index])
                if not _subscript(token, index):
                    words.append(token[index + 1 : close])
                start = index = close + 1
                continue
        index += 1
    words.append(token[start:])
    return [word for word in words if word]


# A token that ran past its literal's closing quote into the code after it: `a.json"))["key"]`.
_RUN_ON_LITERAL = re.compile(r"""([^"'`]+)(["'`])\)""")


def run_on_literal(token: str, word: str) -> str | None:
    """The contents of the string literal of ``word`` that ``token`` starts with and reads past: ``a.json`` for the
    token ``a.json"))["key"]`` of ``print(open("a.json"))["key"]``.
    """
    match = _RUN_ON_LITERAL.match(token)
    return match[1] if match and f"{match[2]}{match[1]}{match[2]}" in word else None


# A shell word that opens a single-quoted `{` or `[`, with the pieces a payload splices in: `'{"id": "'$ID'"}'`.
_JSON_WORD = re.compile(
    r"""(?:(?<![^\s=(\[,])|(?<=\s-[A-Za-z]))\$?(?='\s*[\[{])"""
    r"""(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.|\$\{\w+\}|\$\([^()'"]*\)|\$\w+)+"""
)
_OBJECT_START = re.compile(r'\{(?=\s*")')
# A variable or a command substitution, as a heredoc splices one into the text.
_SPLICE = re.compile(r"\$\{\w+\}|\$\w+|\$\([^()]*\)|`[^`\n]*`")
_UNREAD_TIMES = 4
# A sample cut off several levels deep reads its open levels over again, which a short text must have room for.
_UNREAD_FLOOR = 100_000
_SHELL_PIECE = re.compile(r"""'([^']*)'|"((?:[^"\\]|\\.)*)"|\\(.)|(\$\{\w+\}|\$\([^()'"]*\)|\$\w+)""")
_EXPANSION = re.compile(r"\$\{\w+\}|\$\([^()]*\)|\$\w+|\\(.)")


def json_payloads(lines: Sequence[str], *, unquoted: bool) -> list[list[range]]:
    """For each of ``lines``, the columns that a quoted JSON object or list covers, over several lines as
    ``curl -d '{`` writes one, and with ``unquoted`` those of an object no quotes wrap.
    """
    covered: list[list[range]] = [[] for _ in lines]
    starts = list(accumulate((len(line) + 1 for line in lines), initial=0))
    text = "\n".join(lines)
    spans = list(_objects(text)) if unquoted else []
    for match in _JSON_WORD.finditer(text):
        if _is_json("".join(_piece_value(piece) for piece in _SHELL_PIECE.finditer(match[0]))):
            spans += [(match.start() + begin, match.start() + end) for begin, end in _data_spans(match[0])]
    for first, last in spans:
        for index in range(bisect_right(starts, first) - 1, bisect_right(starts, last - 1)):
            covered[index].append(range(first - starts[index], last - starts[index]))
    return covered


def _objects(text: str) -> Iterator[tuple[int, int]]:
    """The parts of ``text`` that a JSON object with a member holds, one no quotes wrap. A value the shell splices in
    is read as a value of its length; what a command substitution names is left out, since the shell runs it, and so
    is the whole object of a substitution with parentheses of its own.
    """
    read = _SPLICE.sub(lambda found: "1" * len(found[0]), text)
    # A spliced value becomes digits, more of them than int() takes when it is long.
    decoder = json.JSONDecoder(parse_int=str)
    end = unread = 0
    for match in _OBJECT_START.finditer(read):
        if match.start() < end:
            continue
        try:
            _, stop = decoder.raw_decode(read, match.start())
        except json.JSONDecodeError as exc:
            # Objects nested in one that never closes are each read up to where it fails: a bound keeps that linear.
            unread += exc.pos - match.start()
            if unread > max(_UNREAD_TIMES * len(text), _UNREAD_FLOOR):
                return
            continue
        except RecursionError:
            return
        end = stop
        if "$(" in read[match.start() : stop] or "`" in read[match.start() : stop]:
            continue
        start = match.start()
        for run in _SPLICE.finditer(text, match.start(), stop):
            if run[0].startswith(("$(", "`")):
                yield start, run.start()
                start = run.end()
        yield start, stop
    # A substitution's command can hold an object of its own, as a heredoc inside `$(…)` does.
    for run in _SPLICE.finditer(text):
        if run[0].startswith(("$(", "`")) and _OBJECT_START.search(run[0]):
            begin = run.start() + (2 if run[0].startswith("$(") else 1)
            yield from ((begin + first, begin + last) for first, last in _objects(run[0][begin - run.start() : -1]))


def _data_spans(word: str) -> Iterator[tuple[int, int]]:
    """The parts of a payload's shell word that are data: all but the command substitutions, whose paths the shell
    uses.
    """
    start = 0
    for piece in _SHELL_PIECE.finditer(word):
        spliced = piece[2] if piece[2] is not None else piece[4]
        if spliced is not None and ("$(" in spliced or "`" in spliced):
            if piece.start() > start:
                yield start, piece.start()
            start = piece.end()
    if len(word) > start:
        yield start, len(word)


def _piece_value(piece: re.Match[str]) -> str:
    """What the shell passes for one quoted or unquoted piece, with ``0`` for a value only a run would tell."""
    single, double, escaped, expansion = piece.groups()
    if expansion is not None:
        return "0"
    if double is not None:
        return _EXPANSION.sub(lambda found: found[1] or "0", double)
    return single if single is not None else escaped


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError, RecursionError:
        return False
    return True


def shell_words(text: str) -> list[tuple[int, str]]:
    """The words of ``text`` split at unescaped whitespace, as ``path_tokens`` splits a command or a fence line, each
    with where it starts.
    """
    words: list[tuple[int, str]] = []
    start = 0
    for gap in _UNESCAPED_SPACE_RE.finditer(text):
        if gap.start() > start:
            words.append((start, text[start : gap.start()]))
        start = gap.end()
    if start < len(text):
        words.append((start, text[start:]))
    return words


@dataclass(frozen=True)
class PathToken:
    """``text``: the token as written (suffix kept). ``path``: suffix and a
    leading ``./`` removed, the form that is resolved.
    """

    text: str
    path: str


def has_known_extension(path: str, extensions: frozenset[str] = KNOWN_EXTENSIONS) -> bool:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    stem, dot, ext = name.rpartition(".")
    return bool(dot) and bool(stem) and ext.lower() in extensions


def _strip_path_suffix(token: str) -> str:
    reversed_token = token[::-1]
    longest = max((m.end() for r in _REVERSED_PATH_SUFFIXES if (m := r.match(reversed_token))), default=0)
    return token[: len(token) - longest]


# A doc set names the same paths over and over, and one report splits each name several times.
@functools.lru_cache(maxsize=1 << 16)
def split_path_token(
    token: str, extensions: frozenset[str] = KNOWN_EXTENSIONS, file_names: frozenset[str] = KNOWN_FILE_NAMES
) -> PathToken | None:
    """The token as a path candidate, or None when it is not one: a URL, a
    flag, ``~/…``, an absolute ``/…`` (a route or a filesystem path), or text
    with no ``/``, none of ``extensions`` and not one of ``file_names``
    (``ResolutionContext`` adds a language's to those of every repository).
    """
    if not token or token.startswith(("-", "~", "/")) or "://" in token or token.startswith(_URL_PREFIXES):
        return None
    path = _strip_path_suffix(token)
    if (ref := _REF_SUFFIX_RE.search(path)) is not None and has_known_extension(path[: ref.start()], extensions):
        path = path[: ref.start()]
    while path.startswith("./"):
        path = path[2:]
    if not path or ("/" not in path and not has_known_extension(path, extensions) and path not in file_names):
        return None
    return PathToken(token, path)


HOME_UNMAPPED = "a home-directory path that no [docs] home_paths entry maps to this repository"
HOME_OTHER_USER = "a ~ path outside the repository"


def under_home_key(home: tuple[str, str], path: str) -> str:
    """``path`` as a ``~/`` mention through the entry ``home`` writes it, when it lies under the entry's
    directory; else as it is.
    """
    key, value = home
    if value == ".":
        return f"{key}/{path}"
    return f"{key}/{path.removeprefix(value + '/')}" if path.startswith(value + "/") else path


def is_placeholder_path(path: str) -> bool:
    return _PLACEHOLDER_RE.search(path) is not None


def is_written_pattern(path: str) -> bool:
    """A name that reads as a pattern for the reader and may be a file's own; never a glob."""
    return "*" not in path and "?" not in path and _WRITTEN_PATTERN_RE.search(path) is not None


_PLACEHOLDER_STEMS = frozenset({"example", "foo", "bar", "baz", "qux"})


def is_example_path(path: str) -> bool:
    """A ``path/to/`` start, or a segment whose stem starts ``my_``/``my-``/``some_``/``some-``, is
    ``example``, ``foo``, ``bar``, ``baz`` or ``qux``, or starts ``example_``/``example-``/``Example``:
    illustrations, not repository files.
    """
    if path.removeprefix("./").startswith("path/to/"):
        return True
    for seg in path.strip("/").split("/"):
        stem = seg.split(".", 1)[0]
        lowered = stem.lower()
        if lowered.startswith(("my_", "my-", "some_", "some-", "example_", "example-")):
            return True
        if lowered in _PLACEHOLDER_STEMS:
            return True
        if stem.startswith("Example"):
            return True
    return False


def has_skip_dir(path: str) -> bool:
    """A segment such as ``.venv`` or ``node_modules``: local-only, never in git."""
    return any(seg in SKIP_DIRS for seg in path.split("/"))


MAX_BRACE_EXPANSIONS = 256


def expand_braces(path: str, limit: int = MAX_BRACE_EXPANSIONS) -> list[str] | None:
    """``a/{b,c}.py`` → ``["a/b.py", "a/c.py"]``, nested groups expanded in
    turn; None past ``limit`` paths, since the count grows exponentially.
    """
    out: list[str] = []
    pending = [path]
    while pending:
        current = pending.pop()
        match = _BRACES_RE.search(current)
        if match is None:
            out.append(current)
            continue
        head, tail = current[: match.start()], current[match.end() :]
        pending.extend(reversed([head + alternative + tail for alternative in match.group(1).split(",")]))
        if len(out) + len(pending) > limit:
            return None
    return out


def path_variants(path: str, extensions: frozenset[str] = KNOWN_EXTENSIONS) -> list[str]:
    """The path, then the files it may stand for.

    ``pkg/mod.attr`` → ``pkg/mod.py``…; an import specifier without extension → ``x.ts``…
    """
    out = [path]
    name = path.rsplit("/", 1)[-1]
    if not path.endswith("/") and not has_known_extension(path, extensions):
        stem, dot, attr = path.rpartition(".")
        if dot and stem and "/" not in attr and re.fullmatch(r"[A-Za-z_]\w*", attr):
            out.extend(f"{stem}{ext}" for ext in (".py", ".ts", ".tsx", "/__init__.py"))
        if "." not in name:
            out.extend(
                f"{path}{ext}"
                for ext in (
                    ".ts",
                    ".tsx",
                    ".js",
                    ".jsx",
                    ".py",
                    "/index.ts",
                    "/index.tsx",
                    "/index.js",
                    ".mjs",
                    ".cjs",
                    ".json",
                )
            )
    return out


def normalize_repo_path(path: str) -> str | None:
    """POSIX-normalized repo-relative path, or None when it escapes the repository."""
    normalized = posixpath.normpath(path)
    if normalized == "." or normalized.startswith(("../", "/")) or normalized == "..":
        return None
    return normalized


_MARKDOWN_SUFFIXES: tuple[str, ...] = (".md", ".markdown")


def is_external_href(href: str) -> bool:
    """A link with a URL scheme (``https:``, ``mailto:``, ``blob:``…) or ``//host``."""
    if href.startswith("//"):
        return True
    scheme, colon, _ = href.partition(":")
    return bool(colon) and bool(scheme) and scheme[0].isalpha() and all(ch.isalnum() or ch in "+.-" for ch in scheme)


def is_markdown(rel: str) -> bool:
    return rel.lower().endswith(_MARKDOWN_SUFFIXES)


_SYMBOL_RE = re.compile(r"(<\s*)?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(\(\))?(\s*/?\s*>)?")
# `Type::method`, `crate::config::Settings()`, `name!`, `crate::make!`.
_RUST_PATH_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)(\(\)|!)?")
_HUMP_RE = re.compile(r"[A-Z][a-z0-9]+|[A-Z]+(?![a-z])")
_ID_DIGITS = 4
_HEX_RUN_RE = re.compile(r"[0-9A-Fa-f]{8,}")
_CAMEL_WORD_RE = re.compile(r"[A-Z][a-z]{2,}")
CLASS_KINDS = frozenset({"class", "enum"})
_DECLARATION_RE = re.compile(
    r"\b(?:(?:interface|class|function\*?)\s+([A-Za-z_$][\w$]*)"
    r"|type\s+([A-Za-z_$][\w$]*)\s*(?:<[^=\n]*>\s*)?="
    r"|(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*[=:])"
)


def declared_names(lines: Iterable[str]) -> frozenset[str]:
    """The names code lines declare: ``interface X``, ``class X``, ``function x``, ``type X =`` and
    ``const``, ``let`` or ``var x =``.
    """
    return frozenset(
        name for line in lines for match in _DECLARATION_RE.finditer(line) for name in match.groups() if name
    )


@dataclass(frozen=True)
class SymbolMention:
    """``name`` without ``()``, ``!`` or JSX brackets; ``text`` as written.
    ``rust_path``: the parts are joined by ``::``, or it names a macro.
    """

    text: str
    name: str
    call: bool
    jsx: bool
    rust_path: bool = False
    # Qualified by an import path that also reads as a repository path (`go_import_name`).
    go_import: bool = False

    @property
    def parts(self) -> list[str]:
        return self.name.split("::" if "::" in self.name else ".")


def last_part(name: str) -> str:
    """``Class.attr`` → ``attr``, ``Type::method`` → ``method``."""
    return name.rsplit("::" if "::" in name else ".", 1)[-1]


def symbol_mention(span: str, *, rust_paths: bool = False) -> SymbolMention | None:
    """A whole code span that names a symbol: ``Ident(.Ident)*``, optionally
    ``()``, or JSX ``<Comp>``/``<Comp />``. Lowercase or all-caps JSX (``<div>``, ``<ENTRY>``)
    is an HTML tag or a placeholder, and a dotted name ending in a file
    extension (``config.py``) is a file name; neither is a symbol.

    With ``rust_paths`` (the repository tracks Rust), ``Ident(::Ident)+`` and
    a macro ``Ident(::Ident)*!`` are symbols too, the path optionally with
    ``()``. Elsewhere a ``::`` path is another language's (PHP, C++), and no symbol.
    """
    text = span.strip()
    if rust_paths and (rust := _RUST_PATH_RE.fullmatch(text)) is not None:
        name, suffix = rust.group(1), rust.group(2)
        if "::" in name or suffix == "!":
            return SymbolMention(text, name, suffix == "()", jsx=False, rust_path=True)
    match = _SYMBOL_RE.fullmatch(text)
    if match is None:
        return None
    opened, name, call, closed = match.group(1), match.group(2), match.group(3), match.group(4)
    jsx = opened is not None
    if jsx != (closed is not None) or (jsx and call):
        return None
    last = name.rsplit(".", 1)[-1]
    # A component name is capitalized and not all caps; `<ENTRY>` is a placeholder.
    if jsx and not (last[:1].isupper() and any(ch.islower() for ch in last)):
        return None
    if "." in name and name.rsplit(".", 1)[-1].lower() in KNOWN_EXTENSIONS:
        return None
    return SymbolMention(text, name, call is not None, jsx)


# `internal/server.NewServer`, `example.com/shop/internal/server.Server.Start()`.
_GO_QUALIFIED_RE = re.compile(r"((?:[\w.-]+/)+[\w-]+)\.([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)(\(\))?")


def go_qualified(text: str, go_dirs: frozenset[str]) -> tuple[str, str, bool] | None:
    """``(directory, name, call)`` of ``dir/pkg.Name`` whose path ends with a directory of Go
    files: a Go name qualified by its package's path, not a file path (``color/color.go``).
    """
    match = _GO_QUALIFIED_RE.fullmatch(text.strip())
    if match is None or has_known_extension(text.strip(), ALL_EXTENSIONS):
        return None
    segments = match.group(1).split("/")
    directory = next(
        (joined for start in range(len(segments)) if (joined := "/".join(segments[start:])) in go_dirs), None
    )
    return None if directory is None else (directory, match.group(2), match.group(3) is not None)


def go_import_name(text: str, go_dirs: frozenset[str]) -> tuple[str, str, bool] | None:
    """``(path, name, call)`` of a Go name qualified by an import path that no directory of Go
    files ends with (``database/sql.DB``, ``internal/pb.HelloRequest`` with only generated code
    in ``internal/pb``), in a repository with Go files: ``pkg`` starts with a lower-case letter
    and ``Name`` with an upper-case one. It reads as a path too, and the docs check keeps the path
    unless the path is ``missing`` or no path at all (``PathResolver.path``).
    """
    stripped = text.strip()
    match = _GO_QUALIFIED_RE.fullmatch(stripped)
    if match is None or not go_dirs or has_known_extension(stripped, ALL_EXTENSIONS):
        return None
    if go_qualified(stripped, go_dirs) is not None:
        return None
    written, name = match.group(1), match.group(2)
    if not (written.rsplit("/", 1)[-1][:1].islower() and name[:1].isupper()):
        return None
    return written, name, match.group(3) is not None


@dataclass(frozen=True)
class MentionForms:
    """The symbol mentions a repository's languages add to ``symbol_mention``'s. Where it tracks
    Rust, ``::`` paths and macros. Where it tracks Go (``go_dirs``, the directories of its Go
    files), ``dir/pkg.Name`` (``go_qualified``, and ``go_import_name``, marked ``go_import``), and
    no symbol for a Go manifest name, which is a path.
    """

    rust_paths: bool = False
    go_dirs: frozenset[str] = frozenset()

    def mention(self, span: str) -> SymbolMention | None:
        if self.go_dirs:
            text = span.strip()
            if text in GO_FILE_NAMES:
                return None
            if (qualified := go_qualified(text, self.go_dirs)) is not None:
                directory, name, call = qualified
                return SymbolMention(text, f"{directory}.{name}", call, jsx=False)
            if (imported := go_import_name(text, self.go_dirs)) is not None:
                written, name, call = imported
                return SymbolMention(text, f"{written}.{name}", call, jsx=False, go_import=True)
        return symbol_mention(span, rust_paths=self.rust_paths)


NO_FORMS = MentionForms()


_AGENT_KIND_WORDS: Mapping[str, str] = MappingProxyType(
    {
        **dict.fromkeys(("agent", "agents", "subagent", "subagents", "sub-agent", "sub-agents"), "subagent"),
        **dict.fromkeys(("skill", "skills"), "skill"),
        **dict.fromkeys(("command", "commands", "prompt", "prompts"), "command"),
    }
)
_PUNCTUATION = ".,;:!?()[]{}\"'*_`"
_AGENT_NAME_RE = re.compile(r"[A-Za-z0-9][\w.:-]*")


def agent_kinds(lead: str, trail: str) -> tuple[str, ...]:
    """What the words around a code span say it names (``subagent``, ``skill``,
    ``command``): the nouns in its ``lead`` and ``trail``.
    """
    words = (word.strip(_PUNCTUATION) for word in f"{lead} {trail}".split())
    return tuple(dict.fromkeys(kind for word in words if (kind := _AGENT_KIND_WORDS.get(word)) is not None))


def agent_name(span: str) -> str | None:
    """The name a code span is written as: one word of letters, digits, ``-``, ``_``, ``.`` and ``:``."""
    text = span.strip()
    return text if _AGENT_NAME_RE.fullmatch(text) else None


def slash_command(span: str) -> str | None:
    """``deploy`` for a code span that is entirely ``/deploy``."""
    text = span.strip()
    return agent_name(text[1:]) if text.startswith("/") else None


def is_id_like(part: str) -> bool:
    """A part that reads as an identifier value rather than a name: a run of
    eight or more hex digits holding a digit outside its CamelCase words
    (``ABCD00112233445566``, ``c0ffee12``), or, with no CamelCase word, four
    or more digits. A word such as ``Parser`` keeps ``ISO8601Parser`` and
    ``Rfc3339Date`` names.
    """
    plain = _CAMEL_WORD_RE.sub(" ", part)
    if any(any(ch.isdigit() for ch in run) for run in _HEX_RUN_RE.findall(plain)):
        return True
    return plain == part and sum(ch.isdigit() for ch in part) >= _ID_DIGITS


def is_camel_case(word: str) -> bool:
    """Two or more humps (``AppointmentStatus``, ``HTTPException``); a single
    capitalized word, an acronym, UPPER_SNAKE or an identifier value is not.
    """
    return (
        word[:1].isupper()
        and "_" not in word
        and any(ch.islower() for ch in word)
        and len(_HUMP_RE.findall(word)) >= 2
        and not is_id_like(word)
    )


_CASE_STYLES = frozenset(
    {"upper_snake_case", "screaming_snake_case", "snake_case", "camelcase", "pascalcase", "kebab-case"}
)


def is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def symbol_tier(mention: SymbolMention, python_classes: frozenset[str] | set[str]) -> Literal["A", "B"]:
    """Tier A fails when it resolves nowhere; Tier B is reported ``unresolved``
    but never fails. A: a CamelCase last part, a non-dotted ``_private`` name or
    ``name()`` call, a JSX component, or a dotted name whose head is in
    ``python_classes``. Everything else (bare camelCase/snake_case/UPPER_SNAKE,
    a single capitalized word, ``appointment.approve``, a protocol dunder such
    as ``__wrapped__``) is B.

    ``python_classes`` holds Python class names only: TypeScript classes are
    indexed only where the frontend toolchain is installed, and a tier that depended on them would fail
    ``ApiClient.removedMethod`` on one machine and pass it on another.
    """
    parts = mention.parts
    if mention.jsx or is_camel_case(parts[-1]):
        return "A"
    if len(parts) == 1:
        private = mention.name.startswith("_") and not is_dunder(mention.name)
        return "A" if private or mention.call else "B"
    return "A" if parts[0] in python_classes else "B"


_MODULE_INDEX_NAMES = frozenset({"__init__", "index"})
_RUST_MODULE_INDEX_NAMES = frozenset({"mod", "lib", "main"})
# No package binds anything: a report built without reading `__init__.py`.
NO_BINDINGS: Mapping[str, frozenset[str]] = MappingProxyType({})


def module_path(file: str) -> tuple[str, ...]:
    """The import path of a source file as its parts: ``pkg/mod.py`` is
    ``pkg.mod``; a package's ``__init__.py``, a folder's ``index.ts`` or a
    Rust ``mod.rs``, ``lib.rs`` or ``main.rs`` stands for its directory, and a
    Go file for its directory (its package).
    """
    stem, suffix = posixpath.splitext(file)
    parts = stem.split("/")
    if suffix == ".go":
        return tuple(parts[:-1])
    index = _RUST_MODULE_INDEX_NAMES if suffix == ".rs" else _MODULE_INDEX_NAMES
    return tuple(parts[:-1] if parts[-1] in index else parts)


def qualifiers_match(
    container: str | None,
    file: str,
    qualifiers: Sequence[str],
    *,
    name: str,
    scope: str,
    bindings: Mapping[str, frozenset[str]],
) -> bool:
    """A symbol row (``name`` in ``container`` of ``file``) defines
    ``Q1...Qn.name`` when the qualifiers, aligned from the right, fit its
    container chain and, where they outrun it, its module path. One qualifier
    fits a container ending with it (a nested class ``Outer.Inner`` defines
    ``Inner.attr``); more must match the container chain all the way
    (``Wrong.Inner.attr`` is not ``Outer.Inner``'s). Those left over once the
    container is used up name the module, so ``appointment.Appointment.status``
    fits ``backend/service_backend/models/appointment.py`` and
    ``appointment_conflict.check_overlap`` (a module-level row) its file.

    In Python they may instead name a package containing the module, as a run
    of the module path ending at that package, but only when the package's
    ``__init__.py`` binds the next name (the container's first part, else
    ``name``): ``bindings`` maps a package directory to those names. So
    ``models.Appointment.status`` fits, since ``models/__init__.py`` imports
    ``Appointment``, while ``pkg.PkgAuthService`` does not fit
    ``pkg/auth.py`` when ``pkg/__init__.py`` imports nothing, nor
    does ``service_backend.appointment`` (skipping ``models``). A TypeScript
    directory re-exports nothing without its ``index.ts``, and taking it would
    resolve a permission such as ``article.view`` to any ``view`` under
    ``components/article/``. A row with no container is reachable through its
    module only at module level, never as a local of a function body (``const
    timezone`` inside a component).
    """
    chain = tuple(container.split(".")) if container else ()
    wanted = tuple(qualifiers)
    if len(wanted) <= len(chain):
        return chain[len(chain) - len(wanted) :] == wanted
    head = wanted[: len(wanted) - len(chain)]
    if wanted[len(head) :] != chain or (not chain and scope != "module"):
        return False
    module = module_path(file)
    if module[len(module) - len(head) :] == head:
        return True
    if not file.endswith((".py", ".pyi")):
        return False
    exported = chain[0] if chain else name
    return any(
        module[end - len(head) : end] == head and exported in bindings.get("/".join(module[:end]), ())
        for end in range(len(head), len(module))
    )


def is_upper_fragment(name: str) -> bool:
    """``_ACCOUNTING``: an UPPER_SNAKE suffix that prose attaches to a name
    (``HEARTBEAT_HISTORY`` + ``_ACCOUNTING``), resolved against word endings.
    """
    return (
        name.startswith("_")
        and not is_dunder(name)
        and name.lstrip("_").replace("_", "").isalnum()
        and name.upper() == name
    )


def is_example_symbol(mention: SymbolMention) -> bool:
    """A part that is an illustration rather than a name: ``X``/``XXX``/``Xxx``,
    ``my_…``/``MY_…``/``example…``/``Example…`` (``AuditAction.MY_NEW_ACTION``),
    or the name of a case style (``PascalCase``, ``UPPER_SNAKE_CASE``).
    """
    for part in mention.parts:
        lowered = part.lower()
        if lowered in ("x", "xx", "xxx", "xxxx") or lowered.startswith(("my_", "example")):
            return True
        if lowered in _CASE_STYLES:
            return True
    return False


_SHELL_FENCE_INFOS = frozenset({"", "sh", "bash", "shell", "zsh", "console", "shell-session"})


def is_shell_fence(info: str) -> bool:
    words = info.split()
    return (words[0].lower() if words else "") in _SHELL_FENCE_INFOS


# A code block's title naming the file it shows: VitePress ```` ```sh [mise-tasks/build] ````, or `title="path"`.
_FENCE_TITLE_RE = re.compile(r"""\[([^\]\s]+)\]|\btitle=(["'])([^"'\s]+)\2""")
# A code tab's label is also bracketed (```` ```sh [npm] ````); only a path or a file name with an extension names a
# file.
_FILE_TITLE_RE = re.compile(r"[^/]*/.*|[^.]+\.\w+")
_LITERAL_RE = re.compile(r"""`([^`]*)`|"((?:[^"\\\n]|\\.)*)"|'((?:[^'\\\n]|\\.)*)'""")


def fence_title(info: str) -> str | None:
    """The file a code block's info string titles it with, as written."""
    match = _FENCE_TITLE_RE.search(info)
    if match is None:
        return None
    title = match.group(1) or match.group(3)
    return title if _FILE_TITLE_RE.fullmatch(title) else None


def code_literals(lines: Sequence[str]) -> list[str]:
    """The template and string literals of a code block's lines; a template literal may span lines."""
    return [
        next(group for group in match.groups() if group is not None) for match in _LITERAL_RE.finditer("\n".join(lines))
    ]
