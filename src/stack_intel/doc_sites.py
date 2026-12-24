"""Documentation sites: the docs a static site generator renders, and how it reads their links.

A repository may publish a directory of its docs as a site, where links and
heading ids follow the generator's rules rather than GitHub's. The site is
found from its config file. VitePress and Astro Starlight are modeled: their
config is read as text, never run, and anything in it the model cannot follow
(a computed ``srcDir``, ``rewrites`` that are not a literal of string pairs,
dynamic routes, Starlight redirects or custom slugs, a custom slugify or
Markdown plugins) is a ``doubt``: a link or anchor that misses under both
readings is then not checked. Docusaurus, MkDocs, mdBook and VuePress are
detected but not modeled, so every miss in their source roots is not checked.

The rules follow the generators' docs: VitePress routing (file-based routes,
``srcDir``, ``rewrites``, dynamic routes, linking between pages), asset
handling (the ``public`` directory) and Markdown (header anchors and
``{#id}``); Starlight's pages and i18n guides (``src/content/docs``, fallback
content), its ``slug`` frontmatter, and Astro's heading ids (github-slugger).
"""

from __future__ import annotations

import bisect
import posixpath
import re
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, NamedTuple

from stack_intel.definition_files import Unreadable
from stack_intel.markdown_facts import github_slug

Generator = Literal["vitepress", "starlight", "docusaurus", "mkdocs", "mdbook", "vuepress"]

GENERATOR_NAMES: Mapping[Generator, str] = MappingProxyType(
    {
        "vitepress": "VitePress",
        "starlight": "Starlight",
        "docusaurus": "Docusaurus",
        "mkdocs": "MkDocs",
        "mdbook": "mdBook",
        "vuepress": "VuePress",
    }
)

_JS = r"(?:js|mjs|cjs|ts|mts|cts)"
_CONFIG_NAMES: tuple[tuple[re.Pattern[str], Generator | None], ...] = (
    (re.compile(rf"(?:^|/)\.vitepress/config\.{_JS}$"), "vitepress"),
    # An Astro project is a Starlight site only when its config imports Starlight.
    (re.compile(rf"(?:^|/)astro\.config\.{_JS}$"), None),
    (re.compile(rf"(?:^|/)docusaurus\.config\.{_JS}$"), "docusaurus"),
    (re.compile(r"(?:^|/)mkdocs\.ya?ml$"), "mkdocs"),
    (re.compile(r"(?:^|/)book\.toml$"), "mdbook"),
    (re.compile(rf"(?:^|/)\.vuepress/config\.{_JS}$"), "vuepress"),
)


def site_config_files(tracked: Iterable[str]) -> list[str]:
    """The tracked files that may configure a docs site, sorted."""
    return sorted(rel for rel in tracked if any(pattern.search(rel) for pattern, _ in _CONFIG_NAMES))


def project_dir(config_rel: str, generator: Generator | None) -> str:
    """The directory a site config belongs to: above the config's directory for VitePress and VuePress, whose
    config sits in ``.vitepress`` or ``.vuepress``. With no ``generator`` (a config that cannot be read), above
    a directory of that name.
    """
    directory = posixpath.dirname(config_rel)
    if generator is None:
        above = posixpath.basename(directory) in (".vitepress", ".vuepress")
    else:
        above = generator in ("vitepress", "vuepress")
    return posixpath.dirname(directory) if above else directory


@dataclass(frozen=True)
class SiteConfig:
    """What one config file says, read as text. ``source``: the source root
    relative to the project directory (``None``: the config sets one the check
    cannot read). ``rewrites``: VitePress's ``(from, to)`` patterns, in order.
    """

    generator: Generator | None
    source: str | None = ""
    rewrites: tuple[tuple[str, str], ...] = ()
    link_doubt: str | None = None
    anchor_doubt: str | None = None
    # Starlight: the locale directories (`root` excluded), and whether a `root` locale holds the default content.
    locales: frozenset[str] = frozenset()
    root_locale: bool = False
    default_locale: str | None = None
    # VitePress `srcExclude` globs, relative to the source root.
    excluded: tuple[str, ...] = ()
    # An unmodeled generator's content directories under the source root (`""`: all of it).
    content: tuple[str, ...] = ("",)


