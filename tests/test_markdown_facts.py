"""Markdown facts (``markdown_facts``): exact lines, extraction, GitHub slugs and
failures reported as diagnostics.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from stack_intel import code_paths
from stack_intel import markdown_facts as mf


def facts(text: str) -> mf.DocFacts:
    return mf.parse_markdown(textwrap.dedent(text).lstrip("\n"))


def link_lines(doc: mf.DocFacts) -> dict[str, int]:
    return {link.href: link.line for link in doc.links}


# ── Lines ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_lines_count_every_newline_style(newline: str) -> None:
    text = newline.join(["# Title", "", "para [a](a.md)", "more [b](b.md)", "", "`c`", ""])
    doc = mf.parse_markdown(text)
    assert link_lines(doc) == {"a.md": 3, "b.md": 4}
    assert [(span.text, span.line) for span in doc.code_spans] == [("c", 6)]


@pytest.mark.parametrize(
    ("text", "count"),
    [("", 0), ("a", 1), ("a\n", 1), ("a\n\n", 2), ("a\r\nb\rc", 3), ("a\u2028b\x0cc\x85d\n", 1)],
    ids=["empty", "no-newline", "trailing-newline", "blank-last-line", "mixed-newlines", "other-separators"],
)
def test_line_count_is_the_number_of_source_lines(text: str, count: int) -> None:
    assert mf.parse_markdown(text).line_count == count


def test_bom_is_dropped_and_lines_stay_exact() -> None:
    doc, problem = mf.doc_facts_from_bytes("d.md", "﻿# Title\n\n[a](a.md)\n".encode())
    assert problem is None
    assert doc is not None
    assert doc.headings[0].slug == "title"
    assert link_lines(doc) == {"a.md": 3}


def test_softbreaks_and_hardbreaks_advance_the_line() -> None:
    doc = facts(
        """
        first [a](a.md)
        second [b](b.md)\\
        third [c](c.md)
        fourth [d](d.md)
        """
    )
    assert link_lines(doc) == {"a.md": 1, "b.md": 2, "c.md": 3, "d.md": 4}


def test_reference_after_a_multi_line_code_span_keeps_its_line() -> None:
    # markdown-it turns the code span's newlines into spaces without a break
    # token; counting breaks alone would put every later link on line 2.
    doc = facts(
        """
        start `one
        two
        three` then [after](after.md)
        next `x` [last](last.md)
        """
    )
    assert [(s.text, s.line) for s in doc.code_spans] == [("one two three", 1), ("x", 4)]
    assert link_lines(doc) == {"after.md": 3, "last.md": 4}


def test_table_cells_take_their_row_line() -> None:
    doc = facts(
        """
        | Method | Path |
        | --- | --- |
        | `GET` | `/api/a` |
        | `POST` | [b](b.md) |
        """
    )
    assert [(s.text, s.line, s.context) for s in doc.code_spans] == [
        ("GET", 3, "table"),
        ("/api/a", 3, "table"),
        ("POST", 4, "table"),
    ]
    assert doc.links == (mf.Link("b.md", "link", 4, "table"),)


def test_fence_content_lines_follow_the_opening_fence() -> None:
    doc = facts(
        """
        intro

        ```python
        a = 1
        b = 2
        ```
        """
    )
    (fence,) = doc.fences
    assert (fence.info, fence.line, fence.content_line, fence.lines) == ("python", 3, 4, ("a = 1", "b = 2"))


def test_fence_nested_in_a_list_item() -> None:
    doc = facts(
        """
        - item

          ```sh
          uv run x
          ```
        """
    )
    (fence,) = doc.fences
    assert (fence.line, fence.content_line, fence.lines) == (3, 4, ("uv run x",))


def test_indented_code_block_is_a_fence_without_info() -> None:
    doc = facts("para\n\n    code line\n    second\n")
    (fence,) = doc.fences
    assert (fence.indented, fence.line, fence.content_line, fence.lines) == (True, 3, 3, ("code line", "second"))


# ── Extraction ───────────────────────────────────────────────────────────


def test_links_of_every_kind() -> None:
    doc = facts(
        """
        [inline](a.md#sec) and [ref][r] and ![img](pic.png) and <https://x.example/a>
        <a href="h.html">h</a> <img src="i.svg">

        <p><a href="block.md">b</a></p>

        [r]: ref.md
        """
    )
    assert [(link.href, link.kind, link.line) for link in doc.links] == [
        ("a.md#sec", "link", 1),
        ("ref.md", "link", 1),
        ("pic.png", "image", 1),
        ("https://x.example/a", "autolink", 1),
        ("h.html", "html_href", 2),
        ("i.svg", "html_src", 2),
        ("block.md", "html_href", 4),
    ]
    assert {link.context for link in doc.links if link.kind.startswith("html_")} == {"html"}


def test_links_in_comments_and_fences_are_not_links() -> None:
    doc = facts(
        """
        <!-- [hidden](hidden.md) <a href="x.md">x</a> -->

        ```md
        [fenced](fenced.md)
        ```

        text <!-- [inline](inline.md) --> end
        """
    )
    assert doc.links == ()
    assert doc.fences[0].lines == ("[fenced](fenced.md)",)


def test_escaped_backticks_are_not_code_spans() -> None:
    doc = facts("a \\`not code\\` and `real` [l](l.md)\n")
    assert [s.text for s in doc.code_spans] == ["real"]
    assert link_lines(doc) == {"l.md": 1}


def test_double_backtick_span_keeps_inner_backticks() -> None:
    doc = facts("x ``a `b` c``\n")
    assert [s.text for s in doc.code_spans] == ["a `b` c"]


def test_text_runs_carry_line_and_context() -> None:
    doc = facts(
        """
        Call **GET** /api/x here
        then `code` POST /api/y

        ## GET /api/z
        """
    )
    assert [(r.text, r.line, r.context) for r in doc.text_runs] == [
        ("Call GET /api/x here", 1, "prose"),
        ("then ", 2, "prose"),
        (" POST /api/y", 2, "prose"),
        ("GET /api/z", 4, "heading"),
    ]


# ── Slugs and anchors ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("heading", "slug"),
    [
        ("Hello, World!", "hello-world"),
        ("Audit & Analytics", "audit--analytics"),
        ("Café Ünïcode", "café-ünïcode"),
        ("Ship it 🚀 now", "ship-it--now"),
        ("A – B", "a--b"),
        ("snake_case and dash-ed", "snake_case-and-dash-ed"),
        ("`code_span()` heading", "code_span-heading"),
        ("[Link text](x.md) here", "link-text-here"),
        ("*Emphasis* **strong**", "emphasis-strong"),
    ],
)
def test_github_slug(heading: str, slug: str) -> None:
    doc = facts(f"# {heading}\n")
    assert doc.headings[0].slug == slug
    assert slug in doc.anchors


def test_duplicate_slugs_number_like_github_slugger() -> None:
    doc = facts("# Foo\n\n# Foo\n\n# Foo\n\n# Foo 1\n")
    assert [h.slug for h in doc.headings] == ["foo", "foo-1", "foo-2", "foo-1-1"]


def test_literal_numbered_heading_pushes_the_duplicate_on() -> None:
    doc = facts("# Foo\n\n# Foo 1\n\n# Foo\n")
    assert [h.slug for h in doc.headings] == ["foo", "foo-1", "foo-2"]


def test_setext_headings_have_slugs_and_lines() -> None:
    doc = facts("Title One\n=========\n\nSecond\n------\n")
    assert [(h.level, h.text, h.slug, h.line) for h in doc.headings] == [
        (1, "Title One", "title-one", 1),
        (2, "Second", "second", 4),
    ]


def test_html_id_and_name_are_anchors() -> None:
    doc = facts(
        """
        ## <a id="custom"></a>Heading

        <a name="legacy"></a>

        <div id="box">

        text
        </div>
        """
    )
    assert {"custom", "legacy", "box", "heading"} <= doc.anchors


def test_match_anchor_decodes_and_matches_case_exactly() -> None:
    anchors = {"audit--analytics", "café"}
    assert mf.match_anchor("audit--analytics", anchors)
    assert mf.match_anchor("caf%C3%A9", anchors)
    assert not mf.match_anchor("Audit--Analytics", anchors)
    assert not mf.match_anchor("missing", anchors)
    assert not mf.match_anchor("", anchors)
    assert mf.match_anchor("café", iter(["café"]))


# ── Failures ─────────────────────────────────────────────────────────────


def test_undecodable_bytes_are_a_decode_failed_diagnostic() -> None:
    doc, problem = mf.doc_facts_from_bytes("docs/bad.md", b"# ok\n\nbad \xff byte\n")
    assert doc is None
    assert problem is not None
    assert (problem.kind, problem.step, problem.file, problem.line) == (
        "decode_failed",
        "decode file",
        "docs/bad.md",
        3,
    )
    assert problem.stage == "doc refs"


def test_unreadable_file_is_a_read_failed_diagnostic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: Path) -> bytes:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(code_paths, "read_file_bytes", refuse)
    doc, digest, problem = mf.read_doc_facts(tmp_path / "x.md", "x.md")
    assert doc is None
    # No digest: a caller caches only results that carry one.
    assert digest is None
    assert problem is not None
    assert (problem.kind, problem.step, problem.file) == ("read_failed", "read file", "x.md")


def test_read_returns_the_digest_of_the_bytes_parsed(tmp_path: Path) -> None:
    path = tmp_path / "d.md"
    path.write_bytes(b"# T\n")
    doc, digest, problem = mf.read_doc_facts(path, "d.md")
    assert problem is None
    assert doc is not None
    assert digest == code_paths.content_digest(path)


def test_parser_exception_is_a_parse_failed_diagnostic(monkeypatch: pytest.MonkeyPatch) -> None:
    class Exploding:
        def parse(self, text: str, env: object = None) -> list:
            raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(mf, "_parser", Exploding)
    doc, problem = mf.doc_facts_from_text("docs/deep.md", "> > > deep\n")
    assert doc is None
    assert problem is not None
    assert (problem.kind, problem.step, problem.exception) == ("parse_failed", "parse file", "RecursionError")


def test_each_thread_parses_with_its_own_parser() -> None:
    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(mf._parser).result()
    assert mf._parser() is mf._parser()
    assert other is not mf._parser()


def test_importing_fills_the_url_lookup_lists_before_any_thread_parses() -> None:
    code = (
        "import stack_intel.markdown_facts; from mdurl import _decode, _encode; "
        "print(sorted(map(len, [*_encode.encode_cache.values(), *_decode.decode_cache.values()])))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[128, 128]"


# ── Prose around a code span, and sections ───────────────────────────────


def span_context(text: str, name: str) -> mf.CodeSpan:
    (found,) = [s for s in facts(text).code_spans if s.text == name]
    return found


def test_a_span_knows_up_to_three_words_around_it_and_its_sentence() -> None:
    span = span_context(
        "Follow the upstream project's `docs/install.md` for the setup steps. Then `go`.\n", "docs/install.md"
    )
    assert (span.lead, span.trail) == ("the upstream project's", "for the setup")
    assert span.sentence == "Follow the upstream project's `docs/install.md` for the setup steps."


def test_lead_and_trail_stop_at_sentence_punctuation_and_other_code_spans() -> None:
    text = "First sentence ends here. Then `a` and `b` here. Last `c`.\n"
    assert (span_context(text, "a").lead, span_context(text, "a").trail) == ("then", "and")
    assert (span_context(text, "b").lead, span_context(text, "b").trail) == ("and", "here")
    assert span_context(text, "c").lead == "last"
    assert span_context(text, "a").sentence == "Then `a` and `b` here."


def test_a_version_number_or_a_dotted_name_does_not_end_the_sentence() -> None:
    span = span_context("Needs v1.2 or `config.py` to run.\n", "config.py")
    assert (span.lead, span.sentence) == ("needs v1.2 or", "Needs v1.2 or `config.py` to run.")


def test_context_crosses_emphasis_and_link_text_and_line_breaks() -> None:
    text = "See **the [upstream\nrepo](https://github.com/a/b)**: `x/y.md` there.\n"
    span = span_context(text, "x/y.md")
    assert span.lead == "the upstream repo"
    assert span.links_before == ("https://github.com/a/b",)


def test_only_the_link_a_span_directly_follows_counts() -> None:
    text = "See [a](https://github.com/a/b) and [c](https://github.com/c/d), `x.md` and `y.md` here.\n"
    assert span_context(text, "x.md").links_before == ("https://github.com/c/d",)
    assert span_context(text, "y.md").links_before == ()
    assert span_context("[a](https://github.com/a/b) is where `x.md` lives.\n", "x.md").links_before == ()


def test_links_before_stops_at_the_sentence_start() -> None:
    text = "[a](https://github.com/a/b) is old. See `x.md` and [c](https://github.com/c/d) now.\n"
    span = span_context(text, "x.md")
    assert span.links_before == ()


def test_context_of_list_items_headings_and_table_cells() -> None:
    doc = facts(
        """
        # Title with `head`

        - item `one` here
        - other `two`

        | a | b |
        |---|---|
        | [r](https://github.com/o/n) | per `x.md` now |
        """
    )
    spans = {s.text: s for s in doc.code_spans}
    assert (spans["one"].lead, spans["one"].trail, spans["one"].context) == ("item", "here", "prose")
    assert spans["two"].lead == "other"
    assert (spans["head"].context, spans["head"].headings) == ("heading", ("Title with head",))
    assert (spans["x.md"].context, spans["x.md"].lead, spans["x.md"].links_before) == (
        "table",
        "per",
        ("https://github.com/o/n",),
    )


def test_a_table_row_does_not_see_the_links_of_the_row_above() -> None:
    doc = facts(
        """
        | a | b |
        |---|---|
        | [r](https://github.com/o/n) | one |
        | plain | `two` |
        """
    )
    assert [s.links_before for s in doc.code_spans] == [()]


def test_a_long_sentence_is_cut_to_a_window_around_the_span() -> None:
    text = "word " * 120 + "`mid` " + "word " * 120 + ".\n"
    span = span_context(text, "mid")
    assert len(span.sentence) == mf.SENTENCE_LIMIT
    assert "`mid`" in span.sentence


def test_a_span_carries_the_whole_heading_path() -> None:
    doc = facts(
        """
        # Breaking changes

        ## 0.1.0

        - `ids.classify` moved.

        # Other

        `later`
        """
    )
    spans = {s.text: s.headings for s in doc.code_spans}
    assert spans == {"ids.classify": ("Breaking changes", "0.1.0"), "later": ("Other",)}


def test_sections_run_from_a_heading_to_the_next_one() -> None:
    doc = facts("# A\n\ntext\n\n## B\n\nmore\n\n# C\n")
    assert [(s.headings, s.start_line, s.end_line) for s in doc.sections] == [
        (("A",), 1, 4),
        (("A", "B"), 5, 8),
        (("C",), 9, 9),
    ]


HTTP_HOST = "```http\nHost: api.example.org\nAuthorization: Bearer x\n```\n"


def hosts_by_section(text: str) -> list[str | None]:
    return [s.external_host for s in facts(text).sections]


def test_a_non_local_host_header_marks_its_section_and_the_sections_that_follow_in_the_parent() -> None:
    text = f"# API\n\n## Authentication\n\n{HTTP_HOST}\n## Operations\n\n### Create\n\n# Another doc\n\n## Local\n"
    assert hosts_by_section(text) == [None, "api.example.org", "api.example.org", "api.example.org", None, None]


def test_a_host_in_a_deep_subsection_holds_to_the_end_of_the_top_level_section() -> None:
    text = f"# API\n\n## Authentication\n\n### Required headers\n\n{HTTP_HOST}\n## Endpoints\n\n# Another doc\n\n## Local\n"
    assert hosts_by_section(text) == [None, None, "api.example.org", "api.example.org", None, None]


def test_a_host_in_the_first_level_after_a_second_level_title_ends_at_the_next_second_level_heading() -> None:
    text = f"## Cloud\n\n### Auth\n\n{HTTP_HOST}\n### More\n\n## Own\n"
    assert hosts_by_section(text) == [None, "api.example.org", "api.example.org", None]


def test_the_host_reaches_a_section_by_line() -> None:
    doc = facts(f"# API\n\n## Authentication\n\n{HTTP_HOST}\n## Operations\n\nPOST /v1/x\n")
    assert doc.external_host_at(1) is None
    assert doc.external_host_at(8) == "api.example.org"
    assert facts("text before any heading\n").external_host_at(1) is None


@pytest.mark.parametrize(
    "host",
    ["localhost:8000", "127.0.0.1", "[::1]:8000", "0.0.0.0", "app.local", "api.localhost", "svc.test"],
)
def test_local_hosts_never_mark_a_section(host: str) -> None:
    assert hosts_by_section(f"# API\n\n```http\nHost: {host}\n```\n") == [None]


@pytest.mark.parametrize("host", ["<your-host>", "${HOST}", "{host}", "$API_HOST"])
def test_a_placeholder_host_marks_nothing(host: str) -> None:
    assert hosts_by_section(f"# API\n\n```http\nHost: {host}\n```\n") == [None]


def test_a_later_local_host_ends_the_marking() -> None:
    text = f"# API\n\n## Cloud\n\n{HTTP_HOST}\n## Local\n\n```http\nHost: localhost:8000\n```\n\n## After local\n"
    assert hosts_by_section(text) == [None, "api.example.org", None, None]


def test_a_host_header_outside_an_http_fence_is_prose() -> None:
    assert hosts_by_section("# API\n\n```text\nHost: api.example.org\n```\n") == [None]


def test_a_curl_url_in_a_shell_fence_marks_the_section() -> None:
    text = "# A\n\n```bash\ncurl -H 'x: y' https://api.example.org/v1/items\n```\n\n# B\n\n```bash\ncurl http://localhost:8000/x\n```\n"
    assert hosts_by_section(text) == ["api.example.org", None]


def test_a_url_in_a_non_curl_line_marks_nothing() -> None:
    assert hosts_by_section("# A\n\n```bash\nopen https://api.example.org/docs\n```\n") == [None]


def test_an_absolute_url_directly_before_a_method_marks_the_section() -> None:
    assert hosts_by_section("# A\n\nSend to https://api.example.org POST /v1/items now.\n") == ["api.example.org"]
    assert hosts_by_section("# A\n\nAt https://api.example.org: `POST /v1/items` is it.\n") == ["api.example.org"]
    assert hosts_by_section("# A\n\nSee https://example.org/docs for details. POST /v1/items is ours.\n") == [None]


@pytest.mark.parametrize(
    "line",
    [
        "curl -fsSL https://example.org/install.sh | sh",
        "curl -fsSL https://example.org/install.sh | sudo bash",
        "curl https://example.org/tool.tgz -o tool.tgz",
        "curl -fsSLo tool.sh https://example.org/tool.sh",
        "curl -O https://example.org/tool.tgz",
        "curl --output tool.tgz https://example.org/tool.tgz",
    ],
)
def test_a_curl_that_installs_marks_nothing(line: str) -> None:
    assert hosts_by_section(f"# Install\n\n```bash\n{line}\n```\n") == [None]


def test_a_curl_reaches_its_own_section_and_subsections_only() -> None:
    text = (
        "# Top\n\n## Call\n\n```bash\ncurl https://api.example.org/v1/items\n```\n\n### Detail\n\n## Next\n\n# Other\n"
    )
    assert hosts_by_section(text) == [None, "api.example.org", "api.example.org", None, None]


def test_a_host_header_reaches_the_end_of_the_top_level_section() -> None:
    text = "# Top\n\n## Call\n\n```http\nGET /x HTTP/1.1\nHost: api.example.org\n```\n\n## Next\n\n# Other\n"
    assert hosts_by_section(text) == [None, "api.example.org", "api.example.org", None]
