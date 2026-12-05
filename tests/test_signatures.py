"""``symbol_resolve`` signatures: the whole declaration header on one line, built from the AST."""

from __future__ import annotations

import ast
import sys
import textwrap

import pytest

from stack_intel import symbol_resolve
from stack_intel.code_paths import split_source_lines


def _signatures(source: str) -> dict[str, str]:
    text = textwrap.dedent(source)
    symbols = symbol_resolve.index_python_module(ast.parse(text), split_source_lines(text))
    return {symbol.name: symbol.signature for symbol in symbols}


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
