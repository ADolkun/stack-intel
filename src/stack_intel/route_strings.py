"""Strings in the repository that name a backend route, found by a raw-text search.

A route no frontend call reaches may still be used: through
``window.location.href = '/api/auth/login'``, an ``<a href>`` built by a URL
helper, a URL the backend hands the browser (``f"/api/assets/{id}/logo"``,
``request.url_for("callback")``), a health check in a deployment file, or a
call in a generated file git ignores. `name_orphans` moves every backend-only
route some string names to ``backend_only_string_referenced``, so only the rest
can be a confirmed orphan, and records what the search could not see as
limitations that keep the list unconfirmed.

The search reads raw text, so a string in a comment counts too: a slip there
can only keep a route off the confirmed list, never put one on it. Test files,
lockfiles, binary files and route-defining strings (a route decorator's path,
``prefix=`` inside ``APIRouter(…)`` or ``include_router(…)``, ``add_api_route``)
are left out.

Under the frontend root and the backend package, a path is named, also with a
client's ``base_path`` (or a ``[docs] route_prefixes`` entry) left out:

- after a quote or backtick, with or without its leading ``/``
  (``new URL("api/reports", origin)``), or after ``://host`` or ``host:port``: by the whole path,
  each param written as ``${…}``, ``{…}`` or any run without ``/``, quotes or
  whitespace, up to a closing quote, ``?``, ``#``, whitespace or an optional
  trailing ``/``;
- after ``}`` (a hole holding a base URL or path): by any tail of whole
  segments that starts with a literal one (``${EXPORT_BASE}/csv``);
- after a quote or ``}``: by a static prefix, the path up to the segment
  holding its first param, closed by a quote or by a hole that ends the string.
  It names every route under it (``URL_PREFIX = "/api/plugins/logos/"``), so it
  must reach at least one segment past the base path; the written path may drop
  the prefix's trailing ``/`` (``THUMBS = "/api/thumbs"``);
- after a quote or ``}``: by a head past the base path, ``/`` and a hole that
  ends the string (``/api/auth/${provider}``), which names every route under
  the head; not on a client call's line, whose URL matching already weighed;
- by ``url_for("<handler>")`` or ``url_path_for("<handler>")``.

String literals joined with ``+`` (or, in Python, written side by side) are
read as one string, an expression between them as a hole, and a URL assembled
by ``.join('/')``, ``"/".join``, ``posixpath.join``, ``path.join`` or
``urljoin`` as the path it builds. Every other git-visible text file is
searched for the whole path as written, after a quote, ``}``, ``://host`` or
``host:port``, a shell ``$VAR``, the start of a line, whitespace or one of
``=:([,>`` (YAML, shell, compose and chart files), and in quotes for the path
less a base path (a second client outside the frontend root).

A string carries no method, so it names every route at its path.
"""

from __future__ import annotations

import bisect
import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from stack_intel.backend_model import UNRESOLVED_PATH_PART
from stack_intel.code_paths import is_test_path
from stack_intel.code_words import LOCKFILE_NAMES
from stack_intel.config import Config
from stack_intel.file_reads import read_regular_file
from stack_intel.route_paths import PARAM_RE

STAGE = "route strings"
# Limitation kinds `name_orphans` adds (registered in `problems.LIMITATION_KINDS`).
UNREAD = "string_search_unread"
UNSCANNED_IMPORT = "unscanned_import"
UNPLACED_HOLE_CALL = "unplaced_hole_call"

SiteKind = Literal["path", "prefix", "name"]
_KIND_ORDER = {"path": 0, "prefix": 1, "name": 2}


@dataclass(frozen=True)
class StringSite:
    file: str
    line: int
    kind: SiteKind

    def sort_key(self) -> tuple[int, str, int]:
        return (_KIND_ORDER[self.kind], self.file, self.line)

    def as_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "kind": self.kind}


