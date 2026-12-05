"""Strings in the source that name a backend route, found by a raw-text search.

A route no frontend call reaches may still be used: through
``window.location.href = '/api/auth/login'``, an ``<a href>`` built by a URL
helper, or a URL the backend hands the browser (``f"/api/assets/{id}/logo"``).
The search reads the raw text of the frontend root and the backend package, so
a string in a comment counts too; a slip there can only keep a route off the
confirmed orphan list, never put one on it. Test files are left out, and so
are the strings that define routes: a route decorator's path, ``prefix=`` and
``add_api_route``.

A route path is named in two ways, each also with a client's ``base_path`` (or a
``[docs] route_prefixes`` entry) stripped:

- **path:** an opening quote, backtick or ``}`` (a host hole before the path),
  the path with each param as ``${…}``, ``{…}`` or a run of characters other
  than ``/``, quotes and whitespace, then a closing quote, backtick or ``?``;
- **prefix:** an opening quote, backtick or ``}``, the path up to the segment
  holding its first param, then a closing quote, ``${`` or ``{``. It names every
  route under it (``URL_PREFIX = "/api/plugins/logos/"``), so it must reach at
  least one segment past the base path: ``"/api/"`` alone names nothing.

A string carries no method, so it names every route at its path.
"""

from __future__ import annotations

import bisect
import posixpath
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from stack_intel.code_paths import is_test_path
from stack_intel.code_words import is_code_file
from stack_intel.config import Config
from stack_intel.file_reads import read_regular_text
from stack_intel.route_paths import PARAM_RE

SiteKind = Literal["path", "prefix"]


@dataclass(frozen=True, order=True)
class StringSite:
    file: str
    line: int
    kind: SiteKind

    def as_dict(self) -> dict[str, str | int]:
        return {"file": self.file, "line": self.line, "kind": self.kind}


_OPEN = r"['\"`}]"
_PARAM = r"(?:\$\{[^}\n]*\}|\{[^}\n]*\}|[^/'\"`\s]+)"
_PATH_END = r"['\"`?]"
_PREFIX_END = r"(?:['\"`]|\$?\{)"
# Where a needle may start: an opener right before a "/". The first segment
# picks the needles worth trying there.
_START_RE = re.compile(r"['\"`}](?=/)")
_FIRST_SEGMENT_RE = re.compile(r"/([^/'\"`\s{$?#]*)")
_ANY_SEGMENT = ""

# Route-defining strings in Python, read backwards from the opening quote.
_PREFIX_ARG_RE = re.compile(r"\bprefix\s*=\s*\Z")
_DECORATOR_CALL_RE = re.compile(r"(?:\A|\n)[ \t]*@[\w.]+\(\s*\Z")
_REGISTER_CALL_RE = re.compile(r"\b(?:add_api_route|add_api_websocket_route|add_route|add_websocket_route)\(\s*\Z")
_STRING_PREFIX_RE = re.compile(r"[rRbBfFuU]{1,2}\Z")
_LOOKBEHIND = 300


@dataclass(frozen=True)
class _Needle:
    route_path: str
    kind: SiteKind
    regex: re.Pattern[str]


def _body(path: str) -> str:
    pieces: list[str] = []
    last = 0
    for m in PARAM_RE.finditer(path):
        pieces.append(re.escape(path[last : m.start()]))
        pieces.append(_PARAM)
        last = m.end()
    pieces.append(re.escape(path[last:]))
    return "".join(pieces)


def _first_segment(path: str) -> str:
    first = path[1:].split("/", 1)[0]
    return _ANY_SEGMENT if "{" in first else first


def _forms(path: str, base_paths: Sequence[str]) -> list[str]:
    """The path as written, and without each base path it starts with."""
    forms = [path]
    for base in base_paths:
        if path.startswith(base + "/") and len(path) > len(base) + 1:
            forms.append(path[len(base) :])
    return list(dict.fromkeys(forms))


def _static_prefix(path: str) -> str | None:
    """The path up to and including the ``/`` before the segment holding its first param."""
    first = path.find("{")
    return None if first < 0 else path[: path.rfind("/", 0, first) + 1]


def _past_base(prefix: str, base_paths: Sequence[str]) -> bool:
    rest = prefix
    for base in base_paths:
        if prefix.startswith(base + "/") and len(prefix) - len(base) < len(rest):
            rest = prefix[len(base) :]
    return rest.strip("/") != ""


