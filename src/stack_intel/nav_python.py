"""Navigation for Python: ``ty server`` proves the sites, one process per call.

``navigate`` answers for one name, under one deadline:

1. **Scan.** Every Python file, stub and notebook git lists is read, and the Python files that
   spell the name are tokenized: the identifiers, the string literals and the comments that hold
   it. A file the engine cannot be trusted on (it does not parse, is not UTF-8, is a symbolic
   link or a notebook) contributes its whole-word matches, which are never proven.
2. **Engine.** A new ``ty server`` reads the disk. Its ``initialize`` reply must name the tested
   version, the three capabilities used and a position encoding this module converts. Its
   references of the definition must contain the definition.
3. **Attribution.** Every identifier, listed as a reference or not, is asked with
   ``textDocument/definition``. A site is proven only when the engine names the definition asked
   about and no other. One that it names with others (a redefinition, an overload, a receiver of
   two classes) is not proven; one of another definition is listed under that definition.
4. **Count.** ``nav.counts_add_up`` must hold, so an engine site where the name is not written
   turns the whole answer into a failure.

Every engine failure, the deadline included, gives ``nav.failure``: nothing proven, every spelled
site listed.
"""

from __future__ import annotations

import ast
import importlib.metadata
import io
import itertools
import os
import re
import threading
import time
import tokenize
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from stack_intel import nav
from stack_intel.code_paths import TS_SUFFIXES, parse_python
from stack_intel.file_reads import read_regular_file, read_regular_text
from stack_intel.lsp_session import (
    POSITION_ENCODINGS,
    LspDied,
    LspReplyError,
    LspSession,
    LspTimeout,
    code_point_column,
    wire_column,
)
from stack_intel.symbol_resolve import file_hint_matches

ENGINE = "ty"
# The one ty version the answers are tested against; `pyproject.toml` pins the same.
TESTED_TY = "1.5.0"
DEADLINE_S = 10.0
# Identifiers asked one by one; a name written more often than this is narrowed with `at`.
MAX_RESIDUAL = 5_000
MAX_ENGINES = 4
# A loop over sites looks at the clock once in this many, and a failure may spend this long past
# the deadline listing the sites it found.
TICK_EVERY = 256
LISTING_GRACE_S = 0.3
REQUIRED_CAPABILITIES = ("referencesProvider", "callHierarchyProvider", "definitionProvider")
SOURCE_SUFFIXES = (".py", ".pyi", ".pyw")
NOTEBOOK_SUFFIX = ".ipynb"
# ty reads these to find an environment. Without them it looks in the repository, as an editor
# opened there does; with them the answer would depend on how stack-intel itself was started.
ENVIRONMENT_VARIABLES = ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH", "PYTHONHOME")

FIX_INSTALL = f"run `uv sync` in the project that installs stack-intel, which pins ty=={TESTED_TY}"
FIX_TIMEOUT = "pass at= or a narrower name"
FIX_RETRY = "run it again; if it repeats, the sites below are all there is to go on"
FIX_NONE = "none, and a second run gives the same: check the sites below by hand"
FIX_COMMON_NAME = "ask about a less common name; at= does not shorten the scan"

_STRING_TOKENS = frozenset(
    getattr(tokenize, name) for name in ("STRING", "FSTRING_MIDDLE", "TSTRING_MIDDLE") if hasattr(tokenize, name)
)
_SKIPPED_TOKENS = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING})
_OPENERS = frozenset("([{")
_CLOSERS = frozenset(")]}")
_BOM = b"\xef\xbb\xbf"
_SHEBANG = re.compile(rb"#!.*python")
_WORD = re.compile(r"\w+")

_engines = threading.BoundedSemaphore(MAX_ENGINES)

Position = tuple[int, int]  # 1-based line, 0-based code point column
SitePosition = tuple[str, Position]


class _Deadline:
    """The one deadline of a call. ``tick`` is called once per site by every loop over sites and
    raises ``LspTimeout`` past the deadline.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.at = time.monotonic() + seconds
        self._ticks = 0

    def left(self) -> float:
        return self.at - time.monotonic()

    def tick(self) -> None:
        self._ticks += 1
        if self._ticks % TICK_EVERY == 0:
            self.check()

    def check(self) -> None:
        if self.left() <= 0:
            raise LspTimeout


class EngineProblem(Exception):
    def __init__(self, cause: nav.Cause, detail: str, fix: str = FIX_RETRY) -> None:
        super().__init__(detail)
        self.cause: nav.Cause = cause
        self.detail = detail
        self.fix = fix


def installed_version() -> str | None:
    """The installed ty, from its package metadata; no process is started."""
    try:
        return importlib.metadata.version(ENGINE)
    except importlib.metadata.PackageNotFoundError:
        return None


def engine_command() -> list[str]:
    """The ty this package installed. PATH is not searched, so a repository's own ty never answers."""
    try:
        import ty

        return [ty.find_ty_bin(), "server"]
    except (ImportError, FileNotFoundError) as exc:
        raise EngineProblem("engine_unavailable", "ty is not installed beside stack-intel", FIX_INSTALL) from exc


def engine_environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name not in ENVIRONMENT_VARIABLES}


# Why a definition's own file proves nothing, and what to do about it.
UNPROVABLE: Mapping[nav.Reason, tuple[str, str]] = {
    "encoding": ("is not in UTF-8", "save it as UTF-8"),
    "symlink": ("is a symbolic link", "check the sites below by hand"),
    "syntax_error": ("has a syntax error", "fix the syntax error"),
}


def _why_unproven(rel: str, reason: nav.Reason) -> tuple[str, str]:
    # A Python file may be UTF-8 and declare another encoding.
    if reason == "encoding" and not rel.endswith(TS_SUFFIXES):
        return "is not in UTF-8, or declares another encoding", "save it as UTF-8 with no coding line"
    return UNPROVABLE[reason]


def unprovable(rel: str, reason: nav.Reason) -> EngineProblem:
    is_, fix = _why_unproven(rel, reason)
    return EngineProblem("engine_failed", f"{rel} {is_}, so nothing in it is proven", fix)


@dataclass
class _FileScan:
    r"""Where one file spells the name. ``lines`` and every position count lines as LSP does (ended
    by ``\r\n``, ``\n`` or ``\r``) and leave a byte order mark out of line 1. ``unchecked`` says why
    no site of the file can be proven; its ``identifiers`` are then whole-word matches unless the
    file tokenized.
    """

    lines: list[str]
    unchecked: nav.Reason | None = None
    bom: bool = False
    identifiers: list[Position] = field(default_factory=list)
    # Identifiers written after a dot.
    attributes: set[Position] = field(default_factory=set)
    strings: list[Position] = field(default_factory=list)
    comments: int = 0
    import_lines: set[int] = field(default_factory=set)