# Where a needle starts, by what comes before the path.
_QUOTE, _RELATIVE, _BRACE, _AUTHORITY, _BARE = "quote", "relative", "brace", "authority", "bare"
_QUOTES = "'\"`"
_BARE_BEFORE = frozenset(" \t\n\r=:([,>")
# `://host` or a schemeless `host:port` (`curl -f localhost:8000/api/health`).
_AUTHORITY_RE = re.compile(
    r"(?:://[^/\s'\"`<>]*|(?<![\w.:/-])(?:[A-Za-z][\w-]*(?:\.[\w-]+)*|\d{1,3}(?:\.\d{1,3}){3}):\d{1,5})\Z"
)
_SHELL_VAR_RE = re.compile(r"\$\w+\Z")
_FIRST_SEGMENT_RE = re.compile(r"[^/'\"`\s?#{}$|&*\\),;\]<>]*")
_ANY_SEGMENT = ""

_HOLE = r"(?:\$\{(?:[^{}\n]|\{[^{}\n]*\})*\}|\{(?:[^{}\n]|\{[^{}\n]*\})*\})"
_PARAM = rf"(?:{_HOLE}|[^/'\"`\s?#{{}}]+)"
# A path ends at a quote, a query or fragment, whitespace, punctuation, a shell
# pipe or redirect, or a sentence-ending ".".
_PATH_END = r"/?(?=['\"`?#\s),;\]<>|&*$\\]|\.(?:\s|\Z)|\Z)"
_PREFIX_END = rf"(?:['\"`]|{_HOLE}['\"`])"
_HOLE_END = rf"{_HOLE}(?=['\"`?#])"
_URL_FOR_RE = re.compile(r"\burl(?:_path)?_for\(\s*(?:request\s*,\s*)?['\"]([\w.:-]+)['\"]")

# Route-defining strings in Python, read backwards from the opening quote.
_PREFIX_ARG_RE = re.compile(r"\bprefix\s*=\s*\Z")
_ROUTER_CALL_RE = re.compile(r"\b(?:APIRouter|include_router)\s*\(")
_DECORATOR_CALL_RE = re.compile(
    r"(?:\A|\n)[ \t]*@[\w.]+\.(?:get|post|put|patch|delete|head|options|trace|api_route|websocket|route)\(\s*\Z"
)
_REGISTER_CALL_RE = re.compile(r"\b(?:add_api_route|add_api_websocket_route|add_route|add_websocket_route)\(\s*\Z")
_STRING_PREFIX_RE = re.compile(r"[rRbBfFuU]{1,2}\Z")
_LOOKBEHIND = 600

# `'a' + 'b'`, `'a' + expr + 'b'` and `'a' + expr` at the end of an expression.
_EXPR = r"[\w$.]+(?:\((?:[^'\"`()\n]|\([^'\"`()\n]*\))*\))?"
_CONCAT_RE = re.compile(rf"['\"`]\s*\+\s*(?:(['\"`])|({_EXPR})\s*(?:\+\s*(['\"`])|(?=[\s)\];,}}>]|\Z)))")
_JOIN_ITEM = r"(?:[rRbBfFuU]{0,2}(?:'[^'\n]*'|\"[^\"\n]*\")|`[^`\n]*`|[\w$.]+(?:\(\))?)"
_JOIN_ITEMS = rf"({_JOIN_ITEM}(?:\s*,\s*{_JOIN_ITEM})*)\s*,?\s*"
_SLASH_ARG = r"['\"`]/['\"`]"
# URLs assembled from parts: `[...].join('/')`, `"/".join([...])`, and the path
# and URL join calls of Python and Node.
_JOIN_RES = (
    re.compile(rf"\[\s*{_JOIN_ITEMS}\]\s*\.join\(\s*{_SLASH_ARG}\s*\)"),
    re.compile(rf"{_SLASH_ARG}\s*\.join\(\s*[\[(]\s*{_JOIN_ITEMS}[\])]\s*\)"),
)
# `posixpath.join(...)`, `os.path.join`, Node's `path.join` and `path.posix.join`,
# and `urljoin`: the callee, read backwards from its "join(".
_JOIN_CALLEE_RE = re.compile(
    r"(?:(?<![\w.])(?:os\.)?path(?:\.posix)?\.|(?<![\w.])posixpath\.|(?<![\w])(?:urllib\.)?(?:parse\.)?url)\Z"
)
_JOIN_ARGS_RE = re.compile(rf"\s*{_JOIN_ITEMS}\)")
_JOIN_SPLIT_RE = re.compile(_JOIN_ITEM)
_SLASHES_RE = re.compile(r"/{2,}")
# A comment, or a one-line Python string literal.
_PY_LINE_TOKEN_RE = re.compile(
    r"#[^\n]*|[rRbBfFuU]{0,2}(?:'[^'\\\n]*(?:\\.[^'\\\n]*)*'|\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\")"
)
# A closing quote, whitespace, then the next one-line literal's opening quote on the same or the next line.
_ADJACENT_RE = re.compile(r"['\"](?:[ \t]+\n?|\n)[ \t]*[rRbBfFuU]{0,2}['\"](?!['\"])")

