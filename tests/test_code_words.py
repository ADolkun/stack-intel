"""Code identifier words (``code_words``): what counts as a real use of a name."""

from __future__ import annotations

import random
import re
import textwrap
import time
from collections.abc import Callable

import pytest

from stack_intel import code_paths
from stack_intel import code_words as code_words_module
from stack_intel.code_words import (
    BUILTIN_WORDS,
    C_WORDS,
    IMPORT_ROOTS,
    LOCKFILE_NAMES,
    MAX_DOTTED_PARTS,
    PLAIN_WORDS,
    BoundModule,
    CodeWords,
    TopLevel,
    bound_by_module,
    code_words,
    code_words_from_bytes,
    definition_names,
    is_code_file,
    module_bindings,
    open_module,
    package_bindings_from_bytes,
    plain_words,
    python_words,
    words_fact,
)


def py(source: str) -> CodeWords:
    words, problems = python_words("backend/m.py", textwrap.dedent(source).lstrip("\n"))
    assert problems == []
    return words


def test_python_identifiers_of_every_kind_count() -> None:
    words = py(
        """
        import pkg.sub as alias_name
        from other.mod import thing as renamed

        class Config(Base):
            def method(self, arg_one, *rest, key_only=1, **extra):
                return call(keyword_arg=arg_one).attr_name

        try:
            pass
        except ValueError as caught:
            pass
        """
    )
    expected = {
        "pkg",
        "sub",
        "alias_name",
        "other",
        "mod",
        "thing",
        "renamed",
        "Config",
        "Base",
        "method",
        "self",
        "arg_one",
        "rest",
        "key_only",
        "extra",
        "call",
        "keyword_arg",
        "attr_name",
        "ValueError",
        "caught",
    }
    assert expected <= words.words


def test_comments_and_docstrings_do_not_count() -> None:
    words = py(
        '''
        """Module docstring names _stub_headers()."""

        def handler():
            """Calls removed_helper() first."""
            # legacy_name is gone
            return 1

        class Owner:
            """Has old_attribute."""
        '''
    )
    assert not {"_stub_headers", "removed_helper", "legacy_name", "old_attribute", "Module"} & words.words
    assert {"handler", "Owner"} <= words.words


def test_string_constants_count_word_by_word() -> None:
    words = py(
        """
        APP = "service_backend.main:app"
        settings.get("pg_max_retry_seconds")
        message = f"value {x} for some_setting"
        """
    )
    assert {"service_backend", "main", "app", "pg_max_retry_seconds", "some_setting", "for"} <= words.words
    assert "service_backend.main" in words.dotted


def test_attribute_chains_keep_every_dotted_window() -> None:
    words = py(
        """
        value = self.config.HeartbeatConfig.pg_max_retry_seconds
        result = make().first.second
        """
    )
    assert {
        "HeartbeatConfig.pg_max_retry_seconds",
        "self.config.HeartbeatConfig.pg_max_retry_seconds",
        "config.HeartbeatConfig",
        "first.second",
    } <= words.dotted
    # A chain on a call result has no name for its head.
    assert "make.first" not in words.dotted


def test_imports_give_dotted_texts() -> None:
    words = py(
        """
        import service_backend.core.db
        from service_backend.models import Appointment
        """
    )
    assert {"service_backend.core.db", "core.db", "service_backend.models.Appointment", "models.Appointment"} <= (
        words.dotted
    )


def test_python_syntax_error_falls_back_to_plain_words_with_a_limitation() -> None:
    words, problems = python_words("backend/broken.py", "def ok(:\n    # mentioned_in_comment\n")
    assert "mentioned_in_comment" in words.words
    (problem,) = problems
    assert (problem.kind, problem.is_diagnostic, problem.file, problem.line) == (
        "unparsable_code_file",
        False,
        "backend/broken.py",
        1,
    )


def test_python_over_the_parse_limit_is_read_as_plain_words_with_its_own_limitation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = "def defined_here():\n    pass\n# mentioned_in_comment\n"
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(source) - 1)
    words, problems = code_words_from_bytes("gen/big_pb2.py", source.encode())
    assert {"defined_here", "mentioned_in_comment"} <= words.words
    assert words.top is None
    (problem,) = problems
    assert (problem.kind, problem.is_diagnostic, problem.file, problem.line) == (
        "oversized_code_file",
        False,
        "gen/big_pb2.py",
        None,
    )
    assert problem.message.startswith("is over the 5 MiB parse limit for Python, so it is not parsed;")
    names, problems = package_bindings_from_bytes("gen/__init__.py", source.encode())
    assert (names, [p.kind for p in problems]) == (frozenset(), ["oversized_code_file"])
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(source))
    assert python_words("gen/big_pb2.py", source)[1] == []


