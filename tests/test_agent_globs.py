"""Glob matching under the most lenient reading any known reader uses: a
verdict is ``no_match`` only when no reading matches a file or directory.
"""

from __future__ import annotations

import random
import re
import time

import pytest

from stack_intel import agent_globs
from stack_intel.agent_globs import (
    _matcher,
    glob_groups,
    glob_verdict,
    literal_directory,
    path_glob,
    sample_paths,
    split_globs,
)

FILES = frozenset(
    {
        "README.md",
        "docs/guide.md",
        "docs/deep/notes.md",
        "src/api/handler.py",
        "src/ui/view.tsx",
        "src/ui/view.ts",
        "app/[id]/page.tsx",
        ".github/workflows/ci.yml",
        "packages/web/src/a.ts",
        "web/src/components/a.tsx",
    }
)
DIRS = frozenset({"docs", "docs/deep", "src", "src/api", "src/ui", "app", "app/[id]", "packages/web/src"})
PATHS = FILES | DIRS


@pytest.mark.parametrize(
    "glob",
    [
        "*.md",
        "guide.md",
        "/*.md",
        "/docs/guide.md",
        "docs/*/notes.md",
        "src/**/*.py",
        "src/**",
        "src/ui/view.?s",
        "src/ui/*.{ts,tsx}",
        "src/ui/*.{ js, ts }",
        "src/{api,web}/*.py",
        "src/{api}/handler.py",
        "src/[au]pi/handler.py",
        "src/u[a-j]/**",
        "app/[id]/page.tsx",
        "src/ui/",
        "./docs/*.md",
        "././docs/*.md",
        "**/*.yml",
        "**/*.TS",
        "README.MD",
        "SRC/API/**",
        "src/api",
        "src/components/*.tsx",
        "*.py",
        "*",
        "**",
        "**/*",
        "**/**/**/*.md",
    ],
)
def test_globs_some_reader_matches(glob: str) -> None:
    assert glob_verdict(glob, PATHS) == "matches"


@pytest.mark.parametrize(
    "glob",
    [
        "*.rs",
        "/guide.md",
        "/src/*.ts",
        "src/ui/*.{js,jsx}",
        "src/{web,lib}/**",
        "src/[!a]pi/**",
        "app/[xy]/page.tsx",
        "src/renamed/**",
        "src/api/[id",
        "src/[z-a]/handler.py",
        "lib",
    ],
)
def test_globs_no_reader_matches(glob: str) -> None:
    assert glob_verdict(glob, PATHS) == "no_match"


def test_a_trailing_globstar_matches_the_directory_itself() -> None:
    assert glob_verdict("empty/**", frozenset({"empty"})) == "matches"
    assert glob_verdict("src/**", frozenset({"packages/web/src/a.ts"})) == "matches"


@pytest.mark.parametrize(
    "glob",
    ["!src/**", "src/@(api|ui)/**", "src/+(api)/**", "src/\\*.py", "src/[[:alpha:]]pi/**", "src/{1..3}/**", "x" * 300],
)
def test_unmodelled_constructs_skip_the_existence_check(glob: str) -> None:
    assert glob_verdict(glob, PATHS) == "unmodelled"


def test_globs_past_the_expansion_bound_are_unmodelled() -> None:
    assert glob_verdict("x/" + "{a,b,c,d}" * 4, PATHS) == "unmodelled"


@pytest.mark.parametrize(
    ("glob", "path"),
    [
        ("*a*a*a*a/*a*a*a*b", "a" * 40 + "/" + "a" * 40),
        ("*a*a*a*a/*a*a*a*a/*a*a*a*a/*a*a*a*b", "/".join(["a" * 40] * 4)),
        ("a/**/b/**/c/**/d/**/e/**/zz", "a/" + "b/c/d/e/" * 10 + "z"),
    ],
    ids=["two-segments", "four-segments", "many-globstars"],
)
def test_wildcards_never_backtrack(glob: str, path: str) -> None:
    started = time.perf_counter()
    assert glob_verdict(glob, frozenset({path})) == "no_match"
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    ("glob", "path"),
    [
        ("*a*b*c*d*e*/zz", "xaybzcwdveu/zz"),
        ("a/**/b/**/c/**/d/**/e/**/zz", "a/1/b/c/2/d/e/zz"),
        ("src/**/x/**/*.ts", "src/a/x/b/c.ts"),
        ("src/*.ts", "SRC/A.TS"),
    ],
)
def test_many_wildcards_still_match(glob: str, path: str) -> None:
    assert glob_verdict(glob, frozenset({path})) == "matches"