@dataclass
class _Scan:
    """``unread`` could not be read. ``stopped_after`` is the number of files read when the deadline
    stopped the scan, out of ``candidates``.
    """

    files: dict[str, _FileScan]
    unread: tuple[str, ...]
    candidates: int
    stopped_after: int | None = None


def _word(leaf: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(leaf)}(?!\w)")


def _source(data: bytes) -> tuple[bytes, bool]:
    r"""(the bytes with every line end as ``\n`` and without a byte order mark, whether it had one)."""
    bom = data.startswith(_BOM)
    return data.removeprefix(_BOM).replace(b"\r\n", b"\n").replace(b"\r", b"\n"), bom


def _lines(text: str) -> list[str]:
    # Not `splitlines`, which also ends a line at a form feed and at other characters LSP does not.
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _reads_as_utf8(source: bytes, encoding: str) -> bool:
    """Whether the engine, which reads UTF-8 whatever a file declares, reads the text Python does."""
    try:
        return source.decode("utf-8") == source.decode(encoding)
    except UnicodeDecodeError:
        return False


def _same_identifier(written: str, leaf: str) -> bool:
    """Python reads an identifier in its NFKC form, so a fullwidth or ligature spelling is the same name."""
    return unicodedata.normalize("NFKC", written) == leaf


def _spells(data: bytes, needle: bytes, leaf: str) -> bool:
    """Whether the file can hold the name: its bytes, or in a file that is not ASCII, any spelling
    that normalizes to it.
    """
    if needle in data:
        return True
    return not data.isascii() and leaf in unicodedata.normalize("NFKC", data.decode("utf-8", "replace"))


def _is_script(rel: str, path: Path) -> bool:
    """A file without an extension whose first line is a Python shebang."""
    if "." in PurePosixPath(rel).name:
        return False
    try:
        with path.open("rb") as stream:
            first = stream.readline(256)
    except OSError:
        return False
    return _SHEBANG.match(first) is not None


def _scan_tokens(source: bytes, leaf: str, word: re.Pattern[str]) -> _FileScan:
    """Raises ``SyntaxError`` or ``tokenize.TokenError`` for a file that does not tokenize."""
    raw: list[bytes] = []
    stream = io.BytesIO(source)

    def readline() -> bytes:
        line = stream.readline()
        raw.append(line)
        return line

    encoding = "utf-8"
    found = _FileScan([])
    string_spans: list[tuple[Position, Position]] = []
    depth = 0
    at_start = True
    lazy = False
    importing = False
    after_dot = False
    for token in tokenize.tokenize(readline):
        kind = token.type
        if kind == tokenize.ENCODING:
            encoding = token.string
        if kind == tokenize.COMMENT:
            found.comments += len(word.findall(token.string))
        if kind in _SKIPPED_TOKENS:
            continue
        if kind == tokenize.NEWLINE:
            at_start, importing, lazy = True, False, False
            continue
        if at_start or lazy:
            importing = kind == tokenize.NAME and token.string in ("import", "from")
            lazy = at_start and kind == tokenize.NAME and token.string == "lazy"
            at_start = False
        if kind == tokenize.OP:
            if token.string in _OPENERS:
                depth += 1
            elif token.string in _CLOSERS:
                depth -= 1
            elif token.string == ";" and depth == 0:
                at_start, importing = True, False
        elif kind == tokenize.NAME:
            if token.string == leaf or (not token.string.isascii() and _same_identifier(token.string, leaf)):
                found.identifiers.append(token.start)
                if after_dot and not importing:
                    found.attributes.add(token.start)
                if importing:
                    found.import_lines.add(token.start[0])
        elif kind in _STRING_TOKENS and leaf in token.string:
            string_spans.append((token.start, token.end))
        after_dot = kind == tokenize.OP and token.string == "."
    found.lines = [line.decode(encoding, "replace") for line in raw]
    # The tokenizer passes bytes that are not UTF-8 inside a string or a comment.
    if not _reads_as_utf8(source, encoding):
        found.unchecked = "encoding"
    for (first, start), (last, end) in string_spans:
        for number in range(first, last + 1):
            text = found.lines[number - 1]
            low = start if number == first else 0
            high = end if number == last else len(text)
            found.strings.extend((number, match.start()) for match in word.finditer(text, low, high))
    return found


def _scan_words(source: bytes, leaf: str, word: re.Pattern[str], reason: nav.Reason) -> _FileScan:
    found = _FileScan(_lines(source.decode("utf-8", "replace")), unchecked=reason)
    for number, text in enumerate(found.lines, start=1):
        if text.isascii():
            found.identifiers.extend((number, match.start()) for match in word.finditer(text))
        else:
            found.identifiers.extend(
                (number, match.start()) for match in _WORD.finditer(text) if _same_identifier(match[0], leaf)
            )
    return found


def scan(
    root: Path,
    files: Collection[str],
    leaf: str,
    unparsed: Collection[str] = (),
    expired: Callable[[], bool] = lambda: False,
) -> _Scan:
    """Where the sources, stubs, scripts and notebooks among ``files`` spell ``leaf``. ``unparsed``
    are the ``.py`` files the symbol index could not parse; the index reads no other kind, so those
    are parsed here. ``expired`` is asked before each file.
    """
    needle = leaf.encode()
    word = _word(leaf)
    candidates = sorted(
        rel for rel in files if rel.endswith((*SOURCE_SUFFIXES, NOTEBOOK_SUFFIX)) or _is_script(rel, root / rel)
    )
    found = _Scan({}, (), len(candidates))
    unread: list[str] = []
    for number, rel in enumerate(candidates):
        if expired():
            found.stopped_after = number
            break
        path = root / rel
        try:
            linked = path.is_symlink()
            data = path.read_bytes()
        except OSError:
            unread.append(rel)
            continue
        if not _spells(data, needle, leaf):
            continue
        source, bom = _source(data)
        if rel.endswith(NOTEBOOK_SUFFIX):
            result = _scan_words(source, leaf, word, "notebook")
        elif linked:
            # The engine may list the file under this path, under the one it points to, or both.
            result = _scan_words(source, leaf, word, "symlink")
        elif rel in unparsed:
            result = _scan_words(source, leaf, word, "syntax_error")
        else:
            try:
                if not rel.endswith(".py"):
                    ast.parse(source)
                result = _scan_tokens(source, leaf, word)
            except SyntaxError, tokenize.TokenError, ValueError, LookupError:
                result = _scan_words(source, leaf, word, "syntax_error")
        result.bom = bom
        if result.identifiers or result.strings or result.comments:
            found.files[rel] = result
    found.unread = tuple(unread)
    return found


