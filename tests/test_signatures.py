"""``symbol_resolve`` signatures: the whole declaration header on one line, built from the AST."""

from __future__ import annotations

import ast
import sys
import textwrap
from pathlib import Path
from typing import Unpack

import pytest
from fixture_repo import git_init, write
from mcp_fixtures import FakeCandidate, FakeSymbolResult
from typing_extensions import TypedDict

from stack_intel import presenters, queries, symbol_resolve, ts_bridge, ts_facts
from stack_intel.problems import Problem, diagnostic


def _signatures(source: str) -> dict[str, str]:
    text = textwrap.dedent(source)
    symbols = symbol_resolve.index_python_module(ast.parse(text), text)
    headers = symbol_resolve.python_signatures(text, symbols)
    return {symbol.name: headers[symbol.node] for symbol in symbols}


def test_multiline_async_def_is_one_complete_line() -> None:
    sigs = _signatures(
        """
        async def resolve_workspace(
            request: Request,
            workspace_id: str | None = None,
            /,
            *args: int,
            strict: bool = False,
            **extra: object,
        ) -> WorkspaceContext:
            return 1
        """
    )
    assert sigs["resolve_workspace"] == (
        "async def resolve_workspace(request: Request, workspace_id: str | None=None, /, *args: int, "
        "strict: bool=False, **extra: object) -> WorkspaceContext:"
    )


def test_decorators_and_body_are_not_in_the_header() -> None:
    sigs = _signatures(
        """
        @router.get("/x")
        @other
        def handler(a: int) -> None:
            pass
        """
    )
    assert sigs["handler"] == "def handler(a: int) -> None:"


def test_comments_in_the_parameter_list_are_dropped() -> None:
    sigs = _signatures(
        """
        def f(
            a,  # the first: (really)
            # a lone comment line
            b: int = 1,  # trailing
        ):
            pass
        """
    )
    assert sigs["f"] == "def f(a, b: int=1):"


def test_string_defaults_with_closing_parenthesis_and_colon() -> None:
    sigs = _signatures(
        '''
        def f(a: str = "x):", b: str = ":", c: str = """multi
        line""") -> dict[str, int]:
            pass
        '''
    )
    assert sigs["f"] == "def f(a: str='x):', b: str=':', c: str='multi\\nline') -> dict[str, int]:"


def test_pep_695_generics_and_type_alias() -> None:
    sigs = _signatures(
        """
        def first[T: (int, str), *Ts, **P](items: list[T], /) -> T:
            return items[0]

        class Box[T = int](Base[T], metaclass=Meta):
            pass

        type Pair[A, B = A] = tuple[A, B]
        """
    )
    assert sigs["first"] == "def first[T: (int, str), *Ts, **P](items: list[T], /) -> T:"
    assert sigs["Box"] == "class Box[T = int](Base[T], metaclass=Meta):"
    assert sigs["Pair"] == "type Pair[A, B = A] = tuple[A, B]"


def test_class_with_bases_and_keywords() -> None:
    sigs = _signatures(
        """
        class Model(Base, mixins.Audit, metaclass=Meta, table="t"):
            pass

        class Plain:
            pass
        """
    )
    assert sigs["Model"] == "class Model(Base, mixins.Audit, metaclass=Meta, table='t'):"
    assert sigs["Plain"] == "class Plain:"


def test_method_header_keeps_self() -> None:
    sigs = _signatures(
        """
        class C:
            async def run(self, n: int = 2) -> None:
                pass
        """
    )
    assert sigs["run"] == "async def run(self, n: int=2) -> None:"


def test_assignments_show_annotation_and_a_value_capped_at_80_characters() -> None:
    long_value = ", ".join(str(n) for n in range(60))
    sigs = _signatures(
        f"""
        LIMIT: int = 5
        Name: type[Base]
        a = b = None
        BIG = [{long_value}]
        """
    )
    assert sigs["LIMIT"] == "LIMIT: int = 5"
    assert sigs["Name"] == "Name: type[Base]"
    assert sigs["a"] == sigs["b"] == "a = b = None"
    assert sigs["BIG"].startswith("BIG = [0, 1, 2, ")
    assert sigs["BIG"].endswith(" …")
    assert len(sigs["BIG"]) == len("BIG = ") + 80


