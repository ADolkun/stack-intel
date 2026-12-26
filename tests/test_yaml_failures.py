"""A reader of YAML answers "unread" for what PyYAML cannot read, and not for a bug of this project's."""

from __future__ import annotations

from typing import Any, Never

import pytest

from stack_intel import agent_frontmatter, app_runs

# One text for each error PyYAML lets through that is no `YAMLError`.
UNREADABLE = {
    "KeyError": "!!bool maybe",
    "IndexError": "!!int +",
    "ValueError": "2001-99-99T00:00:00Z: !!timestamp 2001-99-99",
    "AttributeError": "!!timestamp soon",
    "TypeError": "? !!merge [a]\n: 1",
    "RecursionError": "[" * 100_000,
}


def planted(*_args: object) -> Never:
    raise TypeError("planted")


@pytest.mark.parametrize("text", UNREADABLE.values(), ids=UNREADABLE)
def test_frontmatter_pyyaml_cannot_read_is_unreadable(text: str) -> None:
    read = agent_frontmatter.parse_frontmatter(
        f"---\nkey:\n  {text.replace(chr(10), chr(10) + '  ')}\n---\n", claude=False
    )

    assert read.present
    assert read.meta is None
    assert read.unreadable or read.error


def test_a_bug_in_the_frontmatter_loader_is_not_an_unreadable_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_frontmatter, "_children", planted)

    with pytest.raises(TypeError, match="planted"):
        agent_frontmatter.parse_frontmatter("---\nname: a\n---\n", claude=False)


def test_a_bug_while_a_list_is_tried_is_not_a_value_to_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_frontmatter.yaml, "safe_load", planted)

    with pytest.raises(TypeError, match="planted"):
        agent_frontmatter.parse_frontmatter("---\ntools: [a]\nx: y: z\n---\n", claude=True)


def compose(text: str) -> list[Any]:
    # No file here reaches a line that reads the repository.
    repo: Any = None
    return list(app_runs._compose(text, repo, "compose.yml"))


@pytest.mark.parametrize("text", UNREADABLE.values(), ids=UNREADABLE)
def test_a_compose_file_pyyaml_cannot_read_is_unread(text: str) -> None:
    assert compose(text) == []
    # One that names a server is reported as unread, not passed over.
    with pytest.raises(app_runs._Unreadable):
        compose(f"command: uvicorn app:app\nkey:\n  {text.replace(chr(10), chr(10) + '  ')}\n")


def test_a_bug_in_the_compose_reader_is_not_an_unread_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_runs, "_compose_lines", planted)

    with pytest.raises(TypeError, match="planted"):
        compose("services: {}\n")
