"""Identifier words that occur as code, per file, for resolving symbol mentions in docs.

A name a doc puts in a code span passes the symbol check when some tracked code
file really uses it. "Really" is the point: Python is read with ``ast``, so a
name that survives only in a comment or docstring (the drift the check exists
to catch, such as a removed helper still described in a docstring) does not
count, while names inside ordinary string constants do (settings keys, dotted
import paths). Other code files have no parser here and contribute every
identifier-shaped word, except Rust and Go, whose comments a lexer
(``native_symbols``) removes first, and C and C++, whose comments
``c_source`` removes.

Dotted texts (``HeartbeatConfig.pg_max_retry_seconds``) are kept as wholes,
every contiguous window of two to ``MAX_DOTTED_PARTS`` parts of each attribute
chain, so a dotted mention can match as written instead of part by part.

The other side of a dotted mention is what a Python module binds at top
level: each file's ``CodeWords.top``, joined across files (star imports
followed) by ``module_bindings`` so ``module.Name`` reaches them, and
``package_bindings_from_bytes`` for a package's ``__init__.py`` alone.

Functions are pure over ``(rel, text)`` or ``(rel, bytes)``: no git, no
filesystem, so the runtime can cache each file's words by its stamp.
"""

from __future__ import annotations

import ast
import builtins
import codecs
import io
import os
import posixpath
import re
import tokenize
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple

from stack_intel import c_source, native_symbols
from stack_intel.code_paths import MAX_PARSE_SIZE, PARSE_ERRORS, SourceTooLarge, bytes_digest, parse_python
from stack_intel.doc_rules import STAGE
from stack_intel.fact_store import NO_STORE, Fact, FactStore
from stack_intel.problems import Problem, diagnostic, failure_message, limitation

if TYPE_CHECKING:
    from stack_intel.doc_universe import PlainWords

# More threads stopped helping at 4 on a 14-core Mac.
PARALLEL_WORKERS = min(8, os.process_cpu_count() or 1)

# Languages with no definition reader: a name they spell is still not missing.
UNREAD_LANGUAGE_SUFFIXES: tuple[str, ...] = (
    ".cs",
    ".cshtml",
    ".razor",
    ".vb",
    ".java",
    ".kt",
    ".kts",
    ".swift",
    ".rb",
    ".php",
    ".scala",
    ".dart",
    ".m",
    ".mm",
    ".ex",
    ".exs",
    ".ps1",
    ".fs",
    ".vue",
    ".svelte",
    ".astro",
)

# Code files whose identifiers count. Lockfiles are left out: they list package
# names, not code, and would make almost any word resolve.
CODE_SUFFIXES: tuple[str, ...] = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".cjs",
    ".mjs",
    ".sql",
    ".tf",
    ".kql",
    ".prisma",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
    ".sh",
    ".proto",
    ".css",
    ".ini",
    ".cfg",
    ".rs",
    ".go",
    *c_source.C_SUFFIXES,
    *UNREAD_LANGUAGE_SUFFIXES,
    ".xml",
    ".xaml",
    ".csproj",
    ".props",
    ".targets",
    ".plist",
    ".resx",
)
CODE_FILE_NAMES = frozenset({".env.example"})
CODE_FILE_PREFIXES: tuple[str, ...] = ("Dockerfile",)
LOCKFILE_NAMES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "poetry.lock",
        "bun.lock",
        "bun.lockb",
        "Cargo.lock",
        "go.sum",
    }
)

BUILTIN_WORDS: frozenset[str] = frozenset(dir(builtins))

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The group is a dotted text (a Rust path). A match starts only where a run of word characters
# does, past its leading digits, and never gives a character back: tried at every position of a
# run, as the plain pattern is, a long run without a dot (a base64 blob) costs its length squared.
_DOTTED_RE = re.compile(r"(?<![A-Za-z0-9_])[0-9]*+([A-Za-z_][A-Za-z0-9_]*+(?:\.[A-Za-z_][A-Za-z0-9_]*+)+)")
_RUST_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[0-9]*+([A-Za-z_][A-Za-z0-9_]*+(?:::[A-Za-z_][A-Za-z0-9_]*+)+)")
# A bad or unknown coding cookie raises SyntaxError from detect_encoding,
# LookupError for an unknown codec, UnicodeDecodeError for rejected bytes.
_DECODE_ERRORS: tuple[type[Exception], ...] = (SyntaxError, LookupError, UnicodeDecodeError)
# The limitations of a Python file whose words are read leniently: every identifier-shaped word of
# its text, and none of its definitions (``LenientWords``).
UNPARSABLE = "unparsable_code_file"
OVERSIZED = "oversized_code_file"
UNDECODABLE = "undecodable_code_file"
LENIENT_KINDS = frozenset({UNPARSABLE, OVERSIZED, UNDECODABLE})
# Node fields that hold identifiers: Name.id, Attribute.attr, arg.arg,
# keyword.arg, alias.name/asname, ImportFrom.module, the name of a def, class,
# except handler, match capture or type parameter, Global/Nonlocal.names, and
# MatchMapping.rest / MatchClass.kwd_attrs.
_IDENTIFIER_FIELDS: tuple[str, ...] = ("id", "attr", "arg", "name", "asname", "module", "names", "rest", "kwd_attrs")
_DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


