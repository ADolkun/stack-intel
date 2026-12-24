"""Links and anchors on the pages of a docs site (``doc_sites``): read as GitHub does, then as
VitePress or Starlight does, and `not_checked` where the site's reading cannot be modeled.
"""

from __future__ import annotations

import textwrap
import unicodedata
from collections.abc import Mapping
from pathlib import Path

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel import doc_refs
from stack_intel.doc_refs import DocIndex, Reference
from stack_intel.doc_sites import Generator, Site, build_site, parse_site_config, project_dir
from stack_intel.markdown_facts import parse_markdown, vitepress_slug

LINKS_ONLY = {"scope": ["**/*.md", "**/*.mdx"], "route_prefixes": [], "reachability": None}

VITEPRESS = {
    "docs/.vitepress/config.ts": 'import { defineConfig } from "vitepress";\nexport default defineConfig({ cleanUrls: true });\n',
    "docs/index.md": "# Home\n",
    "docs/guide/index.md": "# Guide\n\n## Global Flags\n",
    "docs/guide/intro.md": "# Intro\n\n## build.target\n\n## Installing the tool {#install}\n",
    "docs/public/logo.png": "png",
}

STARLIGHT = {
    "site/astro.config.mjs": (
        "import { defineConfig } from 'astro/config';\n"
        "import starlight from '@astrojs/starlight';\n"
        "export default defineConfig({ integrations: [starlight({ title: 'Docs' })] });\n"
    ),
    "site/src/content/docs/index.mdx": "---\ntitle: Home\n---\n\n## Welcome\n",
    "site/src/content/docs/reference/configuration.mdx": (
        "---\ntitle: Configuration\n---\n\nimport { Tabs } from '@astrojs/starlight/components';\n\n## editLink\n"
    ),
    "site/src/content/docs/guides/pages.md": "---\ntitle: Pages\n---\n\n## Add pages\n",
    "site/public/favicon.svg": "<svg/>",
}


def _links(tmp_path: Path, files: Mapping[str, str], doc: str, body: str) -> list[tuple[str, str, str | None]]:
    root = tmp_path / "repo"
    for rel, text in {**files, doc: textwrap.dedent(body)}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    repo = repo_files_on_disk(root)
    report = DocIndex(root).report(repo, [], [], [], [], True, doc_config(LINKS_ONLY))
    refs: list[Reference] = [r for r in report.docs[doc].references if r.kind == "link"]
    return sorted((r.text, r.status, r.detail) for r in refs)


def _vitepress(tmp_path: Path, body: str, config: str | None = None, **files: str) -> list[tuple[str, str, str | None]]:
    site = {**VITEPRESS, **{rel.replace("__", "/"): text for rel, text in files.items()}}
    if config is not None:
        site["docs/.vitepress/config.ts"] = config
    return _links(tmp_path, site, "docs/guide/page.md", f"# Page\n\n{body}\n")


@pytest.mark.parametrize(
    "href",
    [
        "/guide/intro.md",
        "/guide/intro",
        "/guide/intro.html",
        "./intro",
        "intro.html",
        "../guide/intro",
        "/guide/",
        "/guide",
        "/",
        "/logo.png",
        "/guide/#global-flags",
        "/guide/intro#build-target",
        "./intro#install",
        "./intro#installing-the-tool-install",
    ],
)
def test_a_vitepress_page_link_resolves_as_the_site_reads_it(tmp_path: Path, href: str) -> None:
    assert _vitepress(tmp_path, f"[x]({href})") == [(href, "ok", None)]


def test_a_vitepress_link_broken_both_ways_stays_a_finding(tmp_path: Path) -> None:
    assert _vitepress(tmp_path, "[a](/guide/gone) [b](/guide/intro#gone)") == [
        ("/guide/gone", "missing", "guide/gone does not exist"),
        ("/guide/intro#gone", "anchor_missing", "no heading or id in docs/guide/intro.md"),
    ]


