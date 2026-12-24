"""The Bun version files the docs check reads, and which side of 1.5 a version or range is on."""

from __future__ import annotations

import pytest

from stack_intel.bun_declared import BunDeclaration, bun_declarations_from_bytes, era_of
from stack_intel.definition_files import Unreadable


@pytest.mark.parametrize(
    ("spec", "era"),
    [
        ("1.5.0", "new"),
        ("v1.5.0", "new"),
        ("1.5", "new"),
        ("1.5.x", "new"),
        ("1.6.2", "new"),
        ("=1.5.1", "new"),
        (">=1.5.0", "new"),
        (">= 1.5", "new"),
        (">1.4", "new"),
        ("^1.5.0", "new"),
        ("~1.5.2", "new"),
        ("1.5.0 - 1.9.0", "new"),
        ("^1.5.0 || ^2", "new"),
        ("2", "new"),
        ("1.4.5", "old"),
        ("1.4", "old"),
        ("1.4.x", "old"),
        ("<1.5", "old"),
        ("<=1.4.9", "old"),
        ("~1.4.0", "old"),
        ("^1.4.5 <1.5", "old"),
        ("1.3.0 || 1.4.5", "old"),
        ("1", "span"),
        ("1.x", "span"),
        ("*", "span"),
        ("", "span"),
        ("latest", "span"),
        ("lts", "span"),
        (">=1.4.5", "span"),
        ("^1.4.5", "span"),
        ("<=1.5.0", "span"),
        ("1.4.5 || 1.5.0", "span"),
        ("1.5.0-canary.1", "span"),
        ("not a version", "span"),
    ],
)
def test_a_version_or_range_is_new_old_or_spans_1_5(spec: str, era: str) -> None:
    assert era_of(spec) == era


def _read(rel: str, text: str) -> tuple[BunDeclaration, ...] | Unreadable:
    return bun_declarations_from_bytes(rel, text.encode())


def test_a_package_json_declares_bun_by_package_manager_and_engines() -> None:
    manifest = '{"packageManager": "bun@1.5.0+sha512.ab", "engines": {"bun": ">=1.4.5", "node": ">=18"}}'
    assert _read("web/package.json", manifest) == (
        BunDeclaration("web/package.json packageManager", "1.5.0"),
        BunDeclaration("web/package.json engines.bun", ">=1.4.5"),
    )
    assert _read("package.json", '{"packageManager": "pnpm@10.1.0"}') == ()
    assert _read("package.json", "[]") == ()
    assert isinstance(_read("package.json", "{"), Unreadable)


def test_a_bun_version_file_is_its_trimmed_text() -> None:
    assert _read(".bun-version", "1.4.5\n") == (BunDeclaration(".bun-version", "1.4.5"),)
    assert _read(".bun-version", "\n") == ()


def test_tool_versions_names_bun_among_other_tools() -> None:
    text = "nodejs 24.1.0\nbun 1.5.0 1.4.5  # newest first\n# bun 1.3.0\npython 3.14\n"
    assert _read(".tool-versions", text) == (
        BunDeclaration(".tool-versions", "1.5.0"),
        BunDeclaration(".tool-versions", "1.4.5"),
    )


@pytest.mark.parametrize("name", ["mise.toml", ".mise.toml", ".config/mise.toml"])
def test_a_mise_config_declares_bun_under_tools(name: str) -> None:
    for text, specs in [
        ('[tools]\nbun = "1.5.0"\n', ["1.5.0"]),
        ('[tools]\nbun = ["1.5", "1.4"]\n', ["1.5", "1.4"]),
        ('[tools]\nbun = { version = "latest" }\n', ["latest"]),
        ('[tools]\nnode = "24"\n', list[str]()),
        ("[tasks.lint]\nrun = 'x'\n", list[str]()),
    ]:
        assert _read(name, text) == tuple(BunDeclaration(f"{name} tools.bun", spec) for spec in specs)
    assert isinstance(_read(name, "[tools"), Unreadable)


@pytest.mark.parametrize("name", [".prototools", ".proto/.prototools"])
def test_a_prototools_file_declares_bun_at_the_top_level(name: str) -> None:
    assert _read(name, 'node = "24"\nbun = "1.5.0"\n') == (BunDeclaration(f"{name} bun", "1.5.0"),)
    assert _read(name, 'node = "24"\n') == ()
