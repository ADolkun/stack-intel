"""Strings in the repository that name a backend route, found by a raw-text search.

A route no frontend call reaches may still be used: through
``window.location.href = '/api/auth/login'``, an ``<a href>`` built by a URL
helper, a URL the backend hands the browser, a second client, a health check in
a deployment file, or a call in a generated file git ignores. `name_orphans`
moves every backend-only route some string names to
``backend_only_string_referenced``, so only the rest can be a confirmed orphan,
and records what the search could not see as limitations that keep the list
unconfirmed. The forms a string may take, and their limits, are in
docs/analysis.md ("Strings that name a route").

A string that sends no request (in prose, a test, an API schema or a comment)
is no caller: it is shown beside the uncalled route as a mention. Every
git-visible text file is searched; under the frontend root and the backend
package it also collects relative imports and ``url_for`` names.
"""

from __future__ import annotations

import ast
import bisect
import posixpath
import re
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any, Literal, cast

from stack_intel.backend_model import UNRESOLVED_PATH_PART
from stack_intel.code_paths import is_test_path
from stack_intel.code_words import LOCKFILE_NAMES
from stack_intel.config import Config
from stack_intel.file_reads import read_regular_file
from stack_intel.route_gaps import (
    Constants,
    constants_in,
    head_before,
    imported_names,
    segments_of,
    spells,
    string_at,
    takes,
)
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
    at: int = 0  # the string's offset in its file, telling apart two strings on one line
    mention: bool = False  # written where nothing sends it, so it names no caller

    def sort_key(self) -> tuple[int, str, int]:
        return (_KIND_ORDER[self.kind], self.file, self.line)

    def as_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "kind": self.kind}

    def as_dict_key(self) -> tuple[str, int, str]:
        return (self.file, self.line, self.kind)


# Where a needle starts, by what comes before the path.
_QUOTE, _RELATIVE, _BRACE, _AUTHORITY, _BARE = "quote", "relative", "brace", "authority", "bare"
_QUOTES = "'\"`"
_BARE_BEFORE = frozenset(" \t\n\r=:([,>^")  # `^`: a regex anchor (nginx `location ~ ^/api/health$`)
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
# A hole glued to the end of a string is taken for a query or a suffix that may be empty.
_PATH_END = (
    r"(?:/?(?=['\"`?#\s),;\]<>|&*\\]|\$(?!\{)|\.(?:\s|\Z)|\Z)"
    rf"|(?=(?:{_HOLE})+(?:['\"`?#\s]|\Z)))"
)
# A name a string is added to.
_ADDED_RE = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$.]*)\s*\+\s*[fr]?['\"`]\Z")
_ADDED_TO_RE = re.compile(r"(?:\bpath\s*=\s*)?(?:[\w$.]+\s*\+\s*)*\Z")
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

# A string in these names a route without ever requesting it. Not `.mdx`, which renders
# links, nor `.txt`, which holds text email templates.
_MENTION_SUFFIXES = (".md", ".markdown", ".mdc", ".rst", ".adoc", ".http", ".rest", ".d.ts")
# An OpenAPI or Swagger document, and the types openapi-typescript writes from one.
_API_SCHEMA_RE = re.compile(r"""(?m)(?:^|[{,])\s*["']?(?:openapi|swagger)["']?\s*:\s*["']?[23]\.""")
_SCHEMA_TYPES_RE = re.compile(r"(?m)^export (?:interface|type) paths\b")
_SLASH_COMMENT_SUFFIXES = (".mdx", ".vue", ".svelte", ".css", ".scss", ".html", ".htm", ".go", ".rs", ".java", ".kt")
_BLOCK_COMMENTS = (("/*", "*/"), ("{/*", "*/"), ("<!--", "-->"))
# A body line of a block comment; not `*ngIf`, `*login()` or bold text.
_STAR_LINE_RE = re.compile(r"\*(?:[\s/]|$)")
# Not `#define`, a `#id` selector or a Pug `#tag(...)`.
_HASH_LINE_RE = re.compile(r"#(?!\s*define\b)(?:[\s#!]|$)")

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
        followed by one (for paths written without their leading "/").
        """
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
        out, last = cast("list[str]", []), 0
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


def _defines_route(text: str, quote: int) -> bool:
    """Whether the Python string opening at ``quote`` is a route definition's path."""
    before = text[max(0, quote - _LOOKBEHIND) : quote]
    before = _ADDED_TO_RE.sub("", _STRING_PREFIX_RE.sub("", before)).rstrip()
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
    for a quote opener, else the last quote before it on its line.
    """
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
    each removes a closing quote, the whitespace and the next opening quote.
    """
    edits: list[tuple[int, int, str]] = []
    edits.extend((m.start(), m.end(), "") for m in _ADJACENT_RE.finditer(text) if _closes_string(text, m.start()))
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


@dataclass(frozen=True)
class _Gapped:
    """A string that ends like a route after a gap, to be judged once every file's constants are read."""

    route_path: str
    site: StringSite
    string: str


@dataclass
class _FileHits:
    sites: list[tuple[str, StringSite]] = field(default_factory=list)  # (route path or handler, site)
    imports: list[tuple[int, str]] = field(default_factory=list)  # (line, target) of relative imports
    gapped: list[_Gapped] = field(default_factory=list)
    constants: dict[str, str | None] = field(default_factory=dict)
    imported: set[str] = field(default_factory=set)  # where a site is gapped, the names the file imports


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
    rel: str,
    text: str,
    needles: _Needles,
    line_of: Callable[[int], int],
    hits: _FileHits,
    *,
    python: bool,
    joined: _Joined | None,
    base: int = 0,
) -> None:
    slash, quote = needles.scanners()
    starts = [(m.start(), m.end(), _opener(text, m.start()), "") for m in slash.finditer(text)]
    if quote is not None:
        starts += [(m.start(), m.end(), _RELATIVE, "") for m in quote.finditer(text)]
    # `API + "/users"` is a tail after a hole, as `${API}/users` is.
    starts += [
        (at, pos, _BRACE, m[1])
        for at, pos, start, _ in starts
        if start == _QUOTE and (m := _ADDED_RE.search(text, max(0, at - 100), at))
    ]
    for at, pos, start, added_to in starts:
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
        kind = _QUOTE if added_to else start
        opening = at - 1 if kind == _QUOTE else at
        quote_at = _opening_quote(text, opening, kind) if python else -1
        if quote_at >= 0 and _defines_route(text, quote_at):
            continue
        where = joined.original(opening) if joined else opening
        head = f"${{{added_to}}}" if added_to else head_before(text, at) if start == _BRACE else None
        for n in found:
            site = StringSite(rel, line_of(where), n.kind, base + where)
            if head is None or n.kind != "path":
                hits.sites.append((n.route_path, site))
            else:
                hits.gapped.append(_Gapped(n.route_path, site, string_at(text, at, head)))