# Every window is stored, so without a cap a chain of n parts takes cubic
# memory; qualified names are far shorter.
MAX_DOTTED_PARTS = 10


@dataclass(frozen=True)
class CodeWords:
    """``words``: single identifiers. ``dotted``: dotted texts of two or more
    parts. ``top``: what a Python file binds at top level; None for a file
    that is not Python or does not parse, and for a union of files.
    """

    words: frozenset[str]
    dotted: frozenset[str]
    top: TopLevel | None = None

    def has_dotted(self, name: str) -> bool:
        """Whether a dotted text is used as written. One of more than
        ``MAX_DOTTED_PARTS`` parts is stored only as windows, so it counts when
        each of its windows of that length is stored; one window absent means
        the whole chain is in no file.
        """
        parts = name.split(".")
        if len(parts) <= MAX_DOTTED_PARTS:
            return name in self.dotted
        return all(
            ".".join(parts[start : start + MAX_DOTTED_PARTS]) in self.dotted
            for start in range(len(parts) - MAX_DOTTED_PARTS + 1)
        )


EMPTY = CodeWords(frozenset(), frozenset())


# ``is_code_file`` as git pathspecs, for a search of history.
CODE_PATHSPECS: tuple[str, ...] = (
    *(f"*{suffix}" for suffix in CODE_SUFFIXES),
    *(f"*{name}" for name in sorted(CODE_FILE_NAMES)),
    *(f"*{prefix}*" for prefix in CODE_FILE_PREFIXES),
    *(f":(exclude)*{name}" for name in sorted(LOCKFILE_NAMES)),
)


def is_code_file(rel: str) -> bool:
    """Whether a repo-relative path's identifiers feed the word table."""
    name = posixpath.basename(rel)
    if name in LOCKFILE_NAMES:
        return False
    return name in CODE_FILE_NAMES or name.startswith(CODE_FILE_PREFIXES) or name.endswith(CODE_SUFFIXES)


def named_owner(rel: str) -> str | None:
    """The class a file of a language with no definition reader is named for; ``AppController.Voice.cs``
    holds a part of ``AppController``.
    """
    return posixpath.basename(rel).split(".")[0] if rel.endswith(UNREAD_LANGUAGE_SUFFIXES) else None


def is_python_file(rel: str) -> bool:
    return rel.endswith(".py")


def _windows(parts: Sequence[str]) -> Iterable[str]:
    """Every contiguous run of two to ``MAX_DOTTED_PARTS`` parts, joined by dots."""
    for start in range(len(parts) - 1):
        for end in range(start + 2, min(start + MAX_DOTTED_PARTS, len(parts)) + 1):
            yield ".".join(parts[start:end])


def _add_text(text: str, words: set[str], dotted: set[str]) -> None:
    words.update(_WORD_RE.findall(text))
    for match in _DOTTED_RE.findall(text):
        dotted.update(_windows(match.split(".")))


def plain_words(text: str) -> CodeWords:
    """Every identifier-shaped word and dotted text, for files without a parser here."""
    words: set[str] = set()
    dotted: set[str] = set()
    _add_text(text, words, dotted)
    return CodeWords(frozenset(words), frozenset(dotted))


def _chain(node: ast.Attribute) -> list[str]:
    """``a.b.c`` → ``["a", "b", "c"]``; a chain on a call or subscript stops
    there (``f().b.c`` → ``["b", "c"]``).
    """
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    parts.reverse()
    return parts


def _add_identifier(value: str, words: set[str], dotted: set[str]) -> None:
    # Import names (`a.b.c`) and ImportFrom.module arrive dotted.
    parts = value.split(".")
    words.update(part for part in parts if part)
    if len(parts) > 1:
        dotted.update(_windows(parts))


# Per node class: (its identifier fields, its fields that hold child nodes).
_NODE_FIELDS: dict[type, tuple[tuple[str, ...], tuple[str, ...]]] = {}


def _node_fields(cls: type) -> tuple[tuple[str, ...], tuple[str, ...]]:
    fields = _NODE_FIELDS.get(cls)
    if fields is None:
        names: tuple[str, ...] = getattr(cls, "_fields", ())
        fields = (tuple(n for n in _IDENTIFIER_FIELDS if n in names), names)
        _NODE_FIELDS[cls] = fields
    return fields


