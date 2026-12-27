"""Markdown → facts with exact 1-based source lines, for the docs check.

Everything structural comes from markdown-it-py tokens (CommonMark plus GFM
tables, the configuration the drift measurement used); no regex reads Markdown
structure. markdown-it gives block tokens a line ``map`` but none to inline
children, so a child's line is found by a forward search with a cursor in its
block's source (see ``_child_lines``). HTML attributes come from the stdlib
``html.parser``.
"""

from __future__ import annotations

import bisect
import re
import threading
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal, NamedTuple, override
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it import __version__ as markdown_it_version
from markdown_it.token import Token

from stack_intel.code_paths import read_bytes_with_digest, split_source_lines
from stack_intel.doc_claims import ClaimForm, claim_name, claim_path, link_form, link_words, split_node_id
from stack_intel.doc_context import (
    HostCue,
    fence_hosts,
    is_local_host,
    prose_hosts_before_method,
    span_host_before_method,
)
from stack_intel.doc_history import NO_MARKS, AdrMarks, adr_marks
from stack_intel.doc_regions import (
    Marker,
    Region,
    RegionProblem,
    find_regions,
    marker_from_html,
    misplaced_marker_lines,
)
from stack_intel.doc_rules import STAGE
from stack_intel.fact_store import NO_STORE, Fact, FactStore
from stack_intel.problems import Problem, diagnostic

Context = Literal["prose", "heading", "table", "code", "fence", "html"]
LinkKind = Literal["link", "image", "autolink", "html_href", "html_src"]

# `doc_refs` parses docs on threads, and two lazy setups in markdown-it-py race
# on first use. A parser compiles its rule chains on first parse, so each
# thread gets its own. mdurl, its URL helper, publishes each lookup list before
# filling it (an IndexError in CI), so one autolink fills both lists here.
_LOCAL = threading.local()


def _parser() -> MarkdownIt:
    parser = getattr(_LOCAL, "parser", None)
    if parser is None:
        parser = _LOCAL.parser = MarkdownIt("commonmark").enable("table")
    return parser


def _vitepress_parser() -> MarkdownIt:
    """The inline syntax of VitePress's markdown-it (its default preset with HTML), stopped before
    the text join, which VitePress replaces with its own.
    """
    parser = getattr(_LOCAL, "vitepress", None)
    if parser is None:
        parser = _LOCAL.vitepress = MarkdownIt("js-default", {"html": True}).disable("text_join")
    return parser


_parser().parse("<https://example.com>")


def html_blocks(text: str) -> list[tuple[int, str]]:
    """``(line, content)`` of each HTML block, without the markers of a list or quote that holds it."""
    return [
        (token.map[0] + 1, token.content) for token in _parser().parse(text) if token.type == "html_block" and token.map
    ]


_HTML_LINK_ATTRS: dict[str, LinkKind] = {"href": "html_href", "src": "html_src"}
_HTML_ANCHOR_ATTRS = frozenset({"id", "name"})
_HTML_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BREAKS = frozenset({"softbreak", "hardbreak"})


@dataclass(frozen=True)
class Heading:
    level: int
    text: str
    slug: str
    line: int


@dataclass(frozen=True)
class Link:
    """``href`` is the destination as markdown-it normalized it (percent-encoded,
    reference-style links already resolved); decode it before using it as a path.
    """

    href: str
    kind: LinkKind
    line: int
    context: Context


@dataclass(frozen=True)
class CodeSpan:
    """``lead``/``trail``: up to three words of prose right before and after
    the span in its inline block, lower case, cut at sentence punctuation and
    at any other code span, image or HTML. ``sentence``: the sentence holding
    the span (other code spans in backticks), at most ``SENTENCE_LIMIT``
    characters around it. ``links_before``: the destination of the link the
    span directly follows (only spaces and light punctuation between), and the
    last link of an earlier cell of the same table row.
    ``headings``: the texts of the enclosing headings, outermost first.
    ``link``: the destination of the link whose text holds the span.
    ``removal_listed``: the sentence opens with ``Delete:`` or ``Removed:`` and holds only code spans
    from there to this one (read on the whole sentence, which ``sentence`` may cut).
    """

    text: str
    line: int
    context: Context
    lead: str = ""
    trail: str = ""
    sentence: str = ""
    headings: tuple[str, ...] = ()
    links_before: tuple[str, ...] = ()
    link: str | None = None
    removal_listed: bool = False


@dataclass(frozen=True)
class FileClaim:
    """A doc saying a name is in a file, in one of the wordings ``doc_claims`` reads:
    ``node_id`` (one span ``path::name`` or ``path:name``), ``lives_in`` (``name`` lives in /
    is defined in / declared in ``path``), and the weaker ``in`` (``name`` in ``path``),
    ``parens`` (``name`` (``path``)) and ``colon`` (``path``: ``name``). ``name`` keeps its
    ``.`` and ``::`` parts; ``text`` is the claim as the doc writes it: the source from the first
    span's opening backtick to the last span's closing one, whitespace runs as one space (a node id
    is its span's content). ``sentence`` and
    ``headings`` are those of the span holding the path (the node id for a ``node_id``);
    ``links_before`` are the links directly before that span and before the one holding the name.
    """

    name: str
    path: str
    line: int
    form: ClaimForm
    text: str
    context: Context
    sentence: str = ""
    headings: tuple[str, ...] = ()
    links_before: tuple[str, ...] = ()


@dataclass(frozen=True)
class Fence:
    """A fenced (``indented=False``) or indented code block. ``line`` is the
    opening fence line, ``content_line`` the line of ``lines[0]``; for an
    indented block both are its first line.
    """

    info: str
    line: int
    content_line: int
    lines: tuple[str, ...]
    indented: bool = False


@dataclass(frozen=True)
class TextRun:
    """Adjacent plain-text children of one block on one line. Code spans, HTML,
    images and line breaks end a run; emphasis and link boundaries do not, so
    ``**GET** /api/x`` reads as one run.
    """

    text: str
    line: int
    context: Context