class _Place(NamedTuple):
    """Where the engine points. ``file`` is None outside the repository. ``module`` is an empty
    range, which is the engine's way of naming a file as a module: never a place a name is written.
    """

    file: str | None
    position: Position
    module: bool = False
    outside: str | None = None


def _garbage(method: str, reply: object) -> EngineProblem:
    return EngineProblem("engine_failed", f"ty answered {method} with what is not its result: {str(reply)[:80]}")


def _point(value: object) -> tuple[int, int] | None:
    if isinstance(value, Mapping):
        line, character = value.get("line"), value.get("character")
        if type(line) is int and type(character) is int and line >= 0 and character >= 0:
            return line, character
    return None


def _location(method: str, item: object) -> tuple[str, int, int, bool]:
    """(uri, 0-based line, character, whether the range is empty) of a ``Location`` or a ``LocationLink``."""
    if isinstance(item, Mapping):
        uri = item.get("uri", item.get("targetUri"))
        span = item.get("range", item.get("targetSelectionRange"))
        if isinstance(uri, str) and isinstance(span, Mapping):
            start, end = _point(span.get("start")), _point(span.get("end"))
            if start is not None and end is not None:
                return uri, *start, start == end
    raise _garbage(method, item)


def _locations(method: str, reply: object) -> Iterator[tuple[str, int, int, bool]]:
    if reply is None:
        return
    if isinstance(reply, Mapping):
        yield _location(method, reply)
    elif isinstance(reply, list):
        for item in reply:
            yield _location(method, item)
    else:
        raise _garbage(method, reply)


_CALL_METHOD = re.compile(r"\s*(?:async\s+)?def\s+__call__\b")


class _Engine:
    """One ty session over a repository: positions in, repository places out."""

    def __init__(
        self, session: LspSession, root: Path, scans: Mapping[str, _FileScan], tick: Callable[[], None] = lambda: None
    ) -> None:
        self.session = session
        self.root = root
        self._scans = scans
        self._tick = tick
        self._texts: dict[str, tuple[list[str], bool]] = {}
        self.version = ""

    def start(self) -> None:
        """``initialize``, then the self-check of its reply."""
        result = self.session.initialize(
            self.root, {"textDocument": {"references": {}, "definition": {}, "callHierarchy": {}}}
        )
        info = result.get("serverInfo")
        version = info.get("version") if isinstance(info, Mapping) else None
        found = version.split()[0] if isinstance(version, str) and version.split() else "(no version)"
        if found != TESTED_TY:
            detail = f"ty {found} answered, and this stack-intel is tested with ty {TESTED_TY}"
            raise EngineProblem("engine_version", detail, FIX_INSTALL)
        self.version = found
        capabilities = result.get("capabilities")
        offered = capabilities if isinstance(capabilities, Mapping) else {}
        if missing := [name for name in REQUIRED_CAPABILITIES if not offered.get(name)]:
            raise EngineProblem("engine_capability", f"ty {found} does not offer {', '.join(missing)}", FIX_INSTALL)
        if self.session.encoding not in POSITION_ENCODINGS:
            detail = f"ty {found} counts columns in {self.session.encoding or 'no stated encoding'}"
            raise EngineProblem("engine_capability", detail, FIX_INSTALL)

    def _line(self, rel: str, line: int) -> tuple[str, int]:
        """(the text of the line, 1 where the engine counts a byte order mark before it)."""
        scanned = self._scans.get(rel)
        text = (scanned.lines, scanned.bom) if scanned is not None else self._texts.get(rel)
        if text is None:
            try:
                source, bom = _source((self.root / rel).read_bytes())
            except OSError:
                source, bom = b"", False
            text = self._texts[rel] = (_lines(source.decode("utf-8", "replace")), bom)
        lines, bom = text
        return (lines[line - 1] if 0 < line <= len(lines) else ""), int(bom and line == 1)

    def at(self, rel: str, position: Position) -> dict[str, Any]:
        line, column = position
        text, mark = self._line(rel, line)
        return {
            "textDocument": {"uri": (self.root / rel).as_uri()},
            "position": {"line": line - 1, "character": wire_column(text, column, self.session.encoding) + mark},
        }

    def place(self, location: tuple[str, int, int, bool]) -> _Place:
        uri, line, character, empty = location
        parts = urlsplit(uri)
        rel = None
        if parts.scheme == "file":
            try:
                rel = PurePosixPath(unquote(parts.path)).relative_to(self.root.as_posix()).as_posix()
            except ValueError:
                rel = None
        if rel is None:
            path = unquote(parts.path) if parts.scheme == "file" else None
            return _Place(None, (line + 1, character), empty, path)
        text, mark = self._line(rel, line + 1)
        column = code_point_column(text, max(character - mark, 0), self.session.encoding)
        return _Place(rel, (line + 1, column), empty)

    def is_call_method(self, place: _Place) -> bool:
        """Whether the place is a ``def __call__``, which ty names beside a decorated function where
        the object its decorator returns is called.
        """
        path = place.file or place.outside
        if path is None or place.module:
            return False
        return _CALL_METHOD.match(self._line(path, place.position[0])[0]) is not None

    def _places(self, method: str, reply: object) -> list[_Place]:
        return list(dict.fromkeys(self.place(location) for location in _locations(method, reply)))

    def references(self, rel: str, position: Position) -> Iterator[_Place]:
        """One by one and with repeats: the reply of a common name is too large to hold twice."""
        method = "textDocument/references"
        reply = self.session.request(method, {**self.at(rel, position), "context": {"includeDeclaration": True}})
        for location in _locations(method, reply):
            self._tick()
            yield self.place(location)

    def definitions(self, sites: Sequence[SitePosition]) -> list[list[_Place] | None]:
        """Per site, where the engine says the name there is defined; None where it answered with an
        error or with what is not a result.
        """
        method = "textDocument/definition"
        out: list[list[_Place] | None] = []
        for reply in self.session.request_many(method, [self.at(rel, position) for rel, position in sites]):
            if isinstance(reply, LspReplyError):
                out.append(None)
                continue
            try:
                out.append(self._places(method, reply))
            except EngineProblem:
                out.append(None)
        return out

    def callers(self, rel: str, position: Position) -> list[tuple[str, str | None, int, list[Position]]]:
        """(caller name, file, line of its name, positions of its calls), one level up."""
        prepare, incoming = "textDocument/prepareCallHierarchy", "callHierarchy/incomingCalls"
        items = self.session.request(prepare, self.at(rel, position))
        if items is None:
            return []
        if not isinstance(items, list):
            raise _garbage(prepare, items)
        found = []
        for item in items:
            calls = self.session.request(incoming, {"item": item})
            if calls is None:
                continue
            if not isinstance(calls, list):
                raise _garbage(incoming, calls)
            for call in calls:
                origin = call.get("from") if isinstance(call, Mapping) else None
                ranges = call.get("fromRanges") if isinstance(call, Mapping) else None
                if not isinstance(origin, Mapping) or not isinstance(ranges, list):
                    raise _garbage(incoming, call)
                uri = origin.get("uri")
                caller = self.place(_location(incoming, {"uri": uri, "range": origin.get("selectionRange")}))
                calls_at = [self.place(_location(incoming, {"uri": uri, "range": span})).position for span in ranges]
                found.append((str(origin.get("name")), caller.file, caller.position[0], calls_at))
        return found