def test_python_bytes_that_do_not_decode_give_the_words_of_a_lossy_decode_with_a_limitation() -> None:
    words, problems = code_words_from_bytes("backend/bad.py", b"latin_name = '\xff'\n")
    assert "latin_name" in words.words
    assert words.top is None
    assert [(p.kind, p.is_diagnostic) for p in problems] == [("undecodable_code_file", False)]


def test_python_bytes_with_a_nul_are_not_read_lossily() -> None:
    # UTF-16 spells an ASCII name with a NUL between its letters, so a lossy decode would not see it.
    words, problems = code_words_from_bytes("backend/wide.py", "\ufeffwide_name = 1\n".encode("utf-16-le"))
    assert words.words == frozenset()
    assert [(p.kind, p.step) for p in problems] == [("decode_failed", "decode file")]


def test_python_bytes_follow_the_coding_cookie() -> None:
    words, problems = code_words_from_bytes("backend/l1.py", b"# -*- coding: latin-1 -*-\nname_\xe9 = 1\n")
    assert problems == []
    assert "name_é" in words.words


@pytest.mark.parametrize(
    ("rel", "text", "word"),
    [
        ("frontend/a.tsx", "// commentWord\nexport const fetchArticles = () => api.get('/x')", "commentWord"),
        ("backend/schema.sql", "CREATE TABLE article_appointments (id int);", "article_appointments"),
        ("deploy/app.yaml", "env:\n  FEATURE_FLAG_KEY: x\n", "FEATURE_FLAG_KEY"),
        ("src/IProviderHosts.cs", "public interface IProviderHosts {}\n", "IProviderHosts"),
        ("app/HomeScreen.kt", "@Composable\nfun HomeScreen() {}\n", "HomeScreen"),
        ("app/MainActivity.java", "class MainActivity extends Activity {}\n", "MainActivity"),
        ("App/Info.plist", "<key>CFBundleIconFile</key>\n", "CFBundleIconFile"),
    ],
)
def test_non_python_files_give_plain_words(rel: str, text: str, word: str) -> None:
    words, problems = code_words(rel, text)
    assert problems == []
    assert word in words.words


def test_plain_words_keep_dotted_texts() -> None:
    words = plain_words("const x = api.client.get(); // HeartbeatConfig.value")
    assert {"api.client", "api.client.get", "client.get", "HeartbeatConfig.value"} <= words.dotted


def test_non_python_bytes_tolerate_undecodable_bytes() -> None:
    words, problems = code_words_from_bytes("frontend/a.ts", b"const good_name = '\xff';\n")
    assert problems == []
    assert "good_name" in words.words


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("backend/a.py", True),
        ("frontend/b.tsx", True),
        ("frontend/c.mjs", True),
        ("db/schema.sql", True),
        ("infra/main.tf", True),
        ("queries/requests.kql", True),
        ("prisma/schema.prisma", True),
        (".github/workflows/ci.yml", True),
        ("protos/x.proto", True),
        ("src/search.c", True),
        ("src/util.h", True),
        ("lib/x.cc", True),
        ("lib/x.cpp", True),
        ("lib/x.hpp", True),
        ("lib/x.hh", True),
        ("lib/x.hxx", True),
        ("lib/x.cxx", True),
        ("lib/x.inl", True),
        ("backend/Dockerfile", True),
        ("frontend/Dockerfile.dev", True),
        (".env.example", True),
        ("frontend/package-lock.json", False),
        ("backend/uv.lock", False),
        ("pnpm-lock.yaml", False),
        ("bun.lock", False),
        ("web/bun.lockb", False),
        ("docs/guide.md", False),
        ("assets/logo.png", False),
        (".env", False),
    ],
)
def test_code_file_selection(rel: str, expected: bool) -> None:
    assert is_code_file(rel) is expected


def test_c_words_drop_comments_and_keep_literals() -> None:
    source = textwrap.dedent(
        """
        #include "scandir.h"
        /* removed_helper() was here */
        void *f(int fd) { return mmap(0, 1, 1, 1, fd, 0); } // old_call()
        const char *url = "http://host/path"; int after_url;
        char quote = '"'; int after_quote;
        const char *raw = R"x(/* not_a_comment */)x"; int after_raw;
        #error don't stop_reading
        """
    )
    for rel in ("src/search.c", "src/a.h", "src/a.cc", "src/a.cpp", "src/a.hpp"):
        words, problems = code_words(rel, source)
        assert problems == []
        assert {
            "mmap",
            "scandir",
            "after_url",
            "after_quote",
            "not_a_comment",
            "after_raw",
            "stop_reading",
        } <= words.words
        assert not {"removed_helper", "old_call"} & words.words
    # A comment or raw string that never closes runs to the end of the file, as a compiler reads it.
    words = code_words("src/a.c", "int kept; /* tail\nint more;")[0].words
    assert "kept" in words
    assert not {"tail", "more"} & words
    assert {"kept", "tail"} <= code_words("src/a.cxx", 'int kept; auto s = R"(tail')[0].words