@dataclass(frozen=True)
class NativeRead:
    """A Rust or Go file's words and definitions, from one pass of its lexer."""

    words: CodeWords
    facts: native_symbols.NativeFacts


def native_read(rel: str, text: str) -> NativeRead:
    lexed = native_symbols.lex(rel, text)
    return NativeRead(_native_words(rel, text, lexed), native_symbols.facts_of(rel, lexed))


def native_read_from_bytes(
    rel: str, data: bytes, *, store: FactStore = NO_STORE, digest: str | None = None
) -> NativeRead:
    """``native_read`` on bytes read as UTF-8, kept in ``store`` under ``digest`` like ``code_words_from_bytes``."""
    fact = RUST_READ if rel.endswith(native_symbols.RUST_SUFFIX) else GO_READ
    if store is not NO_STORE:
        digest = digest if digest is not None else bytes_digest(data)
        stored = fact.load(store, digest)
        if stored is not None:
            return stored
    found = native_read(rel, data.decode("utf-8", "replace"))
    if store is not NO_STORE and digest is not None:
        fact.save(store, digest, found)
    return found


def native_words(rel: str, text: str) -> CodeWords:
    """Words of a Rust or Go file with its comments removed; a Rust path
    (``config::Settings``) also counts as the dotted text ``config.Settings``.
    A file the lexer cannot read gives every word of its text.
    """
    return _native_words(rel, text, native_symbols.lex(rel, text))


def _native_words(rel: str, text: str, lexed: native_symbols.Lexed | None) -> CodeWords:
    if lexed is None:
        return plain_words(text)
    words: set[str] = set()
    dotted: set[str] = set()
    _add_text(lexed.code, words, dotted)
    if rel.endswith(native_symbols.RUST_SUFFIX):
        for match in _RUST_PATH_RE.findall(lexed.code):
            dotted.update(_windows(match.split("::")))
    return CodeWords(frozenset(words), frozenset(dotted))


def python_tree_words(tree: ast.AST) -> CodeWords:
    """Identifiers of a parsed Python module (see the module docstring).

    One walk over the tree, parents before children, so a docstring and an
    inner link of an attribute chain are known before they are reached; the
    load/store context nodes, which name nothing, are not visited. This is
    the docs check's cold-run hot spot (every tracked Python file).
    """
    words: set[str] = set()
    dotted: set[str] = set()
    docstrings: set[int] = set()
    # Inner links of an attribute chain are covered by the outermost one.
    inner_attrs: set[int] = set()
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        identifier_fields, child_fields = _node_fields(type(node))
        for name in identifier_fields:
            value = getattr(node, name, None)
            if isinstance(value, str):
                _add_identifier(value, words, dotted)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        _add_identifier(item, words, dotted)
        if isinstance(node, ast.Attribute):
            inner_attrs.add(id(node.value))
            if id(node) not in inner_attrs:
                parts = _chain(node)
                if len(parts) > 1:
                    dotted.update(_windows(parts))
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name != "*":
                    dotted.update(_windows([*node.module.split("."), alias.name]))
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, str) and id(node) not in docstrings:
                _add_text(node.value, words, dotted)
        elif isinstance(node, _DOCSTRING_OWNERS) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
        for name in child_fields:
            value = getattr(node, name, None)
            if isinstance(value, ast.AST):
                if not isinstance(value, ast.expr_context):
                    stack.append(value)
            elif isinstance(value, list):
                stack.extend(item for item in value if isinstance(item, ast.AST))
    return CodeWords(frozenset(words), frozenset(dotted))


def python_tree_facts(tree: ast.Module) -> CodeWords:
    """``python_tree_words`` plus what the module binds at top level: everything
    ``python_words`` returns for source that parses, from a tree another reader
    already built.
    """
    words = python_tree_words(tree)
    return CodeWords(words.words, words.dotted, top_level(tree))


def python_words(rel: str, text: str, *, stage: str = STAGE) -> tuple[CodeWords, list[Problem]]:
    """Words of Python source. A file that does not parse falls back to
    ``plain_words``, which also reads comments and docstrings, with an
    ``unparsable_code_file`` limitation: the docs check keeps a verdict that
    only such a file's words support from passing (``LenientWords``).
    """
    try:
        tree = parse_python(text, rel)
    except PARSE_ERRORS as exc:
        return plain_words(text), [_unparsable(rel, exc, stage)]
    return python_tree_facts(tree), []


