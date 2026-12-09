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

import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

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


@dataclass(frozen=True)
class SiteConfig:
    """What one config file says, read as text. ``source``: the source root
    relative to the project directory (``None``: the config sets one the check
    cannot read). ``rewrites``: VitePress's ``(from, to)`` patterns, in order."""

    generator: Generator | None
    source: str | None = ""
    rewrites: tuple[tuple[str, str], ...] = ()
    link_doubt: str | None = None
    anchor_doubt: str | None = None
    locales: bool = False
    default_locale: str | None = None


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
    every occurrence is ``key: 'literal'`` with the same literal."""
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


_PARAM = re.compile(r":[A-Za-z_]\w*\*?")
_LITERAL_SEGMENT = re.compile(r"[^:*?+(){}\[\]\\]+")


def _modeled_pattern(pattern: str) -> bool:
    """A rewrite pattern of literal segments and ``:name`` (one segment) or ``:name*`` (any) parameters."""
    return all(_PARAM.fullmatch(segment) or _LITERAL_SEGMENT.fullmatch(segment) for segment in pattern.split("/"))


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
    if not all(_modeled_pattern(source) and _modeled_pattern(target) for source, target in pairs):
        return (), "a rewrite pattern uses more than :name parameters"
    return tuple(pairs), None


def _vitepress_config(text: str) -> SiteConfig:
    code = _strip_js_comments(text)
    present, src_dir = _string_option(code, "srcDir")
    rewrites, rewrite_doubt = _rewrites(code)
    link_doubt = rewrite_doubt
    if present and src_dir is None:
        link_doubt = "the site's srcDir is not a string literal"
    elif _sets(code, "extends"):
        link_doubt = "the site's config extends another config"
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
    return SiteConfig(
        "starlight",
        None if present and src_dir is None else posixpath.normpath(posixpath.join(base, "content/docs")),
        link_doubt=link_doubt,
        anchor_doubt=anchor_doubt,
        locales=bool(re.search(_KEY.format("locales"), code)),
        default_locale=default_locale,
    )


def _setting(text: str, pattern: str, default: str) -> str | None:
    found = re.search(pattern, text, re.MULTILINE)
    if found is None:
        return default
    value = next((group for group in found.groups() if group is not None), "")
    return posixpath.normpath(value) if value else None


def parse_site_config(rel: str, data: bytes) -> SiteConfig:
    """The site a config file declares; ``NOT_A_SITE`` for an Astro project without Starlight."""
    text = data.decode("utf-8", "replace")
    generator = next(kind for pattern, kind in _CONFIG_NAMES if pattern.search(rel))
    if generator == "vitepress":
        return _vitepress_config(text)
    if generator is None:
        return _starlight_config(text)
    if generator == "mkdocs":
        return SiteConfig("mkdocs", _setting(text, rf"^docs_dir:\s*{_STRING}?\s*([^\s#'\"]+)?", "docs"))
    if generator == "mdbook":
        return SiteConfig("mdbook", _setting(text, rf"^src\s*=\s*{_STRING}", "src"))
    # Docusaurus serves its docs, blog and pages from subdirectories, VuePress the directory of `.vuepress`.
    return SiteConfig(generator)


# ── A site ───────────────────────────────────────────────────────────────


_VITEPRESS_PAGES = (".md",)
_STARLIGHT_PAGES = (".md", ".mdx", ".mdoc")


def _compile_rewrite(pattern: str) -> re.Pattern[str]:
    parts = []
    for segment in pattern.split("/"):
        if segment.endswith("*") and segment.startswith(":"):
            parts.append(f"(?P<{segment[1:-1]}>.*)")
        elif segment.startswith(":"):
            parts.append(f"(?P<{segment[1:]}>[^/]+)")
        else:
            parts.append(re.escape(segment))
    return re.compile("/".join(parts))


def _fill(pattern: str, params: Mapping[str, str | None]) -> str:
    return re.sub(r":([A-Za-z_]\w*)\*?", lambda name: params.get(name[1]) or "", pattern)


def _rewrite(path: str, rules: Iterable[tuple[re.Pattern[str], str]]) -> str:
    for compiled, target in rules:
        found = compiled.fullmatch(path)
        if found is not None:
            return _fill(target, found.groupdict())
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
    ``rewrites``; Starlight: its slug) to the page, ``route_of`` the reverse."""

    generator: Generator
    config: str
    root: str
    public: str | None = None
    routes: Mapping[str, str] = field(default_factory=dict)
    route_of: Mapping[str, str] = field(default_factory=dict)
    link_doubt: str | None = None
    anchor_doubt: str | None = None
    locales: bool = False
    default_locale: str | None = None
    # False when the config hides where the pages are (a computed srcDir).
    readable: bool = True

    @property
    def name(self) -> str:
        return GENERATOR_NAMES[self.generator]

    @property
    def modeled(self) -> bool:
        return self.generator in ("vitepress", "starlight") and self.readable

    def renders(self, doc: str) -> bool:
        """Whether ``doc`` is one of this site's pages (a modeled site) or under its source root (any other)."""
        if self.modeled:
            return doc in self.route_of
        rel = _under(doc, self.root)
        if rel is None:
            return False
        return "/" in rel if self.generator == "docusaurus" else True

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
            for asset in (posixpath.join(self.public or "", rel), posixpath.join(self.root, rel)):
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
            if page is None and self.locales:
                page = self._fallback(slug)
            if page is not None:
                return SiteHit(page, page=True)
        return None

    def _fallback(self, slug: str) -> str | None:
        """The default locale's page Starlight shows for a page a locale has not translated."""
        locale, _, rest = slug.partition("/")
        if not locale:
            return None
        for default in ("", self.default_locale):
            if default is not None:
                page = self.routes.get(posixpath.join(default, rest).strip("/"))
                if page is not None:
                    return page
        return None