@dataclass(frozen=True)
class _Spelled:
    """Everything the scan found, as sites."""

    identifiers: tuple[nav.Site, ...]
    strings: tuple[nav.Site, ...]
    comments: int


def _site(scans: Mapping[str, _FileScan], rel: str, position: Position, *, in_string: bool = False) -> nav.Site:
    line, column = position
    scanned = scans.get(rel)
    role = nav.role_of(rel, on_import=scanned is not None and line in scanned.import_lines)
    return nav.Site(rel, line, column + 1, role, in_string)


def _spelled(
    scans: Mapping[str, _FileScan], until: float, engine_sites: Iterable[nav.Site] = ()
) -> tuple[_Spelled, int]:
    """(the sites built before the clock passed ``until``, how many were left out). ``engine_sites``
    are sites the engine named where the scan found nothing; they come first.
    """
    built: tuple[list[nav.Site], list[nav.Site]] = (list(engine_sites), [])
    left_out = 0
    for in_string, into in enumerate(built):
        for rel, found in scans.items():
            positions = found.strings if in_string else found.identifiers
            for number, position in enumerate(positions):
                if number % TICK_EVERY == 0 and time.monotonic() > until:
                    left_out += len(positions) - number
                    break
                into.append(_site(scans, rel, position, in_string=bool(in_string)))
    return _Spelled(tuple(built[0]), tuple(built[1]), sum(found.comments for found in scans.values())), left_out


def spelled_sites(root: Path, visible: Collection[str], name: str, until: float) -> tuple[nav.Site, ...]:
    """Every identifier of the Python files that spells the name, as far as the files are read by
    ``until`` (``time.monotonic``).
    """
    scanned = scan(root.resolve(), visible, nav.split_name(name)[1], expired=lambda: time.monotonic() >= until)
    return _spelled(scanned.files, until + LISTING_GRACE_S)[0].identifiers


_ACCESSORS = ("setter", "getter", "deleter")


_TYPING = ("typing", "typing_extensions")


