"""Cues in a doc's prose that a name belongs to another host or another
repository, so the check cannot judge it against this one.

Pure text rules over what ``markdown_facts`` extracted. A cue only ever turns
a verdict into ``not_checked``: it never fails a reference.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Collection, Iterable
from typing import NamedTuple

from stack_intel.doc_rules import ROUTE_METHODS, is_shell_fence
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
    (``<host>``, ``${HOST}``)."""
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
    only for its own section and its subsections."""

    host: str
    whole_top_section: bool


def _hosts(raw: Iterable[str]) -> list[str]:
    return [host for item in raw if (host := normalized_host(item)) is not None]


def fence_hosts(info: str, lines: Iterable[str]) -> list[HostCue]:
    """Hosts a code block names as the server it talks to: the ``Host:`` header
    of an ``http`` block, the URL host of a ``curl`` line in a shell block that
    neither downloads nor pipes into a shell."""
    words = info.split()
    kind = words[0].lower() if words else ""
    if kind == "http":
        headers = [m.group(1) for line in lines if (m := _HOST_HEADER_RE.match(line))]
        return [HostCue(host, True) for host in _hosts(headers)]
    if is_shell_fence(info):
        urls = [
            m.group(1)
            for line in lines
            if _CURL_RE.search(line) and not _INSTALL_CURL_RE.search(line)
            for m in _URL_HOST_RE.finditer(line)
        ]
        return [HostCue(host, False) for host in _hosts(urls)]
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


# A sentence that opens "<name> includes ..." lists what <name> has: `zx includes many builtin utilities: ...`.
_HOLDER_RE = re.compile(r"[\W_]*([A-Za-z][\w.-]*)\s+(?:includes|provides|offers|ships|exposes)\b")
_NOT_NAMES = frozenset(
    "a all also an each every everything he here it it's its now our she that the there these they this those "
    "we which who you".split()
)


def sentence_holder(sentence: str) -> str:
    """The name a sentence opens with when it says that name includes or provides what follows
    (``zx`` in "zx includes `retry()`"); ``""`` for any other sentence, or one that opens with a
    pronoun or determiner."""
    match = _HOLDER_RE.match(sentence)
    if match is None or match.group(1).lower() in _NOT_NAMES:
        return ""
    return match.group(1)


def other_repository(lead: str, links_before: Iterable[str], own: Callable[[], Collection[str]]) -> bool:
    """Whether the sentence places a name in a repository other than this one:
    a link to another repository earlier in it (``own`` reads this repository's
    own remotes, only when a link names a repository), the word ``upstream``, or ``<name>'s repo`` for a name that
    is not ``this`` or ``our``."""
    for href in links_before:
        slug = repository_slug(href)
        if slug is not None and slug not in own():
            return True
    words = lead.split()
    if "upstream" in words:
        return True
    for before, word, following in zip(["", *words], words, words[1:], strict=False):
        owner = word.removesuffix("'s").removesuffix("’s")
        if owner != word and owner not in _OWN_POSSESSIVES and before not in _OWN_POSSESSIVES:
            if following in _REPOSITORY_NOUNS:
                return True
    return False