def _needles(paths: Iterable[str], base_paths: Sequence[str]) -> dict[str, list[_Needle]]:
    """Needles by the first segment of the text they match."""
    out: dict[str, list[_Needle]] = {}
    for path in dict.fromkeys(paths):
        for form in _forms(path, base_paths):
            whole = _Needle(path, "path", re.compile(_OPEN + _body(form) + _PATH_END))
            out.setdefault(_first_segment(form), []).append(whole)
            prefix = _static_prefix(form)
            if prefix is not None and _past_base(prefix, base_paths):
                needle = _Needle(path, "prefix", re.compile(_OPEN + re.escape(prefix) + _PREFIX_END))
                out.setdefault(_first_segment(prefix), []).append(needle)
    return out


def _defines_route(text: str, start: int) -> bool:
    """Whether the Python string opening at ``start`` is a route definition's path."""
    before = text[max(0, start - _LOOKBEHIND) : start]
    before = _STRING_PREFIX_RE.sub("", before).rstrip()
    if _PREFIX_ARG_RE.search(before):
        return True
    return bool(_DECORATOR_CALL_RE.search(before) or _REGISTER_CALL_RE.search(before))


def _search(rel: str, text: str, needles: Mapping[str, list[_Needle]]) -> list[tuple[str, StringSite]]:
    python = rel.endswith(".py")
    anywhere = needles.get(_ANY_SEGMENT, [])
    found: list[tuple[str, StringSite]] = []
    line_starts: list[int] | None = None
    for start in _START_RE.finditer(text):
        pos = start.start()
        first = _FIRST_SEGMENT_RE.match(text, pos + 1)
        candidates = [*needles.get(first.group(1), []), *anywhere] if first else anywhere
        hits = [n for n in candidates if n.regex.match(text, pos)]
        if not hits or (python and text[pos] != "}" and _defines_route(text, pos)):
            continue
        if line_starts is None:
            line_starts = [0, *(m.end() for m in re.finditer("\n", text))]
        line = bisect.bisect_right(line_starts, pos)
        found.extend((n.route_path, StringSite(rel, line, n.kind)) for n in hits)
    return found


def search_files(files: Iterable[str], roots: Iterable[str]) -> list[str]:
    """The code files under ``roots`` (repo-relative), test files left out."""
    dirs = {posixpath.normpath(r) for r in roots}
    prefixes = tuple(f"{d}/" for d in dirs)
    everything = "." in dirs
    return sorted(
        rel for rel in files if (everything or rel.startswith(prefixes)) and is_code_file(rel) and not is_test_path(rel)
    )


def find(
    repo_root: Path, files: Iterable[str], paths: Iterable[str], *, base_paths: Iterable[str] = ()
) -> dict[str, tuple[StringSite, ...]]:
    """The sites naming each of ``paths``; a path no string names is absent.
    A file that cannot be read is skipped."""
    needles = _needles(paths, tuple(dict.fromkeys(b.rstrip("/") for b in base_paths if b.strip("/"))))
    if not needles:
        return {}
    sites: dict[str, set[StringSite]] = {}
    for rel in files:
        try:
            text = read_regular_text(repo_root / rel, repo_root, errors="replace")
        except OSError:
            continue
        for route_path, site in _search(rel, text, needles):
            sites.setdefault(route_path, set()).add(site)
    return {path: tuple(sorted(found)) for path, found in sites.items()}


def base_paths(config: Config) -> list[str]:
    """The prefixes a route path may be written without: client base paths and ``[docs] route_prefixes``."""
    clients = [c.base_path for c in config.frontend.clients] if config.frontend else []
    docs = list(config.docs.route_prefixes) if config.docs else []
    return [p for p in dict.fromkeys([*clients, *docs]) if p]


def search_roots(config: Config) -> list[str]:
    roots = [config.frontend.root] if config.frontend else []
    if config.backend is not None:
        roots.append(posixpath.join(config.backend.root, config.backend.package.replace(".", "/")))
    return roots


def for_config(
    repo_root: Path, config: Config, files: Iterable[str], paths: Iterable[str]
) -> dict[str, tuple[StringSite, ...]]:
    """`find` over the frontend root and the backend package, with the config's base paths."""
    return find(repo_root, search_files(files, search_roots(config)), paths, base_paths=base_paths(config))


def finder(
    repo_root: Path, config: Config, list_files: Callable[[], Iterable[str]]
) -> Callable[[Iterable[str]], dict[str, tuple[StringSite, ...]]]:
    """`for_config` over the repository's files, listed only when some path is asked for."""

    def find_paths(paths: Iterable[str]) -> dict[str, tuple[StringSite, ...]]:
        wanted = list(paths)
        if not wanted:
            return {}
        return for_config(repo_root, config, list_files(), wanted)

    return find_paths