def _sends_nothing(rel: str, text: str) -> bool:
    lower = rel.lower()
    if is_test_path(rel) or lower.endswith(_MENTION_SUFFIXES):
        return True
    if lower.endswith((".json", ".yaml", ".yml")):
        return _API_SCHEMA_RE.search(text) is not None
    return lower.endswith(".ts") and _SCHEMA_TYPES_RE.search(text) is not None


def _comment_lines(rel: str, text: str) -> set[int]:
    """Lines that are a whole comment, and in Python the docstrings too."""
    python = rel.endswith(".py")
    slashes = rel.endswith((*_SCRIPT_SUFFIXES, *_SLASH_COMMENT_SUFFIXES))
    # In MDX a `*` opens a list item or bold text.
    stars = not rel.endswith(".mdx")
    lines: set[int] = set()
    for number, line in enumerate(text.split("\n"), 1):
        opening = line.strip()
        if slashes:
            comment = _is_slash_comment(opening, stars=stars)
        else:
            comment = opening.startswith("#") if python else _HASH_LINE_RE.match(opening) is not None
        if comment:
            lines.add(number)
    if python:
        lines |= _bare_string_lines(text)
    return lines


def _is_slash_comment(line: str, *, stars: bool) -> bool:
    if line.startswith("//"):
        return True
    for opening, closing in _BLOCK_COMMENTS:
        if line.startswith(opening):
            end = line.find(closing, len(opening))
            # Code after a closed comment on its line is code.
            return end < 0 or not line[end + len(closing) :].strip(" }")
    return stars and _STAR_LINE_RE.match(line) is not None


def _bare_string_lines(source: str) -> set[int]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError, ValueError, RecursionError:
        return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return lines