def test_c_words_have_their_own_fact_rows() -> None:
    # The same bytes under `.c` and under a suffix read as plain words give different words.
    assert words_fact("src/a.c") is C_WORDS
    assert words_fact("conf/a.yml") is PLAIN_WORDS


@pytest.mark.scaling
def test_c_comments_are_removed_in_linear_time() -> None:
    import scaling_check

    def make(n: int) -> str:
        return "".join(f'int f{i}(void) {{ return g("a // b", \'"\'); }} /* c{i} */ // d{i}\n' for i in range(n))

    scaling_check.assert_scales_linearly(make, lambda text: code_words("src/big.c", text), 4000)


@pytest.mark.scaling
@pytest.mark.parametrize("stray", ["/*", 'R"('])
def test_unterminated_c_comments_and_raw_strings_are_read_in_linear_time(stray: str) -> None:
    import scaling_check

    def make(n: int) -> str:
        return f"int x{n};\n" + f"{stray} y\n" * n

    scaling_check.assert_scales_linearly(make, lambda text: code_words("src/bad.cpp", text), 10000)


def test_dotted_texts_are_what_the_plain_patterns_find() -> None:
    # The linear patterns against the backtracking ones they replaced, on short texts of the characters
    # that decide a match: letters, digits, `_`, the separators, a non-ASCII letter and a space.
    plain = {
        code_words_module._DOTTED_RE: re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+"),
        code_words_module._RUST_PATH_RE: re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)+"),
    }
    rng = random.Random(7)
    for _ in range(20_000):
        text = "".join(rng.choice("aZ_09.: \u00e9") for _ in range(rng.randint(0, 12)))
        for linear, backtracking in plain.items():
            assert linear.findall(text) == backtracking.findall(text), text


@pytest.mark.scaling
@pytest.mark.parametrize(
    ("rel", "make"),
    [
        ("conf/blob.txt", lambda n: "data = " + "A1" * n + "\n"),
        ("backend/blob.py", lambda n: 'DATA = "' + "A1" * n + '"\n'),
        ("src/blob.rs", lambda n: "const DATA: &str = A1" + "A1" * n + ";\n"),
    ],
    ids=["plain", "python-string", "rust"],
)
def test_a_long_run_of_word_characters_is_read_in_linear_time(rel: str, make: Callable[[int], str]) -> None:
    import scaling_check

    scaling_check.assert_scales_linearly(make, lambda text: code_words(rel, text), 5000)


def test_bun_lockfiles_are_lockfiles() -> None:
    assert {"bun.lock", "bun.lockb"} <= LOCKFILE_NAMES


def test_builtins_are_known_words() -> None:
    assert {"len", "isinstance", "ValueError", "print"} <= BUILTIN_WORDS


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("", set()),
        ("__all__: list[str] = []\n", {"__all__"}),
        # `__all__` declares names a module `__getattr__` may serve.
        ('__all__ = ["Lazy", 1]\n__all__ += ("More",)\n', {"__all__", "Lazy", "More"}),
        ("from .mod import Thing\n", {"Thing"}),
        ("from .mod import Thing as Other\n", {"Other"}),
        ("import a.b\nimport c as d\n", {"a", "d"}),
        ("from .mod import *\n", set()),
        ("def f(): pass\nasync def g(): pass\nclass C: pass\n", {"f", "g", "C"}),
        ("x = 1\ny: int = 2\nz: int\na, (b, *c) = 1, (2, 3)\n", {"x", "y", "a", "b", "c"}),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .m import T\nelse:\n    U = 1\n",
            {"TYPE_CHECKING", "T", "U"},
        ),
        (
            "try:\n    from .m import A\nexcept ImportError:\n    B = None\nelse:\n    C = 1\nfinally:\n    D = 2\n",
            {"A", "B", "C", "D"},
        ),
        # A function body binds nothing at package level.
        ("def f():\n    from .m import Hidden\n", {"f"}),
    ],
)
def test_package_bindings(source: str, expected: set[str]) -> None:
    names, problems = package_bindings_from_bytes("backend/pkg/__init__.py", source.encode())
    assert (names, problems) == (frozenset(expected), [])