# Test data outside `is_test_path`'s conventions: pytest-split's durations, keyed by test id.
_TEST_DATA_NAMES = frozenset({".test_durations"})
_SCRIPT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte")
_RELATIVE_SPEC_RE = re.compile(r"['\"](\.{1,2}/[^'\"\n]+)['\"]")
_IMPORT_BEFORE_RE = re.compile(r"\b(?:from|import)\s*\(?\s*\Z")
_RESOLVE_SUFFIXES = ("", *_SCRIPT_SUFFIXES, ".d.ts", ".json")
_NON_CODE_IMPORT = re.compile(r"\.(?:css|scss|sass|less|svg|png|jpe?g|gif|webp|ico|woff2?|ttf|html|md|txt)$")


@dataclass(frozen=True)
class _Needle:
    route_path: str
    kind: SiteKind
    regex: re.Pattern[str]


@dataclass
class _Needles:
    """Needles by opener kind, then by the first segment of the text they match."""

    by_start: dict[str, dict[str, list[_Needle]]] = field(default_factory=dict)
    _scanners: tuple[re.Pattern[str], re.Pattern[str] | None] | None = None

    def add(self, start: str, route_path: str, kind: SiteKind, body: str, first: str, end: str) -> None:
        self._scanners = None
        bucket = self.by_start.setdefault(start, {}).setdefault(first, [])
        bucket.append(_Needle(route_path, kind, re.compile(body + end)))

    def scanners(self) -> tuple[re.Pattern[str], re.Pattern[str] | None]:
        """Where a needle may start: a "/" followed by a first segment some
        needle has (any "/", when a needle starts with a param), and a quote
        followed by one (for paths written without their leading "/")."""
        if self._scanners is not None:
            return self._scanners
        slashed = {k for start, b in self.by_start.items() if start != _RELATIVE for k in b}
        relative = set(self.by_start.get(_RELATIVE, {}))
        end = r"(?:[/'\"`\s?#{}$|&*\\),;\]<>.]|\Z)"

        def keys(found: set[str]) -> str:
            return "|".join(re.escape(k) for k in sorted(found, key=len, reverse=True))

        slash = re.compile("/" if _ANY_SEGMENT in slashed or not slashed else rf"/(?=(?:{keys(slashed)}){end})")
        quote = None
        if relative:
            quote = re.compile(r"['\"`]" if _ANY_SEGMENT in relative else rf"['\"`](?=(?:{keys(relative)})/)")
        self._scanners = (slash, quote)
        return self._scanners

    def at(self, start: str, first: str) -> list[_Needle]:
        buckets = self.by_start.get(start, {})
        return [*buckets.get(first, ()), *buckets.get(_ANY_SEGMENT, ())] if first else buckets.get(_ANY_SEGMENT, [])


def _segments(path: str) -> list[str]:
    return path.strip("/").split("/") if path.strip("/") else []


def _body(segments: Sequence[str]) -> str:
    pieces = []
    for seg in segments:
        out, last = [], 0
        for m in PARAM_RE.finditer(seg):
            out.append(re.escape(seg[last : m.start()]))
            out.append(_PARAM)
            last = m.end()
        out.append(re.escape(seg[last:]))
        pieces.append("".join(out))
    return "/".join(pieces)


