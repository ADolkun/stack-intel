"""Cues in a doc's prose that a name belongs to another host, another
repository or the reader's own project, or is an example, a conditional, a
generated or a removed file, so the check cannot judge it against this one.

Pure text rules over what ``markdown_facts`` extracted. A cue only ever turns
a verdict into ``not_checked``: it never fails a reference.
"""

from __future__ import annotations

import ipaddress
import posixpath
import re
from collections.abc import Callable, Collection, Iterable
from typing import NamedTuple

from stack_intel.doc_rules import ROUTE_METHODS, bare_route_mention, is_shell_fence, method_route_mentions
from stack_intel.git_history import repository_slug

_LOCAL_NAMES = frozenset({"localhost"})
_LOCAL_SUFFIXES = (".local", ".localhost", ".test")
_PLACEHOLDER_CHARS = frozenset("<>{}$*")

_HOST_HEADER_RE = re.compile(r"^\s*Host:\s*(\S+)", re.IGNORECASE)
_CURL_RE = re.compile(r"(?<![\w-])curl(?![\w-])")
_URL_HOST_RE = re.compile(r"https?://([^/\s'\"?#]+)", re.IGNORECASE)
_METHODS = "|".join([*ROUTE_METHODS, "WEBSOCKET"])
_METHOD_START_RE = re.compile(rf"(?:{_METHODS})\s+(?:\.\.\.|…)?/")
# An absolute URL, then (after spaces, backticks or light punctuation) a method and a path.
_URL_THEN_METHOD_RE = re.compile(
    rf"https?://([^/\s`'\")\]>]+)[^\s`]*[\s`:,\-–—]*(?:{_METHODS})\s+`?(?:\.\.\.|…)?/", re.IGNORECASE
)
# A curl that downloads or pipes into a shell installs something; its URL is no API the doc shows.
_INSTALL_CURL_RE = re.compile(
    r"\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b|(?<!\S)-[A-Za-z]*[oO](?!\S)|(?<!\S)--(?:output|remote-name)\b"
)
_REPOSITORY_NOUNS = frozenset({"repo", "repository", "project"})
_OWN_POSSESSIVES = frozenset({"this", "our"})


def normalized_host(raw: str) -> str | None:
    """The lower-case host of a ``Host:`` value or URL authority, without
    userinfo, port or brackets; None for an empty or placeholder host
    (``<host>``, ``${HOST}``).
    """
    authority = raw.rsplit("@", 1)[-1]
    if authority.startswith("["):
        host = authority[1:].partition("]")[0]
    elif authority.count(":") == 1:
        host = authority.partition(":")[0]
    else:
        host = authority
    host = host.strip().lower()
    if not host or _PLACEHOLDER_CHARS & set(host):
        return None
    return host


def is_local_host(host: str) -> bool:
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


class HostCue(NamedTuple):
    """``whole_top_section``: the cue holds to the end of the top-level section
    (a ``Host:`` header names the service every later request is for); else
    only for its own section and its subsections.
    """

    host: str
    whole_top_section: bool


def _hosts(raw: Iterable[str]) -> list[str]:
    return [host for item in raw if (host := normalized_host(item)) is not None]


def fence_hosts(info: str, lines: Iterable[str]) -> list[HostCue]:
    """Hosts a code block names as the server it talks to: the ``Host:`` header
    of an ``http`` block, the URL host of a ``curl`` line in a shell block that
    neither downloads nor pipes into a shell.
    """
    words = info.split()
    kind = words[0].lower() if words else ""
    if kind == "http":
        headers = [m.group(1) for line in lines if (m := _HOST_HEADER_RE.match(line))]
        return [HostCue(host, whole_top_section=True) for host in _hosts(headers)]
    if is_shell_fence(info):
        urls = [
            m.group(1)
            for line in lines
            if _CURL_RE.search(line) and not _INSTALL_CURL_RE.search(line)
            for m in _URL_HOST_RE.finditer(line)
        ]
        return [HostCue(host, whole_top_section=False) for host in _hosts(urls)]
    return []


def prose_hosts_before_method(text: str) -> list[str]:
    """Hosts of an absolute URL that stands directly before a ``METHOD /path`` in one run of prose."""
    return _hosts(m.group(1) for m in _URL_THEN_METHOD_RE.finditer(text))


def span_host_before_method(lead: str, text: str) -> list[str]:
    """The host of an absolute URL written just before a code span that opens with ``METHOD /path``."""
    words = lead.split()
    if not words or not _METHOD_START_RE.match(text.lstrip()):
        return []
    match = _URL_HOST_RE.match(words[-1])
    return _hosts([match.group(1)]) if match else []


