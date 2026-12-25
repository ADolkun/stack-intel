"""The README is PyPI's long description, and PyPI renders a relative link as a 404."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import override

import pytest
from markdown_it import MarkdownIt
from markdown_it.token import Token

README = Path(__file__).resolve().parent.parent / "README.md"


def _parse() -> list[Token]:
    return MarkdownIt("commonmark").enable("table").parse(README.read_text(encoding="utf-8"))


def _targets(tokens: list[Token]) -> Iterator[str]:
    for token in tokens:
        if token.type == "link_open":
            yield str(token.attrs["href"])
        elif token.type == "image":
            yield str(token.attrs["src"])
        if token.children:
            yield from _targets(token.children)


def test_readme_links_are_absolute_or_same_page_anchors() -> None:
    targets = list(_targets(_parse()))
    assert targets, "no links found: the parser no longer sees the README's links"
    assert [t for t in targets if not t.startswith(("https://", "http://", "#"))] == []


class _HtmlTargets(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if not value:
                continue
            if name in ("href", "src", "poster", "data", "xlink:href"):
                self.targets.append(value)
            elif name == "srcset":
                self.targets.extend(candidate.split()[0] for candidate in value.split(",") if candidate.strip())


def _html_fragments(tokens: list[Token]) -> Iterator[str]:
    for token in tokens:
        if token.type in ("html_block", "html_inline"):
            yield token.content
        if token.children:
            yield from _html_fragments(token.children)


def test_readme_html_links_are_absolute_or_same_page_anchors() -> None:
    """Links inside raw HTML are not link tokens, so the test above would not see them."""
    parser = _HtmlTargets()
    for fragment in _html_fragments(_parse()):
        parser.feed(fragment)
    parser.close()
    assert parser.targets, "no href, src or srcset found: the parser no longer sees the README's HTML"
    assert [t for t in parser.targets if not t.startswith(("https://", "http://", "#"))] == []


@pytest.mark.os_dependent
def test_the_demo_picture_is_what_the_script_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACK_INTEL_CACHE_DIR", str(tmp_path / "cache"))
    script = README.parent / "scripts" / "readme-demo.py"
    spec = importlib.util.spec_from_file_location("readme_demo", script)
    assert spec is not None
    assert spec.loader is not None
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    repo = tmp_path / "repo"
    repo.mkdir()
    demo.build_repo(repo)
    assert demo.render(demo.run_doc_check(repo)) == demo.OUTPUT.read_text(encoding="utf-8"), (
        "rewrite it with: uv run --locked python scripts/readme-demo.py"
    )