def _first(segments: Sequence[str]) -> str:
    return segments[0] if segments and "{" not in segments[0] else _ANY_SEGMENT


def _stripped(path: str, base_paths: Sequence[str]) -> list[str]:
    return [path[len(b) :] for b in base_paths if path.startswith(b + "/") and len(path) > len(b) + 1]


def _past_base(prefix: str, base_paths: Sequence[str]) -> bool:
    rest = prefix
    for base in base_paths:
        if prefix.startswith(base + "/") and len(prefix) - len(base) < len(rest):
            rest = prefix[len(base) :]
    return rest.strip("/") != ""


def _prefix_segments(path: str) -> list[str] | None:
    """The whole segments before the one holding the first param; None without a param."""
    segments = _segments(path)
    for i, seg in enumerate(segments):
        if "{" in seg:
            return segments[:i]
    return None


def _inner_needles(paths: Iterable[str], base_paths: Sequence[str]) -> _Needles:
    needles = _Needles()
    for path in dict.fromkeys(paths):
        full = _segments(path)
        forms = [full, *(_segments(s) for s in _stripped(path, base_paths))]
        for segs in forms:
            body, first = _body(segs), _first(segs)
            # Without its leading "/" one segment is any word in quotes (`"health"`, a tag).
            starts = (_QUOTE, _RELATIVE, _AUTHORITY) if len(segs) > 1 else (_QUOTE, _AUTHORITY)
            for start in starts:
                needles.add(start, path, "path", body, first, _PATH_END)
        needles.add(_BARE, path, "path", _body(full), _first(full), _PATH_END)
        for i in range(len(full)):
            tail = full[i:]
            if "{" not in tail[0]:
                needles.add(_BRACE, path, "path", _body(tail), _first(tail), _PATH_END)
        for segs in forms:
            prefix = _prefix_segments("/" + "/".join(segs))
            if not prefix or not _past_base("/" + "/".join(prefix) + "/", base_paths):
                continue
            # A constant holding the full prefix may drop its trailing "/" (`THUMBS = "/api/thumbs"`);
            # a shorter one is too often a collection's own path.
            slash = "/?" if segs is full else "/"
            body = re.escape("/".join(prefix)) + slash
            for start in (_QUOTE, _BRACE):
                needles.add(start, path, "prefix", body, prefix[0], _PREFIX_END)
        # A head and a hole that ends the string (`/api/auth/${provider}`): the
        # hole may hold any segment, a literal one included, and more than one.
        for segs in forms:
            for k in range(1, len(segs)):
                head = segs[:k]
                if "{" in head[0] or not _past_base("/" + "/".join(head) + "/", base_paths):
                    continue
                for start in (_QUOTE, _BRACE):
                    needles.add(start, path, "prefix", _body(head) + "/", head[0], _HOLE_END)
    return needles


def _outer_needles(paths: Iterable[str], base_paths: Sequence[str]) -> _Needles:
    """The whole path, and the path less a base path in quotes (a client outside
    the frontend root, `c.post("/devices/register")`)."""
    needles = _Needles()
    for path in dict.fromkeys(paths):
        full = _segments(path)
        for start in (_QUOTE, _BRACE, _AUTHORITY, _BARE):
            needles.add(start, path, "path", _body(full), _first(full), _PATH_END)
        for stripped in _stripped(path, base_paths):
            segs = _segments(stripped)
            for start in (_QUOTE, _RELATIVE) if len(segs) > 1 else (_QUOTE,):
                needles.add(start, path, "path", _body(segs), _first(segs), _PATH_END)
    return needles


def _defines_route(text: str, quote: int) -> bool:
    """Whether the Python string opening at ``quote`` is a route definition's path."""
    before = text[max(0, quote - _LOOKBEHIND) : quote]
    before = _STRING_PREFIX_RE.sub("", before).rstrip()
    if _PREFIX_ARG_RE.search(before):
        return any(_still_open(before, call.end()) for call in _ROUTER_CALL_RE.finditer(before))
    return bool(_DECORATOR_CALL_RE.search(before) or _REGISTER_CALL_RE.search(before))