def oversized(rel: str, stage: str) -> Problem:
    """The limitation of a Python file over ``code_paths.MAX_PARSE_SIZE``, which is not parsed."""
    return limitation(
        OVERSIZED,
        stage=stage,
        file=rel,
        line=None,
        message=f"is over the {MAX_PARSE_SIZE // (1024 * 1024)} MiB parse limit for Python, so it is not parsed; "
        "its words are read as plain text and its definitions are not seen, so a name only it holds is not checked",
    )


def _unparsable(rel: str, exc: BaseException, stage: str) -> Problem:
    if isinstance(exc, SourceTooLarge):
        return oversized(rel, stage)
    lineno = getattr(exc, "lineno", None)
    return limitation(
        UNPARSABLE,
        stage=stage,
        file=rel,
        line=lineno if isinstance(lineno, int) else None,
        message=f"{failure_message(None, 'parse file', exc)}; its words are read as plain text and its definitions "
        "are not seen, so a name only it holds is not checked",
    )


def python_text(rel: str, data: bytes, *, stage: str = STAGE) -> tuple[str | None, Problem | None]:
    """Python bytes decoded the way the interpreter does (PEP 263, BOM). Bytes
    that do not decode are read as UTF-8 with the undecodable ones replaced, so
    their ASCII names still count, with an ``undecodable_code_file``
    limitation. Bytes with a NUL (UTF-16, UTF-32 or binary) give no text, so
    that lossy reading cannot miss a name: a ``decode_failed`` diagnostic.
    """
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding), None
    except _DECODE_ERRORS as exc:
        if b"\x00" in data:
            return None, diagnostic("decode_failed", stage=stage, step="decode file", file=rel, exc=exc)
        lossy = limitation(
            UNDECODABLE,
            stage=stage,
            file=rel,
            line=None,
            message=f"{failure_message(None, 'decode file', exc)}; its words are read from a lossy UTF-8 decode and "
            "its definitions are not seen, so a name only it holds is not checked",
        )
        return data.decode("utf-8", "replace"), lossy


def code_words(rel: str, text: str, *, stage: str = STAGE) -> tuple[CodeWords, list[Problem]]:
    """Words of one code file: ``ast`` for Python, a lexer for Rust, Go, C and C++, plain words otherwise."""
    if is_python_file(rel):
        return python_words(rel, text, stage=stage)
    if native_symbols.is_native_file(rel):
        return native_words(rel, text), []
    if c_source.is_c_file(rel):
        return plain_words(c_source.without_comments(text)), []
    return plain_words(text), []


def code_words_from_bytes(
    rel: str, data: bytes, *, stage: str = STAGE, store: FactStore = NO_STORE, digest: str | None = None
) -> tuple[CodeWords, list[Problem]]:
    """``code_words`` on raw bytes. Python is decoded by ``python_text``, and
    bytes that do not decode give ``plain_words`` of its lossy text. Other
    files are read as UTF-8 with undecodable bytes replaced: identifier words
    are ASCII, so a stray byte cannot hide one.

    With a ``store``, the words are kept there under ``digest`` (the SHA-256 of
    ``data``, taken here when not given) and read from it the next time. Each
    reader has its own rows (``words_fact``), so the same bytes under ``.py``
    and under another suffix never share one, and a result with a problem is
    not kept.
    """
    if native_symbols.is_native_file(rel):
        return native_read_from_bytes(rel, data, store=store, digest=digest).words, []
    fact = words_fact(rel)
    if store is not NO_STORE:
        digest = digest if digest is not None else bytes_digest(data)
        stored = fact.load(store, digest)
        if stored is not None:
            return stored, []
    words, problems = _words_from_bytes(rel, data, stage)
    if store is not NO_STORE and digest is not None and not problems:
        fact.save(store, digest, words)
    return words, problems


def _words_from_bytes(rel: str, data: bytes, stage: str) -> tuple[CodeWords, list[Problem]]:
    if not is_python_file(rel):
        # Visual Studio and PowerShell write UTF-16, which spells no name when read as UTF-8.
        utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
        return code_words(rel, data.decode("utf-16" if utf16 else "utf-8", "replace"), stage=stage)
    text, problem = python_text(rel, data, stage=stage)
    if problem is not None:
        return (EMPTY if text is None else plain_words(text)), [problem]
    assert text is not None
    words, problems = python_words(rel, text, stage=stage)
    # A coding cookie may name a codec that is not ASCII-compatible (cp037), whose text spells no name.
    if problems and (as_utf8 := data.decode("utf-8", "replace")) != text:
        words = union([words, plain_words(as_utf8)])
    return words, problems


def union(found: Iterable[CodeWords | PlainWords]) -> CodeWords:
    """The words and dotted texts of several files as one ``CodeWords`` (no ``top``)."""
    words: set[str] = set()
    dotted: set[str] = set()
    for one in found:
        words.update(one.words)
        dotted.update(one.dotted)
    return CodeWords(frozenset(words), frozenset(dotted))