@dataclass(frozen=True)
class Section:
    """The lines from one heading to the next heading of any level, with the
    heading path (outermost first). ``external_host`` is the host of another
    service the doc is showing requests to here (``Host:`` header, ``curl``
    URL, an absolute URL before a ``METHOD /path``). A ``Host:`` header holds
    to the end of the top-level section holding it, the others to the end of
    their own section and its subsections; a local host ends either.
    """

    headings: tuple[str, ...]
    start_line: int
    end_line: int
    external_host: str | None


@dataclass(frozen=True)
class DocFacts:
    """``anchors`` holds every heading slug plus every HTML ``id``/``name``, and
    the GitHub slug of each raw HTML ``<h1>``–``<h6>`` block's text.
    ``vitepress_anchors`` holds the ids VitePress gives the headings instead,
    as version 1 or 2 slugs them, and the ``{#id}`` attributes of headings, links,
    images and other inline elements and blocks; ``vitepress_doubt`` says why a
    heading's VitePress id may be none of those. ``components``: the page
    renders something whose ids no text shows (a Vue or MDX component, an
    MDX import, a ``<script setup>``, a bound ``:id``, a VitePress include).
    ``line_count`` is the number of source lines, as GitHub's plain view
    numbers them. ``sections`` has one entry per heading, in order. ``adr``:
    what the text says about the doc being a decision record (``doc_history``).
    ``regions`` are the valid generated regions (``doc_regions``) and
    ``region_problems`` the marker problems; the links, code spans, fences and
    text runs inside a region are not collected, since the region's text is
    compared as a whole.
    """

    headings: tuple[Heading, ...]
    anchors: frozenset[str]
    links: tuple[Link, ...]
    code_spans: tuple[CodeSpan, ...]
    fences: tuple[Fence, ...]
    text_runs: tuple[TextRun, ...]
    line_count: int
    sections: tuple[Section, ...] = ()
    file_claims: tuple[FileClaim, ...] = ()
    adr: AdrMarks = NO_MARKS
    regions: tuple[Region, ...] = ()
    region_problems: tuple[RegionProblem, ...] = ()
    vitepress_anchors: frozenset[str] = frozenset()
    vitepress_doubt: str | None = None
    components: bool = False

    def external_host_at(self, line: int) -> str | None:
        index = bisect.bisect_right(self.sections, line, key=lambda section: section.start_line) - 1
        return self.sections[index].external_host if index >= 0 else None


def github_slug(text: str) -> str:
    """GitHub's heading id (github-slugger): lowercase, keep letters, marks,
    numbers, connector punctuation, ``-`` and spaces, then each space becomes
    ``-`` without collapsing, so ``Audit & Analytics`` → ``audit--analytics``.
    """
    kept = [
        ch
        for ch in text.lower()
        if ch in (" ", "-") or unicodedata.category(ch)[0] in "LMN" or unicodedata.category(ch) == "Pc"
    ]
    return "".join(kept).replace(" ", "-")


class Slugger:
    """Duplicate slugs as github-slugger numbers them: a taken slug tries
    ``slug-1``, ``slug-2``, … per original slug until one is free, so a literal
    ``Foo 1`` heading before a second ``Foo`` pushes it to ``foo-2``.
    """

    def __init__(self) -> None:
        self._occurrences: dict[str, int] = {}

    def slug(self, text: str) -> str:
        original = result = github_slug(text)
        while result in self._occurrences:
            self._occurrences[original] += 1
            result = f"{original}-{self._occurrences[original]}"
        self._occurrences[result] = 0
        return result


# @mdit-vue/shared `slugify`, the default of VitePress's markdown.anchor.slugify, as JavaScript reads
# its patterns: `\s` is JavaScript's white space (U+FEFF but not U+0085) and `\d` an ASCII digit.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_VITEPRESS_SPECIAL = re.compile(f"[{_JS_SPACE}~`!@#$%^&*()\\-_+=\\[\\]{{}}|\\\\;:\"'“”‘’<>,.?/]+")
_COMBINING = re.compile("[\u0300-\u036f]")
_CONTROL = re.compile("[\u0000-\u001f]")
# Characters Unicode 16.0 and 17.0 added that lowercase or decompose (DerivedAge.txt, UnicodeData.txt):
# a site built on a Node.js whose ICU predates them slugs them as written. A character this Python
# does not know (category Cn) may be one a newer Node.js maps.
_UNSETTLED = re.compile(
    r"[\u1c89\ua7cb\ua7cc\ua7ce\ua7d2\ua7d4\ua7da\ua7dc\ua7f1\U000105c9\U000105e4\U00010d50-\U00010d65"
    r"\U00011383\U00011385\U0001138e\U00011391\U000113c5\U000113c7\U000113c8\U00016121-\U00016128"
    r"\U00016d68-\U00016d6a\U00016ea0-\U00016eb8\U0001ccd6-\U0001ccf9]"
)


def vitepress_slug(text: str) -> str:
    slug = _CONTROL.sub("", _COMBINING.sub("", unicodedata.normalize("NFKD", text)))
    slug = re.sub("-{2,}", "-", _VITEPRESS_SPECIAL.sub("-", slug)).strip("-")
    return re.sub("^([0-9])", r"_\1", slug).lower()


def _unsettled_slug(text: str) -> bool:
    """Whether the Unicode version of the Node.js that builds the site may change ``text``'s slug."""
    return _UNSETTLED.search(text) is not None or any(unicodedata.category(ch) == "Cn" for ch in text)