def _still_open(text: str, after: int) -> bool:
    """Whether the call whose "(" ends just before ``after`` is still open at the end of ``text``."""
    depth = 1
    for ch in text[after:]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return False
    return True


def _opening_quote(text: str, pos: int, start: str) -> int:
    """The quote opening the string a match at ``pos`` sits in: the match's own
    for a quote opener, else the last quote before it on its line."""
    if start in (_QUOTE, _RELATIVE):
        return pos
    line_start = text.rfind("\n", 0, pos) + 1
    return max(text.rfind(q, line_start, pos) for q in "'\"")


class _Joined:
    """The text with concatenated string literals joined, and a map back to the original offsets."""

    def __init__(self, text: str, *, python: bool = False) -> None:
        edits: list[tuple[int, int, str]] = []
        for m in _CONCAT_RE.finditer(text):
            if m.group(1):
                replacement = ""
            elif m.group(3):
                replacement = "{}"
            else:
                replacement = "{}" + text[m.start()]
            edits.append((m.start(), m.end(), replacement))
        if python:
            edits += _implicit_concatenations(text)
        out: list[str] = []
        self.anchors: list[tuple[int, int]] = [(0, 0)]  # (joined offset, original offset)
        last = new = 0
        for start, end, replacement in sorted(edits):
            if start < last:
                continue
            chunk = text[last:start]
            out.append(chunk)
            new += len(chunk)
            out.append(replacement)
            new += len(replacement)
            last = end
            self.anchors.append((new, last))
        out.append(text[last:])
        self.text = "".join(out)
        self._joined_offsets = [a[0] for a in self.anchors]

    def original(self, pos: int) -> int:
        i = bisect.bisect_right(self._joined_offsets, pos) - 1
        joined, orig = self.anchors[i]
        return orig + (pos - joined)


def _implicit_concatenations(text: str) -> list[tuple[int, int, str]]:
    """Edits joining Python's adjacent one-line string literals (`"/api/" "devices"`):
    each removes a closing quote, the whitespace and the next opening quote."""
    edits: list[tuple[int, int, str]] = []
    for m in _ADJACENT_RE.finditer(text):
        if _closes_string(text, m.start()):
            edits.append((m.start(), m.end(), ""))
    return edits


def _closes_string(text: str, quote: int) -> bool:
    """Whether the quote at ``quote`` closes a one-line string literal outside a comment."""
    line_start = text.rfind("\n", 0, quote) + 1
    for token in _PY_LINE_TOKEN_RE.finditer(text, line_start, quote + 1):
        if token.group(0).startswith("#"):
            return False
        if token.end() == quote + 1:
            return True
    return False


@dataclass
class _FileHits:
    sites: list[tuple[str, StringSite]] = field(default_factory=list)  # (route path or handler, site)
    imports: list[tuple[int, str]] = field(default_factory=list)  # (line, target) of relative imports


def _opener(text: str, slash: int) -> str | None:
    """What comes before the "/" at ``slash``: the kind of needle that may start there."""
    before = text[slash - 1] if slash else "\n"
    if before in _QUOTES:
        return _QUOTE
    if before == "}":
        return _BRACE
    window = text[max(0, slash - 300) : slash]
    if _AUTHORITY_RE.search(window):
        return _AUTHORITY
    if before in _BARE_BEFORE or _SHELL_VAR_RE.search(window):
        return _BARE
    return None