def test_package_bindings_of_a_file_that_does_not_parse_are_empty_with_its_limitation() -> None:
    names, problems = package_bindings_from_bytes("backend/pkg/__init__.py", b"def (:\n")
    assert names == frozenset()
    assert [p.kind for p in problems] == ["unparsable_code_file"]


def test_a_python_file_carries_what_it_binds_at_top_level_and_other_files_nothing() -> None:
    source = b"from .state import AuthState\nfrom .models import *\n\n\ndef build():\n    inner = 1\n"
    words, _ = code_words_from_bytes("pkg/errors.py", source)
    assert words.top == TopLevel(names=frozenset({"AuthState", "build"}), stars=((1, "models"),))
    words, _ = code_words_from_bytes("web/a.ts", b"export const AuthState = 1;\n")
    assert words.top is None


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("x = 1\n", TopLevel(names=frozenset({"x"}))),
        ("type UserId = int\n", TopLevel(names=frozenset({"UserId"}))),
        ('__all__ = ["A"]\n', TopLevel(names=frozenset({"__all__", "A"}), all=frozenset({"A"}))),
        (
            "__all__ = sorted(_LAZY)\n",
            TopLevel(names=frozenset({"__all__"}), all=frozenset(), all_dynamic=True),
        ),
        (
            '__all__ = ["A"]\n__all__.extend(B)\n',
            TopLevel(names=frozenset({"__all__", "A"}), all=frozenset({"A"}), all_dynamic=True),
        ),
        ("def __getattr__(name):\n    pass\n", TopLevel(names=frozenset({"__getattr__"}), getattr=True)),
        ("from pkg.models import *\n", TopLevel(stars=((0, "pkg.models"),))),
        ("from .. import *\n", TopLevel(stars=((2, ""),))),
    ],
)
def test_top_level_records_all_star_imports_and_module_getattr(source: str, expected: TopLevel) -> None:
    words, problems = python_words("pkg/m.py", source)
    assert (words.top, problems) == (expected, [])


def _modules(
    files: dict[str, str], roots: tuple[str, ...] = IMPORT_ROOTS
) -> dict[tuple[str, ...], tuple[BoundModule, ...]]:
    tops = {}
    for rel, source in files.items():
        words, _ = python_words(rel, textwrap.dedent(source))
        assert words.top is not None
        tops[rel] = words.top
    return dict(module_bindings(tops, roots))


def test_star_imports_are_followed_to_the_tracked_module() -> None:
    modules = _modules(
        {
            "pkg/__init__.py": "from .models import *\nfrom pkg.events import *\n",
            "pkg/models.py": "class UserModel: pass\nclass _Hidden: pass\n",
            "pkg/events.py": '__all__ = ["Event"]\nclass Event: pass\nclass Other: pass\n',
            "pkg/cycle_a.py": "from .cycle_b import *\nA = 1\n",
            "pkg/cycle_b.py": "from .cycle_a import *\nB = 1\n",
        }
    )
    assert bound_by_module(["pkg", "UserModel"], modules) == "pkg/__init__.py"
    assert bound_by_module(["pkg", "Event"], modules) == "pkg/__init__.py"
    # A star import takes `__all__` when there is one, else the public names.
    assert bound_by_module(["pkg", "Other"], modules) is None
    assert bound_by_module(["pkg", "_Hidden"], modules) is None
    assert bound_by_module(["cycle_a", "B"], modules) == "pkg/cycle_a.py"
    assert open_module(["pkg", "Anything"], modules) is None


@pytest.mark.parametrize(
    "files",
    [
        {"lazy.py": "_LAZY = {}\n__all__ = sorted(_LAZY)\n\ndef __getattr__(name):\n    return _LAZY[name]\n"},
        {"lazy.py": "from os.path import *\n"},
        {"lazy.py": "from .dyn import *\n", "dyn.py": "__all__ = sorted(NAMES)\n"},
        {"lazy.py": "from models import *\n", "a/models.py": "X = 1\n", "b/models.py": "Y = 1\n"},
    ],
    ids=["getattr", "untracked-star", "dynamic-all-star", "ambiguous-star"],
)
def test_a_module_that_may_bind_names_at_run_time_is_open(files: dict[str, str]) -> None:
    modules = _modules(files)
    assert bound_by_module(["lazy", "HeavyThing"], modules) is None
    assert open_module(["lazy", "HeavyThing"], modules) == "lazy.py"