def test_a_vitepress_link_from_github_reading_is_unchanged(tmp_path: Path) -> None:
    """A page outside the site reads only GitHub's way, where `{#id}` is part of the heading."""
    rows = _links(tmp_path, VITEPRESS, "README.md", "[a](docs/guide/intro.md#install) [b](/guide/intro)\n")
    assert {text: status for text, status, _ in rows} == {
        "docs/guide/intro.md#install": "anchor_missing",
        "/guide/intro": "missing",
    }


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (
            "const r = { 'a.md': 'b.md' };\nexport default { rewrites: r };\n",
            "the site's rewrites are not a literal of string pairs",
        ),
        (
            "export default { rewrites(id) { return id.replace(/^x\\//, '') } };\n",
            "the site's rewrites are not a literal of string pairs",
        ),
        (
            "export default { rewrites: { 'packages/(.*)': ':1' } };\n",
            "a rewrite pattern uses more than :name parameters",
        ),
        ("export default { srcDir: process.env.SRC };\n", "the site's srcDir is not a string literal"),
    ],
)
def test_a_vitepress_config_the_check_cannot_follow_makes_a_miss_not_checked(
    tmp_path: Path, config: str, reason: str
) -> None:
    [(_, status, detail)] = _vitepress(tmp_path, "[x](/guide/gone)", config)
    assert status == "not_checked"
    assert detail is not None
    assert reason in detail


def test_vitepress_rewrites_move_the_route_relative_links_are_read_from(tmp_path: Path) -> None:
    config = 'export default {\n  // README.md is the index\n  rewrites: { ":c0/README.md": ":c0/index.md" },\n};\n'
    files = {
        **VITEPRESS,
        "docs/.vitepress/config.ts": config,
        "docs/config/README.md": "# Config\n\n## Prompt\n",
    }
    rows = _links(tmp_path, files, "docs/faq/README.md", "# FAQ\n\n[a](../config/#prompt) [b](../config/#nope)\n")
    assert rows == [
        ("../config/#nope", "anchor_missing", "no heading or id in docs/config/README.md"),
        ("../config/#prompt", "ok", None),
    ]


def test_a_dynamic_route_makes_a_vitepress_miss_not_checked(tmp_path: Path) -> None:
    [(_, status, detail)] = _vitepress(tmp_path, "[x](/packages/foo)", **{"docs__packages__[pkg].md": "# {{ pkg }}\n"})
    assert (status, detail) == ("not_checked", "missing on GitHub and on the site, but the site has dynamic routes")


def test_a_custom_slugify_makes_a_vitepress_anchor_miss_not_checked(tmp_path: Path) -> None:
    config = "export default { markdown: { anchor: { slugify: (s) => s } } };\n"
    [(_, status, detail)] = _vitepress(tmp_path, "[x](./intro#Build.Target)", config)
    assert status == "not_checked"
    assert detail == "no heading or id in docs/guide/intro.md, but the site configures its heading anchors"


def test_a_vitepress_page_that_renders_a_component_leaves_an_anchor_miss_unchecked(tmp_path: Path) -> None:
    settings = (
        '<script setup>\nimport Settings from "../components/settings.vue";\n</script>\n\n# Settings\n\n<Settings />\n'
    )
    rows = _vitepress(tmp_path, "[x](/guide/settings.html#jobs)", **{"docs__guide__settings.md": settings})
    assert rows == [
        (
            "/guide/settings.html#jobs",
            "not_checked",
            "docs/guide/settings.md renders components, whose ids the check does not read",
        )
    ]


def test_a_vitepress_badge_renders_no_ids_so_the_anchor_stays_checked(tmp_path: Path) -> None:
    page = '# Create\n\n### `bin/help.overview` <Badge type="tip" text="optional" />\n'
    rows = _vitepress(
        tmp_path, "[a](./create#bin-help-overview) [b](./create#bin-help.overview)", **{"docs__guide__create.md": page}
    )
    assert [status for _, status, _ in rows] == ["ok", "anchor_missing"]


@pytest.mark.parametrize(
    "href",
    [
        "/reference/configuration/#editlink",
        "/reference/configuration/",
        "/guides/pages/#add-pages",
        "/",
        "/favicon.svg",
        "../pages/",
        "../../reference/configuration/",
    ],
)
def test_a_starlight_link_resolves_as_the_site_reads_it(tmp_path: Path, href: str) -> None:
    rows = _links(tmp_path, STARLIGHT, "site/src/content/docs/guides/sidebar.md", f"# Sidebar\n\n[x]({href})\n")
    assert rows == [(href, "ok", None)]


def test_a_starlight_link_broken_both_ways_stays_a_finding(tmp_path: Path) -> None:
    rows = _links(
        tmp_path,
        STARLIGHT,
        "site/src/content/docs/guides/sidebar.md",
        "# Sidebar\n\n[a](/guides/gone/) [b](/guides/pages/#gone) [c](/reference/configuration/#gone)\n",
    )
    assert rows == [
        ("/guides/gone/", "missing", "guides/gone does not exist"),
        ("/guides/pages/#gone", "anchor_missing", "no heading or id in site/src/content/docs/guides/pages.md"),
        (
            "/reference/configuration/#gone",
            "not_checked",
            "site/src/content/docs/reference/configuration.mdx renders components, whose ids the check does not read",
        ),
    ]