def _search_text(
    rel: str, text: str, needles: _Needles, line_of: Any, hits: _FileHits, *, python: bool, joined: _Joined | None
) -> None:
    slash, quote = needles.scanners()
    starts = [(m.start(), m.end(), _opener(text, m.start())) for m in slash.finditer(text)]
    if quote is not None:
        starts += [(m.start(), m.end(), _RELATIVE) for m in quote.finditer(text)]
    for at, pos, start in starts:
        if start is None or start not in needles.by_start:
            continue
        first = _FIRST_SEGMENT_RE.match(text, pos)
        key = first.group(0) if first else ""
        candidates = needles.at(start, key)
        if key.endswith("."):
            candidates = [*candidates, *needles.at(start, key.rstrip("."))]
        found = [n for n in dict.fromkeys(candidates) if n.regex.match(text, pos)]
        if not found:
            continue
        opening = at - 1 if start == _QUOTE else at
        quote_at = _opening_quote(text, opening, start) if python else -1
        if quote_at >= 0 and _defines_route(text, quote_at):
            continue
        where = joined.original(opening) if joined else opening
        hits.sites.extend((n.route_path, StringSite(rel, line_of(where), n.kind)) for n in found)


def _search_file(rel: str, text: str, needles: _Needles, names: AbstractSet[str], *, scripts: bool) -> _FileHits:
    hits = _FileHits()

    def line_of(pos: int) -> int:
        return text.count("\n", 0, pos) + 1

    python = rel.endswith(".py")
    joined = _Joined(text, python=python)
    _search_text(rel, joined.text, needles, line_of, hits, python=python, joined=joined)
    for at, items in _joins(text) if "join(" in text else ():
        parts = "/".join(_join_part(i) for i in _JOIN_SPLIT_RE.findall(items))
        snippet = "'" + _SLASHES_RE.sub("/", parts) + "'"
        line = line_of(at)
        _search_text(rel, snippet, needles, lambda _pos, line=line: line, hits, python=False, joined=None)
    if names and "_for(" in text:
        for m in _URL_FOR_RE.finditer(text):
            if m.group(1) in names:
                hits.sites.append((m.group(1), StringSite(rel, line_of(m.start()), "name")))
    if scripts and rel.endswith(_SCRIPT_SUFFIXES):
        hits.imports.extend(
            (line_of(m.start()), m.group(1))
            for m in _RELATIVE_SPEC_RE.finditer(text)
            if _IMPORT_BEFORE_RE.search(text, max(0, m.start() - 16), m.start())
        )
    return hits


def _joins(text: str) -> Iterable[tuple[int, str]]:
    """(offset, parts) of every URL assembled from parts in ``text``."""
    if ".join(" in text:
        for regex in _JOIN_RES:
            yield from ((m.start(), m.group(1)) for m in regex.finditer(text))
    at = text.find("join(")
    while at >= 0:
        if _JOIN_CALLEE_RE.search(text, max(0, at - 24), at):
            args = _JOIN_ARGS_RE.match(text, at + 5)
            if args:
                yield at, args.group(1)
        at = text.find("join(", at + 5)


def _join_part(item: str) -> str:
    literal = item.lstrip("rRbBfFuU")
    return literal[1:-1] if literal[:1] in ("'", '"', "`") else "{}"


_BINARY_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".icns",
    ".bmp",
    ".avif",
    ".pdf",
    ".zip",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".7z",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp3",
    ".mp4",
    ".webm",
    ".mov",
    ".wasm",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".pyc",
    ".sqlite",
    ".db",
)


def _is_searched(rel: str) -> bool:
    name = posixpath.basename(rel)
    lower = name.lower()
    return not (
        is_test_path(rel) or name in _TEST_DATA_NAMES or name in LOCKFILE_NAMES or lower.endswith(_BINARY_SUFFIXES)
    )


def search_roots(config: Config) -> list[str]:
    roots = [config.frontend.root] if config.frontend else []
    if config.backend is not None:
        roots.append(posixpath.join(config.backend.root, config.backend.package.replace(".", "/")))
    return roots


def base_paths(config: Config) -> list[str]:
    """The prefixes a route path may be written without: client base paths and ``[docs] route_prefixes``."""
    clients = [c.base_path for c in config.frontend.clients] if config.frontend else []
    docs = list(config.docs.route_prefixes) if config.docs else []
    return [p.rstrip("/") for p in dict.fromkeys([*clients, *docs]) if p.strip("/")]