_FAILED: Mapping[str, str] = {
    UNPARSABLE: "could not be parsed",
    OVERSIZED: f"is over the {MAX_PARSE_SIZE // (1024 * 1024)} MiB parse limit",
    UNDECODABLE: "could not be decoded",
}


@dataclass(frozen=True)
class LenientFile:
    """A code file whose words were read leniently: ``kind`` is one of ``LENIENT_KINDS``. ``defined``: the
    names its text spells as a definition (``definition_names``).
    """

    rel: str
    kind: str
    words: CodeWords
    defined: frozenset[str] = frozenset()

    @property
    def failed(self) -> str:
        return f"{self.rel} {_FAILED[self.kind]}"

    @property
    def read_as(self) -> str:
        return "a lossy decode" if self.kind == UNDECODABLE else "plain text"


@dataclass(frozen=True)
class LenientWords:
    """The code files whose words were read leniently and the words of every
    other code file (``strict``). Such a file's definitions are not seen and
    its words may come from comments, so a name only its words support is not
    proven, and a name it holds or may bind is not proven absent.
    ``modules``: every trailing run of each such Python file's module path
    (``_module_key``), to the first file it names.
    """

    strict: CodeWords
    files: tuple[LenientFile, ...] = ()
    modules: Mapping[tuple[str, ...], LenientFile] = field(default_factory=dict)

    @classmethod
    def of(cls, strict: CodeWords, files: Sequence[LenientFile]) -> LenientWords:
        modules: dict[tuple[str, ...], LenientFile] = {}
        for file in files:
            if is_python_file(file.rel):
                key = _module_key(file.rel)
                for start in range(len(key)):
                    modules.setdefault(key[start:], file)
        return cls(strict, tuple(files), MappingProxyType(modules))

    def only_support(self, parts: Sequence[str]) -> str:
        """Why a name that only these files' words support is not checked."""
        name = ".".join(parts)
        file = next(
            (f for f in self.files if parts[-1] in f.words.words or f.words.has_dotted(name)),
            self.files[0],
        )
        return f"used only in {file.rel}, which {_FAILED[file.kind]}, so its words are read from {file.read_as}"

    def may_hold(self, parts: Sequence[str], modules: ModuleBindings) -> str | None:
        """Why one of these files may define or bind the name ``parts`` spells, or None when none can. A
        module's bindings are unknown, and a definition spells its name, which a file's lenient words then
        hold: the last name, or a qualifier it spells as a definition (a class whose attributes the index does
        not see). A qualifier
        that only modules which parse and bind no unseen name (``modules``) answer to rules out every
        definition but theirs.
        """
        module = next((m for k in range(1, len(parts)) if (m := self.modules.get(tuple(parts[:k]))) is not None), None)
        if module is not None:
            return f"{module.failed}, so what it binds is not known"
        qualifier = modules.get(tuple(parts[:-1]), ()) if len(parts) > 1 else ()
        if qualifier and not any(bound.open for bound in qualifier):
            return None
        last = parts[-1]
        file = next((f for f in self.files if last in f.words.words), None)
        if file is not None:
            return f"{file.failed}, so whether it defines {last} is not known"
        # A qualifier counts only where a file spells it as a definition: `self`, `os` and `cls` are
        # words of almost every Python file.
        for part in parts[:-1]:
            file = next((f for f in self.files if part in f.defined), None)
            if file is not None:
                return f"{file.failed}, so whether it defines {part} is not known"
        return None


_SKIPPED_TOKENS = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT})
_OPENERS = frozenset({"(", "[", "{"})
_CLOSERS = frozenset({")", "]", "}"})


def definition_names(text: str) -> frozenset[str]:
    """The names ``text`` may bind, read from its tokens without parsing, per logical line: every name in
    the targets of an assignment (left of its last top-level ``=``, not an attribute or a name an
    attribute, call or subscript follows), the name before ``:=``, ``for`` targets, ``global`` and
    ``nonlocal`` names, ``class``, ``def``, ``async def`` and ``type`` names, and a name that starts a line before
    ``:``. Text that does not tokenize gives every word: the names may be more than the file binds, never
    fewer.
    """
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except tokenize.TokenError, SyntaxError:
        return plain_words(text).words
    names: set[str] = set()
    line: list[tokenize.TokenInfo] = []
    for token in tokens:
        if token.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
            _bound_in_line(line, names)
            line = []
        elif token.type not in _SKIPPED_TOKENS:
            line.append(token)
    return frozenset(names)


_COMPOUND_KEYWORDS = frozenset(
    {"if", "elif", "else", "for", "while", "with", "try", "except", "finally", "class", "def", "async", "match", "case"}
)