# markdown-it-emoji 3's shortcuts.
_EMOJI_SHORTCUTS = (
    ">:(",
    ">:-(",
    ':")',
    ':-")',
    "</3",
    "<\\3",
    ":/",
    ":-/",
    ":'(",
    ":'-(",
    ":,(",
    ":,-(",
    ":(",
    ":-(",
    "<3",
    "]:(",
    "]:-(",
    "o:)",
    "O:)",
    "o:-)",
    "O:-)",
    "0:)",
    "0:-)",
    ":')",
    ":'-)",
    ":,)",
    ":,-)",
    ":'D",
    ":'-D",
    ":,D",
    ":,-D",
    ":*",
    ":-*",
    "x-)",
    "X-)",
    ":|",
    ":-|",
    ":o",
    ":-o",
    ":O",
    ":-O",
    ":@",
    ":-@",
    ":D",
    ":-D",
    ":)",
    ":-)",
    "]:)",
    "]:-)",
    ":,'(",
    ":,'-(",
    ";(",
    ";-(",
    ":P",
    ":-P",
    "8-)",
    "B-)",
    ",:(",
    ",:-(",
    ",:)",
    ",:-)",
    ":s",
    ":-S",
    ":z",
    ":-Z",
    ":$",
    ":-$",
    ";)",
    ";-)",
)

# markdown-it-emoji turns `:name:` and these shortcuts (with no letter or digit beside them) in a
# heading's text into emoji, which VitePress leaves out of the heading's id. Which names it knows
# depends on its version, so a heading that may hold one has an id the check cannot be sure of.
_EMOJI_SHORTCODE = re.compile(r":[a-z0-9_+-]+:")
_EMOJI_SHORTCUT = re.compile(
    r"(?<![^\W_])(?:"
    + "|".join(re.escape(alias) for alias in sorted(_EMOJI_SHORTCUTS, key=len, reverse=True))
    + r")(?![^\W_])"
)


def _restored(token: Token) -> str:
    """A text token as VitePress's text join writes it: an entity as written, an escaped ``&`` as ``&amp;``."""
    if token.info == "entity":
        return token.markup
    return "&amp;" if token.info == "escape" and token.content == "&" else token.content


# markdown-it's white space, where a delimiter run's flanking needs no other test.
_MD_SPACE = frozenset(
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"
)


_DELIMITER_RUN = re.compile(r"\*+|~+|_+")