def other_repository(lead: str, links_before: Iterable[str], own: Callable[[], Collection[str]]) -> bool:
    """Whether the sentence places a name in a repository other than this one:
    a link to another repository earlier in it (``own`` reads this repository's
    own remotes, only when a link names a repository), the word ``upstream``, or ``<name>'s repo`` for a name that
    is not ``this`` or ``our``.
    """
    for href in links_before:
        slug = repository_slug(href)
        if slug is not None and slug not in own():
            return True
    words = lead.split()
    if "upstream" in words:
        return True
    for before, word, following in zip(["", *words], words, words[1:], strict=False):
        owner = word.removesuffix("'s").removesuffix("’s")
        if (
            owner != word
            and owner not in _OWN_POSSESSIVES
            and before not in _OWN_POSSESSIVES
            and following in _REPOSITORY_NOUNS
        ):
            return True
    return False


# Words that make the name right after them an example: "a file like `x`", "such as `x`", "a sample `x`".
_EXAMPLE_LEADS = (("like",), ("such", "as"), ("sample",), ("example",))
# "e.g." and "for example" make the rest of the sentence the example.
_EXAMPLE_SCOPE_RE = re.compile(r"\be\.g\.|\bfor\s+(?:example|instance)\b", re.IGNORECASE)
# Chinese and Korean put the word for "example" next to the name without a space.
_EXAMPLE_NOUNS = ("示例", "例如", "예시", "예를")
_ARTICLES = frozenset({"a", "an", "the"})
_PRESENCE_TRAILS = (("exists",), ("exist",), ("is", "present"), ("is", "found"))
_READER_PROJECT_RE = re.compile(
    r"\byour\b|\bcurrent\s+directory\b|\b(?:a|each|any|every)\s+project\b|\bproject\s+config\b"
    r"|\bthe\s+project\s+directory\b",
    re.IGNORECASE,
)
# The span is the subject of the removal ("`x` was removed", "`x` is gone", "`x` no longer exists") or
# its object ("removed `x`"), with no punctuation between them.
_REMOVED_AFTER_RE = re.compile(
    r"^\s+(?:(?:was|were|is|are|has|have|had|been|got|now|since)\s+)*(?:removed|deleted|renamed|gone|no\s+longer)\b",
    re.IGNORECASE,
)
_REMOVING_BEFORE_RE = re.compile(
    r"\b(?:removed|deleted|renamed|remove|delete|rename|removes|deletes|renames)\s+(?:(?:the|a|an)\s+)?$",
    re.IGNORECASE,
)
# The sentence says there is no such thing: "there is no `x`.", "the former `x`", "`x` does not exist.".
# A bare "no `x`" is left out: it mostly states a rule ("No `x` edits without a migration").
_THERE_IS_NO_RE = re.compile(r"\bthere(?:\s+is|\s+are|['’]s)\s+no(?:\s+longer\s+an?)?\s+$", re.IGNORECASE)
_GONE_ADJECTIVE_RE = re.compile(r"\b(?:former|retired|nonexistent|non-existent)\s+$", re.IGNORECASE)
_DENIED_NOUN = r"(?:\s+(?:layer|directory|folder|file|module|class|script|service|interface|package|component))?"
# What follows the denial must end its clause: "is absent from the wheel" says the repository has it.
_DENIED_END = r"(?=\s*(?:[.;,:()|]|$)|\s+(?:and|since|any\s?more)\b)"
_DENIED_AFTER_RE = re.compile(
    rf"^{_DENIED_NOUN}\s+"
    r"(?:(?:does\s+not|do\s+not|doesn['’]t|don['’]t)\s+(?:yet\s+)?exist|no\s+longer\s+exists?"
    r"|(?:is|are|was|were|has\s+been|have\s+been)\s+(?:now\s+)?(?:retired|gone|absent))"
    rf"(?:\s+yet\b)?{_DENIED_END}",
    re.IGNORECASE,
)
# "There is no `a` and `b` import" and "no `a`, `b` import" name what the clause is about only further on.
_NOTHING_THERE_RE = re.compile(
    rf"^{_DENIED_NOUN}(?=\s*(?:[.;:()|]|,(?!\s*`)|$)|\s+(?:since|any\s?more)\b)", re.IGNORECASE
)
# A condition or a requirement anywhere in the sentence: it does not say the thing is missing.
_CONDITION_RE = re.compile(
    r"\b(?:if|when|once|unless|until|where|whether|in\s+case|make\s+sure|ensure)\b", re.IGNORECASE
)
# "generated by `x`" names the generator, which must exist.
_GENERATOR_FOLLOWERS = frozenset({"by", "from", "using", "with"})
_LIST_SEPARATORS = (",", "and", "or")
_WORD_EDGES = "\"',;:()[]"
_CODE_SPAN_RE = re.compile(r"`[^`]*`")
# The specifier of a JavaScript module import: `import './x'`, `import a from "./x"`, `export * from './x'`,
# `require('./x')`, `import('./x')`. A shell `export NAME='./x'` has no `from`, so it imports nothing.
# Each branch has one unbounded run before its quote, so a long span reads in linear time.
_IMPORT_SPECIFIER_RE = re.compile(
    r"""^\s*import(?:\s+|\b[^'"]*?\bfrom\s*)(['"])([^'"]+)\1"""
    r"""|^\s*export\b[^'"]*?\bfrom\s*(['"])([^'"]+)\3"""
    r"""|\b(?:require|import)\s*\(\s*(['"])([^'"]+)\5"""
)