def build_site(
    config_rel: str, config: SiteConfig, tracked: Collection[str], front_slug: Callable[[str], bool | Unreadable]
) -> Site | None:
    """The site ``config_rel`` declares over the tracked files. ``front_slug`` says whether a Starlight
    page sets its own ``slug`` in its frontmatter."""
    generator = config.generator
    if generator is None:
        return None
    if generator in ("vitepress", "vuepress"):
        project = posixpath.dirname(posixpath.dirname(config_rel))
    else:
        project = posixpath.dirname(config_rel)
    if config.source is None:
        return Site(generator, config_rel, project, link_doubt=config.link_doubt, readable=False)
    root = posixpath.normpath(posixpath.join(project, config.source)) if config.source else project
    root = "" if root == "." else root
    if generator not in ("vitepress", "starlight"):
        return Site(generator, config_rel, root)
    suffixes = _VITEPRESS_PAGES if generator == "vitepress" else _STARLIGHT_PAGES
    public = posixpath.join(root if generator == "vitepress" else project, "public").lstrip("/")
    rules = [(_compile_rewrite(source), target) for source, target in config.rewrites]
    routes: dict[str, str] = {}
    link_doubt = config.link_doubt
    for path in sorted(tracked):
        rel = _under(path, root)
        if rel is None or not rel.endswith(suffixes):
            continue
        segments = rel.split("/")
        if any(segment.startswith(".") or segment == "node_modules" for segment in segments[:-1]):
            continue
        if generator == "vitepress" and (segments[0] == "public" and len(segments) > 1):
            continue
        if "[" in segments[-1]:
            link_doubt = link_doubt or "the site has dynamic routes"
        if generator == "vitepress":
            routes.setdefault(_rewrite(rel, rules), path)
        else:
            if link_doubt is None and front_slug(path) is not False:
                link_doubt = f"{path} sets its own slug"
            routes.setdefault(_starlight_slug(rel), path)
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
        config.default_locale,
    )


_FRONT_SLUG = re.compile(rb"\A---[ \t]*\r?\n(?:(?!---).*\r?\n)*?slug[ \t]*:", re.MULTILINE)


def front_slug_from_bytes(_rel: str, data: bytes) -> bool:
    """Whether a page's YAML frontmatter sets ``slug``."""
    return _FRONT_SLUG.match(data) is not None


def site_of(sites: Iterable[Site], doc: str) -> Site | None:
    """The innermost site that renders ``doc``."""
    found = [site for site in sites if site.renders(doc)]
    return max(found, key=lambda site: len(site.root), default=None)