def search_files(files: Iterable[str], roots: Iterable[str]) -> tuple[list[str], list[str]]:
    """The files searched in full (under ``roots``: the frontend root and the
    backend package) and those searched for whole paths only (the rest)."""
    dirs = {posixpath.normpath(r) for r in roots}
    prefixes = tuple(f"{d}/" for d in dirs)
    everything = "." in dirs
    inner: list[str] = []
    outer: list[str] = []
    for rel in sorted(files):
        if _is_searched(rel):
            (inner if everything or rel.startswith(prefixes) else outer).append(rel)
    return inner, outer


def _read_text(path: Path, root: Path) -> str | None:
    """The file's text, or None for a binary file. Raises OSError."""
    data = read_regular_file(path, root)
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class Naming:
    """A routes result with its backend-only routes split, and every file the search read."""

    result: dict[str, Any]
    read: tuple[str, ...]


def _resolve_import(importer: str, spec: str, visible: AbstractSet[str], root: Path) -> tuple[str, bool] | None:
    """(target, exists) for a relative import outside the visible files; None
    when it resolves to a visible file or names a non-code asset."""
    if _NON_CODE_IMPORT.search(spec):
        return None
    base = posixpath.normpath(posixpath.join(posixpath.dirname(importer), spec))
    stems = [base]
    if base.endswith((".js", ".jsx", ".mjs", ".cjs")):
        stems.append(base.rsplit(".", 1)[0])
    candidates = [s + suffix for s in stems for suffix in _RESOLVE_SUFFIXES]
    candidates += [posixpath.join(base, "index" + suffix) for suffix in _RESOLVE_SUFFIXES[1:]]
    if any(c in visible for c in candidates):
        return None
    on_disk = next((c for c in candidates if not c.startswith("../") and (root / c).is_file()), None)
    return (on_disk, True) if on_disk else (base, False)


@dataclass
class Found:
    """What `find` saw: the sites naming each route path or handler, the
    limitations for what it could not see, and every file it read."""

    sites: dict[str, list[StringSite]] = field(default_factory=dict)
    limitations: list[dict[str, Any]] = field(default_factory=list)
    read: list[str] = field(default_factory=list)


def find(
    repo_root: Path,
    paths: Iterable[str],
    *,
    inner: Iterable[str],
    outer: Iterable[str] = (),
    base_paths: Sequence[str] = (),
    names: AbstractSet[str] = frozenset(),
    visible: AbstractSet[str] | None = None,
    frontend_root: str | None = None,
) -> Found:
    """Search ``inner`` files with every needle and ``outer`` files for whole
    paths; ``names`` are handlers ``url_for`` may name. With ``visible`` and
    ``frontend_root``, a relative import in a frontend script of a file outside
    ``visible`` is reported and the file, when present, searched too."""
    paths = list(dict.fromkeys(paths))
    inner_needles = _inner_needles(paths, [b.rstrip("/") for b in base_paths if b.strip("/")])
    outer_needles = _outer_needles(paths, [b.rstrip("/") for b in base_paths if b.strip("/")])
    found = Found()
    sites: dict[str, set[StringSite]] = {}
    scripts_root = frontend_root.rstrip("/") + "/" if frontend_root and visible is not None else None

    def search(rel: str, needles: _Needles, *, full: bool) -> _FileHits | None:
        found.read.append(rel)
        try:
            text = _read_text(repo_root / rel, repo_root)
        except OSError as exc:
            message = f"{rel} could not be read ({exc.strerror or exc}): {_UNREAD_TAIL}"
            found.limitations.append(_limitation(UNREAD, rel, None, message))
            return None
        if text is None:
            return None
        scripts = full and scripts_root is not None and rel.startswith(scripts_root)
        hits = _search_file(rel, text, needles, names if full else frozenset(), scripts=scripts)
        for key, site in hits.sites:
            sites.setdefault(key, set()).add(site)
        return hits

    unscanned: dict[str, None] = {}
    for rel in inner:
        hits = search(rel, inner_needles, full=True)
        for line, spec in hits.imports if hits else ():
            assert visible is not None, "imports are only collected with the visible files"
            target = _resolve_import(rel, spec, visible, repo_root)
            if target is None:
                continue
            path, exists = target
            state = "is not among the files git shows" if exists else "is missing from the checkout"
            message = (
                f"{rel} imports {spec!r}, which {state} (ignored or generated), so the routes scan does not read "
                "its calls; a route it calls may be listed as backend-only"
            )
            found.limitations.append(_limitation(UNSCANNED_IMPORT, rel, line, message))
            if exists:
                unscanned[path] = None
    for rel in unscanned:
        search(rel, inner_needles, full=True)
    for rel in outer:
        search(rel, outer_needles, full=False)
    found.sites = {key: sorted(hits, key=StringSite.sort_key) for key, hits in sites.items()}
    return found