def _words(text: str) -> list[str]:
    return [word for raw in text.lower().split() if (word := raw.strip(_WORD_EDGES))]


def _ends_with(words: list[str], phrases: Iterable[tuple[str, ...]]) -> bool:
    return any(tuple(words[-len(phrase) :]) == phrase for phrase in phrases)


def _starts_with(words: list[str], phrases: Iterable[tuple[str, ...]]) -> bool:
    return any(tuple(words[: len(phrase)]) == phrase for phrase in phrases)


def _example(before: str, trail: str) -> bool:
    """The prose gives the span as an example. ``before``: the sentence up to the span."""
    if _EXAMPLE_SCOPE_RE.search(_CODE_SPAN_RE.sub(" ", before)):
        return True
    words = _words(before.rsplit("`", 1)[-1])
    while words and words[-1] in _ARTICLES:
        words.pop()
    if _ends_with(words, _EXAMPLE_LEADS):
        return True
    return any(noun in (words[-1:] or [""])[0] or noun in trail for noun in _EXAMPLE_NOUNS)


def _generated_list(before: str) -> bool:
    """The span, or the list of spans it is in, follows the word "generated" (``generated
    manifest files (`a`, `b`)``).
    """
    last = _words(before[: _list_start(before)])[-3:]
    return any(
        word == "generated" and not set(last[at + 1 : at + 2]) & _GENERATOR_FOLLOWERS for at, word in enumerate(last)
    )


def _list_start(text: str) -> int:
    """Where the code spans that end ``text`` start, with their separators (``,``, ``and``, ``or``) and an
    opening parenthesis: ``generated files (`a`, `b`, `` ends its list at ``(``. One backward scan.
    """
    start = at = len(text)
    while True:
        at = _space_before(text, at)
        for separator in _LIST_SEPARATORS:
            if text.endswith(separator, 0, at) and (
                separator == "," or at == len(separator) or not text[at - len(separator) - 1].isalnum()
            ):
                at = _space_before(text, at - len(separator))
                break
        if at == 0 or text[at - 1] != "`":
            break
        opening = text.rfind("`", 0, at - 1)
        if opening < 0:
            break
        start = at = opening
    head = _space_before(text, start)
    return head - 1 if head and text[head - 1] == "(" else start


def _space_before(text: str, at: int) -> int:
    while at and text[at - 1].isspace():
        at -= 1
    return at


def span_doubt(text: str, lead: str, trail: str, sentence: str) -> str | None:
    """Why the prose around a code span makes the path it names something other than a claim
    that this repository has it: an example ("a file like `x`", "e.g. `x`"), a condition
    ("if `x` exists"), a generated file, or a file in the reader's own project ("in your
    repository at `x`", "in a project"). None when it does not. ``lead`` and ``trail`` are
    ``CodeSpan``'s; the span is looked up in ``sentence``, and ``lead`` stands in for the
    sentence before it when it is not there.
    """
    at = sentence.find(f"`{text}`")
    before = sentence[:at] if at >= 0 else lead
    if _example(before, trail):
        return "the sentence gives it as an example"
    if _words(lead)[-1:] == ["if"] and _starts_with(_words(trail), _PRESENCE_TRAILS):
        return "the sentence makes it conditional"
    if _generated_list(before):
        return "the sentence says it is generated"
    if _READER_PROJECT_RE.search(_CODE_SPAN_RE.sub(" ", sentence)):
        return "the sentence places it in the reader's own project"
    return None