NOT_A_SITE = SiteConfig(None)


# ── Reading a config without running it ──────────────────────────────────


def _strip_js_comments(text: str) -> str:
    """``text`` with ``//`` and ``/* */`` comments blanked, string literals kept."""
    out: list[str] = []
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if char in "'\"`":
            end = index + 1
            while end < size and text[end] != char:
                end += 2 if text[end] == "\\" else 1
            out.append(text[index : end + 1])
            index = end + 1
        elif text.startswith("//", index):
            end = text.find("\n", index)
            index = size if end < 0 else end
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = size if end < 0 else end + 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


_STRING = r"""(?:'([^'\\\n]*)'|"([^"\\\n]*)")"""
_STRING_RE = re.compile(_STRING)
_PAIR_RE = re.compile(rf"\s*{_STRING}\s*:\s*{_STRING}\s*,?")
_KEY = r"(?<![\w$.]){}(?![\w$])"


def _sets(code: str, *keys: str) -> bool:
    """Whether ``code`` sets one of ``keys`` as an option or a method."""
    return any(re.search(rf"(?<![\w$.\-]){key}\s*[:(]", code) for key in keys)


def _string_option(code: str, key: str) -> tuple[bool, str | None]:
    """``(present, value)``: whether ``key`` occurs at all, and its value when
    every occurrence is ``key: 'literal'`` with the same literal.
    """
    occurrences = list(re.finditer(_KEY.format(re.escape(key)), code))
    if not occurrences:
        return False, None
    values = set()
    for found in occurrences:
        literal = re.compile(rf"\s*:\s*{_STRING}").match(code, found.end())
        if literal is None:
            return True, None
        values.add(literal[1] if literal[1] is not None else literal[2])
    return True, values.pop() if len(values) == 1 else None


_PARAM = re.compile(r":([A-Za-z_]\w*)\*?")
_LITERAL_SEGMENT = re.compile(r"[^:*?+(){}\[\]\\]+")


def _pattern_params(pattern: str) -> list[str] | None:
    """The parameter names of a rewrite pattern of literal segments and ``:name`` (one segment) or
    ``:name*`` (any) parameters, in order; None for any other pattern.
    """
    names: list[str] = []
    for segment in pattern.split("/"):
        if (param := _PARAM.fullmatch(segment)) is not None:
            names.append(param[1])
        elif not _LITERAL_SEGMENT.fullmatch(segment):
            return None
    return names


# Two `:name*` parameters, or many parameters, make matching one path backtrack exponentially.
_MAX_REWRITE_PARAMS = 8


def _modeled_rewrite(source: str, target: str) -> bool:
    """A rule whose source names each parameter once, at most ``_MAX_REWRITE_PARAMS`` of them and at
    most one ``:name*``, and whose target names only those.
    """
    sources, targets = _pattern_params(source), _pattern_params(target)
    if sources is None or targets is None:
        return False
    repeating = sum(segment.startswith(":") and segment.endswith("*") for segment in source.split("/"))
    return (
        len(set(sources)) == len(sources)
        and len(sources) <= _MAX_REWRITE_PARAMS
        and repeating <= 1
        and set(targets) <= set(sources)
    )


def _rewrites(code: str) -> tuple[tuple[tuple[str, str], ...], str | None]:
    """VitePress's ``rewrites``: the literal pairs, or a doubt."""
    occurrences = list(re.finditer(_KEY.format("rewrites"), code))
    if not occurrences:
        return (), None
    unread = "the site's rewrites are not a literal of string pairs"
    if len(occurrences) > 1:
        return (), unread
    opening = re.compile(r"\s*:\s*\{").match(code, occurrences[0].end())
    if opening is None:
        return (), unread
    pairs: list[tuple[str, str]] = []
    at = opening.end()
    while (pair := _PAIR_RE.match(code, at)) is not None:
        source = pair[1] if pair[1] is not None else pair[2]
        target = pair[3] if pair[3] is not None else pair[4]
        pairs.append((source, target))
        at = pair.end()
    if not re.compile(r"\s*\}").match(code, at):
        return (), unread
    if not all(_modeled_rewrite(source, target) for source, target in pairs):
        return (), "a rewrite pattern uses more than :name parameters"
    return tuple(pairs), None


