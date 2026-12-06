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
from typing import Literal, NamedTuple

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
# `accounts.py:L12` and `accounts.py:L12C3` point at a line, not at a name.
_LINE_ANCHOR_RE = re.compile(r"L\d+(?:C\d+)?")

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
    path, name = match.group("path"), match.group("name")
    if not has_known_extension(path) or _LINE_ANCHOR_RE.fullmatch(name):
        return None
    return path.removeprefix("./"), name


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
        "such",
        "instance",
        "sample",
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
        "sibling",
        "siblings",
        "elsewhere",
        "external",
        "third-party",
    }
)
_DOUBTS = _NEGATIONS | _HISTORY | _HYPOTHETICAL | _ELSEWHERE
_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_WORD_RE = re.compile(r"[a-z]+(?:['-][a-z]+)*")


class Prose(NamedTuple):
    """The prose a command or claim sits in: its sentence (or, for a fence, the paragraph before
    it) and the destinations of the links in it."""

    sentence: str
    links: tuple[str, ...] = ()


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


# ── Cues that a sentence is no instruction to run a command here ─────────

_TOOLING_CONDITION_RE = re.compile(
    r"\b(?:if|when|whenever|unless)\b(?:\W+[\w'-]+){0,4}?\W+(?:has|have|had|there is|there's|there are|exists?|available|present"
    r"|uses|installed|provides|defines|ships|contains)\b|\bif any\b|\bwhere (?:available|present)\b"
)
_EXAMPLE_RE = re.compile(r"\bfor (?:example|instance)\b|\be\.g\b|\bsuch as\b|\bsamples?\b")
_NEGATION_RE = re.compile(r"\b(?:do not|never|avoid|instead of|rather than|not)\b|n't\b")
_COMMAND_SPAN_RE = re.compile(r"`[^`]*\b(?:g?make)\b[^`]*`")
_COMMAND_HISTORY_RE = re.compile(r"\bused to\b|\bformerly\b|\bpreviously\b|\bno longer\b|\bold\b")
_PROJECT_NOUN = r"(?:repository|repo|repos|repositories|project|projects|monorepo|checkout|submodule)"
_OTHER_PROJECT_RE = re.compile(
    rf"\b(?:upstream|downstream|sibling|other|another|external|vendored|forks?|forked|remote|third-party)\b(?:[ -][\w'-]+){{0,2}} {_PROJECT_NOUN}\b"
    rf"|\bin the (?P<name>(?:[\w'-]+ ){{1,3}}){_PROJECT_NOUN}\b"
)
_THIS_PROJECT = frozenset({"this", "our", "current", "same", "root", "main", "whole", "entire", "your", "my"})


def command_doubt(sentence: str) -> str | None:
    """The cue that the sentence of a ``make`` command does not tell the reader to run it in this
    repository: a condition on the makefile or the tooling existing (``if the project has a
    Makefile``, ``if any``), an example, a negation before the command (``do not``, ``instead of``),
    another project (``in the infra repository``), a question or the past (``used to``, ``no longer``).
    A condition on anything else (``if tests fail``) and time or obligation words (``before``,
    ``must``, ``always``) do not count. None for a plain instruction."""
    flat = sentence.replace("\u2019", "'")
    if "?" in flat:
        return "a question"
    command = _COMMAND_SPAN_RE.search(flat)
    plain = _CODE_SPAN_RE.sub(" ", flat).lower()
    before = _CODE_SPAN_RE.sub(" ", flat[: command.start()] if command else flat).lower()
    for pattern, text in (
        (_TOOLING_CONDITION_RE, plain),
        (_EXAMPLE_RE, plain),
        (_NEGATION_RE, before),
        (_COMMAND_HISTORY_RE, plain),
    ):
        if (match := pattern.search(text)) is not None:
            return match.group(0)
    for match in _OTHER_PROJECT_RE.finditer(plain):
        owner = (match.group("name") or "").split() if "name" in match.groupdict() else []
        if not owner or not set(owner) <= _THIS_PROJECT:
            return match.group(0)
    return None