def relatively_imported(path: str, sentence: str) -> bool:
    """A JavaScript import in a code span of the sentence, or in the span itself, names ``path`` by a relative
    specifier (``./x`` or ``../x``), as written or without its extension: ``import `./Component.jsx` with
    `import './Component'```. A relative specifier is read from the importing module's directory, not from
    the doc's, so the check cannot place it.
    """
    if not path.startswith(("./", "../")):
        return False
    stem = posixpath.splitext(path)[0]
    for match in _CODE_SPAN_RE.finditer(sentence):
        found = _IMPORT_SPECIFIER_RE.search(match.group(0)[1:-1])
        if found is not None and (found.group(2) or found.group(4) or found.group(6)) in (path, stem):
            return True
    return False


# A route is more often what a sentence says something about ("the limit on `POST /x` was removed",
# "if `GET /x` does not exist") than what is gone, so the cue needs the route as the clause's first words
# and a singular verb that ends it: there is no history to confirm it.
_CLAUSE_START = r"(?:^|[.;]\s)\s*(?:(?:[-*+]|\d+[.)]|#+)\s+)?"
_ROUTE_LEAD = r"(?:(?:the|an?)\s+)?(?:(?:old|former|previous)\s+)?(?:(?:GET|POST|PUT|PATCH|DELETE)\s+)?$"
_ROUTE_SUBJECT_RE = re.compile(_CLAUSE_START + _ROUTE_LEAD, re.IGNORECASE)
_ROUTE_DENIED_RE = re.compile(
    _CLAUSE_START
    + r"(?:(?:we\s+)?(?:have\s+)?(?:removed|deleted|dropped)|there(?:\s+is|['’]s)\s+no(?:\s+longer\s+an?)?)\s+"
    + _ROUTE_LEAD,
    re.IGNORECASE,
)
_ROUTE_NOUN = r"(?:\s+(?:endpoint|route)\b)?"
_CLAUSE_END = r"(?=\s*(?:[.;)|]|$)|\s+(?:since\s|any\s?more\b))"
# "removed in v2." is history; "is not available in v1." says the other versions have the route.
_GONE_IN_VERSION = r"(?=\s+in\s+v?\d+(?:\.\d+)*\s*(?:[.;)|]|$))"
_ROUTE_GONE_RE = re.compile(
    rf"^{_ROUTE_NOUN}\s+"
    r"(?:(?:(?:was|is|has\s+been|had\s+been|got)\s+(?:(?:now|already)\s+)?)?(?:removed|deleted|dropped|gone)"
    rf"(?:{_CLAUSE_END}|{_GONE_IN_VERSION})"
    r"|(?:no\s+longer\s+exists|does\s+not\s+exist|doesn['’]t\s+exist"
    r"|(?:is\s+(?:no\s+longer|not)|isn['’]t)\s+(?:served|available))"
    rf"{_CLAUSE_END}"
    r"|(?:was|is|has\s+been)\s+renamed\s+to\b)",
    re.IGNORECASE,
)
_ROUTE_END_RE = re.compile(rf"^{_ROUTE_NOUN}{_CLAUSE_END}", re.IGNORECASE)


# The route is the subject: "`POST /x` was proposed but never implemented", "(not yet implemented)".
_ROUTE_NOT_BUILT_RE = re.compile(
    rf"^{_ROUTE_NOUN}(?:\s*\(\s*|\s+)"
    r"(?:(?:was|is)\s+(?:proposed|planned)\s*,?\s+but\s+)?"
    r"(?:(?:(?:was|is|has)\s+)?(?:never|not)|(?:isn|wasn|hasn)['’]t)\s+(?:yet\s+)?(?:been\s+)?"
    r"(?:implemented|built|added)(?:\s+yet)?"
    rf"{_CLAUSE_END}",
    re.IGNORECASE,
)
# A statement of absence, not the "no such route" of a 404.
_NONE_SUCH_RE = re.compile(
    r"\bthere(?:\s+is|['’]s)\s+no\s+such\s+(?:route|endpoint)\b|\bno\s+such\s+(?:route|endpoint)\s+exists\b",
    re.IGNORECASE,
)
# "it" is the route only where the route is what was proposed: elsewhere it is a flag, a page or a limit.
_FLOATED_RE = re.compile(
    _CLAUSE_START + r"(?:we\s+)?(?:floated|proposed|planned|considered|suggested)\s+$", re.IGNORECASE
)
_NEVER_BUILT_IT_RE = re.compile(
    r"(?:(?:\b(?:nobody|no\s+one)(?:\s+has)?(?:\s+ever)?|\bnever)\s+(?:built|implemented)\s+it"
    r"|\bit\s+(?:was|is|has)\s+(?:never|not)\s+(?:yet\s+)?(?:been\s+)?(?:built|implemented))(?=\s*(?:[.;,)]|$))",
    re.IGNORECASE,
)