def test_long_header_is_capped_at_300_characters() -> None:
    params = ", ".join(f"parameter_{n}: int = {n}" for n in range(40))
    sigs = _signatures(f"def long({params}) -> None:\n    pass\n")
    signature = sigs["long"]
    assert len(signature) == 300
    assert signature.startswith("def long(parameter_0: int=0, ")
    assert signature.endswith(" …")


def test_header_under_the_cap_is_not_marked() -> None:
    sigs = _signatures("def f(a: int) -> int:\n    return a\n")
    assert not sigs["f"].endswith("…")


def test_value_too_deep_for_unparse_falls_back_to_the_source_line() -> None:
    chain = " + ".join(['"a"'] * 3000)
    sigs = _signatures(f"CHAIN = {chain}\n")
    assert sigs["CHAIN"].startswith('CHAIN = "a" + "a"')
    assert len(sigs["CHAIN"]) <= 300


@pytest.mark.parametrize(
    "source",
    [
        "def f(a, b=lambda x: (x, ')'), *, c: 'str' = \"\"\"a)\"\"\") -> 'X':\n    pass\n",
        "async def f[T](a: T = {'k': ':'}) -> T:\n    pass\n",
    ],
)
def test_header_reparses_as_a_declaration(source: str) -> None:
    (signature,) = _signatures(source).values()
    reparsed = ast.parse(f"{signature}\n    pass\n").body[0]
    original = ast.parse(source).body[0]
    assert isinstance(reparsed, ast.FunctionDef | ast.AsyncFunctionDef)
    assert isinstance(original, ast.FunctionDef | ast.AsyncFunctionDef)
    assert ast.dump(reparsed.args) == ast.dump(original.args)


@pytest.mark.skipif(sys.version_info < (3, 15), reason="unpacking in comprehensions is Python 3.15 syntax (PEP 798)")
def test_python_315_unpacking_comprehension_default() -> None:
    sigs = _signatures("def f(a=[*xs for xs in groups], b=None) -> None:\n    pass\n")
    assert sigs["f"] == "def f(a=[*xs for xs in groups], b=None) -> None:"


def test_indexing_does_not_build_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real = ast.unparse

    def counting(node: ast.AST) -> str:
        nonlocal calls
        calls += 1
        return real(node)

    monkeypatch.setattr(ast, "unparse", counting)
    text = "def f(a: int = 1) -> int:\n    return a\n\nclass C(B):\n    x: int = 2\n\nY = 3\n"
    symbols = symbol_resolve.index_python_module(ast.parse(text), text)
    assert [symbol.name for symbol in symbols] == ["f", "C", "x", "Y"]
    assert calls == 0
    symbol_resolve.python_signatures(text, symbols[:1])
    assert calls > 0


def test_candidates_build_headers_only_for_the_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = git_init(tmp_path)
    write(
        repo / "backend" / "a.py",
        "def target(a: int) -> int:\n    return a\n\ndef other(b: str = ')') -> str:\n    return b\n",
    )
    write(repo / "backend" / "b.py", "def another(c): ...\n")
    toolchain = ts_bridge.Toolchain("/node", "node", "24.0.0", "path", None, None, None, None, None, ())
    index = symbol_resolve.SymbolIndex(
        repo, ts_facts.FactsCache(repo, lambda: toolchain), symbol_resolve.SymbolLayout("backend", None, ("backend/",))
    )
    calls = 0
    real = ast.unparse

    def counting(node: ast.AST) -> str:
        nonlocal calls
        calls += 1
        return real(node)

    monkeypatch.setattr(ast, "unparse", counting)
    first = index.resolve("target", side="backend").candidates
    assert [c.signature for c in first] == ["def target(a: int) -> int:"]
    built = calls
    assert 0 < built < 6
    again = index.resolve("target", side="backend").candidates
    assert [c.signature for c in again] == ["def target(a: int) -> int:"]
    assert calls == built


def _backend_index(tmp_path: Path, files: dict[str, str]) -> symbol_resolve.SymbolIndex:
    repo = git_init(tmp_path)
    for name, text in files.items():
        write(repo / "backend" / name, text)
    toolchain = ts_bridge.Toolchain("/node", "node", "24.0.0", "path", None, None, None, None, None, ())
    index = symbol_resolve.SymbolIndex(
        repo, ts_facts.FactsCache(repo, lambda: toolchain), symbol_resolve.SymbolLayout("backend", None, ("backend/",))
    )
    index._python_files([])
    return index