def name_orphans(result: Mapping[str, Any], repo_root: Path, config: Config, visible: AbstractSet[str]) -> Naming:
    """``result`` with each backend-only route some string names moved to
    ``backend_only_string_referenced`` (with its ``strings``), the summary
    counts to match, and a limitation for every unread file, every relative
    import of a file the routes scan does not read, and every frontend-only call
    whose hole may hold "/"."""
    rows = list(result["backend_only"])
    inner, outer = search_files(visible, search_roots(config))
    found = find(
        repo_root,
        # A path with a part the analysis could not evaluate is not the route's
        # real path, so no string can be matched against it.
        [r["path"] for r in rows if UNRESOLVED_PATH_PART not in r["path"]],
        inner=inner,
        outer=outer,
        base_paths=base_paths(config),
        names=frozenset(r["handler"] for r in rows),
        visible=visible,
        frontend_root=config.frontend.root if config.frontend else None,
    )
    # A client call's URL was already matched with its method and every value
    # its holes can take, so the prefix it spells is no further evidence: `api.delete(`/budgets/${id}`)`
    # does not name `POST /budgets/copy-month`.
    calls = {(c["file"], c["line"]) for c in result["frontend_calls"]}
    unnamed: list[dict[str, Any]] = []
    named: list[dict[str, Any]] = []
    for r in rows:
        sites = sorted(
            {
                site
                for site in (*found.sites.get(r["path"], ()), *found.sites.get(r["handler"], ()))
                if site.kind != "prefix" or (site.file, site.line) not in calls
            },
            key=StringSite.sort_key,
        )
        if sites:
            named.append({**r, "strings": [site.as_dict() for site in sites]})
        else:
            unnamed.append(dict(r))
    limitations = list(found.limitations)
    for call in result["frontend_only"]:
        if "{" in call["path"]:
            message = (
                f"{call['method']} {call['raw_path']} matches no route, but its hole may hold '/' and so reach a "
                "route listed as backend-only"
            )
            limitations.append(_limitation(UNPLACED_HOLE_CALL, call["file"], call["line"], message))
    summary = {**result["summary"], "backend_only": len(unnamed), "backend_only_string_referenced": len(named)}
    return Naming(
        {
            **result,
            "analysis_limitations": [*result["analysis_limitations"], *limitations],
            "backend_only": unnamed,
            "backend_only_string_referenced": named,
            "summary": summary,
        },
        tuple(dict.fromkeys(found.read)),
    )


# String sites a text row names before summarizing the rest; the JSON lists all.
_SITES_SHOWN = 3


def site_labels(sites: Sequence[Mapping[str, Any]]) -> str:
    """``web/a.ts:3 (path), api/x.py:9 (prefix) and 2 more``: whole-path sites first."""
    ordered = sorted(sites, key=lambda s: (_KIND_ORDER[s["kind"]], s["file"], s["line"]))
    labels = list(dict.fromkeys(f"{s['file']}:{s['line']} ({s['kind']})" for s in ordered))
    rest = len(labels) - _SITES_SHOWN
    return ", ".join(labels[:_SITES_SHOWN]) + (f" and {rest} more" if rest > 0 else "")


_UNREAD_TAIL = "a string in it naming a route is not seen, so a route listed as backend-only may be used"


def _limitation(kind: str, file: str, line: int | None, message: str) -> dict[str, Any]:
    return {"kind": kind, "stage": STAGE, "file": file, "line": line, "message": message}