def _skip(code: str, index: int, end: int) -> int:
    """The index of the last character of the string literal opening at ``code[index]``."""
    quote, index = code[index], index + 1
    while index < end and code[index] != quote:
        index += 2 if code[index] == "\\" else 1
    return index


def _value_end(code: str, index: int, end: int) -> int:
    """The index of the ``,`` or closing bracket that ends the value starting at ``index``
    (``end`` when nothing does before it).
    """
    depth = 0
    while index < end:
        char = code[index]
        if char in "'\"`":
            index = _skip(code, index, end)
        elif char in "{[(":
            depth += 1
        elif char in "}])":
            if depth == 0:
                return index
            depth -= 1
        elif char == "," and depth == 0:
            return index
        index += 1
    return end


_OBJECT_KEY = re.compile(rf"\s*(?:([A-Za-z_$][\w$]*)|{_STRING})\s*:")


def _object_keys(code: str, key: str) -> frozenset[str] | None:
    """The keys of the one object literal ``key`` is set to (``key: {...}`` or ``key = {...}``), or None
    when there is not exactly one, or it holds anything but ``key: value`` entries.
    """
    openings = [found.end() for found in re.finditer(rf"(?<![\w$.]){key}\s*[:=]\s*\{{", code)]
    if len(openings) != 1:
        return None
    at, keys = openings[0], set()
    while True:
        close = _value_end(code, at, len(code))
        if close < len(code) and code[close] == "}" and not code[at:close].strip():
            return frozenset(keys)
        found = _OBJECT_KEY.match(code, at)
        if found is None:
            return None
        keys.add(next(group for group in found.groups() if group is not None))
        at = _value_end(code, found.end(), len(code))
        if at == len(code):
            return None
        if code[at] == "}":
            return frozenset(keys)
        at += 1


_STRING_ARRAY = re.compile(rf"\s*:\s*\[((?:\s*{_STRING}\s*,?)*)\s*\]")


def _string_array(code: str, key: str) -> tuple[bool, tuple[str, ...] | None]:
    """``(present, values)``: whether ``key`` occurs, and its values when it is one literal array of strings."""
    occurrences = list(re.finditer(_KEY.format(re.escape(key)), code))
    if not occurrences:
        return False, None
    found = _STRING_ARRAY.match(code, occurrences[0].end()) if len(occurrences) == 1 else None
    if found is None:
        return True, None
    return True, tuple(a or b for a, b in _STRING_RE.findall(found[1]))


_GLOB_SPECIAL = re.compile(r"[\[\]{}()!+@\\]")


def glob_pattern(glob: str) -> re.Pattern[str] | None:
    """A glob of ``**``, ``*`` and ``?`` as a pattern over ``/``-separated paths; None for anything richer."""
    if _GLOB_SPECIAL.search(glob):
        return None
    out: list[str] = []
    index = 0
    while index < len(glob):
        if glob.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif glob.startswith("**", index):
            out.append(".*")
            index += 2
        else:
            out.append({"*": "[^/]*", "?": "[^/]"}.get(glob[index], re.escape(glob[index])))
            index += 1
    return re.compile("".join(out))