def test_starlight_falls_back_to_the_default_locale(tmp_path: Path) -> None:
    files = {
        **STARLIGHT,
        "site/astro.config.mjs": STARLIGHT["site/astro.config.mjs"].replace(
            "title: 'Docs'", "title: 'Docs', locales: { root: { label: 'English' }, de: { label: 'Deutsch' } }"
        ),
    }
    rows = _links(
        tmp_path, files, "site/src/content/docs/de/intro.md", "# Intro\n\n[a](/de/guides/pages/) [b](/de/gone/)\n"
    )
    assert rows == [("/de/gone/", "missing", "de/gone does not exist"), ("/de/guides/pages/", "ok", None)]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            {"site/astro.config.mjs": STARLIGHT["site/astro.config.mjs"] + "export const x = { redirects: {} };\n"},
            "redirects",
        ),
        ({"site/src/content/docs/moved.md": "---\ntitle: Moved\nslug: elsewhere/moved\n---\n"}, "sets its own slug"),
    ],
)
def test_starlight_redirects_and_custom_slugs_make_a_miss_not_checked(
    tmp_path: Path, change: Mapping[str, str], reason: str
) -> None:
    [(_, status, detail)] = _links(
        tmp_path, {**STARLIGHT, **change}, "site/src/content/docs/guides/sidebar.md", "# S\n\n[x](/elsewhere/moved/)\n"
    )
    assert status == "not_checked"
    assert detail is not None
    assert reason in detail


def test_an_astro_project_without_starlight_is_not_a_site(tmp_path: Path) -> None:
    files = {"web/astro.config.mjs": "import { defineConfig } from 'astro/config';\nexport default defineConfig({});\n"}
    rows = _links(tmp_path, files, "web/src/content/docs/a.md", "# A\n\n[x](/b/)\n")
    assert [status for _, status, _ in rows] == ["missing"]


@pytest.mark.parametrize(
    ("files", "doc", "name"),
    [
        ({"website/docusaurus.config.js": "module.exports = {};\n"}, "website/docs/intro.md", "Docusaurus"),
        ({"mkdocs.yml": "site_name: x\n"}, "docs/intro.md", "MkDocs"),
        ({"book/book.toml": '[book]\nsrc = "pages"\n'}, "book/pages/intro.md", "mdBook"),
        ({"docs/.vuepress/config.js": "module.exports = {};\n"}, "docs/intro.md", "VuePress"),
    ],
)
def test_an_unmodeled_generator_makes_a_miss_in_its_source_root_not_checked(
    tmp_path: Path, files: Mapping[str, str], doc: str, name: str
) -> None:
    [(_, status, detail)] = _links(tmp_path, files, doc, "# Intro\n\n[x](/gone/) [y](#gone)\n")[:1]
    assert (status, detail) == ("not_checked", f"{name} renders {doc}, and the check does not model its links")


def test_outside_an_unmodeled_source_root_the_github_reading_stands(tmp_path: Path) -> None:
    rows = _links(
        tmp_path, {"mkdocs.yml": "site_name: x\ndocs_dir: site\n"}, "docs/intro.md", "# Intro\n\n[x](/gone/)\n"
    )
    assert [status for _, status, _ in rows] == ["missing"]


def test_a_raw_html_heading_gets_githubs_id(tmp_path: Path) -> None:
    body = "<h1 align=center><code>tool</code></h1>\n\nText.\n\n[top](#tool) [gone](#nope)\n"
    rows = _links(tmp_path, {}, "README.md", body)
    assert [status for _, status, _ in rows] == ["anchor_missing", "ok"]


def test_a_link_that_climbs_above_the_root_is_a_github_page(tmp_path: Path) -> None:
    files = {".github/workflows/ci.yml": "on: push\n"}
    rows = _links(
        tmp_path,
        files,
        "README.md",
        "[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)\n",
    )
    assert rows == [
        ("../../actions/workflows/ci.yml", "not_checked", "climbs above the repository root, to a GitHub page"),
        (
            "../../actions/workflows/ci.yml/badge.svg",
            "not_checked",
            "climbs above the repository root, to a GitHub page",
        ),
    ]


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("build.target", "build-target"),
        ("`bin/list-all` ", "bin-list-all"),
        ("Café & Bar", "cafe-bar"),
        ("1. Start", "_1-start"),
        ("ASDF_CONFIG_FILE", "asdf-config-file"),
        ("🎉 Party", "🎉-party"),
        ("⚠\ufe0f Warn", "⚠\ufe0f-warn"),
        ("👨\u200d👩\u200d👧 Family", "👨\u200d👩\u200d👧-family"),
        ("🏳\ufe0f\u200d🌈 👍🏽", "🏳\ufe0f\u200d🌈-👍🏽"),
        ("1\ufe0f\u20e3 Install", "_1\ufe0f\u20e3-install"),
        ("Cafe\u0301 n\u0303", "cafe-n"),
        ("e\u20dd x\u1ab0y", "e\u20dd-x\u1ab0y"),
        ("x\ufeffy", "x-y"),
        ("x\u0085y", "x\u0085y"),
        ("٣ apples", "٣-apples"),
        ("３ apples", "_3-apples"),
    ],
)
def test_vitepress_slugs_as_mdit_vue_does(text: str, slug: str) -> None:
    assert vitepress_slug(text.replace("`", "")) == slug