def _bound_in_line(line: Sequence[tokenize.TokenInfo], names: set[str]) -> None:
    for statement in _statements(line):
        _bound_in_statement(statement, names)


def _statements(line: Sequence[tokenize.TokenInfo]) -> Iterator[Sequence[tokenize.TokenInfo]]:
    """A logical line's simple statements: split at a top-level ``;``, and after the top-level ``:`` of a
    compound statement's header (kept with the header) when a statement follows on the line.
    """
    depth = 0
    start = 0
    header = bool(line) and line[0].string in _COMPOUND_KEYWORDS
    for i, token in enumerate(line):
        if token.string in _CLOSERS:
            depth = max(depth - 1, 0)
        elif token.string in _OPENERS:
            depth += 1
        elif depth == 0 and token.type == tokenize.OP and (token.string == ";" or (token.string == ":" and header)):
            yield line[start : i + 1 if token.string == ":" else i]
            start = i + 1
            header = start < len(line) and line[start].string in _COMPOUND_KEYWORDS
    yield line[start:]


def _bound_in_statement(line: Sequence[tokenize.TokenInfo], names: set[str]) -> None:
    strings = [token.string for token in line]
    kinds = [token.type for token in line]
    depths: list[int] = []
    depth = 0
    for text in strings:
        if text in _CLOSERS:
            depth = max(depth - 1, 0)
        depths.append(depth)
        if text in _OPENERS:
            depth += 1

    def is_name(i: int) -> bool:
        return 0 <= i < len(line) and kinds[i] == tokenize.NAME

    def text_at(i: int) -> str:
        return strings[i] if 0 <= i < len(line) else ""

    if is_name(0) and text_at(1) == ":":
        names.add(strings[0])
    if text_at(0) == "type" and is_name(1):
        names.add(strings[1])
    if text_at(0) in ("global", "nonlocal"):
        names.update(strings[i] for i in range(1, len(line)) if is_name(i))
    assigned = [i for i, text in enumerate(strings) if text == "=" and kinds[i] == tokenize.OP and depths[i] == 0]
    if assigned:
        names.update(
            strings[i]
            for i in range(assigned[-1])
            if is_name(i) and text_at(i - 1) != "." and text_at(i + 1) not in (".", "(", "[")
        )
    for i, text in enumerate(strings):
        if text in ("class", "def") and is_name(i + 1):
            names.add(strings[i + 1])
        elif text == ":=" and is_name(i - 1):
            names.add(strings[i - 1])
        elif text == "for" and is_name(i):
            end = next((j for j in range(i + 1, len(line)) if strings[j] == "in" and depths[j] == depths[i]), len(line))
            names.update(strings[j] for j in range(i + 1, end) if is_name(j))