def _vitepress_config(text: str) -> SiteConfig:
    code = _strip_js_comments(text)
    present, src_dir = _string_option(code, "srcDir")
    rewrites, rewrite_doubt = _rewrites(code)
    link_doubt = rewrite_doubt
    if present and src_dir is None:
        link_doubt = "the site's srcDir is not a string literal"
    elif _sets(code, "extends"):
        link_doubt = "the site's config extends another config"
    exclude_present, excluded = _string_array(code, "srcExclude")
    if exclude_present and (excluded is None or any(glob_pattern(glob) is None for glob in excluded)):
        link_doubt = link_doubt or "the site's srcExclude is not a literal of plain globs"
        excluded = None
    anchor_doubt = None
    if _sets(code, "slugify", "anchor"):
        anchor_doubt = "the site configures its heading anchors"
    elif _sets(code, "attrs"):
        anchor_doubt = "the site configures heading attributes"
    source = None if present and src_dir is None else posixpath.normpath(src_dir or ".")
    return SiteConfig(
        "vitepress",
        "" if source == "." else source,
        rewrites,
        link_doubt,
        anchor_doubt,
        excluded=excluded or (),
    )


_STARLIGHT_IMPORT = re.compile(r"""\bfrom\s*['"]@astrojs/starlight['"]|\bimport\(\s*['"]@astrojs/starlight['"]""")


def _starlight_config(text: str) -> SiteConfig:
    code = _strip_js_comments(text)
    if not _STARLIGHT_IMPORT.search(code):
        return NOT_A_SITE
    present, src_dir = _string_option(code, "srcDir")
    link_doubt = None
    if present and src_dir is None:
        link_doubt = "the site's srcDir is not a string literal"
    elif _sets(code, "redirects"):
        link_doubt = "the site configures redirects"
    anchor_doubt = None
    if _sets(code, "rehypePlugins", "remarkPlugins", "processor"):
        anchor_doubt = "the site adds Markdown plugins, which may set heading ids"
    base = posixpath.normpath(src_dir) if src_dir is not None else "src"
    _, default_locale = _string_option(code, "defaultLocale")
    locales: frozenset[str] = frozenset()
    if re.search(_KEY.format("locales"), code):
        keys = _object_keys(code, "locales")
        if keys is None:
            link_doubt = link_doubt or "the site's locales are not one literal object"
        else:
            locales = keys
    return SiteConfig(
        "starlight",
        None if present and src_dir is None else posixpath.normpath(posixpath.join(base, "content/docs")),
        link_doubt=link_doubt,
        anchor_doubt=anchor_doubt,
        locales=locales - {"root"},
        root_locale="root" in locales,
        default_locale=default_locale,
    )


_MKDOCS_DIR = re.compile(rf"^docs_dir[ \t]*:[ \t]*(?:{_STRING}|([\w./-]+))[ \t]*(?:#.*)?$", re.MULTILINE)
# `i18n/<locale>/docusaurus-plugin-content-*` holds the translations of the others.
_DOCUSAURUS_CONTENT = ("docs", "blog", "src/pages", "versioned_docs", "i18n")
_PATH_KEY = re.compile(r"""(?:[{,]|^)\s*(?:path|'path'|"path")\s*:""", re.MULTILINE)


def _mkdocs_config(text: str) -> SiteConfig:
    if not re.search(r"^docs_dir\b", text, re.MULTILINE):
        return SiteConfig("mkdocs", "docs")
    found = _MKDOCS_DIR.search(text)
    value = next((group for group in found.groups() if group), None) if found is not None else None
    return SiteConfig("mkdocs", value, link_doubt=None if value else "the site's docs_dir is not a literal")


def _mdbook_config(text: str) -> SiteConfig:
    try:
        book = tomllib.loads(text).get("book", {})
    except tomllib.TOMLDecodeError:
        return SiteConfig("mdbook", None, link_doubt="book.toml could not be parsed")
    source = book.get("src", "src") if isinstance(book, dict) else None
    if not isinstance(source, str) or not source:
        return SiteConfig("mdbook", None, link_doubt="the book's src is not a string")
    return SiteConfig("mdbook", source)


def _docusaurus_config(text: str) -> SiteConfig:
    """Docusaurus serves the content directories, which ``path`` options of its plugins may add to."""
    code = _strip_js_comments(text)
    content = list(_DOCUSAURUS_CONTENT)
    for found in _PATH_KEY.finditer(code):
        literal = re.compile(rf"\s*{_STRING}").match(code, found.end())
        if literal is None:
            return SiteConfig("docusaurus", link_doubt="a path option of the site is not a string literal")
        content.append(literal[1] if literal[1] is not None else literal[2])
    return SiteConfig("docusaurus", content=tuple(posixpath.normpath(path) for path in content))