def test_vitepress_anchors_number_repeats_and_take_heading_attributes() -> None:
    facts = parse_markdown("# A\n\n## A\n\n## Install it {#install .wide}\n\n## `task.shell` {#task.shell}\n\n## A\n")
    assert facts.vitepress_anchors == {"a", "a-1", "install", "task.shell", "a-2"}
    assert "install" not in facts.anchors


@pytest.mark.parametrize(
    ("heading", "anchors"),
    [
        ("Q &amp; A", {"q-amp-a"}),
        ("&amp;", {""}),
        ("x \\& y", {"x-amp-y"}),
        ("Img ![alt text](x.png) end", {"img-end", "img-alt-text-end"}),
        ("a~~b~~c", {"abc"}),
        ("See <b>bold</b> `code`", {"see-bold-code"}),
        ("日本語の**強調**です", {unicodedata.normalize("NFKD", "日本語の強調です")}),
        ("**한국어**입니다", {unicodedata.normalize("NFKD", "한국어입니다")}),
        ("Open [x](u){target=_blank} in a tab", {"open-x-in-a-tab", "open-x-target-blank-in-a-tab"}),
        ("A `c`{.x} b *e*{.k} z", {"a-c-b-e-z", "a-c-x-b-e-k-z"}),
        ("**s**{a=1}tail", {"stail", "s-a-1-tail"}),
        ("a{.x} b", {"a-x-b"}),
        ("[x](u){a}} b", {"x-a-b"}),
        ("[x](u){.a} {.b} c", {"x-b-c", "x-a-b-c"}),
        ("[x](u){#q} b {#h}", {"q", "h"}),
        ("Code `x`{} and {y} more + q", {"code-x-and-y-more-q", "code-x-more-q"}),
        ('Code `x`{.a"} c + q', {"code-x-a-c-q", "code-x-c-q"}),
        ("Code `x`{.a}{.b} c", {"code-x-c", "code-x-a-b-c"}),
        ("see <https://example.com/%41b> here", {"see-https-example-com-ab-here"}),
    ],
)
def test_vitepress_slugs_a_heading_from_the_text_versions_1_and_2_read(heading: str, anchors: set[str]) -> None:
    assert parse_markdown(f"## {heading}\n").vitepress_anchors == anchors


@pytest.mark.parametrize(
    ("heading", "status"),
    [
        (":tada: Done", "not_checked"),
        ("Done :)", "not_checked"),
        ("Done[^1]\n\n[^1]: note", "not_checked"),
        ("Title^[note] end", "not_checked"),
        ("See https://example.com/%41b here", "not_checked"),
        ("See https://xn--bcher-kva.ch here", "not_checked"),
        ("See https://example.com/ab here", "anchor_missing"),
        ("Title [note] end", "anchor_missing"),
        ("Code `x`{.a}{.b} c", "not_checked"),
        ("Code `x`{.a} c", "not_checked"),
        ("`x`{} and {y}\n\n## `x`{.a} and {y}", "not_checked"),
        ('Code `x`{x="a}b"} q', "not_checked"),
        ("Code `x` c {#cid}", "anchor_missing"),
        ("测试**中文。**测试", "not_checked"),
        ("中~~删除。~~文", "not_checked"),
        ("ＡＢ**Ｃ．**Ｄ", "not_checked"),
        ("a**🎉**b", "not_checked"),
        ("日本語の**強調**です", "anchor_missing"),
        ("中文标题 **粗体** 后", "anchor_missing"),
        ("_中文。_测试", "anchor_missing"),
        ("中文_斜体。_文", "anchor_missing"),
        ("a\ufe0e*.x*", "not_checked"),
        ("a\ufe0e_.x_", "not_checked"),
        ("\U00020000*。x*", "not_checked"),
        ("x_🎉_y", "not_checked"),
        ("Code {x} c", "anchor_missing"),
        ("Garay \U00010d50", "not_checked"),
        ("Done 🎉", "anchor_missing"),
        ("Done:)", "anchor_missing"),
        ("Port 80:443", "anchor_missing"),
    ],
)
def test_a_heading_whose_vitepress_id_is_uncertain_leaves_a_miss_on_its_page_unchecked(
    heading: str, status: str, tmp_path: Path
) -> None:
    [(_, found, _)] = _vitepress(
        tmp_path, "[x](./notes#gone)", **{"docs__guide__notes.md": f"# Notes\n\n## {heading}\n"}
    )
    assert found == status