def _md_punct(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "PS"


def _maybe_cjk(ch: str) -> bool:
    """Whether markdown-it-cjk-friendly may count ``ch`` as CJK: a fullwidth, halfwidth or wide
    character from U+1100 on (an emoji too, which it leaves out), Hangul, an ideographic variation
    selector, or a character this Python does not know.
    """
    code = ord(ch)
    if code < 0x1100:
        return False
    return (
        unicodedata.east_asian_width(ch) in "FHW"
        or 0xE0100 <= code <= 0xE01EF
        or unicodedata.category(ch) == "Cn"
        or "HANGUL" in unicodedata.name(ch, "")
    )


def _emphasis_differs(text: str) -> bool:
    """Whether a ``*``, ``~`` or ``_`` run of ``text`` may open or close emphasis in one VitePress
    and not in the check's parse. VitePress 2's markdown-it-cjk-friendly skips a variation selector
    before any run, and lets a ``*`` or ``~`` run beside a CJK character flank on both sides, which
    changes the reading where punctuation is on one side only (a ``_`` run flanks as markdown-it's
    does); VitePress 1's markdown-it reads a character beyond U+FFFF as two UTF-16 halves, never as
    punctuation or a symbol.
    """
    for run in _DELIMITER_RUN.finditer(text):
        start, pos = run.span()
        last = text[start - 1] if start else " "
        after = text[pos] if pos < len(text) else " "
        if "\ufe00" <= last <= "\ufe0e":
            return True
        if last in _MD_SPACE or after in _MD_SPACE:
            continue
        if any(ord(ch) > 0xFFFF and _md_punct(ch) for ch in (last, after)):
            return True
        if run[0][0] == "_":
            continue
        if (_maybe_cjk(last) or _maybe_cjk(after)) and _md_punct(last) != _md_punct(after):
            return True
    return False


def _recoded_url(word: str) -> bool:
    """Whether ``word`` may be a URL or email markdown-it's linkify links with text it decodes
    (``%41``, an ``xn--`` host), which the check does not link.
    """
    lowered = word.lower()
    return ("%" in word or "xn--" in lowered) and any(mark in lowered for mark in ("://", "www.", "@"))


def _quoted_attrs(text: str) -> bool:
    """Whether a quote follows a ``{`` in ``text``: VitePress 2 skips a ``}`` inside quotes in an
    attribute block, and VitePress 1 does not.
    """
    start = text.find("{")
    return start >= 0 and any(quote in text[start:] for quote in "\"'")


def _ends_element(token: Token) -> bool:
    """Whether an attribute block right after ``token`` is the attributes plugin's: after an image,
    a code span or the end of a link or emphasis.
    """
    return token.type in ("image", "code_inline") or token.nesting == -1


def _leading_attrs_end(text: str) -> int:
    """Where an attribute block at the start of ``text`` ends, as markdown-it-attrs finds one (a ``}``
    from the third character on, not doubled, with a name after ``#`` or ``.``); 0 without one.
    """
    end = text.find("}", 2) if text.startswith("{") else -1
    if end < 0 or text[end + 1 : end + 2] == "}" or (text[1] in "#." and end < 3):
        return 0
    return end + 1


def _leading_attrs(text: str) -> tuple[int, int]:
    """``(end, count)`` of the attribute blocks in a row at the start of ``text``."""
    end = count = 0
    while step := _leading_attrs_end(text[end:]):
        end += step
        count += 1
    return end, count


def vitepress_titles(children: Sequence[Token], *, cut: bool) -> tuple[str, str, int]:
    """The text VitePress 1 and VitePress 2 slug a heading from, given its inline tokens before
    any text join, and how many attribute blocks it holds right after a link, image, code span or
    emphasis, which ``cut`` leaves out. VitePress joins runs of text, writing each entity as it is
    written unless it stands alone; version 1 then reads the text and code spans, version 2
    everything but inline HTML (an image's alt text too). Its two attribute plugins do not cut the
    same blocks, so a caller reads a heading both ways.
    """
    parts: list[tuple[str, str]] = []
    run: list[Token] = []
    start = blocks = 0
    for index, child in enumerate([*children, None]):
        if child is not None and child.type in ("text", "text_special"):
            if not run:
                start = 0
                if index > 0 and _ends_element(children[index - 1]) and child.type == "text":
                    end, count = _leading_attrs(child.content)
                    blocks += count
                    start = end if cut else 0
            run.append(child)
            continue
        if run:
            joined = run[0].content if len(run) == 1 else "".join(_restored(t) for t in run)
            parts.append(("text", joined[start:]))
            run.clear()
        if child is not None:
            parts.append((child.type, child.content))
    first = "".join(content for kind, content in parts if kind in ("text", "code_inline"))
    second = "".join(content for kind, content in parts if kind != "html_inline")
    return first, second, blocks


class VitePressSlugger:
    """Heading ids as @mdit/plugin-anchor assigns them on one page.

    A ``{#id}`` attribute is taken as written, a taken slug becomes ``slug-1``, ``slug-2``, …
    """

    def __init__(self) -> None:
        self.taken: set[str] = set()
        self._next: dict[str, int] = {}

    def add(self, text: str, custom: str | None) -> str:
        found = custom
        if found is None:
            slug = found = vitepress_slug(text)
            if slug in self.taken:
                index = self._next.get(slug, 1)
                while f"{slug}-{index}" in self.taken:
                    index += 1
                self._next[slug] = index + 1
                found = f"{slug}-{index}"
        self.taken.add(found)
        return found


# A trailing attribute block of a heading (`## Title {#id .class}`), as @mdit/plugin-attrs reads it.
_ATTR_ID = re.compile(r"(?:^|\s)#([^\s{}]+)")


def _trailing_attrs(text: str) -> tuple[int, str] | None:
    """``(start, inside)`` of a ``{...}`` block that ends ``text`` but for white space, ``start``
    taking the white space before it; None without one. String methods, not a regex: a regex that
    lets white space run before and after the block takes quadratic time on a long run of it.
    """
    stripped = text.rstrip()
    if not stripped.endswith("}"):
        return None
    start = stripped.rfind("{")
    if start < 0 or "}" in stripped[start + 1 : -1]:
        return None
    return len(stripped[:start].rstrip()), stripped[start + 1 : -1]


def inline_attr_ids(children: Sequence[Token]) -> set[str]:
    """The ``#id`` of each attribute block markdown-it-attrs reads in one inline run: right after an
    image, a code span or the end of a link or emphasis (``[text](url){#id}``), or at the run's end,
    where it names the block (``A paragraph {#id}``).
    """
    curlies: list[str] = []
    for index, child in enumerate(children):
        if child.type != "text":
            continue
        before = children[index - 1] if index else None
        if (
            before is not None
            and (before.type in ("image", "code_inline") or before.nesting == -1)
            and child.content.startswith("{")
            and (end := child.content.find("}")) > 0
        ):
            curlies.append(child.content[1:end])
        if index == len(children) - 1 and (found := _trailing_attrs(child.content)) is not None:
            curlies.append(found[1])
    return {named for curly in curlies for named in _ATTR_ID.findall(curly)}


def heading_attrs(text: str) -> tuple[str, str | None]:
    """``(title, id)``: the heading text without a trailing ``{...}`` block, and its ``#id``."""
    found = _trailing_attrs(text)
    if found is None:
        return text, None
    named = _ATTR_ID.search(found[1])
    return text[: found[0]], named[1] if named is not None else None


# What makes a page render ids no Markdown text shows. VitePress's `<Badge>` and
# `<ClientOnly>` render none of their own.
_IDLESS_COMPONENTS = frozenset({"Badge", "ClientOnly"})
_COMPONENT_TAG = re.compile(r"<([A-Z][\w.]*|[a-z][a-z0-9]*-[\w-]*)(?=[\s/>])")
_RENDERING_HTML = re.compile(r"<script\b[^>]*\bsetup\b|\s(?::|v-bind:)id\s*=|<!--\s*@include:", re.IGNORECASE)
_MODULE_LINE = re.compile(r"(?:import|export)\s")


def renders_components(html: str) -> bool:
    if _RENDERING_HTML.search(html):
        return True
    return any(tag not in _IDLESS_COMPONENTS for tag in _COMPONENT_TAG.findall(html))


def match_anchor(fragment: str, anchors: Iterable[str]) -> bool:
    """Whether a link fragment (without ``#``), URL-decoded, is exactly one of
    ``anchors``. Case counts: how GitHub treats a fragment in another case is
    unverified, and a lenient reading could only hide a broken anchor. An
    empty fragment never matches.
    """
    wanted = unquote(fragment)
    return bool(wanted) and wanted in (anchors if isinstance(anchors, (set, frozenset)) else set(anchors))


class _HtmlScan(HTMLParser):
    """Collects ``href``/``src`` and ``id``/``name`` attribute values with their
    1-based line within the fed snippet. Comments yield nothing.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, LinkKind, int]] = []
        self.anchors: list[str] = []
        # The text of each `<h1>`-`<h6>`, in order; `_heading` collects the open one.
        self.headings: list[str] = []
        self._heading: list[str] | None = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HTML_HEADINGS:
            self._heading = []
        line = self.getpos()[0]
        for name, value in attrs:
            if value is None:
                continue
            kind = _HTML_LINK_ATTRS.get(name)
            if kind is not None:
                self.links.append((value, kind, line))
            if name in _HTML_ANCHOR_ATTRS and value:
                self.anchors.append(value)

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_HEADINGS and self._heading is not None:
            self.headings.append("".join(self._heading))
            self._heading = None

    @override
    def handle_data(self, data: str) -> None:
        if self._heading is not None:
            self._heading.append(data)


def _scan_html(snippet: str) -> _HtmlScan:
    scan = _HtmlScan()
    scan.feed(snippet)
    scan.close()
    return scan


def _code_span_pattern(child: Token) -> re.Pattern[str]:
    """Locates an already-parsed code span in its block's source. markdown-it
    turns a newline inside a code span into a space and strips one padding
    space, so the content's words are matched with any whitespace between them.
    """
    fence = re.escape(child.markup or "`")
    words = r"\s+".join(re.escape(word) for word in child.content.split())
    return re.compile(rf"{fence}\s*{words}\s*{fence}")


def _child_lines(block: Token, children: Sequence[Token]) -> list[int]:
    """1-based line of each inline child.

    Line breaks would be enough if every newline in the source became a
    ``softbreak``/``hardbreak``, but a multi-line code span's newline turns into
    a space, which shifts every later child. So each child is located by a
    forward search from a cursor in the block's source: breaks find the next
    newline, text, HTML and code spans find themselves, and anything else
    (link and emphasis markers) sits at the cursor. A child whose source form
    differs from its content (an escape, an entity) is not found and leaves
    the cursor where it was; the next found child corrects it.
    """
    base = block.map[0] + 1 if block.map else 1
    source = block.content
    if "\n" not in source:
        return [base] * len(children)
    lines: list[int] = []
    cursor = 0
    last_pos = 0
    line = base
    for child in children:
        pos = cursor
        if child.type in _BREAKS:
            found = source.find("\n", cursor)
            if found >= 0:
                pos, cursor = found, found + 1
        elif child.type == "code_inline":
            match = _code_span_pattern(child).search(source, cursor)
            if match is not None:
                pos, cursor = match.start(), match.end()
        elif child.type in ("text", "html_inline") and child.content:
            found = source.find(child.content, cursor)
            if found >= 0:
                pos, cursor = found, found + len(child.content)
        line += source.count("\n", last_pos, pos)
        last_pos = pos
        lines.append(line)
    return lines


SENTENCE_LIMIT = 300
_CONTEXT_WORDS = 3
_SENTENCE_END_RE = re.compile(r"[.!?](?=\s|$)")
# A sentence also goes on after an abbreviation: "(e.g. `make lint`)" is one sentence.
_SENTENCE_BREAK_RE = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\bcf)(?<!\bvs)(?<!\bviz)[.!?](?=\s|$)", re.IGNORECASE)
_WORD_EDGES = "\"',;:()[]"


class _Piece(NamedTuple):
    kind: Literal["text", "code", "link", "link_end", "stop"]
    text: str


class _SpanContext(NamedTuple):
    lead: str
    trail: str
    sentence: str
    links_before: tuple[str, ...]
    removal_listed: bool


def _flow(children: Sequence[Token]) -> list[tuple[int, _Piece]]:
    """The inline children that carry prose, as ``(child index, piece)``: text
    (a break counts as a space), code spans, link destinations and ends (zero
    width) and the images and HTML that end a run. Emphasis and link markers drop out.
    """
    out: list[tuple[int, _Piece]] = []
    for index, child in enumerate(children):
        kind = child.type
        if kind == "text":
            out.append((index, _Piece("text", child.content)))
        elif kind in _BREAKS:
            out.append((index, _Piece("text", " ")))
        elif kind == "code_inline":
            out.append((index, _Piece("code", child.content)))
        elif kind == "link_open":
            out.append((index, _Piece("link", str(child.attrGet("href") or ""))))
        elif kind == "link_close":
            out.append((index, _Piece("link_end", "")))
        elif kind in ("image", "html_inline"):
            out.append((index, _Piece("stop", "")))
    return out


def _words(text: str) -> list[str]:
    return [word for raw in text.split() if (word := raw.strip(_WORD_EDGES))]


def _sentence_window(sentence: str, start: int, end: int) -> str:
    if len(sentence) <= SENTENCE_LIMIT:
        return sentence
    first = min(max(0, (start + end - SENTENCE_LIMIT) // 2), len(sentence) - SENTENCE_LIMIT)
    return sentence[first : first + SENTENCE_LIMIT]


# A removal label and nothing but other code spans and separators: ``Delete: `a`, `b` and ``. Not
# ``DELETE:``, which names the HTTP method.
_REMOVAL_LIST_RE = re.compile(r"(?:\[[ xX]?\]\s*)?(?:[Rr]emoved?|[Dd]eleted?)\s*:(?:\s|,|\band\b|\bor\b|`[^`]*`)*")


def _span_contexts(flow: Sequence[tuple[int, _Piece]]) -> dict[int, _SpanContext]:
    """The prose around each code span of one inline block (its ``_flow``), by child index."""
    rendered = [
        f"`{piece.text}`" if piece.kind == "code" else piece.text if piece.kind == "text" else "" for _, piece in flow
    ]
    offsets = [0]
    for text in rendered:
        offsets.append(offsets[-1] + len(text))
    full = "".join(rendered)
    ends = [match.end() for match in _SENTENCE_BREAK_RE.finditer(full)]
    out: dict[int, _SpanContext] = {}
    for position, (index, piece) in enumerate(flow):
        if piece.kind != "code":
            continue
        start, end = offsets[position], offsets[position + 1]
        before = bisect.bisect_right(ends, start)
        after = bisect.bisect_left(ends, end + 1)
        first = ends[before - 1] if before else 0
        last = ends[after] if after < len(ends) else len(full)
        sentence = _sentence_window(full[first:last].strip(), start - first, end - first)
        links = _link_just_before(flow, position)
        out[index] = _SpanContext(
            lead=_edge_words(flow, position, -1),
            trail=_edge_words(flow, position, 1),
            sentence=sentence,
            links_before=links,
            removal_listed=_REMOVAL_LIST_RE.fullmatch(full[first:start].strip()) is not None,
        )
    return out


_JOINING = " \t:,-–—("


def _link_just_before(flow: Sequence[tuple[int, _Piece]], position: int) -> tuple[str, ...]:
    """The destination of the link the code span at ``position`` follows
    directly: nothing but spaces and a colon, comma, dash or parenthesis
    stands between the link's text and the span.
    """
    at = position - 1
    while at >= 0 and flow[at][1].kind == "text" and not flow[at][1].text.strip(_JOINING):
        at -= 1
    if at < 0 or flow[at][1].kind != "link_end":
        return ()
    while at >= 0 and flow[at][1].kind != "link":
        at -= 1
    return (flow[at][1].text,) if at >= 0 else ()


def _edge_words(flow: Sequence[tuple[int, _Piece]], position: int, step: int) -> str:
    """The up-to-three words of adjacent text before (``step`` -1) or after (1)
    the code span at ``position``, up to sentence punctuation.
    """
    pieces: list[str] = []
    at = position + step
    while 0 <= at < len(flow):
        piece = flow[at][1]
        if piece.kind in ("code", "stop"):
            break
        if piece.kind == "text":
            pieces.append(piece.text)
        at += step
    text = "".join(pieces if step > 0 else reversed(pieces))
    if step > 0:
        end = _SENTENCE_END_RE.search(text)
        words = _words(text[: end.start()] if end else text)[:_CONTEXT_WORDS]
    else:
        ends = list(_SENTENCE_END_RE.finditer(text))
        words = _words(text[ends[-1].end() :] if ends else text)[-_CONTEXT_WORDS:]
    return " ".join(words).lower()


def _text_at(flow: Sequence[tuple[int, _Piece]], position: int) -> str | None:
    if 0 <= position < len(flow) and flow[position][1].kind == "text":
        return flow[position][1].text
    return None


def _code_at(flow: Sequence[tuple[int, _Piece]], position: int) -> str | None:
    if 0 <= position < len(flow) and flow[position][1].kind == "code":
        return flow[position][1].text
    return None


class _Found(NamedTuple):
    """``partner``: the flow position of the span that holds the name, when that is not the path's own."""

    name: str
    path: str
    form: ClaimForm
    text: str
    partner: int | None = None


def _code_extents(source: str, children: Sequence[Token]) -> dict[int, tuple[int, int]]:
    """Where each code span child sits in its block's source, as ``(start, end)``, searched forward
    like ``_child_lines``; a span that is not found has no entry.
    """
    out: dict[int, tuple[int, int]] = {}
    cursor = 0
    for index, child in enumerate(children):
        if child.type == "code_inline":
            match = _code_span_pattern(child).search(source, cursor)
            if match is not None:
                out[index] = match.start(), match.end()
                cursor = match.end()
        elif child.type in ("text", "html_inline") and child.content:
            found = source.find(child.content, cursor)
            if found >= 0:
                cursor = found + len(child.content)
    return out


def _claims_at(flow: Sequence[tuple[int, _Piece]], position: int) -> list[_Found]:
    """The file claims the code span at ``position`` takes part in. A claim joins a name's span and
    a path's span with nothing but plain text between them (no link, image or HTML), so a name
    inside a link or a path in another cell is no claim.
    """
    span = flow[position][1].text
    if (node := split_node_id(span)) is not None:
        return [_Found(node[1], node[0], "node_id", span.strip())]
    path = claim_path(span)
    if path is None:
        return []
    found: list[_Found] = []
    between, name = _text_at(flow, position - 1), _code_at(flow, position - 2)
    if (
        between is not None
        and name is not None
        and (before := claim_name(name)) is not None
        and (form := link_form(between)) is not None
    ):
        text = f"{before} ({path})" if form == "parens" else f"{before} {link_words(between)} {path}"
        found.append(_Found(before, path, form, text, position - 2))
    colon, after = _text_at(flow, position + 1), _code_at(flow, position + 2)
    if colon is not None and after is not None and colon.strip() == ":" and (named := claim_name(after)) is not None:
        found.append(_Found(named, path, "colon", f"{path}: {named}", position + 2))
    return found


class _Collector:
    def __init__(self, env: dict[str, object] | None = None) -> None:
        self.env = env if env is not None else {}
        self.headings: list[Heading] = []
        self.anchors: set[str] = set()
        self.links: list[Link] = []
        self.code_spans: list[CodeSpan] = []
        self.file_claims: list[FileClaim] = []
        self.fences: list[Fence] = []
        self.text_runs: list[TextRun] = []
        self.slugger = Slugger()
        self.vitepress = tuple(VitePressSlugger() for _ in range(4))
        self.vitepress_ids: set[str] = set()
        self.vitepress_doubt: str | None = None
        self.components = False
        self.path: tuple[str, ...] = ()
        self._levels: list[tuple[int, str]] = []
        self.section_paths: list[tuple[str, ...]] = []
        self.section_tops: list[int] = []
        self.host_cues: list[tuple[int, HostCue]] = []
        self.row_links: list[str] = []
        self.markers: list[Marker] = []
        self.misplaced: list[int] = []

    def html(self, snippet: str, first_line: int, *, block: bool = False) -> None:
        scan = _scan_html(snippet)
        for href, kind, line in scan.links:
            self.links.append(Link(href, kind, first_line + line - 1, "html"))
        self.anchors.update(scan.anchors)
        self.components = self.components or renders_components(snippet)
        if block:
            # GitHub gives a raw HTML heading the id of its text, numbered with the Markdown headings.
            self.anchors.update(self.slugger.slug(text) for text in scan.headings)

    def inline(self, block: Token, context: Context) -> None:
        children = block.children or []
        lines = _child_lines(block, children)
        flow = _flow(children)
        contexts = _span_contexts(flow)
        row_links = tuple(self.row_links) if context == "table" else ()
        extents: dict[int, tuple[int, int]] | None = None
        for position, (index, piece) in enumerate(flow):
            if piece.kind != "code":
                continue
            around = contexts[index]
            for found in _claims_at(flow, position):
                links = around.links_before
                text = found.text
                if found.partner is not None:
                    links = (*links, *contexts[flow[found.partner][0]].links_before)
                    extents = _code_extents(block.content, children) if extents is None else extents
                    first, last = sorted((index, flow[found.partner][0]))
                    if first in extents and last in extents:
                        written = block.content[extents[first][0] : extents[last][1]]
                        text = " ".join(written.split())
                self.file_claims.append(
                    FileClaim(
                        found.name,
                        found.path,
                        lines[index],
                        found.form,
                        text,
                        context,
                        around.sentence,
                        self.path,
                        links,
                    )
                )
        run: list[str] = []
        run_line = 0
        open_link: str | None = None

        def flush() -> None:
            if run and "".join(run).strip():
                text = "".join(run)
                self.text_runs.append(TextRun(text, run_line, context))
                self.host_cues.extend(
                    (run_line, HostCue(host, whole_top_section=False)) for host in prose_hosts_before_method(text)
                )
            run.clear()

        for index, (child, line) in enumerate(zip(children, lines, strict=True)):
            kind = child.type
            if kind == "text":
                if run and line != run_line:
                    flush()
                if not run:
                    run_line = line
                run.append(child.content)
                continue
            if kind in ("link_open", "link_close", "strong_open", "strong_close", "em_open", "em_close"):
                if kind == "link_open":
                    link_kind: LinkKind = "autolink" if child.markup == "autolink" else "link"
                    href = str(child.attrGet("href") or "")
                    self.links.append(Link(href, link_kind, line, context))
                    open_link = href
                    if context == "table":
                        self.row_links.append(href)
                elif kind == "link_close":
                    open_link = None
                continue
            flush()
            if kind == "code_inline":
                around = contexts[index]
                self.code_spans.append(
                    CodeSpan(
                        child.content,
                        line,
                        context,
                        lead=around.lead,
                        trail=around.trail,
                        sentence=around.sentence,
                        headings=self.path,
                        links_before=(*row_links[-1:], *around.links_before),
                        link=open_link,
                        removal_listed=around.removal_listed,
                    )
                )
                self.host_cues.extend(
                    (line, HostCue(host, whole_top_section=False))
                    for host in span_host_before_method(around.lead, child.content)
                )
            elif kind == "image":
                self.links.append(Link(str(child.attrGet("src") or ""), "image", line, context))
            elif kind == "html_inline":
                self.html(child.content, line)
        flush()
        self.vitepress_ids.update(inline_attr_ids(children))

    def heading(self, block: Token, level: int) -> None:
        line = block.map[0] + 1 if block.map else 1
        # GitHub slugs the heading's rendered text: text and code spans count,
        # emphasis markers and HTML tags drop out, and image alt text is not
        # part of it (scope docs have no image in a heading; unverified beyond).
        parts: list[str] = []
        for child in block.children or []:
            if child.type in ("text", "code_inline"):
                parts.append(child.content)
            elif child.type == "softbreak":
                parts.append("\n")
        text = "".join(parts)
        slug = self.slugger.slug(text)
        self.headings.append(Heading(level, text.strip(), slug, line))
        self.anchors.add(slug)
        self.vitepress_heading(block)
        self._levels = [(other, name) for other, name in self._levels if other < level]
        self._levels.append((level, text.strip()))
        self.path = tuple(name for _, name in self._levels)
        self.section_paths.append(self.path)
        self.section_tops.append(self._levels[0][0])

    def vitepress_heading(self, block: Token) -> None:
        (parsed,) = _vitepress_parser().parseInline(block.content, self.env)
        children = parsed.children or []
        *cut_titles, blocks = vitepress_titles(children, cut=True)
        *whole_titles, _ = vitepress_titles(children, cut=False)
        titles = (*cut_titles, *whole_titles)
        for slugger, text in zip(self.vitepress, titles, strict=True):
            title, custom = heading_attrs(text)
            slugger.add(title, custom)
        if self.vitepress_doubt is not None:
            return
        texts = [child.content for child in children if child.type == "text"]
        if any(_EMOJI_SHORTCODE.search(text) or _EMOJI_SHORTCUT.search(text) for text in texts):
            self.vitepress_doubt = "a heading may hold an emoji shortcode, which VitePress leaves out of its id"
        elif "[^" in block.content or "^[" in block.content:
            self.vitepress_doubt = "a heading may hold a footnote, which VitePress 2 leaves out of its id"
        elif any(_recoded_url(word) for text in texts for word in text.split()):
            self.vitepress_doubt = "a heading holds a URL whose text VitePress decodes when it links it"
        elif _emphasis_differs(block.content):
            self.vitepress_doubt = (
                "a heading has emphasis beside CJK text or an emoji, which VitePress reads differently"
            )
        elif (blocks and titles[:2] != titles[2:]) or _quoted_attrs(block.content):
            self.vitepress_doubt = "a heading holds attribute blocks VitePress 1 and 2 may cut differently"
        elif any(_unsettled_slug(title) for title in titles):
            self.vitepress_doubt = "a heading holds a character whose slug depends on the Unicode version"

    def fence_cues(self, info: str, lines: Sequence[str], line: int) -> None:
        self.host_cues.extend((line, cue) for cue in fence_hosts(info, lines))

    def sections(self, line_count: int) -> tuple[Section, ...]:
        starts = [heading.line for heading in self.headings]
        cues: list[list[HostCue]] = [[] for _ in starts]
        for line, cue in self.host_cues:
            index = bisect.bisect_right(starts, line) - 1
            if index >= 0:
                cues[index].append(cue)
        out: list[Section] = []
        # (level of the heading that ends it, host)
        active: tuple[int, str] | None = None
        for index, heading in enumerate(self.headings):
            if active is not None and heading.level <= active[0]:
                active = None
            external = next((cue for cue in cues[index] if not is_local_host(cue.host)), None)
            if external is not None:
                ends_at = self.section_tops[index] if external.whole_top_section else heading.level
                active = (ends_at, external.host)
            elif cues[index]:
                active = None
            end = starts[index + 1] - 1 if index + 1 < len(starts) else line_count
            out.append(Section(self.section_paths[index], heading.line, end, active[1] if active is not None else None))
        return tuple(out)

    def facts(self, line_count: int, lines: Sequence[str], adr: AdrMarks) -> DocFacts:
        regions, region_problems = find_regions(self.markers, lines, self.misplaced)

        def outside[T](items: Iterable[T], line: Callable[[T], int]) -> tuple[T, ...]:
            return tuple(
                item for item in items if not any(region.begin < line(item) < region.end for region in regions)
            )

        return DocFacts(
            headings=tuple(self.headings),
            anchors=frozenset(self.anchors),
            links=outside(self.links, lambda link: link.line),
            code_spans=outside(self.code_spans, lambda span: span.line),
            fences=outside(self.fences, lambda fence: fence.line),
            text_runs=outside(self.text_runs, lambda run: run.line),
            line_count=line_count,
            sections=self.sections(line_count),
            file_claims=tuple(self.file_claims),
            adr=adr,
            regions=regions,
            region_problems=region_problems,
            vitepress_anchors=frozenset(self.vitepress_ids.union(*(slugger.taken for slugger in self.vitepress))),
            vitepress_doubt=self.vitepress_doubt,
            components=self.components,
        )


def _content_lines(content: str) -> tuple[str, ...]:
    # markdown-it has already turned \r\n and \r into \n; splitlines() would
    # also split on form feeds and U+2028 and shift every later line.
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return tuple(lines)


def parse_markdown(text: str) -> DocFacts:
    """Facts of one Markdown document. Raises whatever the parser raises."""
    env: dict[str, object] = {}
    collector = _Collector(env)
    heading_level: int | None = None
    in_cell = False
    for token in _parser().parse(text, env):
        kind = token.type
        if kind == "heading_open":
            heading_level = int(token.tag[1:])
        elif kind == "heading_close":
            heading_level = None
        elif kind == "tr_open":
            collector.row_links.clear()
        elif kind in ("th_open", "td_open"):
            in_cell = True
        elif kind in ("th_close", "td_close"):
            in_cell = False
        elif kind == "inline":
            if heading_level is not None:
                collector.heading(token, heading_level)
                collector.inline(token, "heading")
            elif in_cell:
                collector.inline(token, "table")
            else:
                collector.components = collector.components or bool(_MODULE_LINE.match(token.content))
                collector.inline(token, "prose")
        elif kind in ("fence", "code_block") and token.map:
            fenced = kind == "fence"
            start = token.map[0] + 1
            fence = Fence(
                info=token.info.strip() if fenced else "",
                line=start,
                content_line=start + 1 if fenced else start,
                lines=_content_lines(token.content),
                indented=not fenced,
            )
            collector.fences.append(fence)
            collector.fence_cues(fence.info, fence.lines, start)
        elif kind == "html_block" and token.map:
            line = token.map[0] + 1
            if (marker := marker_from_html(token.content, line, level=token.level)) is not None:
                collector.markers.append(marker)
            else:
                collector.misplaced.extend(misplaced_marker_lines(token.content, line))
                collector.html(token.content, line, block=True)
    lines = split_source_lines(text)
    return collector.facts(len(lines) - (lines[-1] == ""), lines, adr_marks(text))


def decode_markdown(rel: str, data: bytes, *, stage: str = STAGE) -> tuple[str | None, Problem | None]:
    """UTF-8 with a leading BOM dropped, or a ``decode_failed`` diagnostic that
    names the line of the first bad byte.
    """
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError as exc:
        line = data.count(b"\n", 0, exc.start) + 1
        return None, diagnostic("decode_failed", stage=stage, step="decode file", file=rel, line=line, exc=exc)


def doc_facts_from_text(rel: str, text: str, *, stage: str = STAGE) -> tuple[DocFacts | None, Problem | None]:
    """``parse_markdown`` with a parser failure reported as ``parse_failed``:
    RecursionError on deep nesting, html.parser's AssertionError on a malformed
    marked section, or a parser bug is reported for this document instead of
    stopping the whole check.
    """
    try:
        return parse_markdown(text), None
    except Exception as exc:  # noqa: BLE001 - one document must not stop the check
        return None, diagnostic("parse_failed", stage=stage, step="parse file", file=rel, exc=exc)


def doc_facts_from_bytes(rel: str, data: bytes, *, stage: str = STAGE) -> tuple[DocFacts | None, Problem | None]:
    text, problem = decode_markdown(rel, data, stage=stage)
    if text is None:
        return None, problem
    return doc_facts_from_text(rel, text, stage=stage)


# What `read_doc_facts` keeps in a fact store. markdown-it-py is not part of
# this package's digest, so its version is part of the name.
DOC_FACTS = Fact(f"markdown_facts.doc_facts markdown-it-py={markdown_it_version}", DocFacts)


def read_doc_facts(
    path: Path, rel: str, *, stage: str = STAGE, store: FactStore = NO_STORE
) -> tuple[DocFacts | None, str | None, Problem | None]:
    """``(facts, SHA-256 of the bytes read, None)`` or ``(None, digest-or-None,
    problem)``. The digest comes from the same read as the facts, so a cache
    can store them together; it is None only when the read failed
    (``read_failed``), which a caller must not cache.

    With a ``store``, facts read without a problem are kept there under that
    digest and taken from it the next time.
    """
    data, digest, problem = read_bytes_with_digest(path, rel, stage=stage)
    if data is None or digest is None:
        return None, None, problem
    if store is not NO_STORE:
        stored = DOC_FACTS.load(store, digest)
        if stored is not None:
            return stored, digest, None
    facts, problem = doc_facts_from_bytes(rel, data, stage=stage)
    if facts is not None and problem is None:
        DOC_FACTS.save(store, digest, facts)
    return facts, digest, problem
