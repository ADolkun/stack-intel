"""Justfiles as just 1.59 reads them: which names a file defines, and how a repository's
justfiles, imports and modules settle the words of a command line.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Mapping
from typing import SupportsIndex, override

import pytest

from stack_intel import just_recipes
from stack_intel.definition_files import Target, Unreadable
from stack_intel.just_recipes import (
    JustFile,
    JustProject,
    Unsettled,
    _Lexer,
    just_file_from_bytes,
    ordered_recipes,
    recipes,
)


def _read(text: str) -> JustFile:
    found = just_file_from_bytes("justfile", textwrap.dedent(text).encode())
    assert isinstance(found, JustFile)
    return found


def _names(text: str) -> set[str]:
    found = _read(text)
    assert found.opaque is None, found.opaque
    return {recipe.name for recipe in found.recipes} | {alias.name for alias in found.aliases}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("x := '''\nfoo:\n  bar\n'''\nreal:\n  echo\n", {"real"}, id="triple-single-quoted"),
        pytest.param('x := """\nfoo:\n"""\nreal:\n  echo\n', {"real"}, id="triple-double-quoted"),
        pytest.param("x := ```\nfoo:\n```\nreal:\n  echo\n", {"real"}, id="triple-backtick"),
        pytest.param("x := 'a' + \\\n'b'\nreal:\n  echo\n", {"real"}, id="backslash-continuation"),
        pytest.param("x := ('a' +\n'b')\nreal:\n", {"real"}, id="open-parenthesis"),
        pytest.param(
            "x := if 'a' == 'b' {\n 'c'\n} else {\n 'd'\n}\nreal:\n  echo\n", {"real"}, id="if-else-expression"
        ),
        pytest.param("x := f'a{{ 'b' }}c'\nreal:\n", {"real"}, id="format-string"),
        pytest.param("#!/usr/bin/env just\n# foo:\nreal:\n", {"real"}, id="comments"),
        pytest.param("a:\n  echo {{ 'x' }} {{{{\n  echo '''\nb:\n  '''\nc:\n", {"a", "b", "c"}, id="quotes-in-a-body"),
        pytest.param("a: # comment\n  echo\n\n  echo still\nb:\n", {"a", "b"}, id="blank-line-in-a-body"),
        pytest.param("a param=('x' +\n'y'):\n  echo\n", {"a"}, id="default-across-lines"),
        pytest.param("@quiet a b +rest:\n  echo\n", {"quiet"}, id="quiet-recipe"),
        pytest.param(
            'name: dep (dep2 "arg") && after\n  echo\ndep:\ndep2 x:\nafter:\n',
            {"name", "dep", "dep2", "after"},
            id="dependencies",
        ),
        pytest.param("alias t := test\ntest:\n  echo\n", {"t", "test"}, id="alias"),
        pytest.param("export X := 'a'\nunexport Y\nset dotenv-load\na:\n", {"a"}, id="export-unexport-set"),
        pytest.param("\ufeffa:\n", {"a"}, id="byte-order-mark"),
        pytest.param("set fallback := false\na:\n", {"a"}, id="fallback-false"),
    ],
)
def test_column_0_text_that_is_not_an_item(text: str, expected: set[str]) -> None:
    assert _names(text) == expected


def test_a_recipe_header_says_whether_it_takes_parameters() -> None:
    found = _read(
        """\
        @quiet a b='x' +rest:
            echo
        star $exp *opt:
            echo
        bare: dep
            echo
        """
    )
    assert {recipe.name: recipe.parameters for recipe in found.recipes} == {
        "quiet": True,
        "star": True,
        "bare": False,
    }


def test_attributes_stacked_or_comma_separated() -> None:
    found = _read(
        """\
        [private]
        [group('x')]
        [group: 'y']
        a:
        [linux]
        b:
        [no-cd, script]
        [doc('hello')]
        c:
            echo
        _d:
        # above
        [doc: 'over']
        f:
        # kept
        [group('g')]
        g:
        """
    )
    assert [(r.name, r.private, r.systems, r.description) for r in found.recipes] == [
        ("a", True, False, None),
        ("b", False, True, None),
        ("c", False, False, "hello"),
        ("_d", True, False, None),
        ("f", False, False, "over"),
        ("g", False, False, "kept"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("set fallback\na:\n", id="set-fallback"),
        pytest.param("set fallback := true\na:\n", id="set-fallback-true"),
        pytest.param("set mystery\na:\n", id="unknown-setting"),
        pytest.param("set lists\na:\n", id="unstable-setting"),
        pytest.param("[mystery]\na:\n", id="unknown-attribute"),
        pytest.param("[private\na:\n", id="unclosed-attribute"),
        pytest.param("f(x) := x\na:\n", id="function-definition"),
        pytest.param("import x / 'y'\na:\n", id="computed-import-path"),
        pytest.param("import '''x'''\na:\n", id="triple-quoted-import"),
        pytest.param("import 'x/{{y}}.just'\na:\n", id="templated-import"),
        pytest.param('import "x\\ty"\na:\n', id="escaped-import"),
        pytest.param("[linux]\nimport 'x.just'\na:\n", id="os-gated-import"),
        pytest.param("a:\n\techo\n  echo\n", id="mixed-indentation"),
        pytest.param("a:\n    echo\n  echo\n", id="inconsistent-indentation"),
        pytest.param("a: ^\n", id="unknown-token"),
        pytest.param("x := 'unterminated\n", id="unterminated-string"),
        pytest.param("x := 'a' \\ 'b'\n", id="stray-backslash"),
    ],
)
def test_what_the_reader_does_not_model_makes_the_file_opaque(text: str) -> None:
    assert _read(text).opaque is not None


def test_a_file_that_is_not_utf_8_is_unreadable() -> None:
    assert isinstance(just_file_from_bytes("justfile", b"a:\n\xff\n"), Unreadable)


def test_names_and_ordered_recipes() -> None:
    data = b"alias b := build\n# Build it\nbuild:\n  echo\n[private]\nhidden:\n"
    assert recipes("justfile", data) == {"b", "build", "hidden"}
    assert ordered_recipes("justfile", data) == [Target("build", "Build it"), Target("hidden", None, True)]


def test_a_doc_attribute_whose_text_is_not_a_plain_string_is_flagged() -> None:
    assert _read("[doc(x)]\na:\n").unread_docs
    assert not _read("[doc]\na:\n").unread_docs


def _project(
    files: Mapping[str, str], *, untracked: frozenset[str] = frozenset(), dirs: frozenset[str] = frozenset()
) -> JustProject:
    texts = {rel: textwrap.dedent(text).encode() for rel, text in files.items()}
    tracked = frozenset(texts) - untracked
    parents = {rel.rsplit("/", 1)[0] for rel in texts if "/" in rel}
    return JustProject(texts, tracked, parents | dirs, lambda rel: just_file_from_bytes(rel, texts[rel]))


def _outcomes(project: JustProject, words: str, cwd: str = "", overrides: frozenset[str] = frozenset()) -> list[str]:
    return [step.outcome for step in project.steps(cwd, words.split(), overrides)]


MODULES = {
    "justfile": """\
        import 'just/extra.just'
        mod db
        mod site 'site/site.just'
        alias b := build
        alias m := db::migrate
        version := "1"
        build:
            echo
        test *args:
            echo
        [linux]
        linux-only:
        """,
    "just/extra.just": "lint:\n    echo\n",
    "db.just": "migrate:\n    echo\nseed count:\n    echo\n",
    "site/site.just": "serve:\n    echo\n",
}


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        ("build", ["ok"]),
        ("b", ["ok"]),
        ("m", ["ok"]),
        ("lint", ["ok"]),
        ("build lint", ["ok", "ok"]),
        ("test unit lint", ["ok", "argument", "argument"]),
        ("db migrate", ["module", "ok"]),
        ("db", ["ok"]),
        ("db::migrate", ["ok"]),
        ("db::migrate::", ["ok"]),
        ("db seed 3 build", ["module", "ok", "argument", "argument"]),
        ("site serve", ["module", "ok"]),
        ("nope", ["fail"]),
        ("nope build", ["fail", "after"]),
        ("db nope", ["module", "fail"]),
        ("db::nope", ["fail"]),
        ("nope::build", ["other"]),
        ("build::x", ["other"]),
        (":build", ["fail"]),
        ("a:b", ["fail"]),
        ("linux-only build", ["unknown", "after"]),
    ],
)
def test_a_command_line_is_settled_word_by_word(words: str, expected: list[str]) -> None:
    assert _outcomes(_project(MODULES), words) == expected


def test_an_override_of_a_variable_the_justfile_does_not_assign_is_unsettled() -> None:
    project = _project(MODULES)
    assert _outcomes(project, "build", overrides=frozenset({"version"})) == ["ok"]
    with pytest.raises(Unsettled, match="does not assign"):
        project.steps("", ["build"], frozenset({"other"}))


def test_the_nearest_justfile_at_or_above_the_directory_is_read() -> None:
    project = _project({"justfile": "root:\n", "backend/justfile": "worker:\n", "backend/app/x.py": ""})
    assert project.justfile("backend/app") == "backend/justfile"
    assert project.justfile("docs") == "justfile"
    assert _outcomes(project, "root", "backend") == ["fail"]
    assert project.candidates("backend/app", "backend/justfile") == [
        "backend/app/justfile",
        "backend/app/.justfile",
        "backend/app/Justfile",
        "backend/.justfile",
        "backend/Justfile",
    ]


def test_no_justfile_in_the_repository_is_none() -> None:
    project = _project({"backend/justfile": "worker:\n"})
    assert project.justfile("") is None
    with pytest.raises(Unsettled, match="looks above it"):
        project.steps("", ["worker"], frozenset())


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        pytest.param({"justfile": "a:\n", ".justfile": "b:\n"}, "more than one justfile", id="two-justfiles"),
        pytest.param({"justfile": "a:\n", "Justfile": "b:\n"}, "more than one justfile", id="two-cases"),
        pytest.param({"justfile": "import 'x.just'\na:\n"}, "does not track", id="absent-import"),
        pytest.param({"justfile": "import? 'x.just'\na:\n"}, "does not track", id="absent-optional-import"),
        pytest.param({"justfile": "import '/etc/x.just'\na:\n"}, "outside the repository", id="absolute-import"),
        pytest.param({"justfile": "import '~/x.just'\na:\n"}, "outside the repository", id="home-import"),
        pytest.param({"justfile": "import '../x.just'\na:\n"}, "outside the repository", id="leaving-import"),
        pytest.param({"justfile": "mod x\na:\n"}, "has no file", id="absent-module"),
        pytest.param({"justfile": "mod? x\na:\n"}, "optional module", id="absent-optional-module"),
        pytest.param({"justfile": "mod x '../x.just'\na:\n"}, "leaves the repository", id="leaving-module"),
        pytest.param(
            {"justfile": "mod x\na:\n", "x.just": "b:\n", "x/mod.just": "c:\n"}, "more than one file", id="ambiguous"
        ),
        pytest.param({"justfile": "mod x\nx:\n", "x.just": "b:\n"}, "twice", id="module-and-recipe"),
        pytest.param({"justfile": "a:\na:\n"}, "twice", id="duplicate-recipe"),
        pytest.param({"justfile": "alias a := b\na:\n"}, "twice", id="alias-and-recipe"),
        pytest.param({"justfile": "alias a := nope\nb:\n"}, "the alias a", id="alias-to-nothing"),
        pytest.param({"justfile": "alias a := b\nalias c := a\nb:\n"}, "the alias c", id="alias-to-an-alias"),
        pytest.param({"justfile": "set fallback\na:\n"}, "sets fallback", id="fallback"),
        pytest.param({"justfile": "import 'a.just'\nx:\n", "a.just": "import 'justfile'\n"}, "imports it", id="cycle"),
    ],
)
def test_what_just_rejects_or_the_reader_cannot_settle(files: Mapping[str, str], reason: str) -> None:
    with pytest.raises(Unsettled, match=reason):
        _project(files).steps("", ["a"], frozenset())


def test_duplicate_recipes_are_allowed_by_the_setting() -> None:
    assert _outcomes(_project({"justfile": "set allow-duplicate-recipes\na:\na:\n"}), "a") == ["ok"]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {"justfile": "set allow-duplicate-recipes\nbuild:\n    echo\nbuild target:\n    echo\n"},
            ["ok", "argument"],
            id="the-last-in-one-file-wins",
        ),
        pytest.param(
            {"justfile": "set allow-duplicate-recipes\nbuild target:\n    echo\nbuild:\n    echo\n"},
            ["ok", "fail"],
            id="the-last-takes-none",
        ),
        pytest.param(
            {
                "justfile": "set allow-duplicate-recipes\nimport 'x.just'\nbuild target:\n    echo\n",
                "x.just": "build:\n    echo\n",
            },
            ["ok", "argument"],
            id="the-shallower-wins-over-an-import",
        ),
        pytest.param(
            {
                "justfile": "set allow-duplicate-recipes\nbuild:\n    echo\nimport 'x.just'\n",
                "x.just": "build target:\n    echo\n",
            },
            ["ok", "fail"],
            id="the-shallower-wins-even-before-the-import",
        ),
        pytest.param(
            {
                "justfile": "set allow-duplicate-recipes\nimport 'x.just'\nimport 'y.just'\n",
                "x.just": "build:\n    echo\n",
                "y.just": "build target:\n    echo\n",
            },
            ["ok", "unknown"],
            id="two-imports-at-one-depth-are-not-settled",
        ),
    ],
)
def test_duplicate_recipes_follow_justs_precedence(files: Mapping[str, str], expected: list[str]) -> None:
    assert _outcomes(_project(files), "build api") == expected


def test_a_directory_named_like_a_justfile_is_unsettled() -> None:
    project = _project({"justfile": "a:\n", "Justfile/x": ""})
    with pytest.raises(Unsettled, match="directory of that name"):
        project.justfile("")


def test_an_untracked_justfile_is_unsettled() -> None:
    project = _project({"justfile": "a:\n", "web/justfile": "b:\n"}, untracked=frozenset({"web/justfile"}))
    with pytest.raises(Unsettled, match="does not track"):
        project.justfile("web")


def test_a_module_directory_holds_its_justfile() -> None:
    project = _project({"justfile": "mod tools\n", "tools/Justfile": "fmt:\n"})
    assert _outcomes(project, "tools fmt") == ["module", "ok"]


def test_random_bytes_never_stop_the_reader() -> None:
    import random

    rng = random.Random(11)
    seed = (
        b'set shell := ["bash", "-c"]\nimport? "x.just"\nmod db\nalias b := build\n'
        b'[private]\nbuild target="x" *rest: dep\n    echo "{{target}}" {{ f"a{{b}}" }}\n'
    )
    alphabet = b" :=-'\"`{}()[]@*+$?!&|,/\\\n\t\r#abcxyz_019"
    for _ in range(3000):
        data = bytearray(seed)
        for _ in range(rng.randint(1, 6)):
            data[rng.randrange(len(data))] = rng.choice(alphabet)
        found = just_file_from_bytes("justfile", bytes(data))
        assert isinstance(found, JustFile | Unreadable), bytes(data)


def _justfile_of(units: int) -> bytes:
    unit = (
        'build{n} target="x":\n    echo "{{{{target}}}} \'q\' {{{{ "a" + "b" }}}}" && ls\n\n# note\nv{n} := "{n}"\n\n'
    )
    return "".join(unit.format(n=n) for n in range(units)).encode()


class _CopyCounter(str):
    """A source that counts the characters each slice of it copies."""

    __slots__ = ()
    copied = 0

    @override
    def __getitem__(self, key: SupportsIndex | slice) -> str:
        part = str.__getitem__(self, key)
        _CopyCounter.copied += len(part)
        return part


def test_the_lexer_copies_each_character_a_bounded_number_of_times() -> None:
    data = _justfile_of(2000).decode()
    _CopyCounter.copied = 0
    tokens = _Lexer(_CopyCounter(data)).tokenize()
    assert tokens[-1].kind == "Eof"
    assert _CopyCounter.copied < 5 * len(data)


def test_a_long_run_of_blank_lines_in_a_recipe_is_searched_once(monkeypatch: pytest.MonkeyPatch) -> None:
    searches: list[int] = []
    solid = just_recipes._SOLID_RE

    class Counting:
        def search(self, text: str, start: int) -> re.Match[str] | None:
            found = solid.search(text, start)
            searches.append((found.start() if found is not None else len(text)) - start)
            return found

    monkeypatch.setattr(just_recipes, "_SOLID_RE", Counting())
    data = "a:\n    echo\n" + "\n" * 20000 + "    echo\nb:\n    echo\n"
    found = just_file_from_bytes("justfile", data.encode())
    assert isinstance(found, JustFile)
    assert [recipe.name for recipe in found.recipes] == ["a", "b"]
    assert sum(searches) < 2 * len(data)


@pytest.mark.scaling
def test_a_large_justfile_reads_in_linear_time() -> None:
    import scaling_check

    found = just_file_from_bytes("justfile", _justfile_of(11000))
    assert isinstance(found, JustFile)
    assert found.opaque is None
    assert len(found.recipes) == 11000
    scaling_check.assert_scales_linearly(_justfile_of, lambda data: just_file_from_bytes("justfile", data), 4000)