def test_repeated_globstars_collapse_and_stay_fast() -> None:
    deep = "/".join(f"d{i}" for i in range(17)) + "/file"
    started = time.perf_counter()
    assert glob_verdict("**/" * 25 + "zz", frozenset({deep})) == "no_match"
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    "glob", ["src/[z-a].ts", "src/[a-[]", "[", "]", "[]]", "[!]", "a[--z]", "x[a&&b]", "y[a~~b]", "[^]", "{,}", "{"]
)
def test_no_glob_raises(glob: str) -> None:
    assert glob_verdict(glob, PATHS) in ("matches", "no_match", "unmodelled")


@pytest.mark.parametrize(
    ("value", "groups"),
    [
        ("src/**, lib/**", [("src/**", (("src/**", False),)), ("lib/**", (("lib/**", False),))]),
        ("src/**,,lib/**, ", [("src/**", (("src/**", False),)), ("lib/**", (("lib/**", False),))]),
        (
            "src/*.{ts,tsx}, lib/**",
            [("src/*.{ts,tsx}", (("src/*.{ts,tsx}", True),)), ("lib/**", (("lib/**", False),))],
        ),
        ("src/[a,b].ts", [("src/[a,b].ts", (("src/[a,b].ts", True),))]),
        ("src/*.{ts}", [("src/*.{ts}", (("src/*.{ts}", False),))]),
        (
            ["src/**/*.ts, lib/**/*.ts "],
            [("src/**/*.ts, lib/**/*.ts", (("src/**/*.ts", False), ("lib/**/*.ts", False)))],
        ),
        ([["src/**"], 3, None, " "], [("src/**", (("src/**", False),))]),
        (3, []),
        (None, []),
    ],
)
def test_glob_groups_flatten_split_and_drop(value: object, groups: list[object]) -> None:
    assert glob_groups(value) == groups


def test_comma_strings_split_outside_braces_and_brackets() -> None:
    assert split_globs("src/[a,b].ts, x/*.{a,b}, y") == ["src/[a,b].ts", "x/*.{a,b}", "y"]


@pytest.mark.parametrize(
    ("glob", "directory", "samples"),
    [
        ("gen/**/*.ts", "gen", ["gen/.ts", "gen/x.ts"]),
        ("/src/gen/*.py", "src/gen", ["src/gen/.py", "src/gen/x.py"]),
        ("**/.env*", "", [".env", ".envx"]),
        ("src/[ab]/?.md", "src", ["src/a/x.md"]),
        ("src/api", "src", ["src/api"]),
    ],
)
def test_literal_directory_and_sample_paths(glob: str, directory: str, samples: list[str]) -> None:
    assert literal_directory(glob) == directory
    assert sample_paths(glob) == samples


@pytest.mark.parametrize(
    ("glob", "path", "verdict"),
    [
        ("docs/[B-a]*.md", "docs/x.md", "matches"),
        ("docs/[Z-a]*.md", "docs/x.md", "no_match"),
        ("docs/[A-_]*.md", "docs/x.md", "matches"),
        ("docs/[A-z]*.md", "docs/_index.md", "matches"),
        ("docs/[A-z]*-*-*.md", "docs/_a-b-c.md", "matches"),
        ("docs/[B-a]*-*-*.md", "docs/x-b-c.md", "matches"),
        ("docs/?stanbul.md", "docs/İstanbul.md", "matches"),
        ("docs/?stanbul-*-*.md", "docs/İstanbul-a-b.md", "matches"),
        ("docs/k.md", "docs/K.md", "matches"),
    ],
)
def test_case_folds_per_character_with_bounds_in_their_case(glob: str, path: str, verdict: str) -> None:
    assert glob_verdict(glob, frozenset({path})) == verdict


