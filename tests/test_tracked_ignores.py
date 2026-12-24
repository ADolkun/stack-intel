"""The tracked ``.gitignore`` rules the docs check matches in-process (``tracked_ignores``)."""

from __future__ import annotations

import warnings

import pytest

from stack_intel.tracked_ignores import IgnoreRule, TrackedIgnores

FILES = {
    ".gitignore": (
        "# generated\n*.pb.go\n!keep.pb.go\n*\n*.*\n.*\n**\n?\ndist/\n/build\ninternal/pb/*.json\ndocs/**/*.tmp\n"
    ),
    "app/.gitignore": "*_pb2.py\n\\#notes.md\n",
    "tmp/.gitignore": "*\n!.gitignore\n",
}


def ignores(reads: list[str] | None = None) -> TrackedIgnores:
    def read(path: str) -> str | None:
        if reads is not None:
            reads.append(path)
        return FILES.get(path)

    return TrackedIgnores([*FILES, "app/x.py"], read)


@pytest.mark.parametrize(
    ("path", "rule"),
    [
        ("internal/pb/hello.pb.go", IgnoreRule(".gitignore", 2, "*.pb.go")),
        ("internal/pb/keep.pb.go", None),
        ("dist/old.js", IgnoreRule(".gitignore", 9, "dist/")),
        ("web/dist/old.js", IgnoreRule(".gitignore", 9, "dist/")),
        ("web/dist", None),
        ("build/x.js", IgnoreRule(".gitignore", 10, "/build")),
        ("web/build/x.js", None),
        ("internal/pb/a.json", IgnoreRule(".gitignore", 11, "internal/pb/*.json")),
        ("x/internal/pb/a.json", None),
        ("docs/a/b/c.tmp", IgnoreRule(".gitignore", 12, "docs/**/*.tmp")),
        ("app/m/x_pb2.py", IgnoreRule("app/.gitignore", 1, "*_pb2.py")),
        ("other/x_pb2.py", None),
        ("app/#notes.md", IgnoreRule("app/.gitignore", 2, "\\#notes.md")),
        ("tmp/settings.py", None),
        ("config/settings.py", None),
        ("a", None),
    ],
)
def test_only_specific_rules_in_scope_ignore_a_path(path: str, rule: IgnoreRule | None) -> None:
    assert ignores().rule_for(path) == rule


def test_each_gitignore_is_read_once_and_only_when_asked() -> None:
    reads: list[str] = []
    found = ignores(reads)
    for path in ["app/a_pb2.py", "app/b_pb2.py", "web/x.go"]:
        found.rule_for(path)
    assert sorted(reads) == [".gitignore", "app/.gitignore"]


def test_first_ignored_places_a_shortened_path_under_each_directory() -> None:
    texts = {f"p{i}/.gitignore": "*.tmp\n" for i in range(50)} | {"q/.gitignore": "pb/*.json\n", ".gitignore": "gen/\n"}
    found = TrackedIgnores(texts, texts.get)
    parents = ("", *(f"p{i}" for i in range(50)), "q")
    assert found.first_ignored(parents, "pb/x.tmp") == ("p0/pb/x.tmp", IgnoreRule("p0/.gitignore", 1, "*.tmp"))
    assert found.first_ignored(parents, "pb/x.json") == ("q/pb/x.json", IgnoreRule("q/.gitignore", 1, "pb/*.json"))
    assert found.first_ignored(parents, "pb/x.go") is None
    assert found.first_ignored(("",), "gen/pb/x.go") == ("gen/pb", IgnoreRule(".gitignore", 1, "gen/"))


@pytest.mark.parametrize(
    "pattern", ["[[:digit:]].py", "q[/]r.py", "[abc.py", "x.py\\", "*_*", "*-*", "*~", "[a\\]].py"]
)
def test_a_pattern_this_reading_cannot_take_or_that_names_nothing_ignores_nothing(pattern: str) -> None:
    texts = {".gitignore": f"{pattern}\n"}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        found = TrackedIgnores(texts, texts.get)
        assert [found.rule_for(path) for path in ["1.py", "q/r.py", "a.py", "x.py", "a_b", "a-b", "a~"]] == [None] * 7


def test_a_negation_this_reading_cannot_take_re_includes_everything() -> None:
    texts = {".gitignore": "*.pb.go\n![[:alpha:]].pb.go\n"}
    assert TrackedIgnores(texts, texts.get).rule_for("pb/x.pb.go") is None