def _search_file(rel: str, text: str, needles: _Needles, names: AbstractSet[str], *, scripts: bool) -> _FileHits:
    hits = _FileHits()

    @cache
    def newlines() -> list[int]:
        return [m.start() for m in re.finditer("\n", text)]

    def line_of(pos: int) -> int:
        return bisect.bisect_left(newlines(), pos) + 1

    python = rel.endswith(".py")
    joined = _Joined(text, python=python)
    _search_text(rel, joined.text, needles, line_of, hits, python=python, joined=joined)
    for at, items in _joins(text) if "join(" in text else ():
        parts = "/".join(_join_part(i) for i in _JOIN_SPLIT_RE.findall(items))
        snippet = "'" + _SLASHES_RE.sub("/", parts) + "'"
        line = line_of(at)
        _search_text(rel, snippet, needles, lambda _pos, line=line: line, hits, python=False, joined=None, base=at)
    if names and "_for(" in text:
        for m in _URL_FOR_RE.finditer(text):
            if m.group(1) in names:
                hits.sites.append((m.group(1), StringSite(rel, line_of(m.start()), "name")))
    hits.constants = constants_in(text, python=python)
    if hits.sites or hits.gapped:
        unsent = _sends_nothing(rel, text)
        comments = set() if unsent else _comment_lines(rel, text)
        hits.sites = [(key, replace(s, mention=unsent or s.line in comments)) for key, s in hits.sites]
        hits.gapped = [replace(g, site=replace(g.site, mention=unsent or g.site.line in comments)) for g in hits.gapped]
        hits.imported = imported_names(text) if hits.gapped else set()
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
    return not (name in _TEST_DATA_NAMES or name in LOCKFILE_NAMES or lower.endswith(_BINARY_SUFFIXES))


def search_roots(config: Config) -> list[str]:
    roots = [config.frontend.root] if config.frontend else []
    if config.backend is not None:
        roots.append(config.backend.source_dir)
    return roots


def base_paths(config: Config) -> list[str]:
    """The prefixes a route path may be written without: client base paths and ``[docs] route_prefixes``."""
    clients = [c.base_path for c in config.frontend.clients] if config.frontend else []
    docs = list(config.docs.route_prefixes) if config.docs else []
    return [p.rstrip("/") for p in dict.fromkeys([*clients, *docs]) if p and p.strip("/")]


def search_files(files: Iterable[str], roots: Iterable[str]) -> tuple[list[str], list[str]]:
    """The files under ``roots`` (the frontend root and the backend package),
    also read for imports and ``url_for``, and the rest, test files among them.
    """
    dirs = {posixpath.normpath(r) for r in roots}
    prefixes = tuple(f"{d}/" for d in dirs)
    everything = "." in dirs
    inner: list[str] = []
    outer: list[str] = []
    for rel in sorted(files):
        if _is_searched(rel):
            under = not is_test_path(rel) and (everything or rel.startswith(prefixes))
            (inner if under else outer).append(rel)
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
    when it resolves to a visible file or names a non-code asset.
    """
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
    limitations for what it could not see, and every file it read.
    """

    sites: dict[str, list[StringSite]] = field(default_factory=dict)
    limitations: list[dict[str, Any]] = field(default_factory=list)
    read: list[str] = field(default_factory=list)


def _one_value_of_each(files: Iterable[Mapping[str, str | None]]) -> dict[str, str | None]:
    """Each constant's value across the files, None where two of them give it different ones."""
    values: dict[str, str | None] = {}
    for constants in files:
        for name, value in constants.items():
            values[name] = value if values.get(name, value) == value else None
    return values


def _constants_of(
    own: Mapping[str, str | None], imported: AbstractSet[str], everywhere: Mapping[str, str | None]
) -> Constants:
    """What a name holds in a file: as the file defines it, else, where it imports it, as the other definitions do."""
    return lambda name: own[name] if name in own else everywhere.get(name) if name in imported else None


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
    routes: Iterable[str] = (),
) -> Found:
    """Search ``inner`` and ``outer`` files for every form of each path;
    ``routes`` are the other paths a string may spell, which keeps it from naming one it only ends like;
    ``names`` are handlers a ``url_for`` in an ``inner`` file may name. With ``visible`` and
    ``frontend_root``, a relative import in a frontend script of a file outside
    ``visible`` is reported and the file, when present, searched too.
    """
    paths = list(dict.fromkeys(paths))
    inner_needles = _inner_needles(paths, [b.rstrip("/") for b in base_paths if b.strip("/")])
    found = Found()
    sites: dict[str, set[StringSite]] = {}
    gapped: list[_Gapped] = []
    constants: dict[str, dict[str, str | None]] = {}  # file -> its constants
    imported: dict[str, set[str]] = {}
    scripts_root = frontend_root.rstrip("/") + "/" if frontend_root and visible is not None else None

    def search(rel: str, needles: _Needles, *, full: bool) -> _FileHits | None:
        found.read.append(rel)
        try:
            text = _read_text(repo_root / rel, repo_root)
        except OSError as exc:
            if is_test_path(rel) or rel.lower().endswith(_MENTION_SUFFIXES):
                return None
            message = f"{rel} could not be read ({exc.strerror or exc}): {_UNREAD_TAIL}"
            found.limitations.append(_limitation(UNREAD, rel, None, message))
            return None
        if text is None:
            return None
        scripts = full and scripts_root is not None and rel.startswith(scripts_root)
        hits = _search_file(rel, text, needles, names if full else frozenset(), scripts=scripts)
        for key, site in hits.sites:
            sites.setdefault(key, set()).add(site)
        gapped.extend(hits.gapped)
        constants[rel] = hits.constants
        imported[rel] = hits.imported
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
        search(rel, inner_needles, full=False)
    everywhere = _one_value_of_each(constants.values())
    spelled = [_segments(p) for p in dict.fromkeys((*paths, *routes))]
    for g in gapped:
        file = g.site.file
        known = _constants_of(constants.get(file, {}), imported.get(file, set()), everywhere)
        string = segments_of(g.string, known)
        if takes(_segments(g.route_path), string) or not any(spells(route, string) for route in spelled):
            sites.setdefault(g.route_path, set()).add(g.site)
    found.sites = {key: sorted(hits, key=StringSite.sort_key) for key, hits in sites.items()}
    return found