_ATOMS = [
    "a", "b", "A", "B", "z", "_", ".", "-", "/", "*", "**", "**/", "?",
    "[ab]", "[!a]", "[^b]", "[a-c]", "[A-C]", "[A-z]", "[B-a]", "[]a]", "[a-]", "[-a]", "[0-9]",
    "ß", "İ", "K", "k",
]  # fmt: skip
_PATH_CHARS = "abzABZ_.-/ 0ßSsİiıKkK"


def test_the_automaton_agrees_with_the_regex() -> None:
    """Both read each glob character through the same one-character regexes
    (``re``'s per-character case folding), so they agree on every pair.
    """
    rng = random.Random(20261119)
    compared = 0
    for _ in range(4000):
        pattern = "".join(rng.choice(_ATOMS) for _ in range(rng.randint(1, 6)))
        try:
            fast, slow = (
                _matcher(pattern, classes=True, engine="regex"),
                _matcher(pattern, classes=True, engine="automaton"),
            )
        except re.error:
            continue
        for _ in range(60):
            path = "".join(rng.choice(_PATH_CHARS) for _ in range(rng.randint(0, 14)))
            assert fast.matches(path) == slow.matches(path), (pattern, path)
            compared += 1
    assert compared > 150_000


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("docs/**/*.md", "docs/a.md", True),
        ("docs/**/*.md", "docs/x/y/a.md", True),
        ("tools/*/README.md", "tools/a/b/README.md", False),
        ("app/[id]/*.tsx", "app/[id]/page.tsx", True),
        ("app/[id]/*.tsx", "app/i/page.tsx", False),
        ("src/*.{ts,tsx}", "src/a.ts", False),
        ("src/*.{ts,tsx}", "src/a.{ts,tsx}", True),
        ("src/*.py", "src/A.PY", False),
        ("*.md", ".hidden.md", True),
        ("a/?", "a/", False),
        ("a/?", "a//", False),
    ],
)
def test_a_path_glob_is_case_sensitive_with_literal_brackets_and_braces(
    pattern: str, path: str, expected: bool
) -> None:
    assert path_glob(pattern).matches(path) is expected


def _reference_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def test_a_path_glob_agrees_with_the_regex_it_replaced() -> None:
    rng = random.Random(20261204)
    atoms = ["a", "b", "A", ".", "-", "/", "*", "**", "**/", "?", "[a]", "{a,b}", "[id]"]
    chars = "abAB./-[]{},id"
    for _ in range(3000):
        pattern = "".join(rng.choice(atoms) for _ in range(rng.randint(1, 7)))
        reference, matcher = _reference_regex(pattern), path_glob(pattern)
        for _ in range(40):
            path = "".join(rng.choice(chars) for _ in range(rng.randint(0, 12)))
            assert matcher.matches(path) == (reference.fullmatch(path) is not None), (pattern, path)


def test_a_path_glob_with_many_wildcards_does_not_backtrack() -> None:
    """The regex it replaced runs for minutes on this pair."""
    pattern = "src/" + "*a" * 14 + "*.py"
    matcher = path_glob(pattern)
    assert matcher.regex is None
    assert not matcher.matches("src/" + "a" * 40 + ".txt")
    assert matcher.matches("src/" + "a" * 40 + ".py")


def test_the_automaton_memo_stays_bounded_without_changing_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_globs, "_MAX_MOVES", 500)
    pattern = "*a" + "?" * 30 + "*b*c"
    automaton, regex = (
        _matcher(pattern, classes=False, engine="automaton"),
        _matcher(pattern, classes=False, engine="regex"),
    )
    rng = random.Random(20261205)
    for _ in range(60):
        path = "".join(rng.choice("ab") for _ in range(120)) + rng.choice(["c", "x"])
        assert automaton.matches(path) == regex.matches(path)
        assert len(automaton.moves) <= 500