def route_gone_cue(sentence: str, written: str) -> bool:
    """The sentence says, each time it writes the route ``written`` (with its backticks in a code span),
    that it is gone, not there or not built; or it names that one route and says no such route exists.
    """
    prose = _CODE_SPAN_RE.sub(" ", sentence)
    at = sentence.find(written)
    floated = at >= 0 and _FLOATED_RE.search(sentence, 0, at) and _NEVER_BUILT_IT_RE.search(prose)
    if at >= 0 and (floated or _NONE_SUCH_RE.search(prose)) and not _CONDITION_RE.search(prose):
        paths = sum(bare_route_mention(span[1:-1]) is not None for span in _CODE_SPAN_RE.findall(sentence))
        if len(method_route_mentions(sentence, code=True)) + paths == 1:
            return True
    said = []
    for match in re.finditer(rf"{re.escape(written)}(?![\w/{{-])", sentence):
        before, rest = sentence[: match.start()], sentence[match.end() :]
        subject = _ROUTE_SUBJECT_RE.search(before) is not None
        said.append(
            (subject and (_ROUTE_GONE_RE.match(rest) or _ROUTE_NOT_BUILT_RE.match(rest)) is not None)
            or (_ROUTE_DENIED_RE.search(before) is not None and _ROUTE_END_RE.match(rest) is not None)
        )
    return bool(said) and all(said)


def denial_cue(sentence: str, text: str) -> bool:
    """The sentence says, each time it writes the code span ``text``, that there is no such thing. Unlike a
    removal, that needs no proof from history: the sentence does not claim the repository has it.
    """
    if _CONDITION_RE.search(_CODE_SPAN_RE.sub(" ", sentence)):
        return False
    said = []
    for match in re.finditer(re.escape(f"`{text}`"), sentence):
        before, rest = sentence[: match.start()], sentence[match.end() :]
        said.append(
            _GONE_ADJECTIVE_RE.search(before) is not None
            or _DENIED_AFTER_RE.match(rest) is not None
            or (_THERE_IS_NO_RE.search(before) is not None and _NOTHING_THERE_RE.match(rest) is not None)
        )
    return bool(said) and all(said)


_CREATE_BEFORE_RE = re.compile(_CLAUSE_START + r"(?:create|touch)\s+$", re.IGNORECASE)
_CREATE_PURPOSE_RE = re.compile(r"\s+to\s+[a-z]")
# "To mute the alerts, touch `x/SNOOZE`.": the purpose first, and nothing after the path.
_CREATE_AFTER_PURPOSE_RE = re.compile(_CLAUSE_START + r"to\s+[a-z][^.;,`]*,\s*(?:create|touch)\s+$", re.IGNORECASE)
_CREATE_END_RE = re.compile(r"\s*(?:[.;)]|$)")


def creation_cue(sentence: str, text: str) -> bool:
    """The sentence has the reader make the code span ``text`` to get an effect ("Create `x/PAUSE` to
    pause", "To pause, touch `x/PAUSE`"), so it need not be there.
    """
    said = [
        (
            _CREATE_BEFORE_RE.search(sentence, 0, match.start()) is not None
            and _CREATE_PURPOSE_RE.match(sentence, match.end()) is not None
        )
        or (
            _CREATE_AFTER_PURPOSE_RE.search(sentence, 0, match.start()) is not None
            and _CREATE_END_RE.match(sentence, match.end()) is not None
        )
        for match in re.finditer(re.escape(f"`{text}`"), sentence)
    ]
    return bool(said) and all(said)


def removal_cue(sentence: str, text: str) -> bool:
    """The sentence says the code span ``text`` was removed, deleted, renamed or is gone."""
    quoted = f"`{text}`"
    at = sentence.find(quoted)
    while at >= 0:
        if _REMOVED_AFTER_RE.match(sentence[at + len(quoted) :]) or _REMOVING_BEFORE_RE.search(sentence[:at]):
            return True
        at = sentence.find(quoted, at + 1)
    return False