NOTES = (
    "# Notes\n\nSee [the API](https://example.com){#api} and ![logo](/logo.png){#logo .wide}.\n\nA paragraph {#para}\n"
)


def test_vitepress_reads_the_ids_attributes_give_links_images_and_blocks(tmp_path: Path) -> None:
    body = "[a](./notes#api) [b](./notes#logo) [c](./notes#para) [d](./notes#gone)"
    rows = _vitepress(tmp_path, body, **{"docs__guide__notes.md": NOTES})
    assert [(text, status) for text, status, _ in rows] == [
        ("./notes#api", "ok"),
        ("./notes#gone", "anchor_missing"),
        ("./notes#logo", "ok"),
        ("./notes#para", "ok"),
    ]
    assert not {"api", "logo", "para"} & parse_markdown(NOTES).anchors


def test_a_site_that_configures_attributes_leaves_an_anchor_miss_unchecked(tmp_path: Path) -> None:
    config = "export default { markdown: { attrs: { leftDelimiter: '{{' } } };\n"
    rows = _vitepress(tmp_path, "[a](./notes#api) [b](./notes#gone)", config, **{"docs__guide__notes.md": NOTES})
    assert [(text, status) for text, status, _ in rows] == [("./notes#api", "ok"), ("./notes#gone", "not_checked")]


@pytest.mark.parametrize(
    ("text", "components"),
    [
        ("# A\n\n<Badge text='x' />\n", False),
        ("# A\n\n<details><summary>x</summary></details>\n", False),
        ("# A\n\n<Settings />\n", True),
        ("# A\n\n<my-widget></my-widget>\n", True),
        ("# A\n\n<script setup>\nconst x = 1\n</script>\n", True),
        ('# A\n\n<h2 :id="key">x</h2>\n', True),
        ("# A\n\n<!--@include: ./part.md-->\n", True),
        ("import { Tabs } from '@astrojs/starlight/components';\n\n# A\n", True),
    ],
)
def test_a_page_renders_components(text: str, components: bool) -> None:
    assert parse_markdown(text).components is components


def test_a_vitepress_config_is_read_without_running_it() -> None:
    config = parse_site_config(
        "docs/.vitepress/config.mts",
        b"export default defineConfig({\n  srcDir: 'src', // the pages\n  ignoreDeadLinks: [/\\/toml\\/.*/],\n"
        b'  rewrites: { "README.md": "index.md", ":c0/README.md": ":c0/index.md" },\n})\n',
    )
    assert (config.generator, config.source, config.rewrites, config.link_doubt, config.anchor_doubt) == (
        "vitepress",
        "src",
        (("README.md", "index.md"), (":c0/README.md", ":c0/index.md")),
        None,
        None,
    )


@pytest.mark.scaling
def test_a_site_builds_and_resolves_in_linear_time() -> None:
    import scaling_check

    config = parse_site_config(
        "docs/.vitepress/config.ts", b'export default { rewrites: { ":a/README.md": ":a/index.md" } };\n'
    )

    def make(n: int) -> tuple[list[str], frozenset[str]]:
        pages = [f"docs/section{i}/{name}" for i in range(n) for name in ("README.md", "page.md", "logo.png")]
        paths = sorted([*pages, *(f"src/module{i}.py" for i in range(3 * n))])
        return paths, frozenset(paths)

    def run(made: tuple[list[str], frozenset[str]]) -> None:
        paths, files = made
        site = build_site("docs/.vitepress/config.ts", config, paths, lambda _rel: False)
        assert site is not None
        for page in site.route_of:
            site.resolve(page, "/section0/page", files)
            site.resolve(page, "/section1/logo.png", files)

    scaling_check.assert_scales_linearly(make, run, 2000)


