"""``init_text.docs_url``: the link to a page of the docs at the release that is running, and a check that every
page and anchor the sources link to exists in ``docs/``.
"""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path

import pytest

from stack_intel import init_text, markdown_facts

ROOT = Path(__file__).resolve().parent.parent
BLOB = "https://github.com/ADolkun/stack-intel/blob"
CALL = re.compile(r"(?<![\w.])docs_url\(")
LITERAL = re.compile(r"""docs_url\(\s*(?:"([^"\n\\]*)"|'([^'\n\\]*)')\s*\)""")


def installed(monkeypatch: pytest.MonkeyPatch, version: str | None) -> None:
    def read(name: str) -> str:
        assert name == "stack-intel"
        if version is None:
            raise importlib.metadata.PackageNotFoundError(name)
        return version

    monkeypatch.setattr(importlib.metadata, "version", read)


@pytest.mark.parametrize(
    ("version", "ref"),
    [("1.2.3", "v1.2.3"), ("0.3.0rc8", "v0.3.0rc8"), ("1.2.3.dev4", "main"), ("1.2.3+local", "main"), (None, "main")],
    ids=["release", "release-candidate", "development", "local", "not-installed"],
)
def test_the_link_points_at_the_tag_of_the_running_release(
    monkeypatch: pytest.MonkeyPatch, version: str | None, ref: str
) -> None:
    installed(monkeypatch, version)
    assert init_text.docs_url("install.md#anchor") == f"{BLOB}/{ref}/docs/install.md#anchor"


def literal_pages(source: str) -> list[str]:
    """The page each ``docs_url`` call in ``source`` names; every call must pass one string literal."""
    calls = [call.start() for call in CALL.finditer(source) if not source[: call.start()].endswith("def ")]
    pages = [match.group(1) or match.group(2) for match in LITERAL.finditer(source)]
    assert len(pages) == len(calls), "a docs_url call whose argument is not one string literal"
    return pages


def test_a_call_with_anything_but_a_literal_is_found() -> None:
    assert literal_pages("x = docs_url(\"a.md#b\") + docs_url('c.md')\ndef docs_url(page):\n") == ["a.md#b", "c.md"]
    for source in ("docs_url(page)", 'docs_url("a.md" + b)', 'docs_url(f"{a}.md")'):
        with pytest.raises(AssertionError):
            literal_pages(source)


def test_every_page_and_anchor_the_sources_link_to_exists() -> None:
    linked = {
        page
        for path in sorted((ROOT / "src" / "stack_intel").glob("*.py"))
        for page in literal_pages(path.read_text("utf-8"))
    }
    for link in sorted(linked):
        page, _, anchor = link.partition("#")
        doc = ROOT / "docs" / page
        assert doc.is_file(), f"{link}: docs/{page} does not exist"
        if anchor:
            anchors = markdown_facts.parse_markdown(doc.read_text("utf-8")).anchors
            assert markdown_facts.match_anchor(anchor, anchors), f"{link}: docs/{page} has no anchor {anchor}"


def test_no_source_file_but_init_text_holds_a_docs_url() -> None:
    holders = [
        path.name
        for path in sorted((ROOT / "src" / "stack_intel").glob("*.py"))
        if path.name != "init_text.py"
        and re.search(r"github\.com/[^/\s\"']+/[^/\s\"']+/blob/", path.read_text("utf-8"))
    ]
    assert holders == []
