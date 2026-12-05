"""Where a doc says a name lives: which wordings are a claim, which cues make a
sentence no claim, and the proof that a file does not hold a name.

Pure text rules, like ``doc_rules`` and ``doc_context``. Only a *strong* claim
(a pytest node id or import-style ``path::name``, and ``name`` lives in /
defined in / declared in ``path``) can fail; a weaker wording is read only so the
report can say it was not checked. A cue only ever turns a verdict into
``not_checked``: it never fails a claim.
"""

from __future__ import annotations

import ast
import posixpath
import re
from collections.abc import Sequence
from typing import Literal

from stack_intel.code_paths import PARSE_ERRORS
from stack_intel.doc_rules import has_known_extension, split_path_token

ClaimForm = Literal["node_id", "lives_in", "in", "parens", "colon"]
STRONG_FORMS: frozenset[str] = frozenset({"node_id", "lives_in"})

# The one identifier chain a claim may name: `name`, `Class.method`, `Class::method`, `name()`.
_NAME_RE = re.compile(r"[A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)*(?:\(\))?")
# `path::name`, `path::Class::name[param]` (a pytest node id) and `path:name`: the path ends in a file extension.
_NODE_ID_RE = re.compile(
    r"(?P<path>[\w./@+-]+)(?:::|:)(?P<name>[A-Za-z_]\w*(?:(?:::|\.)[A-Za-z_]\w*)*)(?:\[[^\]\s]*\])?(?:\(\))?"
)
_PARTS_RE = re.compile(r"::|\.")

_LIVES_IN = frozenset(
    {
        "lives in",
        "live in",
        "defined in",
        "is defined in",
        "are defined in",
        "declared in",
        "is declared in",
        "are declared in",
    }
)
_LINK_EDGES = "(,:-–— "


def claim_name(text: str) -> str | None:
    """The name a whole code span is: one identifier chain, ``()`` dropped; a file name
    (``config.py``) is not one."""
    stripped = text.strip()
    if not _NAME_RE.fullmatch(stripped) or has_known_extension(stripped):
        return None
    return stripped.removesuffix("()")


def claim_path(text: str) -> str | None:
    """The repository path a whole code span is (a file name, a path or a directory), with no
    line suffix, glob or placeholder; ``./`` is dropped."""
    stripped = text.strip()
    if not stripped or any(char in stripped for char in " \t*?{}<>$|"):
        return None
    written = stripped
    while written.startswith("./"):
        written = written[2:]
    token = split_path_token(stripped)
    return token.path if token is not None and token.path == written else None


def split_node_id(text: str) -> tuple[str, str] | None:
    """``(path, name)`` of a whole code span ``path::name`` or ``path:name`` where the path
    ends in a file extension (``app/main:app`` is an import target, not a file); the name
    keeps its ``::`` and ``.`` parts, and a pytest parameter ``[...]`` is dropped."""
    match = _NODE_ID_RE.fullmatch(text.strip())
    if match is None:
        return None
    path = match.group("path")
    if not has_known_extension(path):
        return None
    return path.removeprefix("./"), match.group("name")


def link_form(between: str) -> ClaimForm | None:
    """How the prose between a name's code span and a path's code span ties them:
    ``lives_in`` for lives in / is defined in / declared in, ``in`` for a bare "in",
    ``parens`` for an opening parenthesis. Anything else (a negation, a modal, another
    verb) is no claim."""
    words = " ".join(between.replace("’", "'").lower().split())
    if words == "(":
        return "parens"
    core = words.strip(_LINK_EDGES)
    if core in _LIVES_IN:
        return "lives_in"
    return "in" if core == "in" else None


def link_words(between: str) -> str:
    return " ".join(between.lower().split()).strip(_LINK_EDGES)


def last_identifier(name: str) -> str:
    return _PARTS_RE.split(name)[-1]


def qualifiers(name: str) -> list[str]:
    return _PARTS_RE.split(name)[:-1]


