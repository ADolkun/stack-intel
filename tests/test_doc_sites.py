"""Links and anchors on the pages of a docs site (``doc_sites``): read as GitHub does, then as
VitePress or Starlight does, and `not_checked` where the site's reading cannot be modeled."""

from __future__ import annotations

import textwrap
from collections.abc import Mapping
from pathlib import Path

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel.doc_refs import DocIndex, Reference
from stack_intel.doc_sites import build_site, parse_site_config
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
    assert detail is not None and reason in detail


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
    assert detail is not None and reason in detail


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
    ],
)
def test_vitepress_slugs_as_mdit_vue_does(text: str, slug: str) -> None:
    assert vitepress_slug(text.replace("`", "")) == slug


def test_vitepress_anchors_number_repeats_and_take_heading_attributes() -> None:
    facts = parse_markdown("# A\n\n## A\n\n## Install it {#install .wide}\n\n## `task.shell` {#task.shell}\n\n## A\n")
    assert facts.vitepress_anchors == {"a", "a-1", "install", "task.shell", "a-2"}
    assert "install" not in facts.anchors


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

    def make(n: int) -> list[str]:
        return [f"docs/section{i}/README.md" for i in range(n)] + [f"docs/section{i}/page.md" for i in range(n)]

    def run(tracked: list[str]) -> None:
        site = build_site("docs/.vitepress/config.ts", config, tracked, lambda _rel: False)
        assert site is not None
        for page in tracked:
            site.resolve(page, "../section0/", tracked)

    scaling_check.assert_scales_linearly(make, run, 2000)