_ALTERNATIVES = frozenset({"either", "depending", "depends", "alternatively", "varies"})


def sentence_alternatives(sentence: str, path: str) -> str | None:
    """Why the sentence may not mean ``path`` alone: it names another file in a code span, or
    says the place depends (``either``, ``depending``). None for a sentence with one file."""
    for span in _CODE_SPAN_RE.findall(sentence):
        inner = span[1:-1]
        other = None if split_node_id(inner) is not None else claim_path(inner)
        if other is not None and other != path:
            return f"the sentence also names {other}"
    for word in _WORD_RE.findall(_CODE_SPAN_RE.sub(" ", sentence).lower()):
        if word in _ALTERNATIVES:
            return f"the sentence says {word!r}"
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
#
# A name's absence from a file is proof only when the file is closed: nothing in it can expose
# a name it never spells as a word. The openers below are the constructs that can, per language.

# A claim is checked in these files only: a Python, TypeScript or JavaScript name a doc points at.
CLAIM_SUFFIXES: tuple[str, ...] = (".py", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_PYTHON_SUFFIXES = (".py", ".pyi")

_PY_OPEN_RE = re.compile(
    r"^[ \t]*from[ \t]+\S+[ \t]+import[ \t]+\(?[ \t]*\*"
    r"|\bdef[ \t]+__getattr__\b|\b(?:globals|locals|vars|exec)[ \t]*\(|\bsetattr[ \t]*\(|\b__dict__\b"
    r"|\bsys\.modules[ \t]*\[",
    re.MULTILINE,
)
_JS_OPEN_RE = re.compile(
    r"\bexport[ \t]*\*"
    r"|\bexport[ \t]+default\b"
    r"|\bexport[ \t]*\{[^}]*\bdefault\b"
    r"|\bexport[ \t]*="
    r"|\bexports\.default\b"
    r"|\b(?:module\.)?exports[ \t]*\["
    r"|\bObject\.assign\([ \t]*(?:(?:module\.)?exports\b|[\w.]*\.prototype\b)"
    r"|\bObject\.defineProperty\([ \t]*(?:module\.)?exports[ \t]*,[ \t]*[^\"'\s]"
    r"|\b__export(?:Star)?\b"
    r"|\b(?:globalThis|window|global|self)[ \t]*\["
    r"|\bthis[ \t]*\[|\.prototype[ \t]*\["
    r"|\bnew[ \t]+Proxy\b|\beval[ \t]*\(|\bnew[ \t]+Function\b"
)
# `module.exports = x` and `exports = x`: closed only when `x` is an object literal that gives its names one by one.
_COMMONJS_ASSIGN_RE = re.compile(r"\b(?:module\.)?exports[ \t]*=(?!=)[ \t\n]*")
_COMPUTED_KEY_RE = re.compile(r"(?:^|[,{])\s*\[")
_OBJECT_MEMBERS = frozenset(
    {"constructor", "prototype", "toString", "toJSON", "valueOf", "length", "name", "call", "apply", "bind", "mro"}
)


def is_claim_file(rel: str) -> bool:
    return posixpath.basename(rel).endswith(CLAIM_SUFFIXES)


def holds_word(text: str, name: str) -> bool:
    """Whether ``name`` occurs in ``text`` as a whole word, in code, comments or strings, in this letter case."""
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) is not None


def _literal_object(rest: str) -> bool:
    """Whether ``rest`` starts with an object literal with neither a spread nor a computed key."""
    depth = 0
    for index, char in enumerate(rest):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                body = rest[1:index]
                return "..." not in body and _COMPUTED_KEY_RE.search(body) is None
    return False


def _commonjs_open(text: str) -> str | None:
    for match in _COMMONJS_ASSIGN_RE.finditer(text):
        rest = text[match.end() :]
        if not (rest.startswith("{") and _literal_object(rest)):
            return f"{match.group(0).strip()} {rest[:20].strip()}"
    return None