def _overload_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names that mean ``typing.overload`` in the module, and the names that mean the ``typing``
    module (or ``typing_extensions``). A name the module binds in any other way, in any scope, is
    left out: a group joined on a decorator that only looks like ``overload`` would prove wrong sites.
    A star import from another module may bind any name, so with one there are none.
    """
    functions: set[str] = set()
    modules: set[str] = set()
    other: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names) and not (node.level == 0 and node.module in _TYPING):
                return set(), set()
            for alias in node.names:
                typed = node.level == 0 and node.module in _TYPING and alias.name == "overload"
                (functions if typed else other).add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _TYPING:
                    modules.add(alias.asname or alias.name)
                else:
                    other.add(alias.asname or alias.name.partition(".")[0])
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            other.add(node.name)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            other.add(node.id)
        elif isinstance(node, ast.arg):
            other.add(node.arg)
        elif isinstance(node, ast.Global | ast.Nonlocal):
            other.update(node.names)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar | ast.MatchMapping | ast.TypeVar):
            name = node.rest if isinstance(node, ast.MatchMapping) else node.name
            if name is not None:
                other.add(name)
    return functions - other - modules, modules - other - functions


def _decorated(
    node: ast.FunctionDef | ast.AsyncFunctionDef, leaf: str, overloads: tuple[set[str], set[str]]
) -> str | None:
    functions, modules = overloads
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Name):
            if decorator.id in functions:
                return "overload"
            if decorator.id == "property":
                return "property"
        elif isinstance(decorator, ast.Attribute) and isinstance(decorator.value, ast.Name):
            if decorator.attr == "overload" and decorator.value.id in modules:
                return "overload"
            if decorator.attr in _ACCESSORS and decorator.value.id == leaf:
                return "accessor"
    return None


# Decorators that leave every call of the function written under its name.
_CALLED_BY_NAME = frozenset(
    "abstractmethod asynccontextmanager cache cached_property classmethod contextmanager dataclass deleter "
    "deprecated final getter lru_cache overload override property runtime_checkable setter staticmethod "
    "total_ordering wraps".split()
)


def _receiving_decorators(source: str, line: int) -> tuple[str, ...]:
    """The decorators of the function on ``line`` that may call it where its name is not written, as a
    command or task registry does.
    """
    try:
        tree = parse_python(source)
    except SyntaxError, ValueError:
        return ()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.lineno == line:
            names = [ast.unparse(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list]
            return tuple(name for name in names if name.rpartition(".")[2] not in _CALLED_BY_NAME)
    return ()


def _group_lines(source: str, leaf: str, line: int) -> set[int]:
    """The lines of the functions that are one definition with the function on ``line``: the
    ``@overload`` siblings of a function and its implementation, or a property and its
    ``@name.setter``, ``.getter`` and ``.deleter``. Only the decorators of the same-named functions
    of one block decide; any other function of the name among them means there is no group.
    ``overload`` is the one the module imports from ``typing`` or ``typing_extensions``.
    """
    try:
        tree = parse_python(source)
    except SyntaxError, ValueError:
        return {line}
    overloads = _overload_names(tree)
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        members = [n for n in body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == leaf]
        if line not in {member.lineno for member in members}:
            continue
        kinds = [_decorated(member, leaf, overloads) for member in members]
        overloaded = kinds.count("overload") >= max(len(members) - 1, 1) and set(kinds) <= {"overload", None}
        accessed = kinds.count("property") == 1 and set(kinds) <= {"property", "accessor"}
        return {member.lineno for member in members} if overloaded or accessed else {line}
    return {line}


def _group(scans: Mapping[str, _FileScan], leaf: str, file: str, line: int) -> dict[int, _Place]:
    """Line -> place of the name, for every function of the definition group of ``file``:``line``."""
    scanned = scans.get(file)
    if scanned is None or scanned.unchecked is not None:
        return {}
    firsts: dict[int, Position] = {}
    for position in scanned.identifiers:
        firsts.setdefault(position[0], position)
    lines = _group_lines("".join(scanned.lines), leaf, line)
    return {number: _Place(file, firsts[number]) for number in sorted(lines) if number in firsts}


def _target(candidate: nav.Candidate, leaf: str, scans: Mapping[str, _FileScan]) -> nav.Target:
    scanned = scans.get(candidate.file)
    if scanned is not None and scanned.unchecked in UNPROVABLE:
        raise unprovable(candidate.file, scanned.unchecked)
    column = next(
        (column for line, column in (scanned.identifiers if scanned else ()) if line == candidate.line),
        None,
    )
    if column is None:
        detail = f"{candidate.file} changed while it was read: its line {candidate.line} no longer defines the name"
        raise EngineProblem("engine_failed", detail)
    return nav.Target(
        candidate.qualified(leaf), candidate.file, candidate.line, column + 1, candidate.kind, candidate.header
    )


# Why a file holds no definition the index can see, when the index did not say (`navigate`'s ``unparsed``).
NOT_PARSED = "could not be parsed"
_NONE_UNPARSED: Mapping[str, str] = MappingProxyType({})


def unsearched(
    root: Path, visible: Collection[str], name: str, view: nav.View, at: tuple[str, int], searched: str
) -> nav.NavAnswer | None:
    """The answer for a place in a file the search does not read, where the name is written there. None
    for a file it reads and for a line without the name, which the search answers itself.
    """
    rel, line = PurePosixPath(at[0]).as_posix().removeprefix("./"), at[1]
    suffix = PurePosixPath(rel).suffix
    # A file without a suffix may be a Python script.
    if not suffix or rel not in visible:
        return None
    language = "backend" if suffix in SOURCE_SUFFIXES else "frontend" if suffix in TS_SUFFIXES else None
    if language is not None and searched in (language, "both"):
        return None
    leaf = nav.split_name(name)[1]
    try:
        lines = _lines(read_regular_file(root / rel, root).decode("utf-8", "replace"))
    except OSError:
        return None
    if not (0 < line <= len(lines) and re.search(rf"(?<![\w$]){re.escape(leaf)}(?![\w$])", lines[line - 1])):
        return None
    if language is not None:
        only = "Python" if searched == "backend" else "TypeScript"
        detail = f"`{leaf}` on {rel}:{line} is not searched: only the {only} side is asked"
        return nav.NavAnswer(name=name, view=view, status="not_found", detail=detail)
    return nav.failure(
        name,
        view,
        "engine_failed",
        f"{rel} is a kind of file the engine does not read, so nothing in it is proven",
        "give at= a line of a Python or TypeScript file",
        target=None,
        engine="",
        identifiers=(),
        strings=(),
        comments=0,
    )


def navigate(
    root: Path,
    name: str,
    candidates: Sequence[nav.Candidate],
    visible: Collection[str],
    unparsed: Mapping[str, str] = _NONE_UNPARSED,
    *,
    view: nav.View = "references",
    at: str | None = None,
    file_hint: str | None = None,
    deadline_s: float | None = None,
    until: float | None = None,
) -> nav.NavAnswer:
    """``candidates``: the index's definitions of the name's last part. ``visible``: the files git
    lists. ``unparsed``: the Python files among them that the index could not parse, each with why
    (``is over the 5 MiB parse limit``, ``could not be parsed``). ``deadline_s``
    covers the scan, the wait for one of ``MAX_ENGINES`` engines, and the engine; ``until``
    (``time.monotonic``) is where a deadline that began before this call ends.
    """
    root = root.resolve()
    deadline_s = DEADLINE_S if deadline_s is None else deadline_s
    deadline = _Deadline(deadline_s)
    if until is not None:
        deadline.at = until
    left = deadline.left
    owner, leaf = nav.split_name(name)
    scanned = scan(root, visible, leaf, unparsed, expired=lambda: left() <= 0)
    scans = scanned.files

    def answer(status: nav.Status, **fields: Any) -> nav.NavAnswer:  # noqa: ANN401 - NavAnswer's own fields
        return nav.NavAnswer(name=name, view=view, status=status, **fields)

    def not_found(detail: str = "", on: tuple[str, int] | None = None) -> nav.NavAnswer:
        """``not_found``, not checked where a file that does not parse spells the name (on the line
        ``on`` names): the index sees none of its definitions.
        """
        unparsed_spelling = sorted(
            rel
            for rel, found in scans.items()
            if found.unchecked == "syntax_error"
            and any(on is None or (rel, position[0]) == on for position in found.identifiers)
        )
        notes = tuple(
            f"{rel} {unparsed.get(rel, NOT_PARSED)}, so whether it defines `{leaf}` is not known"
            for rel in unparsed_spelling
        )
        return answer("not_found", detail=detail, unchecked=notes)

    def failed(
        problem: EngineProblem,
        target: nav.Target | None = None,
        engine: str = ENGINE,
        requests: int = 0,
        engine_sites: Iterable[nav.Site] = (),
    ) -> nav.NavAnswer:
        spelled, left_out = _spelled(scans, deadline.at + LISTING_GRACE_S, engine_sites)
        detail = problem.detail
        if left_out:
            detail += f"; {left_out} more sites that spell the name are not listed, for lack of time"
        return nav.failure(
            name,
            view,
            problem.cause,
            detail,
            problem.fix,
            target=target,
            engine=engine,
            identifiers=spelled.identifiers,
            strings=spelled.strings,
            comments=spelled.comments,
            unread=scanned.unread,
            requests=requests,
        )

    if scanned.stopped_after is not None:
        detail = (
            f"the {deadline_s:g} s ran out while reading the files: "
            f"scanned {scanned.stopped_after} of {scanned.candidates} files"
        )
        return failed(EngineProblem("scan_timeout", detail, FIX_COMMON_NAME))

    chosen: nav.Candidate | None = None
    use: SitePosition | None = None
    if at is not None:
        place = nav.parse_at(at)
        if place is None:
            return answer("not_found", detail=f"at={at!r} is not path:line")
        rel, line = PurePosixPath(place[0]).as_posix().removeprefix("./"), place[1]
        chosen = next((c for c in candidates if (c.file, c.line) == (rel, line)), None)
        if chosen is None:
            in_file = scans.get(rel)
            on_line = [
                p
                for p in (in_file.identifiers if in_file is not None and in_file.unchecked is None else ())
                if p[0] == line
            ]
            if (
                in_file is not None
                and in_file.unchecked == "syntax_error"
                and any(p[0] == line for p in in_file.identifiers)
            ):
                return not_found(f"`{leaf}` on {rel}:{line} is not checked", (rel, line))
            if (
                in_file is not None
                and in_file.unchecked in UNPROVABLE
                and any(p[0] == line for p in in_file.identifiers)
            ):
                return failed(unprovable(rel, in_file.unchecked))
            if not on_line:
                return not_found(f"`{leaf}` is not written on {rel}:{line}", (rel, line))
            use = (rel, on_line[0])
    else:
        hinted = [c for c in candidates if not file_hint or file_hint_matches(c.file, file_hint)]
        options = nav.narrow(hinted, owner)
        if not options:
            return not_found()
        if len(options) > 1:
            first = min(options, key=lambda c: (c.file, c.line))
            members = _group(scans, leaf, first.file, first.line)
            # An overloaded function or a property with its setter is one definition under several `def`s.
            if not all(c.file == first.file and c.line in members for c in options):
                return answer("ambiguous", candidates=tuple(options))
            options = [first]
        chosen = options[0]

    target: nav.Target | None = None
    engine_label = ENGINE
    requests = 0
    try:
        if chosen is not None:
            target = _target(chosen, leaf, scans)
        if not _engines.acquire(timeout=max(left(), 0.0)):
            detail = f"{MAX_ENGINES} other questions held the engine for the whole {deadline_s:g} s"
            raise EngineProblem("engine_busy", f"busy: {detail}", "ask again when they have answered")
        try:
            with LspSession(engine_command(), root, deadline_s=left(), env=engine_environment()) as session:
                try:
                    engine = _Engine(session, root, scans, deadline.tick)
                    engine.start()
                    engine_label = f"{ENGINE} {engine.version}"
                    if use is not None:
                        found = _target_at_use(engine, use, name, view, candidates, scans, unparsed)
                        if isinstance(found, nav.NavAnswer):
                            return found
                        target = found
                    assert target is not None
                    proven = _prove(engine, target, leaf, candidates, scanned, visible, unparsed, view, deadline)
                finally:
                    requests = max(session.requests - 1, 0)
        finally:
            _engines.release()
    except LspTimeout:
        problem = EngineProblem("engine_timeout", f"ty was stopped at the {deadline_s:g} s deadline", FIX_TIMEOUT)
    except EngineProblem as exc:
        problem = exc
    except (LspDied, LspReplyError, OSError) as exc:
        problem = EngineProblem("engine_failed", f"ty did not answer: {exc}")
    else:
        unspelled = proven.pop("unspelled")
        result = answer(
            "proven", target=target, engine=engine_label, requests=requests, unread=scanned.unread, **proven
        )
        if nav.counts_add_up(result):
            return result
        detail = (
            f"ty's sites do not add up: {result.proven_identifiers} proven + "
            f"{result.residual_count('other_definition')} of other definitions + "
            f"{result.residual_count('not_proven')} not proven + {result.residual_count('not_checked')} not checked "
            f"is not the {result.identifier_sites} places `{leaf}` is written"
        )
        # What either side saw is listed: the engine's sites where the scan found no such name too.
        return failed(EngineProblem("engine_inconsistent", detail, FIX_NONE), target, engine_label, requests, unspelled)
    return failed(problem, target, engine_label, requests)


def _target_at_use(
    engine: _Engine,
    use: SitePosition,
    name: str,
    view: nav.View,
    candidates: Sequence[nav.Candidate],
    scans: Mapping[str, _FileScan],
    unparsed: Mapping[str, str],
) -> nav.Target | nav.NavAnswer:
    """The definition of the name used at ``use``: an indexed one with its header, or the place the
    engine names, when the name is written there.
    """
    rel, position = use
    leaf = nav.split_name(name)[1]
    definitions = engine.definitions([use])[0]
    if definitions is None:
        raise EngineProblem("engine_failed", f"ty did not say what `{leaf}` on {rel}:{position[0]} is")

    def not_found(detail: str) -> nav.NavAnswer:
        return nav.NavAnswer(name=name, view=view, status="not_found", detail=detail)

    if len(definitions) > 1 and all(place.file is not None and not place.module for place in definitions):
        first = min(definitions, key=lambda place: (place.file, place.position))
        assert first.file is not None
        members = _group(scans, leaf, first.file, first.position[0]).values()
        if all(place in members for place in definitions):
            definitions = [first]
    if len(definitions) > 1 and leaf != "__call__":
        definitions = [place for place in definitions if not engine.is_call_method(place)] or definitions
    if len(definitions) != 1 or definitions[0].file is None:
        inside = sum(1 for place in definitions if place.file is not None)
        return not_found(
            f"ty names {len(definitions)} definitions for `{leaf}` on {rel}:{position[0]}, {inside} of them "
            "in the repository"
        )
    file, (line, column), module, _ = definitions[0]
    assert file is not None
    if module:
        return not_found(f"`{leaf}` on {rel}:{position[0]} is the module {file}, not a name defined in a file")
    scanned = scans.get(file)
    if scanned is not None and scanned.unchecked in UNPROVABLE and (line, column) in scanned.identifiers:
        # A file left out of the index is marked as one with a syntax error, whatever kept it out.
        if (why := unparsed.get(file, NOT_PARSED)) != NOT_PARSED:
            raise EngineProblem("engine_failed", f"{file} {why}, so nothing in it is proven", FIX_NONE)
        raise unprovable(file, scanned.unchecked)
    if scanned is None or scanned.unchecked is not None or (line, column) not in scanned.identifiers:
        return not_found(f"`{leaf}` on {rel}:{position[0]} is defined at {file}:{line} under another name")
    for candidate in candidates:
        if (candidate.file, candidate.line) == (file, line):
            return nav.Target(candidate.qualified(leaf), file, line, column + 1, candidate.kind, candidate.header)
    return nav.Target(leaf, file, line, column + 1, "name", scanned.lines[line - 1].strip())


def _prove(
    engine: _Engine,
    target: nav.Target,
    leaf: str,
    candidates: Sequence[nav.Candidate],
    scanned: _Scan,
    visible: Collection[str],
    broken: Collection[str],
    view: nav.View,
    deadline: _Deadline,
) -> dict[str, Any]:
    """The fields of a proven answer, and under ``unspelled`` the engine's sites where the scan found
    no such name. Raises ``EngineProblem`` when the engine's reply lacks the definition, and
    ``LspTimeout`` past the deadline, which every loop over sites or files looks at. A name can be
    written millions of times, so no step here holds a second copy of every site.
    """
    tick = deadline.tick
    scans = scanned.files
    at_target: SitePosition = (target.file, (target.line, target.column - 1))
    # The target and the functions that are one definition with it: its overloads, its property accessors.
    group = {_Place(*at_target), *_group(scans, leaf, target.file, target.line).values()}
    unchecked = {rel for rel, found in scans.items() if found.unchecked is not None}
    checked = sorted(rel for rel in scans if rel not in unchecked)
    identifiers: dict[str, set[Position]] = {}
    strings: dict[str, set[Position]] = {}
    for rel in checked:
        deadline.check()
        identifiers[rel], strings[rel] = set(scans[rel].identifiers), set(scans[rel].strings)
    nowhere: set[Position] = set()

    def ordered(wanted: Callable[[SitePosition], bool], *, in_strings: bool = False) -> Iterator[SitePosition]:
        """The identifiers (or strings) of the checked files that ``wanted`` accepts, in file and position order."""
        for rel in checked:
            for position in scans[rel].strings if in_strings else scans[rel].identifiers:
                tick()
                if wanted((rel, position)):
                    yield rel, position

    listed: set[SitePosition] = set()
    listed_strings: set[SitePosition] = set()
    unspelled: set[SitePosition] = set()
    unlisted = 0
    for file, position, module, _ in engine.references(*at_target):
        if module:
            continue
        if file is None or file not in visible:
            unlisted += 1
        elif file in unchecked or file in scanned.unread:
            continue
        elif position in strings.get(file, nowhere):
            listed_strings.add((file, position))
        elif position in identifiers.get(file, nowhere):
            listed.add((file, position))
        else:
            unspelled.add((file, position))
    if at_target not in listed:
        held = scans.get(target.file)
        if held is not None and target.line in held.import_lines:
            for candidate in candidates:
                found = scans.get(candidate.file)
                if found is not None and found.unchecked == "encoding":
                    is_, fix = _why_unproven(candidate.file, "encoding")
                    detail = (
                        f"ty reads no definition of `{leaf}` past the import on {target.file}:{target.line}; "
                        f"{candidate.file} {is_}, and ty does not read it"
                    )
                    raise EngineProblem("engine_failed", detail, fix)
        raise EngineProblem(
            "engine_failed", f"ty's references of `{leaf}` lack its definition at {target.file}:{target.line}"
        )

    proven = {at_target}
    proven_strings: set[SitePosition] = set()
    # Listed sites first, so that the cap leaves out the ones that could only be other definitions.
    wanted = itertools.chain(
        ordered(lambda site: site in listed and site != at_target),
        ordered(listed_strings.__contains__, in_strings=True),
        ordered(lambda site: site not in listed),
    )
    asked = list(itertools.islice(wanted, MAX_RESIDUAL))
    was_asked = {at_target, *asked}
    owned = {(c.file, c.line): c for c in candidates}
    in_class = (own := owned.get((target.file, target.line))) is not None and own.container is not None
    added = 0
    groups: dict[nav.Reason, set[SitePosition]] = {}
    owners: dict[nav.Reason, Counter[str]] = {"another_definition": Counter(), "possible_override": Counter()}
    for site, definitions in zip(asked, engine.definitions(asked), strict=True):
        tick()
        named = any(place in group for place in definitions or ())
        of_target = named and all(
            place in group or (leaf != "__call__" and engine.is_call_method(place)) for place in definitions or ()
        )
        if site in listed_strings:
            if of_target:
                proven_strings.add(site)
            continue
        reason: nav.Reason
        if definitions is None:
            reason = "engine_error"
        elif of_target:
            proven.add(site)
            added += site not in listed
            continue
        elif named:
            reason = "several_definitions"
        elif site in listed:
            reason = "unconfirmed"
        elif not definitions:
            reason = "unknown_receiver" if site[1] in scans[site[0]].attributes else "unresolved"
        else:
            file, (line, _), module, _ = definitions[0]
            other = owned.get((file, line)) if file is not None and not module else None
            reason = "possible_override" if in_class and other is not None and other.container else "another_definition"
            if file is None:
                label = "outside the repository"
            elif module:
                label = f"the module {file}"
            else:
                label = f"{other.qualified(leaf)} {file}:{line}" if other is not None else f"{file}:{line}"
            owners[reason][label] += 1
        groups.setdefault(reason, set()).add(site)

    def sites(found: Collection[SitePosition], *, in_string: bool = False) -> tuple[nav.Site, ...]:
        kept = ordered(found.__contains__, in_strings=in_string) if found else ()
        return tuple(_site(scans, rel, position, in_string=in_string) for rel, position in kept)

    def residual(status: nav.ResidualStatus, reason: nav.Reason) -> nav.Residual:
        if reason == "too_common":
            unasked = ordered(lambda site: site not in was_asked) if len(asked) == MAX_RESIDUAL else ()
            listing = tuple(_site(scans, rel, position) for rel, position in unasked)
        elif reason in groups:
            listing = sites(groups[reason])
        else:
            listing = tuple(
                _site(scans, rel, position)
                for rel in sorted(unchecked)
                if scans[rel].unchecked == reason
                for position in scans[rel].identifiers
            )
        return nav.Residual(status, reason, listing, tuple(owners.get(reason, Counter()).most_common()))

    references = proven - {at_target}
    calls: dict[str, Any] = {}
    if view == "callers":
        # ty answers a definition lookup in a script without an extension and leaves the script out of
        # its call hierarchy, so whether a reference there is a call is not known.
        groups["calls_unread"] = {site for site in references if not site[0].endswith(SOURCE_SUFFIXES)}
        references -= groups["calls_unread"]
        stubs = sorted(site for site in references if site[0].endswith(".pyi"))

        def unproven(site: SitePosition) -> bool:
            return site not in proven and site[1] in identifiers.get(site[0], nowhere)

        calls = _callers(engine, [at_target, *stubs], references, unproven, visible, {*broken, *unchecked})
        # ty files no call under a variable, such as `cached = functools.cache(load)`.
        unread = _written_as_calls(scans, references - calls.pop("call_sites"), deadline)
        groups["calls_unread"] |= unread
        references -= unread
        calls["not_calls"] -= len(unread)
        if not calls["callers"]:
            calls["handed_to"] = _receiving_decorators("".join(scans[target.file].lines), target.line)
            calls["imported_as"] = _other_names(scans, leaf, references)

    mentions = tuple(
        _site(scans, rel, position, in_string=True)
        for rel in sorted(scans)
        for position in scans[rel].strings
        if (rel, position) not in proven_strings
    )
    residuals = [
        residual("not_proven", "unknown_receiver"),
        residual("not_proven", "unresolved"),
        residual("not_proven", "several_definitions"),
        residual("not_proven", "unconfirmed"),
        residual("not_proven", "calls_unread"),
        residual("other_definition", "possible_override"),
        residual("other_definition", "another_definition"),
        nav.Residual("not_proven", "string", mentions),
        residual("not_checked", "syntax_error"),
        residual("not_checked", "encoding"),
        residual("not_checked", "symlink"),
        residual("not_checked", "notebook"),
        residual("not_checked", "engine_error"),
        residual("not_checked", "too_common"),
    ]
    # An engine site where the name is not written stays among the sites: the count then fails, and with it the answer.
    phantoms = tuple(_site(scans, rel, position) for rel, position in sorted(unspelled))
    found_sites = sites(references)
    if proven_strings or phantoms:
        merged = (*found_sites, *sites(proven_strings, in_string=True), *phantoms)
        found_sites = tuple(sorted(merged, key=lambda site: (site.file, site.line, site.column)))
    return {
        "sites": found_sites,
        "residuals": tuple(found for found in residuals if found.sites),
        "identifier_sites": sum(len(found.identifiers) for found in scans.values()),
        "comments": sum(found.comments for found in scans.values()),
        "unlisted": unlisted,
        "engine_added": added,
        "unspelled": phantoms,
        **calls,
    }


def _callers(
    engine: _Engine,
    declarations: Sequence[SitePosition],
    references: Collection[SitePosition],
    unproven: Callable[[SitePosition], bool],
    visible: Collection[str],
    broken: Collection[str],
) -> dict[str, Any]:
    """``declarations``: the definition and its sites in stubs, since the engine files the calls of a
    stubbed function under the stub. A call where the name is written counts only at a proven
    reference; a call under another name (an import alias) has no such site and counts. Callers
    left with no call, in files git does not list, or in files that are not checked, are counted
    and not named.
    """
    calls_by_caller: dict[tuple[str, int, str], set[Position]] = {}
    hidden: set[tuple[str | None, int, str]] = set()
    for declaration in declarations:
        for caller, rel, line, calls in engine.callers(*declaration):
            kept: list[Position] = (
                [] if rel is None else [position for position in calls if not unproven((rel, position))]
            )
            if rel is None or rel not in visible or rel in broken or not kept:
                hidden.add((rel, line, caller))
            else:
                calls_by_caller.setdefault((rel, line, caller), set()).update(kept)
    call_sites = {(rel, position) for (rel, _, _), calls in calls_by_caller.items() for position in calls}
    return {
        "callers": tuple(
            nav.Caller(caller, rel, line, tuple(sorted(position[0] for position in calls)))
            for (rel, line, caller), calls in sorted(calls_by_caller.items())
        ),
        "not_calls": sum(1 for site in references if site not in call_sites),
        "unlisted_callers": len(hidden),
        "call_sites": call_sites,
    }


def _written_as_calls(
    scans: Mapping[str, _FileScan], sites: Collection[SitePosition], deadline: _Deadline
) -> set[SitePosition]:
    """The sites that name what a call expression calls. An import is none, so a file that only imports
    the name is not parsed.
    """
    by_file: dict[str, list[Position]] = {}
    for rel, position in sites:
        # After a `;` an import line can hold a call too.
        if position[0] not in scans[rel].import_lines or ";" in scans[rel].lines[position[0] - 1]:
            by_file.setdefault(rel, []).append(position)
    found: set[SitePosition] = set()
    for rel, positions in by_file.items():
        deadline.check()
        callees = _callee_names(scans[rel].lines)
        found.update((rel, position) for position in positions if position in callees)
    return found


def _callee_names(lines: Sequence[str]) -> set[Position]:
    try:
        tree = parse_python("".join(lines))
    except SyntaxError, ValueError:
        return set()
    found: set[Position] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            line, offset = func.lineno, func.col_offset
        elif isinstance(func, ast.Attribute) and func.end_lineno is not None and func.end_col_offset is not None:
            line, offset = func.end_lineno, func.end_col_offset - len(func.attr.encode())
        else:
            continue
        found.add((line, len(lines[line - 1].encode()[:offset].decode(errors="ignore"))))
    return found


_AS_NAME = re.compile(r"\s+as\s+(\w+)")


def _other_names(scans: Mapping[str, _FileScan], leaf: str, sites: Collection[SitePosition]) -> tuple[str, ...]:
    """The names ``import … as`` gives the sites, whose uses are not sites of this name."""
    found: set[str] = set()
    for rel, (line, column) in sites:
        if line in scans[rel].import_lines:
            # `as` may stand on the next line, inside parentheses or after a backslash.
            text = "".join(scans[rel].lines[line - 1 : line + 1]).replace("\\\n", "  ")
            renamed = _AS_NAME.match(text, column + len(leaf))
            if renamed is not None and renamed[1] != leaf:
                found.add(renamed[1])
    return tuple(sorted(found))


_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def enclosing_definitions(root: Path, sites: Iterable[nav.Site]) -> dict[tuple[str, int, int], nav.Enclosing]:
    """Where each site (file, line, column) sits (`nav.Enclosing`). A statement holds its decorators,
    its parameters and its body. A site whose file cannot be read or parsed is left out: nothing is
    said about it. Lines are enough: no statement starts on a line a definition ends on, or ends on
    one it starts on, outside that definition.
    """
    by_file: dict[str, list[nav.Site]] = {}
    for site in sites:
        by_file.setdefault(site.file, []).append(site)
    out: dict[tuple[str, int, int], nav.Enclosing] = {}
    for rel, found in by_file.items():
        try:
            text = read_regular_text(root / rel, root, encoding="utf-8-sig")
            tree = parse_python(text)
        except OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError, MemoryError:
            continue
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        spans = [
            (min(n.lineno for n in [node, *node.decorator_list]), node.end_lineno or node.lineno, node.lineno, node)
            for node in ast.walk(tree)
            if isinstance(node, _DEFINITIONS)
        ]
        binds = _bindings(tree, lines)
        for site in found:
            holding = sorted(
                ((start, line, node) for start, end, line, node in spans if start <= site.line <= end),
                key=lambda held: held[:2],
            )
            if not holding:
                out[site.file, site.line, site.column] = nav.Enclosing((), binds=binds.get((site.line, site.column)))
                continue
            start, _, node = holding[-1]
            header = start <= site.line < node.body[0].lineno
            out[site.file, site.line, site.column] = nav.Enclosing(
                tuple(line for _, line, _ in reversed(holding)), header
            )
    return out


def _bindings(tree: ast.Module, lines: Sequence[str]) -> dict[tuple[int, int], str]:
    """For each one-line name or attribute assigned to a single name (``_space = deps.current``), where
    its last name is written (line, column in code points) and the name it is assigned to.
    """
    out: dict[tuple[int, int], str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if not isinstance(target, ast.Name) or not isinstance(value, (ast.Name, ast.Attribute)):
            continue
        if value.lineno != value.end_lineno or value.end_col_offset is None:
            continue
        offset = value.col_offset if isinstance(value, ast.Name) else value.end_col_offset - len(value.attr.encode())
        written = lines[value.lineno - 1].encode()[:offset].decode(errors="replace")
        out[value.lineno, len(written) + 1] = target.id
    return out