def _cached_headers(index: symbol_resolve.SymbolIndex) -> list[dict[tuple[int, int], str]]:
    return [entry.signatures for entry in index._py.values()]


class ReadOptions(TypedDict, total=False, closed=True):
    stage: str


def test_a_file_changed_before_the_headers_are_read_gives_no_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _backend_index(tmp_path, {"a.py": "def target(a: int) -> int:\n    return a\n"})
    real = symbol_resolve.read_python_source

    def edit_then_read(
        path: Path, rel: str | None = None, **kwargs: Unpack[ReadOptions]
    ) -> tuple[str | None, Problem | None]:
        path.write_text("def delete_everything(force: bool = True) -> None:\n    pass\n")
        return real(path, rel, **kwargs)

    monkeypatch.setattr(symbol_resolve, "read_python_source", edit_then_read)
    result = index.resolve("target", side="backend")
    assert [(c.name, c.signature) for c in result.candidates] == [("target", "")]
    assert result.complete is False
    assert [problem.kind for problem in result.problems] == ["analysis_failed"]
    assert all(not headers for headers in _cached_headers(index))


def test_a_name_at_the_stored_position_must_still_define_the_symbol() -> None:
    old = "x = 1\n"
    symbols = symbol_resolve.index_python_module(ast.parse(old), old)
    assert symbol_resolve.python_signatures("y = 2\n", symbols) == {}
    assert symbol_resolve.python_signatures("x, y = 2, 3\n", symbols) == {(1, 0): "(x, y) = (2, 3)"}


def test_an_unreadable_file_gives_a_problem_and_no_cached_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _backend_index(tmp_path, {"a.py": "def target(a): ...\n"})
    problem = diagnostic("read_failed", stage="x", step="read file", file="backend/a.py", message="denied")
    monkeypatch.setattr(symbol_resolve, "read_python_source", lambda *_a, **_k: (None, problem))
    result = index.resolve("target", side="backend")
    assert [c.signature for c in result.candidates] == [""]
    assert result.complete is False
    assert [p.kind for p in result.problems] == ["read_failed"]
    assert all(not headers for headers in _cached_headers(index))
    monkeypatch.undo()
    assert [c.signature for c in index.resolve("target", side="backend").candidates] == ["def target(a):"]


def test_a_file_that_no_longer_parses_gives_a_problem_and_no_cached_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _backend_index(tmp_path, {"a.py": "def target(a): ...\n"})
    monkeypatch.setattr(symbol_resolve, "read_python_source", lambda *_a, **_k: ("def target(:\n", None))
    result = index.resolve("target", side="backend")
    assert [c.signature for c in result.candidates] == [""]
    assert result.complete is False
    assert [p.kind for p in result.problems] == ["parse_failed"]
    assert all(not headers for headers in _cached_headers(index))


def test_the_text_answer_omits_a_missing_signature_line() -> None:
    found = FakeSymbolResult([FakeCandidate("target", "backend/a.py", 1, 2, "function", "", "python", score=0.5)])
    result = queries.symbol_resolution("target", found, side="backend", kind=None, file_hint=None, limit=None)
    lines = presenters.symbol_resolution(result).text.splitlines()
    assert lines[2].startswith("  1. function")
    assert lines[3] == "     score 0.50"


def test_loop_and_walrus_headers_come_from_the_ast_not_the_source_line() -> None:
    sigs = _signatures(
        """
        é = "ü"; for_ = 1
        for item, other in make_items(  # trailing comment
            1, 2
        ):  # another
            pass
        if (walrus := compute(1)):  # note
            pass
        async def f():
            async for row in stream():
                pass
        """
    )
    assert sigs["item"] == sigs["other"] == "for (item, other) in make_items(1, 2):"
    assert sigs["walrus"] == "walrus := compute(1)"


def test_whitespace_runs_collapse_to_one_space() -> None:
    sigs = _signatures('X = "a\\n\\n   b" + \\\n    "c"\n')
    assert "  " not in sigs["X"]


def test_the_fallback_line_after_non_ascii_text_starts_at_the_node() -> None:
    chain = " + ".join(['"a"'] * 3000)
    sigs = _signatures(f"é = 'ü'; CHAIN = {chain}\n")
    assert sigs["CHAIN"].startswith('CHAIN = "a" + "a"')