# ── Review repros ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "config",
    [
        "export default { rewrites: { 'pkg/:a/:a/index.md': ':a/index.md' } };\n",
        "export default { rewrites: { 'a/:x.md': ':y/index.md' } };\n",
        "export default { rewrites: { ':0bad': 'x' } };\n",
        "export default { rewrites: { 'a': 'b', ...more } };\n",
        "export default { rewrites: {",
        "export default { srcDir: '../../..' };\n",
        "export default { srcDir: '/abs' };\n",
        "export default { srcDir: '' };\n",
        "export default { srcExclude: ['[ab].md', '{x,y}/**'] };\n",
        "export default { srcExclude: patterns };\n",
        "export default { locales: { ...shared, root: { label: '{' } } };\n",
        "'unterminated `string\n/* unterminated comment",
    ],
)
def test_no_vitepress_config_text_stops_the_check(tmp_path: Path, config: str) -> None:
    [(_, status, _)] = _vitepress(tmp_path, "[x](/guide/gone)", config)
    assert status in ("missing", "not_checked")


def test_a_repeated_rewrite_parameter_is_a_doubt(tmp_path: Path) -> None:
    config = "export default { rewrites: { 'pkg/:a/:a/index.md': ':a/index.md' } };\n"
    assert _vitepress(tmp_path, "[x](/guide/gone)", config) == [
        (
            "/guide/gone",
            "not_checked",
            "missing on GitHub and on the site, but a rewrite pattern uses more than :name parameters",
        )
    ]


@pytest.mark.parametrize(
    "locales",
    [
        "locales: { root: { label: 'English' }, fr: { label: 'Fran\u00e7ais' } }",
        "locales: [ 'fr' ]",
        "locales: { root: {}, 'pt-br': { label: '}' }, fr: { lang: \"fr\" }, }",
        "locales: { root: { label: 'English', } fr: {} }",
        "locales",
    ],
)
def test_no_starlight_locales_text_stops_the_check(tmp_path: Path, locales: str) -> None:
    files = {**STARLIGHT, "site/astro.config.mjs": STARLIGHT["site/astro.config.mjs"].replace("title: 'Docs'", locales)}
    rows = _links(tmp_path, files, "site/src/content/docs/guides/sidebar.md", "# S\n\n[x](/gone/)\n")
    assert [status for _, status, _ in rows] in (["missing"], ["not_checked"])


def _localized(tmp_path: Path, locales: str, body: str) -> list[tuple[str, str, str | None]]:
    files = {
        "site/astro.config.mjs": (
            "import starlight from '@astrojs/starlight';\n"
            f"export default {{ integrations: [starlight({{ title: 'Docs', {locales} }})] }};\n"
        ),
        "site/src/content/docs/index.md": "# Home\n",
        "site/src/content/docs/intro.md": "# Intro\n\n## Start\n",
    }
    return _links(tmp_path, files, "site/src/content/docs/fr/guide.md", f"# Guide\n\n{body}\n")


def test_starlight_falls_back_only_from_a_real_locale(tmp_path: Path) -> None:
    locales = "locales: { root: { label: 'English', lang: 'en' }, fr: { label: 'Fran\u00e7ais' } }"
    rows = _localized(
        tmp_path, locales, "[a](/does-not-exist) [b](/nothere/intro) [c](/typo-page#nope) [d](/fr/intro#start)"
    )
    assert rows == [
        ("/does-not-exist", "missing", "does-not-exist does not exist"),
        ("/fr/intro#start", "ok", None),
        ("/nothere/intro", "missing", "nothere/intro does not exist"),
        ("/typo-page#nope", "missing", "typo-page does not exist"),
    ]


def test_starlight_locales_it_cannot_read_are_a_doubt(tmp_path: Path) -> None:
    rows = _localized(tmp_path, "locales: shared", "[a](/fr/intro) [b](/nothere/intro)")
    assert rows == [
        (
            "/fr/intro",
            "not_checked",
            "missing on GitHub and on the site, but the site's locales are not one literal object",
        ),
        (
            "/nothere/intro",
            "not_checked",
            "missing on GitHub and on the site, but the site's locales are not one literal object",
        ),
    ]


def test_starlight_pages_have_a_top_anchor(tmp_path: Path) -> None:
    rows = _links(tmp_path, STARLIGHT, "site/src/content/docs/guides/sidebar.md", "# S\n\n[x](/guides/pages/#_top)\n")
    assert rows == [("/guides/pages/#_top", "ok", None)]