def name_orphans(result: Mapping[str, Any], repo_root: Path, config: Config, visible: AbstractSet[str]) -> Naming:
    """``result`` with each backend-only route some string names moved to
    ``backend_only_string_referenced`` (with its ``strings``), the summary
    counts to match, and a limitation for every unread file, every relative
    import of a file the routes scan does not read, and every frontend-only call
    whose hole may hold "/".
    """
    rows = list(result["backend_only"])
    capture = config.backend.capture if config.backend else None
    # The capture file records the routes; it names every one of them and uses none.
    searched = visible - {capture.file} if capture is not None else visible
    inner, outer = search_files(searched, search_roots(config))
    found = find(
        repo_root,
        # A path with a part the analysis could not evaluate is not the route's
        # real path, so no string can be matched against it.
        [r["path"] for r in rows if UNRESOLVED_PATH_PART not in r["path"]],
        inner=inner,
        outer=outer,
        base_paths=base_paths(config),
        names=frozenset(r["handler"] for r in rows),
        routes=[r["path"] for r in (*result["backend_routes"], *result["library_routes"])],
        visible=visible,
        frontend_root=config.frontend.root if config.frontend else None,
    )
    calls: dict[tuple[str, int], set[tuple[int, str, str]]] = {}
    for c in result["frontend_calls"]:
        if "{" in c["path"]:
            head = c["path"][: c["path"].index("{")]
            calls.setdefault((c["file"], c["line"]), set()).add((c["column"], c["method"], head))
    unnamed: list[dict[str, Any]] = []
    named: list[dict[str, Any]] = []
    for r in rows:
        sites = {*found.sites.get(r["path"], ()), *found.sites.get(r["handler"], ())}
        sites -= _other_method_prefixes(sites, calls, r)
        sent = [s for s in sites if not s.mention]
        if sent:
            named.append({**r, "strings": _shown(sent)})
        else:
            unnamed.append({**r, "mentions": _shown(sites)} if sites else dict(r))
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


def _shown(sites: Iterable[StringSite]) -> list[dict[str, Any]]:
    ordered = dict.fromkeys(site.as_dict_key() for site in sorted(sites, key=StringSite.sort_key))
    return [{"file": f, "line": n, "kind": k} for f, n, k in ordered]


def mention_note(row: Mapping[str, Any]) -> str:
    """What a text row of an uncalled route adds for the places that only mention it."""
    return f"  mentioned at {site_labels(row['mentions'])}" if row.get("mentions") else ""


def _other_method_prefixes(
    sites: AbstractSet[StringSite],
    calls: Mapping[tuple[str, int], AbstractSet[tuple[int, str, str]]],
    route: Mapping[str, Any],
) -> set[StringSite]:
    """The prefix sites that are client calls' URLs whose method no request to
    ``route`` can have: `api.delete(`/budgets/${id}`)` spells the head of
    `POST /budgets/copy-month` but cannot reach it. Calls carry a line, not the
    string's span, so a line's sites go only when every holed call there under
    the route's head has a method that cannot reach it, and those calls account
    for every such string on the line (a link beside a call keeps its own). A
    call whose method fits keeps its prefix as evidence, since matching may
    report only the route its hole reaches exactly (`/budgets/{budget_id}`) and
    not a literal segment the hole may hold.
    """
    by_line: dict[tuple[str, int], set[StringSite]] = {}
    for site in sites:
        if site.kind == "prefix":
            by_line.setdefault((site.file, site.line), set()).add(site)
    dropped: set[StringSite] = set()
    for key, line_sites in by_line.items():
        under = [method for _col, method, head in calls.get(key, ()) if route["path"].startswith(head)]
        if (
            under
            and not any(_method_fits(method, route["method"]) for method in under)
            and len({site.at for site in line_sites}) <= len(under)
        ):
            dropped |= line_sites
    return dropped


def _method_fits(call: str, route: str) -> bool:
    return call == route or "UNKNOWN" in (call, route) or route == "ANY" or (call, route) == ("HEAD", "GET")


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