# ── Cues that a sentence is no claim of where a name lives now ───────────

_NEGATIONS = frozenset({"not", "no", "never", "nor", "without", "cannot", "neither", "none", "longer", "instead"})
_HISTORY = frozenset(
    {
        "formerly",
        "previously",
        "previous",
        "once",
        "used",
        "before",
        "earlier",
        "old",
        "older",
        "legacy",
        "was",
        "were",
        "been",
        "had",
        "became",
        "moved",
        "moves",
        "renamed",
        "removed",
        "deleted",
        "replaced",
        "deprecated",
        "obsolete",
        "stale",
        "rather",
        "unlike",
        "except",
    }
)
_HYPOTHETICAL = frozenset(
    {
        "if",
        "unless",
        "when",
        "whenever",
        "whether",
        "otherwise",
        "would",
        "could",
        "might",
        "may",
        "should",
        "must",
        "will",
        "shall",
        "maybe",
        "perhaps",
        "eventually",
        "planned",
        "todo",
        "fixme",
        "proposed",
        "future",
        "example",
        "suppose",
        "imagine",
        "say",
        "like",
    }
)
# Another repository, vendored or external code: its files are not this repository's.
_ELSEWHERE = frozenset(
    {
        "repo",
        "repos",
        "repository",
        "repositories",
        "upstream",
        "downstream",
        "fork",
        "forks",
        "submodule",
        "vendored",
        "remote",
        "other",
        "another",
        "elsewhere",
        "external",
        "third-party",
    }
)
_DOUBTS = _NEGATIONS | _HISTORY | _HYPOTHETICAL | _ELSEWHERE
_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_WORD_RE = re.compile(r"[a-z]+(?:['-][a-z]+)*")


def sentence_doubt(sentence: str) -> str | None:
    """The word that makes the sentence something other than a plain statement of where a
    name lives now: a negation (``not``, ``no longer``, ``n't``), a time word (``formerly``,
    ``moved``), a condition or modal (``if``, ``should``, ``e.g.``), a question, or a cue that
    it speaks of another repository (``upstream``, ``fork``, ``vendored``). None for a plain one."""
    text = _CODE_SPAN_RE.sub(" ", sentence.replace("’", "'")).lower()
    if "?" in text:
        return "a question"
    if "e.g" in text or "i.e" in text:
        return "e.g."
    for word in _WORD_RE.findall(text):
        if word in _DOUBTS or word.endswith("n't"):
            return word
    return None


_HISTORY_DIRS = frozenset(
    {
        "adr",
        "adrs",
        "decision",
        "decisions",
        "decision-records",
        "archive",
        "archives",
        "archived",
        "history",
        "historical",
        "rfc",
        "rfcs",
        "proposals",
        "plan",
        "plans",
        "changelog",
        "changes",
        "release-notes",
    }
)
_HISTORY_HEADING_RE = re.compile(
    r"context|background|problem|status|considered options?|\boptions?\b|alternatives?|pros and cons|history|historical"
    r"|changelog|change log|release notes|breaking changes?|migrat|upgrad|renam|remov|deprecat|legacy|superseded"
    r"|roadmap|todo|future|planned|proposal|proposed|non-goals?|example|timeline|incident|post-?mortem",
    re.IGNORECASE,
)


def history_doc(doc: str, headings: Sequence[str]) -> str | None:
    """Why a claim in ``doc`` under ``headings`` may describe what was, or what is planned: the
    doc sits in a decision-record, archive or plan directory, or a heading above the claim names
    a context, a history, a migration or a proposal. None otherwise."""
    for part in doc.lower().split("/")[:-1]:
        if part in _HISTORY_DIRS:
            return f"{part} directory"
    for heading in headings:
        if _HISTORY_HEADING_RE.search(heading):
            return f'the "{heading}" section'
    return None


# ── The proof that a file does not hold a name ───────────────────────────