def test_an_absolute_star_import_resolves_only_from_an_import_root() -> None:
    # A tracked `lib/enum.py` is not the standard library's `enum`.
    modules = _modules({"std/__init__.py": "from enum import *\n", "lib/enum.py": "class Mine: pass\n"})
    assert bound_by_module(["std", "Mine"], modules) is None
    assert open_module(["std", "IntEnum"], modules) == "std/__init__.py"
    src = _modules({"app/__init__.py": "from pkg.models import *\n", "src/pkg/models.py": "class Model: pass\n"})
    assert bound_by_module(["app", "Model"], src) == "app/__init__.py"
    backend = {"svc/__init__.py": "from core.base import *\n", "backend/core/base.py": "class Base: pass\n"}
    assert bound_by_module(["svc", "Base"], _modules(backend, ("", "backend/"))) == "svc/__init__.py"
    assert bound_by_module(["svc", "Base"], _modules(backend)) is None


def test_star_import_chains_resolve_in_linear_time() -> None:
    count = 400
    files = {
        f"p/m{i:03}.py": "".join(f"from .m{j:03} import *\n" for j in (i + 1, i + 2) if j < count) + f"N{i} = 1\n"
        for i in range(count)
    }
    started = time.perf_counter()
    modules = _modules(files)
    assert time.perf_counter() - started < 2.0
    assert bound_by_module(["m000", f"N{count - 1}"], modules) == "p/m000.py"


def test_a_long_dotted_chain_keeps_a_bounded_window_per_part() -> None:
    parts = [f"a{i}" for i in range(1200)]
    chain = ".".join(parts)
    for words in (plain_words(chain), py(f"import {chain}\n"), py(f"value = {chain}\n")):
        assert len(words.dotted) <= len(parts) * MAX_DOTTED_PARTS
        assert ".".join(parts[600 : 600 + MAX_DOTTED_PARTS]) in words.dotted
        assert ".".join(parts[600 : 600 + MAX_DOTTED_PARTS + 1]) not in words.dotted


def test_a_module_level_elif_chain_is_scanned_without_recursion() -> None:
    count = 3000
    source = "if X == 0:\n    A0 = 0\n" + "".join(f"elif X == {i}:\n    A{i} = {i}\n" for i in range(1, count))
    words, problems = python_words("backend/gen.py", source)
    assert problems == []
    assert words.top is not None
    assert {"A0", f"A{count - 1}"} <= words.top.names


def test_a_dotted_name_past_the_window_cap_is_found_by_its_windows() -> None:
    name = ".".join(f"p{i}" for i in range(MAX_DOTTED_PARTS + 4))
    words = plain_words(f"x = {name}")
    assert words.has_dotted(name)
    assert words.has_dotted(".".join(name.split(".")[2:]))
    other = name.replace(f"p{MAX_DOTTED_PARTS + 2}", "q")
    assert not words.has_dotted(other)
    assert not words.has_dotted(f"{name}.more")
    assert not plain_words(f"x = {other}").has_dotted(name)


def test_definition_names_are_what_a_line_may_bind_and_not_what_it_only_uses() -> None:
    text = (
        "class Box(Base):\n"
        "    async def run(self, item):\n"
        "        self.size = os.sep\n"
        "        if (found := item) == other: pass\n"
        "        global hits, misses\n"
        "        counts[key] += 1\n"
        "label: str\n"
        "print(value, sep=sep2)\n"
    )
    assert definition_names(text) == {"Box", "run", "found", "hits", "misses", "label"}


def test_definition_names_of_text_that_does_not_tokenize_are_every_word() -> None:
    # Since Python 3.12 the tokenizer rejects a control character such as ESC.
    assert definition_names("used_name \x1b[0m\n") == {"used_name", "m"}


@pytest.mark.parametrize(
    "rel",
    [
        "a.cs",
        "a.cshtml",
        "a.vb",
        "a.resx",
        "a.razor",
        "a.java",
        "a.kt",
        "a.kts",
        "a.swift",
        "a.rb",
        "a.php",
        "a.scala",
        "a.dart",
        "a.m",
        "a.mm",
        "a.ex",
        "a.exs",
        "a.ps1",
        "a.fs",
        "a.vue",
        "a.svelte",
        "a.astro",
        "a.xml",
        "a.xaml",
        "a.csproj",
        "Directory.Build.props",
        "a.targets",
        "Info.plist",
    ],
)
def test_the_words_of_a_language_with_no_definition_reader_count(rel: str) -> None:
    assert is_code_file(rel)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_a_utf16_file_spells_its_words(encoding: str) -> None:
    words, problems = code_words_from_bytes("a.ps1", "\ufefffunction Get-Widget {}".encode(encoding))
    assert problems == []
    assert "Widget" in words.words