def test_a_root_docusaurus_config_covers_only_its_content_directories(tmp_path: Path) -> None:
    files = {
        "docusaurus.config.js": "module.exports = { presets: [['classic', { docs: { path: 'guides' } }]] };\n",
        "backend/other.md": "# Other\n",
    }
    assert _links(tmp_path, files, "backend/README.md", "# Backend\n\n[a](gone.md) [b](other.md#nope)\n") == [
        ("gone.md", "missing", "backend/gone.md does not exist"),
        ("other.md#nope", "anchor_missing", "no heading or id in backend/other.md"),
    ]
    for doc in ("docs/intro.md", "guides/intro.md", "src/pages/intro.md"):
        [(_, status, _)] = _links(tmp_path / doc.replace("/", "-"), files, doc, "# Intro\n\n[a](gone.md)\n")
        assert status == "not_checked"


def test_a_docusaurus_path_it_cannot_read_covers_the_whole_project(tmp_path: Path) -> None:
    files = {"website/docusaurus.config.js": "module.exports = { docs: { path: DOCS } };\n"}
    [(_, status, detail)] = _links(tmp_path, files, "website/notes/intro.md", "# Intro\n\n[a](gone.md)\n")
    assert (status, detail) == ("not_checked", "a path option of the site is not a string literal")


def test_mkdocs_and_mdbook_cover_only_their_source_directories(tmp_path: Path) -> None:
    files = {"mkdocs.yml": "site_name: x\n", "book/book.toml": "[book]\ntitle = 'x'\n"}
    for doc, status in (
        ("docs/a.md", "not_checked"),
        ("backend/README.md", "missing"),
        ("book/src/a.md", "not_checked"),
        ("book/README.md", "missing"),
    ):
        [(_, found, _)] = _links(tmp_path / doc.replace("/", "-"), files, doc, "# A\n\n[a](gone.md)\n")
        assert (doc, found) == (doc, status)


def test_a_vitepress_src_exclude_removes_its_pages(tmp_path: Path) -> None:
    config = "export default { srcExclude: ['adr/**', 'README.md'] };\n"
    rows = _vitepress(tmp_path, "[a](/adr/one) [b](/guide/intro)", config, **{"docs__adr__one.md": "# One\n"})
    assert rows == [("/adr/one", "missing", "adr/one does not exist"), ("/guide/intro", "ok", None)]


def test_a_vitepress_link_to_a_non_asset_file_outside_public_is_missing(tmp_path: Path) -> None:
    rows = _vitepress(
        tmp_path,
        "[a](/files/guide.pdf) [b](/files/diagram.svg) [c](/logo.png)",
        **{"docs__files__guide.pdf": "pdf", "docs__files__diagram.svg": "<svg/>"},
    )
    assert rows == [
        ("/files/diagram.svg", "ok", None),
        ("/files/guide.pdf", "missing", "files/guide.pdf does not exist"),
        ("/logo.png", "ok", None),
    ]


@pytest.mark.parametrize(
    ("html", "anchor"),
    [("<h1> Spaced</h1>", "-spaced"), ("<h1>\n  Multi-line\n</h1>", "--multi-line")],
)
def test_a_raw_html_heading_id_keeps_githubs_leading_whitespace(html: str, anchor: str) -> None:
    assert anchor in parse_markdown(f"{html}\n\nText.\n").anchors


@pytest.mark.parametrize(
    "config",
    [
        "export default { rewrites: { ':a\u00b2/index.md': 'x/index.md' } };\n",
        "export default { rewrites: { ':\u0661/index.md': ':\u0661.md' } };\n",
        "export default { rewrites: { 'a/:x*/:y*': ':y*/:x*' } };\n",
        "export default { srcExclude: ['\u00b2**/*?'] };\n",
    ],
)
def test_a_hostile_vitepress_config_leaves_a_miss_unchecked_or_missing(tmp_path: Path, config: str) -> None:
    [(_, status, _)] = _vitepress(tmp_path, "[x](/gone)", config)
    assert status in ("missing", "not_checked")


def test_a_site_reading_that_raises_leaves_one_link_unchecked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> None:
        raise RuntimeError("misread")

    monkeypatch.setattr(Site, "resolve", broken)
    assert _vitepress(tmp_path, "[x](/gone)") == [
        ("/gone", "not_checked", "missing on GitHub, and the check could not read it as VitePress does (RuntimeError)")
    ]


def test_a_site_that_cannot_be_built_is_a_doubt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> None:
        raise ValueError("misread")

    monkeypatch.setattr(doc_refs, "build_site", broken)
    assert _vitepress(tmp_path, "[x](/gone)") == [
        (
            "/gone",
            "not_checked",
            "the check could not read the site's config (ValueError)",
        )
    ]