# A claim is checked in these files only: a Python, TypeScript or JavaScript name a doc points at.
CLAIM_SUFFIXES: tuple[str, ...] = (".py", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_PYTHON_SUFFIXES = (".py", ".pyi")

_PY_OPEN_RE = re.compile(
    r"^[ \t]*from[ \t]+\S+[ \t]+import[ \t]+\(?[ \t]*\*"
    r"|\bdef[ \t]+__getattr__\b|\b(?:globals|locals|vars|exec)[ \t]*\(|\bsetattr[ \t]*\(|\b__dict__\b",
    re.MULTILINE,
)
_JS_OPEN_RE = re.compile(
    r"\bexport[ \t]*\*|\bmodule\.exports[ \t]*=[ \t]*require\b|\bObject\.assign\([ \t]*(?:module\.)?exports\b"
    r"|\bexports[ \t]*\["
)


def is_claim_file(rel: str) -> bool:
    return posixpath.basename(rel).endswith(CLAIM_SUFFIXES)


def holds_word(text: str, name: str) -> bool:
    """Whether ``name`` occurs in ``text`` as a whole word, in code, comments or strings, in this letter case."""
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) is not None


def opens_names(rel: str, text: str) -> str | None:
    """Why the file may have names that do not appear in it as words: a star re-export, a module
    ``__getattr__`` or names set at run time in Python; ``export *`` or a ``require`` re-export in
    JavaScript and TypeScript."""
    pattern = _PY_OPEN_RE if rel.endswith(_PYTHON_SUFFIXES) else _JS_OPEN_RE
    match = pattern.search(text)
    if match is None:
        return None
    return f"{rel} may bind names it does not spell out ({match.group(0).strip()})"


def inherits(rel: str, text: str, parents: Sequence[str]) -> str | None:
    """The first class of ``parents`` (the qualifiers of a claimed name) that the file declares
    with a base class: it may inherit the name without spelling it."""
    for parent in parents:
        name = re.escape(parent)
        if rel.endswith(_PYTHON_SUFFIXES):
            declared = re.search(rf"^[ \t]*class[ \t]+{name}[ \t]*\([ \t\n]*[^)\s]", text, re.MULTILINE)
        else:
            declared = re.search(rf"\bclass[ \t]+{name}\b[^{{;]*\bextends\b", text)
        if declared is not None:
            return f"{parent} has a base class in {rel}, which may supply the name"
    return None


Binding = Literal["defined", "re-exported", "none"]


def python_binding(rel: str, text: str, name: str) -> Binding | None:
    """What the Python file binds ``name`` as, at any depth: ``defined`` (a def, class, assignment,
    parameter, loop, ``with`` or ``except`` target, ``global``, type parameter or attribute store),
    ``re-exported`` (``import x as x``, or ``name`` as a string, as in ``__all__``), else ``none``
    (only imported without an alias of the same name, used, or in a comment). None when the file does
    not parse."""
    try:
        tree = ast.parse(text, filename=rel)
    except PARSE_ERRORS:
        return None
    exported = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler):
            defined = node.name == name
        elif isinstance(node, ast.Name):
            defined = node.id == name and not isinstance(node.ctx, ast.Load)
        elif isinstance(node, ast.Attribute):
            defined = node.attr == name and isinstance(node.ctx, ast.Store)
        elif isinstance(node, ast.arg):
            defined = node.arg == name
        elif isinstance(node, ast.Global | ast.Nonlocal):
            defined = name in node.names
        elif isinstance(node, ast.MatchAs | ast.MatchStar | ast.TypeVar | ast.ParamSpec | ast.TypeVarTuple):
            defined = node.name == name
        elif isinstance(node, ast.MatchMapping):
            defined = node.rest == name
        else:
            defined = False
            if isinstance(node, ast.alias):
                exported = exported or (node.asname == name and node.name == name)
            elif isinstance(node, ast.Constant):
                exported = exported or node.value == name
        if defined:
            return "defined"
    return "re-exported" if exported else "none"