def opens_names(rel: str, text: str) -> str | None:
    """Why the file may have names that do not appear in it as words.

    Python: a star import, a module ``__getattr__``, names set at run time (``globals()``,
    ``locals()``, ``vars()``, ``exec``, ``setattr``, ``__dict__``) or the module replaced
    (``sys.modules[...]``). JavaScript and TypeScript: ``export *``, ``export default`` (the
    doc's name for it need not be spelled), ``export { x as default }``, ``export =``,
    ``exports.default``, a ``module.exports`` or ``exports`` assignment that is not an object
    literal giving its names one by one (a spread, a computed key, ``require(...)``), a computed
    ``exports[...]``, ``Object.assign`` onto ``exports`` or a prototype, ``Object.defineProperty``
    with a computed name, compiled re-exports (``__exportStar``), a computed property of
    ``globalThis``, ``window``, ``global``, ``self`` or ``this``, a ``Proxy``, ``eval`` and
    ``new Function``."""
    if rel.endswith(_PYTHON_SUFFIXES):
        match = _PY_OPEN_RE.search(text)
        found = match.group(0).strip() if match is not None else None
    else:
        match = _JS_OPEN_RE.search(text)
        found = match.group(0).strip() if match is not None else _commonjs_open(text)
    return None if found is None else f"{rel} may bind names it does not spell out ({found})"


def _runs_call(body: Sequence[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            return True
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        nested = [getattr(stmt, field, None) for field in ("body", "orelse", "finalbody")]
        nested += [handler.body for handler in getattr(stmt, "handlers", ())]
        nested += [case.body for case in getattr(stmt, "cases", ())]
        if any(isinstance(block, list) and _runs_call(block) for block in nested):
            return True
    return False


def calls_at_import(rel: str, text: str) -> str | None:
    """Why a Python module may gain names from a call it makes on import: a top-level expression
    statement that calls something (pytest-bdd's ``scenarios("x.feature")`` creates the test
    functions of its feature files). A module that does not parse counts as one."""
    try:
        tree = ast.parse(text, filename=rel)
    except PARSE_ERRORS:
        return f"{rel} cannot be parsed"
    if _runs_call(tree.body):
        return f"{rel} calls something at import, which may create the test or name"
    return None


def implicit_member(name: str) -> bool:
    """Whether every class or module has the last identifier of ``name`` without spelling it: a
    dunder, or (qualified) a member of every JavaScript object or Python class."""
    last = last_identifier(name)
    return (last.startswith("__") and last.endswith("__")) or (last != name and last in _OBJECT_MEMBERS)


def _plain_class(rel: str, text: str, name: str) -> bool:
    if rel.endswith(_PYTHON_SUFFIXES):
        try:
            tree = ast.parse(text, filename=rel)
        except PARSE_ERRORS:
            return False
        classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == name]
        return bool(classes) and all(not (c.bases or c.keywords or c.decorator_list) for c in classes)
    headers = re.findall(rf"\bclass[ \t]+{re.escape(name)}\b[^{{;]*\{{", text)
    decorated = re.search(r"^[ \t]*@[A-Za-z_]", text, re.MULTILINE) is not None
    return bool(headers) and not decorated and not any(re.search(r"\bextends\b", header) for header in headers)


def qualifier_open(rel: str, text: str, qualifiers_of: Sequence[str]) -> str | None:
    """The first qualifier of a dotted name (``utils`` in ``utils.helper``, ``Version`` in
    ``Version.__le__``) that occurs in the file without being a class the file defines with no base
    class, decorator or ``extends``: an imported module, an alias or a decorated class may supply the
    name without the file spelling it."""
    for qualifier in qualifiers_of:
        if holds_word(text, qualifier) and not _plain_class(rel, text, qualifier):
            return f"{qualifier} in {rel} is not a plain class it defines, so it may supply the name"
    return None