def parse_site_config(rel: str, data: bytes) -> SiteConfig:
    """The site a config file declares; ``NOT_A_SITE`` for an Astro project without Starlight."""
    generator = next(kind for pattern, kind in _CONFIG_NAMES if pattern.search(rel))
    try:
        return _parse_site_config(generator, data.decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001 - one config the check misreads must not stop it
        return SiteConfig(
            generator, None, link_doubt=f"the check could not read the site's config ({type(exc).__name__})"
        )


def _parse_site_config(generator: Generator | None, text: str) -> SiteConfig:
    if generator == "vitepress":
        return _vitepress_config(text)
    if generator is None:
        return _starlight_config(text)
    if generator == "mkdocs":
        return _mkdocs_config(text)
    if generator == "mdbook":
        return _mdbook_config(text)
    if generator == "docusaurus":
        return _docusaurus_config(text)
    # VuePress renders the directory that holds `.vuepress`.
    return SiteConfig(generator)


# ── A site ───────────────────────────────────────────────────────────────


# Starlight's default PageTitle gives every page's h1 `id="_top"` (`PAGE_TITLE_ID`), its skip link's target.
STARLIGHT_ANCHORS = frozenset({"_top"})

_VITEPRESS_PAGES = (".md",)
_STARLIGHT_PAGES = (".md", ".mdx", ".mdoc")


class _Rule(NamedTuple):
    """A compiled rewrite: its pattern, with one positional group per parameter, ``names`` in that order."""

    pattern: re.Pattern[str]
    names: tuple[str, ...]
    target: str


def _compile_rewrite(source: str, target: str) -> _Rule:
    parts: list[str] = []
    names: list[str] = []
    for segment in source.split("/"):
        if segment.startswith(":"):
            names.append(segment[1:].removesuffix("*"))
            parts.append("(.*)" if segment.endswith("*") else "([^/]+)")
        else:
            parts.append(re.escape(segment))
    return _Rule(re.compile("/".join(parts)), tuple(names), target)


def _fill(pattern: str, params: Mapping[str, str | None]) -> str:
    return re.sub(r":(\w+)\*?", lambda name: params.get(name[1]) or "", pattern)


def _rewrite(path: str, rules: Iterable[_Rule]) -> str:
    for rule in rules:
        found = rule.pattern.fullmatch(path)
        if found is not None:
            return _fill(rule.target, dict(zip(rule.names, found.groups(), strict=True)))
    return path


def _starlight_slug(path: str) -> str:
    """A content file's page slug: each segment slugged as Astro does, without the extension and ``index``."""
    stem = path.rsplit(".", 1)[0]
    segments = [github_slug(segment) for segment in stem.split("/")]
    if segments and segments[-1] == "index":
        segments.pop()
    return "/".join(segments)


def _under(path: str, root: str) -> str | None:
    """``path`` relative to the directory ``root`` (``""`` is the repository root), or None."""
    if not root:
        return path
    return path[len(root) + 1 :] if path.startswith(root + "/") else None


@dataclass(frozen=True)
class SiteHit:
    """Where a link lands on the site: a page (``page``) or another file."""

    path: str
    page: bool


@dataclass(frozen=True)
class Site:
    """One docs site. ``root`` is its source root, ``public`` its public
    directory. ``routes`` maps each page's route (VitePress: its path after
    ``rewrites``; Starlight: its slug) to the page, ``route_of`` the reverse.
    ``content``: the directories under ``root`` an unmodeled generator renders.
    """

    generator: Generator
    config: str
    root: str
    public: str | None = None
    routes: Mapping[str, str] = field(default_factory=dict)
    route_of: Mapping[str, str] = field(default_factory=dict)
    link_doubt: str | None = None
    anchor_doubt: str | None = None
    locales: frozenset[str] = frozenset()
    default_locales: tuple[str, ...] = ()
    content: tuple[str, ...] = ("",)
    # False when the config hides where the pages are (a computed srcDir).
    readable: bool = True

    @property
    def name(self) -> str:
        return GENERATOR_NAMES[self.generator]

    @property
    def modeled(self) -> bool:
        return self.generator in ("vitepress", "starlight") and self.readable

    def renders(self, doc: str) -> bool:
        """Whether ``doc`` is one of this site's pages (a modeled site) or in its content directories (any other)."""
        if self.modeled:
            return doc in self.route_of
        rel = _under(doc, self.root)
        if rel is None or (self.generator == "docusaurus" and "/" not in rel):
            return False
        return any(not directory or rel.startswith(directory + "/") for directory in self.content)

    def resolve(self, doc: str, path: str, files: Collection[str]) -> SiteHit | None:
        """Where the link ``path`` (decoded, without query and fragment) on page ``doc`` lands, or None."""
        if self.generator == "vitepress":
            return self._vitepress(doc, path, files)
        return self._starlight(doc, path, files)

    def _join(self, base: str, path: str) -> str | None:
        joined = posixpath.normpath(posixpath.join(base, path))
        if joined == ".":
            return ""
        return None if joined == ".." or joined.startswith("../") else joined

    def _vitepress(self, doc: str, path: str, files: Collection[str]) -> SiteHit | None:
        absolute = path.startswith("/")
        rel = self._join("" if absolute else posixpath.dirname(self.route_of[doc]), path.lstrip("/"))
        if rel is None:
            return None
        if absolute and rel:
            # Vite bundles images, media and fonts from anywhere under the source root; any other
            # linked file is served only from `public/`.
            assets = [posixpath.join(self.public or "", rel)]
            if rel.lower().endswith(_BUNDLED_ASSETS):
                assets.append(posixpath.join(self.root, rel))
            for asset in assets:
                if asset in files and not asset.endswith(_VITEPRESS_PAGES):
                    return SiteHit(asset, page=False)
        directory = path.endswith("/") or not rel
        stem = rel.removesuffix(".html")
        if stem.endswith(".md"):
            candidates = [stem]
        elif directory:
            candidates = [posixpath.join(stem, "index.md")]
        else:
            candidates = [f"{stem}.md", posixpath.join(stem, "index.md")]
        for candidate in candidates:
            page = self.routes.get(candidate)
            if page is not None:
                return SiteHit(page, page=True)
        return None

    def _starlight(self, doc: str, path: str, files: Collection[str]) -> SiteHit | None:
        if path.startswith("/"):
            rel = self._join("", path.lstrip("/"))
            if rel and self.public is not None and posixpath.join(self.public, rel) in files:
                return SiteHit(posixpath.join(self.public, rel), page=False)
            candidates = [rel]
        else:
            # The browser resolves it against the page's URL, a directory by default.
            slug = self.route_of[doc]
            candidates = [self._join(slug, path), self._join(posixpath.dirname(slug), path)]
        for rel in candidates:
            if rel is None:
                continue
            slug = rel.strip("/").removesuffix("/index").removesuffix(".html")
            page = self.routes.get("" if slug == "index" else slug)
            if page is None:
                page = self._fallback(slug)
            if page is not None:
                return SiteHit(page, page=True)
        return None

    def _fallback(self, slug: str) -> str | None:
        """The default locale's page Starlight shows where a locale has not translated one."""
        locale, _, rest = slug.partition("/")
        if locale not in self.locales:
            return None
        for default in self.default_locales:
            page = self.routes.get(posixpath.join(default, rest).strip("/"))
            if page is not None:
                return page
        return None


# Vite's known asset types: images, media and fonts.
_BUNDLED_ASSETS = tuple(
    f".{extension}"
    for extension in (
        *("apng", "bmp", "png", "jpg", "jpeg", "jfif", "pjpeg", "pjp", "gif", "svg", "ico", "webp", "avif"),
        *("cur", "jxl", "mp4", "webm", "ogg", "mp3", "wav", "flac", "aac", "opus", "mov", "m4a", "vtt"),
        *("woff", "woff2", "eot", "ttf", "otf"),
    )
)


def _range(paths: Sequence[str], root: str) -> Sequence[str]:
    """The paths under the directory ``root`` of the sorted ``paths``."""
    if not root:
        return paths
    prefix = root + "/"
    return paths[bisect.bisect_left(paths, prefix) : bisect.bisect_left(paths, root + "0")]


def _inside(path: str) -> bool:
    return path != ".." and not path.startswith("../") and not path.startswith("/")


def build_site(
    config_rel: str, config: SiteConfig, paths: Sequence[str], front_slug: Callable[[str], bool | Unreadable]
) -> Site | None:
    """The site ``config_rel`` declares over the sorted tracked ``paths``. ``front_slug`` says whether
    a Starlight page sets its own ``slug`` in its frontmatter.
    """
    generator = config.generator
    if generator is None:
        return None
    project = project_dir(config_rel, generator)
    root = posixpath.normpath(posixpath.join(project, config.source)) if config.source else project
    root = "" if root == "." else root
    if config.source is None or not _inside(root):
        doubt = config.link_doubt or "the site's source directory is outside the repository"
        return Site(generator, config_rel, project, link_doubt=doubt, readable=False)
    if generator not in ("vitepress", "starlight"):
        return Site(generator, config_rel, root, link_doubt=config.link_doubt, content=config.content)
    suffixes = _VITEPRESS_PAGES if generator == "vitepress" else _STARLIGHT_PAGES
    public = posixpath.join(root if generator == "vitepress" else project, "public").lstrip("/")
    rules = [_compile_rewrite(source, target) for source, target in config.rewrites]
    excluded = [pattern for glob in config.excluded if (pattern := glob_pattern(glob)) is not None]
    routes: dict[str, str] = {}
    link_doubt = config.link_doubt
    for path in _range(paths, root):
        rel = _under(path, root)
        if rel is None or not rel.endswith(suffixes):
            continue
        segments = rel.split("/")
        if any(segment.startswith(".") or segment == "node_modules" for segment in segments[:-1]):
            continue
        if generator == "vitepress" and (segments[0] == "public" and len(segments) > 1):
            continue
        if any(pattern.fullmatch(rel) for pattern in excluded):
            continue
        if "[" in segments[-1]:
            link_doubt = link_doubt or "the site has dynamic routes"
        if generator == "vitepress":
            routes.setdefault(_rewrite(rel, rules), path)
        else:
            if link_doubt is None and front_slug(path) is not False:
                link_doubt = f"{path} sets its own slug"
            routes.setdefault(_starlight_slug(rel), path)
    defaults = ("",) if config.root_locale else ()
    if config.default_locale is not None:
        defaults = (*defaults, config.default_locale)
    if config.locales and not defaults:
        link_doubt = link_doubt or "the site's default locale is not a literal"
    return Site(
        generator,
        config_rel,
        root,
        public,
        MappingProxyType(routes),
        MappingProxyType({page: route for route, page in routes.items()}),
        link_doubt,
        config.anchor_doubt,
        config.locales,
        defaults,
    )


_FRONT_SLUG = re.compile(rb"\A---[ \t]*\r?\n(?:(?!---).*\r?\n)*?slug[ \t]*:", re.MULTILINE)


def front_slug_from_bytes(_rel: str, data: bytes) -> bool:
    """Whether a page's YAML frontmatter sets ``slug``."""
    return _FRONT_SLUG.match(data) is not None


def failed_site(config_rel: str, config: SiteConfig, error: Exception) -> Site | None:
    """The site of a config whose site could not be built: every miss under its project is a doubt."""
    if config.generator is None:
        return None
    project = project_dir(config_rel, config.generator)
    doubt = f"the check could not read the site's config ({type(error).__name__})"
    return Site(config.generator, config_rel, project, link_doubt=doubt, readable=False)


def site_of(sites: Iterable[Site], doc: str) -> Site | None:
    """The innermost site that renders ``doc``."""
    found = [site for site in sites if site.renders(doc)]
    return max(found, key=lambda site: len(site.root), default=None)