def _bound_targets(target: ast.expr) -> Iterable[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_targets(element.value if isinstance(element, ast.Starred) else element)


@dataclass(frozen=True)
class TopLevel:
    """What a Python module binds at top level (``top_level``). ``names``:
    imports (``import a.b`` binds ``a``, an ``as`` name replaces the
    original), defs, classes, assignments, ``type`` aliases and the names a
    literal ``__all__`` lists. ``all``: those ``__all__`` names, None without
    an ``__all__``.
    ``all_dynamic``: ``__all__`` is also built some way that is not a literal
    list, so what a star import of the module takes is unknown. ``stars``: the
    ``(level, module)`` of each star import, which ``module_bindings``
    follows. ``getattr``: a module ``__getattr__`` may serve any other name.
    """

    names: frozenset[str] = frozenset()
    all: frozenset[str] | None = None
    all_dynamic: bool = False
    stars: tuple[tuple[int, str], ...] = ()
    getattr: bool = False


@dataclass
class _Scan:
    names: set[str] = field(default_factory=set)
    all: set[str] | None = None
    all_dynamic: bool = False
    stars: list[tuple[int, str]] = field(default_factory=list)
    getattr: bool = False

    def add_all(self, value: ast.expr | None) -> None:
        if self.all is None:
            self.all = set()
        if not isinstance(value, (ast.List, ast.Tuple)):
            self.all_dynamic = True
            return
        for element in value.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                self.all.add(element.value)
            else:
                self.all_dynamic = True


def _is_all(target: ast.expr) -> bool:
    return isinstance(target, ast.Name) and target.id == "__all__"


def _scan(body: Sequence[ast.stmt], scan: _Scan) -> None:
    names = scan.names
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_is_all(target) for target in targets) and node.value is not None:
                scan.add_all(node.value)
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names if alias.name != "*")
            if any(alias.name == "*" for alias in node.names):
                scan.stars.append((node.level, node.module or ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            scan.getattr = scan.getattr or node.name == "__getattr__"
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_bound_targets(target))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            names.update(_bound_targets(node.target))
        elif isinstance(node, ast.TypeAlias):
            names.add(node.name.id)
        elif isinstance(node, ast.Expr) and isinstance(call := node.value, ast.Call):
            # `__all__.append(...)`, `__all__.extend(...)`
            if isinstance(call.func, ast.Attribute) and _is_all(call.func.value):
                scan.all_dynamic = True
        elif isinstance(node, ast.If):
            pending.extend(reversed([*node.body, *node.orelse]))
        elif isinstance(node, (ast.Try, ast.TryStar)):
            inner = [*node.body, *(stmt for handler in node.handlers for stmt in handler.body)]
            pending.extend(reversed([*inner, *node.orelse, *node.finalbody]))


def top_level(tree: ast.Module) -> TopLevel:
    """``TopLevel`` of a parsed module, also under a top-level ``if``
    (``TYPE_CHECKING``) or ``try``.
    """
    scan = _Scan()
    _scan(tree.body, scan)
    names = scan.names | (scan.all or set())
    return TopLevel(
        frozenset(names),
        None if scan.all is None else frozenset(scan.all),
        scan.all_dynamic,
        tuple(scan.stars),
        scan.getattr,
    )


# What `code_words_from_bytes` keeps in a fact store, by the function that read the bytes.
PYTHON_WORDS = Fact("code_words.python_words", CodeWords)
PLAIN_WORDS = Fact("code_words.plain_words", CodeWords)
C_WORDS = Fact("code_words.c_words", CodeWords)


@dataclass(frozen=True)
class WordGroup:
    """The words of a group of files that are not Python, Rust or Go
    (``doc_refs.DocIndex.word_groups``), and the digest of the stamps they were read under.
    """

    stamps: str
    words: CodeWords


GROUP_WORDS = Fact("code_words.group_words", WordGroup)
# Rust and Go keep words and definitions in one row, read by one pass of the lexer.
RUST_READ = Fact("code_words.native_read.rust", NativeRead)
GO_READ = Fact("code_words.native_read.go", NativeRead)


def words_fact(rel: str) -> Fact[CodeWords]:
    """The fact a Python or other non-native code file's words are kept under, by the reader that reads it."""
    if is_python_file(rel):
        return PYTHON_WORDS
    return C_WORDS if c_source.is_c_file(rel) else PLAIN_WORDS


def package_bindings_from_bytes(rel: str, data: bytes, *, stage: str = STAGE) -> tuple[frozenset[str], list[Problem]]:
    """``TopLevel.names`` of a package's ``__init__.py``; star imports are not
    followed. A file that cannot be decoded or parsed binds nothing, with the
    problem its words have (``python_text``, ``python_words``).
    """
    text, problem = python_text(rel, data, stage=stage)
    if problem is not None:
        return frozenset(), [problem]
    assert text is not None
    try:
        tree = parse_python(text, rel)
    except PARSE_ERRORS as exc:
        return frozenset(), [_unparsable(rel, exc, stage)]
    return top_level(tree).names, []


class BoundModule(NamedTuple):
    """A Python module's file, the names it binds at top level with its star
    imports followed, and whether it may bind names those do not show
    (``open``): a module ``__getattr__``, or a star import of a module that
    is not tracked, is ambiguous or builds its ``__all__`` at run time.
    """

    file: str
    names: frozenset[str]
    open: bool


ModuleBindings = Mapping[tuple[str, ...], tuple[BoundModule, ...]]
"""Every trailing run of a Python module's dotted path (``errors``,
``pkg.errors``, ``src.pkg.errors`` for ``src/pkg/errors.py``) → the modules
it ends."""
NO_MODULES: ModuleBindings = MappingProxyType({})


def _module_key(file: str) -> tuple[str, ...]:
    parts = posixpath.splitext(file)[0].split("/")
    return tuple(parts[:-1] if parts[-1] == "__init__" else parts)


IMPORT_ROOTS: tuple[str, ...] = ("", "src")


def _star_targets(
    tops: Mapping[str, TopLevel], roots: Sequence[str], unread: Collection[str] = ()
) -> dict[str, list[str | None]]:
    """Each file's star-import targets in order, None for one that is not a
    single tracked module or is one of ``unread`` (Python files whose top
    level is not known). A relative import resolves from the file's
    package; an absolute one only from an import root (``roots``), so a
    tracked ``lib/enum.py`` does not stand in for the standard library's
    ``enum``.
    """
    exact: dict[tuple[str, ...], str | None] = {}
    # A package's `__init__.py` first: the import system picks the package
    # over a same-named `.py` beside it.
    unknown = frozenset(unread)
    for file in sorted({*tops, *unknown}, key=lambda f: (not f.endswith("/__init__.py"), f)):
        exact.setdefault(_module_key(file), None if file in unknown else file)
    root_parts = [tuple(root.strip("/").split("/")) if root.strip("/") else () for root in dict.fromkeys(roots)]
    out: dict[str, list[str | None]] = {}
    for file, top in tops.items():
        targets: list[str | None] = []
        for level, module in top.stars:
            wanted = tuple(module.split(".")) if module else ()
            if level == 0:
                found = {exact[key] for root in root_parts if (key := (*root, *wanted)) in exact}
                targets.append(found.pop() if len(found) == 1 else None)
                continue
            package = posixpath.dirname(file).split("/") if posixpath.dirname(file) else []
            if level - 1 > len(package):
                targets.append(None)
                continue
            targets.append(exact.get((*package[: len(package) - (level - 1)], *wanted)))
        out[file] = targets
    return out


def _components(nodes: Sequence[str], edges: Mapping[str, Sequence[str]]) -> list[list[str]]:
    """Tarjan's strongly connected components, each after every component it
    reaches; iterative, so a long import chain does not exhaust the stack.
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    out: list[list[str]] = []
    for root in nodes:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, position = work.pop()
            if position == 0:
                index[node] = low[node] = len(index)
                stack.append(node)
                on_stack.add(node)
            successors = edges[node]
            if position < len(successors):
                work.append((node, position + 1))
                successor = successors[position]
                if successor not in index:
                    work.append((successor, 0))
                elif successor in on_stack:
                    low[node] = min(low[node], index[successor])
                continue
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                out.append(component)
    return out


def _resolved(
    tops: Mapping[str, TopLevel], roots: Sequence[str], unread: Collection[str] = ()
) -> dict[str, tuple[frozenset[str], bool]]:
    """Each file's names with its star imports followed, and whether it is
    open (``BoundModule.open``). Modules that star-import each other share
    what they export, settled by iterating to a fixed point; the work is
    linear in modules and imports otherwise.
    """
    targets = _star_targets(tops, roots, unread)
    files = sorted(tops)
    edges = {file: sorted({t for t in targets[file] if t is not None}) for file in files}
    done: dict[str, tuple[frozenset[str], bool]] = {}

    def exports(target: str, names: frozenset[str]) -> frozenset[str]:
        source = tops[target]
        if source.all is not None:
            return source.all
        return frozenset(n for n in names if not n.startswith("_"))

    for component in _components(files, edges):
        names = {file: set(tops[file].names) for file in component}
        is_open = {
            file: tops[file].getattr
            or None in targets[file]
            or any(t is not None and tops[t].all_dynamic for t in targets[file])
            for file in component
        }
        changed = True
        while changed:
            changed = False
            for file in component:
                for target in edges[file]:
                    if target in done:
                        target_names, target_open = done[target]
                    else:
                        target_names, target_open = frozenset(names[target]), is_open[target]
                    added = exports(target, target_names) - names[file]
                    if added or (target_open and not is_open[file]):
                        names[file] |= added
                        is_open[file] = is_open[file] or target_open
                        changed = True
        for file in component:
            done[file] = (frozenset(names[file]), is_open[file])
    return done


def module_bindings(
    tops: Mapping[str, TopLevel], roots: Sequence[str] = IMPORT_ROOTS, unread: Collection[str] = ()
) -> ModuleBindings:
    """``ModuleBindings`` from each tracked Python file's ``TopLevel``; a
    package's ``__init__.py`` stands for its directory. ``roots``: the
    directories an absolute import resolves from. ``unread``: the tracked
    Python files whose top level is not known; a star import of one is open.
    """
    resolved = _resolved(tops, roots, unread)
    index: dict[tuple[str, ...], list[BoundModule]] = {}
    for file in sorted(tops):
        names, is_open = resolved[file]
        key = _module_key(file)
        for start in range(len(key)):
            index.setdefault(key[start:], []).append(BoundModule(file, names, is_open))
    return MappingProxyType({key: tuple(value) for key, value in index.items()})


def bound_by_module(parts: Sequence[str], modules: ModuleBindings) -> str | None:
    """The first file of a module whose dotted path ends with ``parts[:-1]``
    and that binds ``parts[-1]`` at top level: ``pkg.errors.AuthState`` is
    bound by ``pkg/errors.py`` when it imports ``AuthState``, wherever that
    class is defined.
    """
    return next((m.file for m in modules.get(tuple(parts[:-1]), ()) if parts[-1] in m.names), None)


def open_module(parts: Sequence[str], modules: ModuleBindings) -> str | None:
    """The first file of a module whose dotted path ends with ``parts[:-1]``
    and that may bind names it does not show (``BoundModule.open``).
    """
    return next((m.file for m in modules.get(tuple(parts[:-1]), ()) if m.open), None)