@pytest.mark.parametrize(
    "config",
    [
        "import path from 'path';\nmodule.exports = { baseUrl: '/path/', title: path.join('a', 'b') };\n",
        "const path = require('path');\nmodule.exports = { plugins: [path.resolve(__dirname, 'x')] };\n",
    ],
)
def test_a_path_word_that_is_no_option_keeps_docusaurus_to_its_content(tmp_path: Path, config: str) -> None:
    rows = _links(tmp_path, {"docusaurus.config.js": config}, "backend/README.md", "# B\n\n[a](gone.md)\n")
    assert rows == [("gone.md", "missing", "backend/gone.md does not exist")]


def test_docusaurus_translations_are_its_content(tmp_path: Path) -> None:
    doc = "i18n/fr/docusaurus-plugin-content-docs/current/a.md"
    [(_, status, detail)] = _links(
        tmp_path, {"docusaurus.config.js": "module.exports = {};\n"}, doc, "# A\n\n[x](./intro)\n"
    )
    assert (status, detail) == ("not_checked", f"Docusaurus renders {doc}, and the check does not model its links")


def test_a_rewrite_that_would_backtrack_is_a_doubt_and_builds_fast() -> None:
    import time

    source = "/".join(f":p{index}*" for index in range(14)) + "/index.md"
    config = parse_site_config(
        ".vitepress/config.ts", f"export default {{ rewrites: {{ '{source}': 'x.md' }} }};\n".encode()
    )
    started = time.monotonic()
    site = build_site(".vitepress/config.ts", config, ["/".join(["d"] * 30) + "/page.md"], lambda _rel: False)
    assert time.monotonic() - started < 1
    assert site is not None
    assert site.link_doubt == "a rewrite pattern uses more than :name parameters"


@pytest.mark.parametrize(
    "source",
    ["a/:x*/:y*/index.md", "/".join(f":p{index}" for index in range(9)) + ".md"],
)
def test_two_repeating_or_nine_rewrite_parameters_are_a_doubt(source: str) -> None:
    config = parse_site_config(
        ".vitepress/config.ts", f"export default {{ rewrites: {{ '{source}': 'x.md' }} }};\n".encode()
    )
    assert config.link_doubt == "a rewrite pattern uses more than :name parameters"


@pytest.mark.scaling
@pytest.mark.parametrize("prefix", ["", "## "])
def test_a_long_run_of_spaces_before_a_block_end_parses_in_linear_time(prefix: str) -> None:
    import scaling_check

    scaling_check.assert_scales_linearly(lambda n: f"{prefix}a{' ' * n}b\n", parse_markdown, 20_000)


@pytest.mark.parametrize(
    ("heading", "fragment"),
    [
        ("Code `x`{} and {y} more + q", "code-x-and-y-more-q"),
        ("Code `x`{} and {y} more + q", "code-x-more-q"),
        ('Code `x`{.a"} c + q', "code-x-c-q"),
        ('Code `x`{.a"} c + q', "code-x-a-c-q"),
        ("Code `x`{.a}{.b} c", "code-x-c"),
    ],
)
def test_a_heading_id_either_vitepress_version_gives_is_ok(heading: str, fragment: str, tmp_path: Path) -> None:
    page = f"# Notes\n\n## {heading}\n"
    [(_, status, _)] = _vitepress(tmp_path, f"[x](./notes#{fragment})", **{"docs__guide__notes.md": page})
    assert status == "ok"


def test_an_underscore_run_beside_an_emoji_leaves_a_miss_unchecked(tmp_path: Path) -> None:
    page = "# Notes\n\n## 🚀__init__.py\n"
    [(_, status, _)] = _vitepress(tmp_path, "[x](./notes#🚀-init-py)", **{"docs__guide__notes.md": page})
    assert status == "not_checked"


@pytest.mark.scaling
def test_a_long_heading_of_underscore_runs_parses_in_linear_time() -> None:
    import scaling_check

    scaling_check.assert_scales_linearly(lambda n: "## " + "a_🎉_" * n + "\n", parse_markdown, 5_000)


@pytest.mark.parametrize(
    ("config_rel", "generator", "expected"),
    [
        ("docs/.vitepress/config.ts", "vitepress", "docs"),
        ("docs/.vuepress/config.js", "vuepress", "docs"),
        ("docs/mkdocs.yml", "mkdocs", "docs"),
        ("docs/.vitepress/mkdocs.yml", "mkdocs", "docs/.vitepress"),
        ("docs/.vitepress/mkdocs.yml", None, "docs"),
        ("docs/mkdocs.yml", None, "docs"),
    ],
)
def test_the_project_directory_follows_the_generator(
    config_rel: str, generator: Generator | None, expected: str
) -> None:
    assert project_dir(config_rel, generator) == expected
