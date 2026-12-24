"""Protocol oracle cases: one class against one Protocol each, with what ty decides.

A case id ends in the verdict the Protocol matcher owes it, after ``__``:

- ``explicit``: the class's lineage names the Protocol; ``extending``: the class is itself a
  Protocol that extends it; ``structural``: every member is compatible. ty accepts all three.
- ``mismatch``: a member is incompatible; ``partial``: a member is missing and none is
  incompatible. ty rejects both.
- ``undecided``: the matcher cannot prove it either way; ``UNDECIDED`` holds the reason.
- ``unlisted``: below the listing threshold. A class with a base outside the repository may be
  accepted by ty and still unlisted.

For the last two the case gives ty's verdict (``accepts``); for the others it follows from the
verdict. A rejected case names the member ty reports (``member``) and how it fails
(``failure``): ty names one failing member, the first in name order, not declaration order. With
one failing member a ``mismatch`` fails as ``incompatible`` and a ``partial`` as ``missing``; any
other rejected case gives its ``failure``. Every case is the package ``case_<id>``; ``files`` maps
paths inside it to their text, and ``implementer`` and ``protocol`` are ``module:qualname`` within
the package. ``diagnostics`` lists the codes ty reports in the case's own files, once per
diagnostic, so a typo in a case, which ty would read as Unknown and accept, fails the oracle.

The cells measured with ty 1.2.0 when the matching rules were written are all here, so a ty that
decides one of them differently fails the oracle test before the pin moves.
"""

from __future__ import annotations

import textwrap
from typing import Literal, NamedTuple, get_args

Verdict = Literal["explicit", "extending", "structural", "mismatch", "partial", "undecided", "unlisted"]
ACCEPTED: frozenset[Verdict] = frozenset({"explicit", "extending", "structural"})
REJECTED: frozenset[Verdict] = frozenset({"mismatch", "partial"})
Failure = Literal["incompatible", "missing"]
_ONE_FAILURE: dict[Verdict, Failure] = {"mismatch": "incompatible", "partial": "missing"}


class ProtocolCase(NamedTuple):
    files: dict[str, str]
    implementer: str = "m:C"
    protocol: str = "m:P"
    type_params: int = 0
    accepts: bool | None = None
    member: str | None = None
    failure: Failure | None = None
    diagnostics: tuple[str, ...] = ()


_VERDICTS: tuple[Verdict, ...] = get_args(Verdict)


def verdict(case_id: str) -> Verdict:
    name = case_id.rpartition("__")[2]
    for known in _VERDICTS:
        if known == name:
            return known
    raise ValueError(f"{case_id}: the id does not end in a verdict")


def ty_accepts(case_id: str, case: ProtocolCase) -> bool:
    if case.accepts is not None:
        return case.accepts
    return verdict(case_id) in ACCEPTED


def ty_failure(case_id: str, case: ProtocolCase) -> Failure | None:
    if case.failure is not None or ty_accepts(case_id, case):
        return case.failure
    return _ONE_FAILURE.get(verdict(case_id))


_PRELUDE = """\
import ast
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import cached_property
from typing import Any, ClassVar, Final, Generic, Literal, NamedTuple, Protocol, Self, TypeVar, overload
"""


class _Protocol(NamedTuple):
    name: str
    text: str


def _protocol(name: str, text: str) -> _Protocol:
    return _Protocol(name, textwrap.dedent(text))


def _against(
    protocol: _Protocol,
    impl: str,
    *,
    implementer: str = "C",
    type_params: int = 0,
    accepts: bool | None = None,
    member: str | None = None,
    failure: Failure | None = None,
    diagnostics: tuple[str, ...] = (),
    modules: dict[str, str] | None = None,
) -> ProtocolCase:
    """A case of one module ``m``: the prelude, ``protocol``'s text and ``impl``; ``modules`` are more
    files of the package, by path.
    """
    text = f"{_PRELUDE}\n{protocol.text}\n{textwrap.dedent(impl)}"
    more = {path: textwrap.dedent(source) for path, source in (modules or {}).items()}
    return ProtocolCase(
        {"__init__.py": "", "m.py": text, **more},
        implementer=f"m:{implementer}",
        protocol=f"m:{protocol.name}",
        type_params=type_params,
        accepts=accepts,
        member=member,
        failure=failure,
        diagnostics=diagnostics,
    )


_RUNNER = _protocol(
    "Runner",
    """
    class Req: ...
    class Ev: ...
    class Resp: ...
    class Words: ...

    class Runner(Protocol):
        def run(self, request: Req) -> AsyncIterator[Ev]: ...
    """,
)

_RUN_REQUEST = _protocol(
    "Runner",
    """
    class RunRequest: ...
    class Event: ...
    class Context: ...
    class Req: ...
    class Resp: ...
    class Words: ...

    class Runner(Protocol):
        def run(self, request: RunRequest) -> AsyncIterator[Event]: ...
    """,
)

_INT_METHOD = _protocol(
    "P",
    """
    class P(Protocol):
        def run(self, x: int) -> int: ...
    """,
)

_ASYNC_P = _protocol(
    "AsyncP",
    """
    class Base: ...
    class Derived(Base): ...

    class AsyncP(Protocol):
        async def fetch(self, key: str) -> Base: ...
    """,
)

_ITEMS = _protocol(
    "P",
    """
    class P(Protocol):
        def items(self) -> AsyncIterator[int]: ...
    """,
)

_NAMED_PROP = _protocol(
    "NamedProp",
    """
    class NamedProp(Protocol):
        @property
        def name(self) -> str: ...
    """,
)

_NAMED_ATTR = _protocol(
    "NamedAttr",
    """
    class NamedAttr(Protocol):
        name: str
    """,
)

_NAMED_CV = _protocol(
    "NamedCV",
    """
    class NamedCV(Protocol):
        name: ClassVar[str]
    """,
)

_CLASS_METHOD = _protocol(
    "P",
    """
    class P(Protocol):
        @classmethod
        def make(cls) -> int: ...
    """,
)

_STATIC_METHOD = _protocol(
    "P",
    """
    class P(Protocol):
        @staticmethod
        def make() -> int: ...
    """,
)

_DEFAULTED = _protocol(
    "P",
    """
    class P(Protocol):
        def f(self, x: int = 0) -> None: ...
    """,
)

_VARIANCE = _protocol(
    "P",
    """
    class Base: ...
    class Derived(Base): ...

    class P(Protocol):
        def f(self, x: Derived) -> Base: ...
    """,
)

_NARROW_PARAM = _protocol(
    "P",
    """
    class Base: ...
    class Derived(Base): ...

    class P(Protocol):
        def f(self, x: Base) -> None: ...
    """,
)

_THREE_MEMBERS = _protocol(
    "P",
    """
    class P(Protocol):
        def zed(self) -> int: ...
        def beta(self) -> int: ...
        def alpha(self) -> int: ...
    """,
)

_CLONE = _protocol(
    "P",
    """
    class Base: ...

    class P(Protocol):
        def clone(self) -> Self: ...
    """,
)

_OVERLOADED = _protocol(
    "P",
    """
    class P(Protocol):
        @overload
        def g(self, x: int) -> int: ...
        @overload
        def g(self, x: str) -> str: ...
    """,
)

_CHILD = _protocol(
    "Child",
    """
    class Parent(Protocol):
        def open(self) -> None: ...

    class Child(Parent, Protocol):
        def read(self) -> bytes: ...
        def close(self) -> None: ...
    """,
)

_REPO = _protocol(
    "Repo",
    """
    T = TypeVar("T")

    class Repo(Protocol[T]):
        def get(self) -> T: ...
        def put(self, value: T) -> None: ...
    """,
)

_WITH_INIT = _protocol(
    "P",
    """
    class P(Protocol):
        def __init__(self, x: int) -> None: ...
        def run(self) -> int: ...
    """,
)

_KEYWORD_ONLY = _protocol(
    "P",
    """
    class P(Protocol):
        def f(self, *, x: int) -> int: ...
    """,
)

_OPEN_TAIL = _protocol(
    "P",
    """
    class P(Protocol):
        def f(self, x: int, *args: Any, **kwargs: Any) -> int: ...
    """,
)

_STAR_ARGS = _protocol(
    "P",
    """
    class P(Protocol):
        def f(self, *args: int) -> int: ...
    """,
)

_OPTIONAL_ATTR = _protocol(
    "P",
    """
    class P(Protocol):
        name: str | None
    """,
)

_TWO_ATTRS = _protocol(
    "P",
    """
    class P(Protocol):
        name: str
        size: int
    """,
)

_THREE_METHODS = _protocol(
    "P",
    """
    class P(Protocol):
        def a(self) -> int: ...
        def b(self) -> int: ...
        def c(self) -> int: ...
    """,
)

_MAKES_PROTOCOL = _protocol(
    "P",
    """
    class Q(Protocol):
        def ping(self) -> int: ...

    class P(Protocol):
        def make(self) -> Q: ...
    """,
)

_TAKES_PROTOCOL = _protocol(
    "P",
    """
    class Q(Protocol):
        def ping(self) -> int: ...

    class P(Protocol):
        def use(self, q: Q) -> None: ...
    """,
)

_RECURSIVE = _protocol(
    "P",
    """
    class P(Protocol):
        def child(self) -> "P": ...
    """,
)

_MERGE = _protocol(
    "P",
    """
    class Base: ...

    class P(Protocol):
        def merge(self, other: Self) -> Self: ...
    """,
)

_SELF_ATTR = _protocol(
    "P",
    """
    class P(Protocol):
        def run(self) -> int:
            self.hidden = 1
            return 1
    """,
)


def _with_dunder(line: str) -> _Protocol:
    """A Protocol of ``run``, ``go`` and one more member, so a class defining the first two is listed."""
    return _protocol(
        "P",
        f"""
        class P(Protocol):
            def run(self) -> int: ...
            def go(self) -> int: ...
            {line}
        """,
    )


_RUN_GO = """
class C:
    def run(self) -> int:
        return 1
    def go(self) -> int:
        return 1
"""

_OBJECT_ONLY = _protocol(
    "P",
    """
    class P(Protocol):
        def __str__(self) -> str: ...
    """,
)

_CALLABLE_RUN = _protocol(
    "P",
    """
    class P(Protocol):
        run: Callable[[int], int]
    """,
)

_CLASSVAR_CALLABLE_RUN = _protocol(
    "P",
    """
    class P(Protocol):
        run: ClassVar[Callable[[int], int]]
    """,
)

_FINAL_NAME = _protocol(
    "P",
    """
    class P(Protocol):
        name: Final[str]
    """,
)

_BOUND_PARAM = _protocol(
    "P",
    """
    class Base: ...
    class Sub(Base): ...
    T_co = TypeVar("T_co", bound=Base, covariant=True)

    class P(Protocol[T_co]):
        def get(self) -> T_co: ...
    """,
)

_CONSTRAINED_PARAM = _protocol(
    "P",
    """
    T_co = TypeVar("T_co", int, str, covariant=True)

    class P(Protocol[T_co]):
        def get(self) -> T_co: ...
    """,
)

_PEP695_BOUND_PARAM = _protocol(
    "P",
    """
    class P[T: int](Protocol):
        def get(self) -> T: ...
    """,
)

_DEFAULTED_PARAM = _protocol(
    "P",
    """
    T_co = TypeVar("T_co", default=int, covariant=True)

    class P(Protocol[T_co]):
        def get(self) -> T_co: ...
    """,
)

_GENERIC_METHOD = _protocol(
    "P",
    """
    class P(Protocol):
        def get[S](self, x: S) -> S: ...
    """,
)

_KEYWORD_ONLY_X = _protocol(
    "P",
    """
    class P(Protocol):
        def run(self, *, x: int) -> None: ...
    """,
)

_VARIADIC = _protocol(
    "P",
    """
    class P(Protocol):
        def run(self, *args: int, **kwargs: int) -> None: ...
    """,
)

_PARAMSPEC_METHOD = _protocol(
    "P",
    """
    class P(Protocol):
        def run[**Q](self, *args: Q.args, **kwargs: Q.kwargs) -> None: ...
    """,
)

_TWO_INT_METHODS = _protocol(
    "P",
    """
    class P(Protocol):
        def run(self, x: int) -> int: ...
        def go(self) -> int: ...
    """,
)


PROTOCOL_CASES: dict[str, ProtocolCase] = {
    # Runner.run: a sync def returning an async iterator.
    "async_generator_run__structural": _against(
        _RUNNER,
        """
        class C:
            async def run(self, request: Req) -> AsyncIterator[Ev]:
                yield Ev()
        """,
    ),
    "coroutine_run__mismatch": _against(
        _RUNNER,
        """
        class C:
            async def run(self, request: Req) -> AsyncIterator[Ev]:
                raise NotImplementedError
        """,
        member="run",
    ),
    "extra_leading_param__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, context: object, request: Req) -> Resp:
                return Resp()
        """,
        member="run",
    ),
    "extra_required_param__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, request: Req, flag: bool) -> AsyncIterator[Ev]:
                raise NotImplementedError
        """,
        member="run",
    ),
    "unrelated_signature__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, tree: ast.AST) -> Words:
                return Words()
        """,
        member="run",
    ),
    "renamed_param__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, req: Req) -> AsyncIterator[Ev]:
                raise NotImplementedError
        """,
        member="run",
    ),
    "positional_only_param__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, request: Req, /) -> AsyncIterator[Ev]:
                raise NotImplementedError
        """,
        member="run",
    ),
    "keyword_only_param__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, *, request: Req) -> AsyncIterator[Ev]:
                raise NotImplementedError
        """,
        member="run",
    ),
    "extra_defaulted_param__structural": _against(
        _RUNNER,
        """
        class C:
            def run(self, request, flag=False):
                raise NotImplementedError
        """,
    ),
    "star_args_kwargs__structural": _against(
        _RUNNER,
        """
        class C:
            def run(self, *args: Any, **kwargs: Any):
                raise NotImplementedError
        """,
    ),
    "staticmethod_for_method__structural": _against(
        _RUNNER,
        """
        class C:
            @staticmethod
            def run(request):
                raise NotImplementedError
        """,
    ),
    "classmethod_for_method__structural": _against(
        _RUNNER,
        """
        class C:
            @classmethod
            def run(cls, request):
                raise NotImplementedError
        """,
    ),
    "unannotated_method__structural": _against(
        _RUNNER,
        """
        class C:
            def run(self, request):
                return [1]
        """,
    ),
    "list_return__mismatch": _against(
        _RUNNER,
        """
        class C:
            def run(self, request: Req) -> list[Ev]:
                return []
        """,
        member="run",
    ),
    "property_for_method__mismatch": _against(
        _RUNNER,
        """
        class C:
            @property
            def run(self) -> str:
                return "run"
        """,
        member="run",
    ),
    "inherited_method__structural": _against(
        _RUNNER,
        """
        class Base:
            async def run(self, request: Req) -> AsyncIterator[Ev]:
                yield Ev()

        class C(Base):
            pass
        """,
    ),
    "nested_class__structural": _against(
        _RUNNER,
        """
        class Outer:
            class C:
                async def run(self, request: Req) -> AsyncIterator[Ev]:
                    yield Ev()
        """,
        implementer="Outer.C",
    ),
    # Two classes a match by member names alone listed as implementers.
    "same_name_two_params_plain_return__mismatch": _against(
        _RUN_REQUEST,
        """
        class SomeTool:
            def run(self, context: Context, request: Req) -> Resp:
                return Resp()
        """,
        implementer="SomeTool",
        member="run",
    ),
    "same_name_other_param__mismatch": _against(
        _RUN_REQUEST,
        """
        class AstWalker:
            def run(self, tree: ast.AST) -> Words:
                return Words()
        """,
        implementer="AstWalker",
        member="run",
    ),
    # A method Protocol met by something other than a def.
    "callable_attribute__undecided": _against(
        _INT_METHOD,
        """
        class C:
            run: Callable[[int], int]
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "function_assigned_in_class__structural": _against(
        _INT_METHOD,
        """
        def some_function(self, x: int) -> int:
            return x

        class C:
            run = some_function
        """,
    ),
    "untyped_decorator__undecided": _against(
        _INT_METHOD,
        """
        def deco(f):
            return f

        class C:
            @deco
            def run(self, x: str) -> str:
                return x
        """,
        accepts=True,
    ),
    # AsyncP.fetch: async def returning Base.
    "sync_awaitable_for_async__mismatch": _against(
        _ASYNC_P,
        """
        class C:
            def fetch(self, key: str) -> Awaitable[Base]:
                raise NotImplementedError
        """,
        member="fetch",
    ),
    "sync_coroutine_for_async__mismatch": _against(
        _ASYNC_P,
        """
        class C:
            def fetch(self, key: str) -> Coroutine[Any, Any, Base]:
                raise NotImplementedError
        """,
        member="fetch",
    ),
    "sync_plain_for_async__mismatch": _against(
        _ASYNC_P,
        """
        class C:
            def fetch(self, key: str) -> Base:
                return Base()
        """,
        member="fetch",
    ),
    "sync_unannotated_return_for_async__structural": _against(
        _ASYNC_P,
        """
        class C:
            def fetch(self, key: str):
                return Base()
        """,
    ),
    "async_narrower_return__structural": _against(
        _ASYNC_P,
        """
        class C:
            async def fetch(self, key: str) -> Derived:
                return Derived()
        """,
    ),
    "unannotated_async_generator_for_async__structural": _against(
        _ASYNC_P,
        """
        class C:
            async def fetch(self, key):
                yield 1
        """,
    ),
    "getattr_for_members__undecided": _against(
        _ASYNC_P,
        """
        class C:
            def __getattr__(self, name: str) -> Any:
                return None
        """,
        accepts=False,
        member="fetch",
        failure="missing",
    ),
    "unannotated_coroutine_for_async_iterator__mismatch": _against(
        _ITEMS,
        """
        class C:
            async def items(self):
                return 1
        """,
        member="items",
    ),
    # NamedProp: a read-only str property.
    "class_attr_literal_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            name = "github"
        """,
    ),
    "annotated_class_attr_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            name: str = "github"
        """,
    ),
    "classvar_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            name: ClassVar[str] = "github"
        """,
    ),
    "property_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            @property
            def name(self) -> str:
                return "github"
        """,
    ),
    "cached_property_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            @cached_property
            def name(self) -> str:
                return "github"
        """,
    ),
    "self_attr_annotated_param_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            def __init__(self, name: str) -> None:
                self.name = name
        """,
    ),
    "self_attr_unannotated_param_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            def __init__(self, name) -> None:
                self.name = name
        """,
    ),
    "frozen_dataclass_field_for_property__structural": _against(
        _NAMED_PROP,
        """
        @dataclass(frozen=True)
        class C:
            name: str
        """,
    ),
    "namedtuple_field_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C(NamedTuple):
            name: str
        """,
    ),
    "final_for_property__structural": _against(
        _NAMED_PROP,
        """
        class C:
            name: Final = "github"
        """,
    ),
    "method_for_property__mismatch": _against(
        _NAMED_PROP,
        """
        class C:
            def name(self) -> str:
                return "github"
        """,
        member="name",
    ),
    "int_attr_for_str_property__mismatch": _against(
        _NAMED_PROP,
        """
        class C:
            name: int
        """,
        member="name",
    ),
    "inferred_int_for_str_property__mismatch": _against(
        _NAMED_PROP,
        """
        class C:
            name = 3
        """,
        member="name",
    ),
    # NamedAttr: a settable str attribute.
    "classvar_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        class C:
            name: ClassVar[str] = "github"
        """,
        member="name",
    ),
    "property_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        class C:
            @property
            def name(self) -> str:
                return "github"
        """,
        member="name",
    ),
    "frozen_dataclass_field_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        @dataclass(frozen=True)
        class C:
            name: str
        """,
        member="name",
    ),
    "namedtuple_field_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        class C(NamedTuple):
            name: str
        """,
        member="name",
    ),
    "final_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        class C:
            name: Final = "github"
        """,
        member="name",
    ),
    "literal_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        class C:
            name: Literal["x"] = "x"
        """,
        member="name",
    ),
    "optional_for_attribute__mismatch": _against(
        _NAMED_ATTR,
        """
        class C:
            name: str | None = None
        """,
        member="name",
    ),
    "cached_property_for_attribute__structural": _against(
        _NAMED_ATTR,
        """
        class C:
            @cached_property
            def name(self) -> str:
                return "github"
        """,
    ),
    "dataclass_field_for_attribute__structural": _against(
        _NAMED_ATTR,
        """
        @dataclass
        class C:
            name: str
        """,
    ),
    "self_attr_for_attribute__structural": _against(
        _NAMED_ATTR,
        """
        class C:
            def __init__(self, name: str) -> None:
                self.name = name
        """,
    ),
    # NamedCV: a ClassVar.
    "classvar_for_classvar__structural": _against(
        _NAMED_CV,
        """
        class C:
            name: ClassVar[str] = "github"
        """,
    ),
    "annotated_attr_for_classvar__mismatch": _against(
        _NAMED_CV,
        """
        class C:
            name: str = "github"
        """,
        member="name",
    ),
    "property_for_classvar__mismatch": _against(
        _NAMED_CV,
        """
        class C:
            @property
            def name(self) -> str:
                return "github"
        """,
        member="name",
    ),
    # Bindings.
    "instance_method_for_classmethod__mismatch": _against(
        _CLASS_METHOD,
        """
        class C:
            def make(self) -> int:
                return 1
        """,
        member="make",
    ),
    "instance_method_for_staticmethod__mismatch": _against(
        _STATIC_METHOD,
        """
        class C:
            def make(self) -> int:
                return 1
        """,
        member="make",
    ),
    "staticmethod_for_classmethod__structural": _against(
        _CLASS_METHOD,
        """
        class C:
            @staticmethod
            def make() -> int:
                return 1
        """,
    ),
    "classmethod_for_staticmethod__structural": _against(
        _STATIC_METHOD,
        """
        class C:
            @classmethod
            def make(cls) -> int:
                return 1
        """,
    ),
    "staticmethod_for_staticmethod__structural": _against(
        _STATIC_METHOD,
        """
        class C:
            @staticmethod
            def make() -> int:
                return 1
        """,
    ),
    "classmethod_for_classmethod__structural": _against(
        _CLASS_METHOD,
        """
        class C:
            @classmethod
            def make(cls) -> int:
                return 1
        """,
    ),
    # Two failing members: ty names the first by name, here the missing one declared last. ``beta``
    # holds the class over the listing threshold.
    "incompatible_and_missing__mismatch": _against(
        _THREE_MEMBERS,
        """
        class C:
            def zed(self) -> str:
                return ""
            def beta(self) -> int:
                return 1
        """,
        member="alpha",
        failure="missing",
    ),
    # Defaults, variance, Self, overloads.
    "missing_default__mismatch": _against(
        _DEFAULTED,
        """
        class C:
            def f(self, x: int) -> None:
                return None
        """,
        member="f",
    ),
    "wider_param_narrower_return__structural": _against(
        _VARIANCE,
        """
        class C:
            def f(self, x: Base) -> Derived:
                return Derived()
        """,
    ),
    "narrower_param__mismatch": _against(
        _NARROW_PARAM,
        """
        class C:
            def f(self, x: Derived) -> None:
                return None
        """,
        member="f",
    ),
    "own_class_for_self__structural": _against(
        _CLONE,
        """
        class C:
            def clone(self) -> "C":
                return C()
        """,
    ),
    "other_class_for_self__mismatch": _against(
        _CLONE,
        """
        class C:
            def clone(self) -> Base:
                return Base()
        """,
        member="clone",
    ),
    "union_for_overloads__undecided": _against(
        _OVERLOADED,
        """
        class C:
            def g(self, x: int | str) -> Any:
                return x
        """,
        accepts=True,
    ),
    "one_signature_for_overloads__undecided": _against(
        _OVERLOADED,
        """
        class C:
            def g(self, x: int) -> int:
                return x
        """,
        accepts=False,
        member="g",
        failure="incompatible",
    ),
    # Lineage.
    "unresolved_base__unlisted": _against(
        _RUNNER,
        """
        from not_installed_anywhere import Base

        class C(Base):
            pass
        """,
        accepts=True,
        diagnostics=("import-not-found",),
    ),
    "explicit_incompatible_override__explicit": _against(
        _INT_METHOD,
        """
        class C(P):
            def run(self, x: str) -> str:
                return x
        """,
        diagnostics=("incompatible-method-override",),
    ),
    "explicit_via_protocol__explicit": _against(
        _INT_METHOD,
        """
        class Q(P, Protocol):
            def stop(self) -> None: ...

        class C(Q):
            def run(self, x: str) -> str:
                return x
            def stop(self) -> None:
                return None
        """,
        diagnostics=("incompatible-method-override",),
    ),
    "extending_protocol__extending": _against(
        _INT_METHOD,
        """
        class C(P, Protocol):
            def stop(self) -> None: ...
        """,
    ),
    "parent_and_child_members__structural": _against(
        _CHILD,
        """
        class C:
            def open(self) -> None:
                return None
            def read(self) -> bytes:
                return b""
            def close(self) -> None:
                return None
        """,
    ),
    "child_members_only__partial": _against(
        _CHILD,
        """
        class C:
            def read(self) -> bytes:
                return b""
            def close(self) -> None:
                return None
        """,
        member="open",
    ),
    "generic_protocol__structural": _against(
        _REPO,
        """
        class C:
            def get(self) -> int:
                return 1
            def put(self, value: str) -> None:
                return None
        """,
        type_params=1,
    ),
    "init_is_not_a_member__structural": _against(
        _WITH_INIT,
        """
        class C:
            def run(self) -> int:
                return 1
        """,
    ),
    "self_attribute_is_not_a_member__structural": _against(
        _SELF_ATTR,
        """
        class C:
            def run(self) -> int:
                return 1
        """,
        diagnostics=("ambiguous-protocol-member",),
    ),
    # Call shapes.
    "keyword_only_met_by_positional_or_keyword__structural": _against(
        _KEYWORD_ONLY,
        """
        class C:
            def f(self, x: int) -> int:
                return x
        """,
    ),
    "open_tail_extra_params__structural": _against(
        _OPEN_TAIL,
        """
        class C:
            def f(self, x: int, y: str) -> int:
                return x
        """,
    ),
    "open_tail_renamed_param__mismatch": _against(
        _OPEN_TAIL,
        """
        class C:
            def f(self, z: int) -> int:
                return z
        """,
        member="f",
    ),
    "extra_keyword_only_required__mismatch": _against(
        _INT_METHOD,
        """
        class C:
            def run(self, x: int, *, y: int) -> int:
                return x
        """,
        member="run",
    ),
    "star_args_wrong_type__mismatch": _against(
        _INT_METHOD,
        """
        class C:
            def run(self, *args: str, **kwargs: int) -> int:
                return 1
        """,
        member="run",
    ),
    "star_args_without_kwargs__mismatch": _against(
        _INT_METHOD,
        """
        class C:
            def run(self, *args: int) -> int:
                return 1
        """,
        member="run",
    ),
    "star_args_may_fill_a_default__undecided": _against(
        _STAR_ARGS,
        """
        class C:
            def f(self, a: int = 0, *args: int) -> int:
                return a
        """,
        accepts=False,
        member="f",
        failure="incompatible",
    ),
    "wider_param_object__structural": _against(
        _INT_METHOD,
        """
        class C:
            def run(self, x: object) -> bool:
                return True
        """,
    ),
    "optional_return__mismatch": _against(
        _INT_METHOD,
        """
        class C:
            def run(self, x: int) -> int | None:
                return x
        """,
        member="run",
    ),
    # Lineage: method resolution order, bases outside the repository.
    "diamond_method_resolution_order__structural": _against(
        _INT_METHOD,
        """
        class X:
            def run(self, x: int) -> str:
                return ""

        class Y:
            def run(self, x: int) -> int:
                return x

        class A(X): ...
        class B(Y, X): ...
        class C(A, B): ...
        """,
        diagnostics=("incompatible-method-override",) * 2,
    ),
    "own_member_before_stdlib_base__mismatch": _against(
        _INT_METHOD,
        """
        class X:
            def run(self, x: str) -> int:
                return 1

        class C(X, Exception): ...
        """,
        member="run",
    ),
    "member_after_unresolved_base__undecided": _against(
        _INT_METHOD,
        """
        from not_installed_anywhere import Base

        class C(Base):
            def run(self, x: str) -> int:
                return 1
        """,
        accepts=True,
        diagnostics=("import-not-found",),
    ),
    "member_from_imported_base__mismatch": _against(
        _THREE_METHODS,
        """
        from .other import Base

        class C(Base):
            def a(self) -> int:
                return 1
            def b(self) -> int:
                return 1
        """,
        member="c",
        modules={"other.py": "class Base:\n    def c(self) -> str:\n        return ''\n"},
    ),
    "member_from_star_imported_base__structural": _against(
        _THREE_METHODS,
        """
        from .other import *

        class C(Base):
            def a(self) -> int:
                return 1
            def b(self) -> int:
                return 1
        """,
        modules={"other.py": "class Base:\n    def c(self) -> int:\n        return 1\n"},
    ),
    "base_missing_from_its_module__undecided": _against(
        _THREE_METHODS,
        """
        from .other import Missing

        class C(Missing):
            def a(self) -> int:
                return 1
            def b(self) -> str:
                return ""
        """,
        accepts=True,
        modules={"other.py": "x = 1\n"},
        diagnostics=("missing-module-member",),
    ),
    "getattr_with_members__undecided": _against(
        _THREE_METHODS,
        """
        class C:
            def a(self) -> int:
                return 1
            def b(self) -> int:
                return 1
            def __getattr__(self, name: str) -> Any:
                return 1
        """,
        accepts=False,
        member="c",
        failure="missing",
    ),
    # Attributes.
    "self_attr_union_for_property__mismatch": _against(
        _NAMED_PROP,
        """
        class C:
            def __init__(self, name: str) -> None:
                self.name = name
            def reset(self) -> None:
                self.name = None
        """,
        member="name",
    ),
    "self_attr_union_for_optional_attribute__structural": _against(
        _OPTIONAL_ATTR,
        """
        class C:
            def __init__(self, name: str) -> None:
                self.name = name
            def reset(self) -> None:
                self.name = None
        """,
    ),
    "class_and_self_values_differ__undecided": _against(
        _OPTIONAL_ATTR,
        """
        class C:
            name = None
            def __init__(self, name: str) -> None:
                self.name = name
        """,
        accepts=True,
    ),
    "self_attr_of_in_repo_class__mismatch": _against(
        _NAMED_PROP,
        """
        class Base: ...

        class C:
            def __init__(self) -> None:
                self.name = Base()
        """,
        member="name",
    ),
    "value_declared_by_base__undecided": _against(
        _NAMED_ATTR,
        """
        class B:
            name: str | None = None

        class C(B):
            def __init__(self) -> None:
                self.name = "x"
        """,
        accepts=False,
        member="name",
        failure="incompatible",
    ),
    "class_attr_literal_for_attribute__structural": _against(
        _NAMED_ATTR,
        """
        class C:
            name = "github"
        """,
    ),
    "property_setter_for_attribute__undecided": _against(
        _NAMED_ATTR,
        """
        class C:
            @property
            def name(self) -> str:
                return ""
            @name.setter
            def name(self, value: int) -> None: ...
        """,
        accepts=False,
        member="name",
        failure="incompatible",
    ),
    "frozen_by_metaclass_transform__undecided": _against(
        _NAMED_ATTR,
        """
        from typing import dataclass_transform

        @dataclass_transform(frozen_default=True)
        class ModelMeta(type): ...

        class Model(metaclass=ModelMeta): ...

        class C(Model):
            name: str
        """,
        accepts=False,
        member="name",
        failure="incompatible",
    ),
    "inferred_bool_for_int_attribute__mismatch": _against(
        _TWO_ATTRS,
        """
        class C:
            name = "x"
            size = True
        """,
        member="size",
    ),
    "unannotated_param_attribute__structural": _against(
        _TWO_ATTRS,
        """
        class C:
            def __init__(self, name: str, size) -> None:
                self.name = name
                self.size = size
        """,
    ),
    "frozen_dataclass_base_field__mismatch": _against(
        _TWO_ATTRS,
        """
        @dataclass(frozen=True)
        class B:
            name: str

        class C(B):
            size: int = 0
        """,
        member="name",
    ),
    "literal_classvar_for_classvar__mismatch": _against(
        _NAMED_CV,
        """
        class C:
            name: ClassVar[Literal["x"]] = "x"
        """,
        member="name",
    ),
    # Types naming Protocols and Self.
    "returns_an_implementer__structural": _against(
        _MAKES_PROTOCOL,
        """
        class Impl:
            def ping(self) -> int:
                return 1

        class C:
            def make(self) -> Impl:
                return Impl()
        """,
    ),
    "returns_a_near_miss__mismatch": _against(
        _MAKES_PROTOCOL,
        """
        class Impl:
            def ping(self) -> str:
                return ""

        class C:
            def make(self) -> Impl:
                return Impl()
        """,
        member="make",
    ),
    "takes_an_equal_protocol__structural": _against(
        _TAKES_PROTOCOL,
        """
        class Q2(Protocol):
            def ping(self) -> int: ...

        class C:
            def use(self, q: Q2) -> None: ...
        """,
    ),
    "takes_a_wider_protocol__mismatch": _against(
        _TAKES_PROTOCOL,
        """
        class Q2(Protocol):
            def ping(self) -> int: ...
            def pong(self) -> int: ...

        class C:
            def use(self, q: Q2) -> None: ...
        """,
        member="use",
    ),
    "recursive_protocol__undecided": _against(
        _RECURSIVE,
        """
        class C:
            def child(self) -> "C":
                return self
        """,
        accepts=True,
    ),
    "base_for_self_parameter__structural": _against(
        _MERGE,
        """
        class C(Base):
            def merge(self, other: Base) -> "C":
                return self
        """,
    ),
    "other_class_for_self_parameter__mismatch": _against(
        _MERGE,
        """
        class D: ...

        class C:
            def merge(self, other: D) -> "C":
                return self
        """,
        member="merge",
    ),
    # Dunders: every one but the few ty leaves out is a member; one ``object`` defines is compared only
    # where it is not ``object``'s, and ty accepts some that differ from the Protocol's.
    "dunder_object_lacks__partial": _against(
        _with_dunder("def __lt__(self, other: Any) -> bool: ..."), _RUN_GO, member="__lt__"
    ),
    "dunder_defined__structural": _against(
        _with_dunder("def __lt__(self, other: Any) -> bool: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            def __lt__(self, other: Any) -> bool:
                return True
        """,
    ),
    "dunder_returning_other_type__mismatch": _against(
        _with_dunder("def __lt__(self, other: Any) -> bool: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            def __lt__(self, other: Any) -> str:
                return ""
        """,
        member="__lt__",
    ),
    "str_returning_int__mismatch": _against(
        _with_dunder("def __str__(self) -> str: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            def __str__(self) -> int:
                return 1
        """,
        member="__str__",
        diagnostics=("incompatible-method-override",),
    ),
    "str_returning_int_for_object_members__undecided": _against(
        _OBJECT_ONLY,
        """
        class C:
            def __str__(self) -> int:
                return 1
        """,
        accepts=True,
        diagnostics=("incompatible-method-override",),
    ),
    "format_from_object__undecided": _against(
        _with_dunder("def __format__(self, spec: str, /) -> str: ..."), _RUN_GO, accepts=True
    ),
    "format_taking_other_type__mismatch": _against(
        _with_dunder("def __format__(self, spec: str, /) -> str: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            def __format__(self, spec: int, /) -> str:
                return ""
        """,
        member="__format__",
        diagnostics=("incompatible-method-override",),
    ),
    "eq_taking_own_type__mismatch": _against(
        _with_dunder("def __eq__(self, other: object, /) -> bool: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            def __eq__(self, other: "C", /) -> bool:
                return True
        """,
        member="__eq__",
        diagnostics=("incompatible-method-override",),
    ),
    "repr_set_to_none__undecided": _against(
        _with_dunder("def __repr__(self) -> str: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            __repr__ = None
        """,
        accepts=False,
        member="__repr__",
        failure="incompatible",
    ),
    "hash_set_to_none__undecided": _against(
        _with_dunder("def __hash__(self) -> int: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            __hash__ = None
        """,
        accepts=False,
        member="__hash__",
        failure="incompatible",
    ),
    "hash_of_plain_dataclass__undecided": _against(
        _with_dunder("def __hash__(self) -> int: ..."),
        """
        @dataclass
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            x: int = 0
        """,
        accepts=False,
        member="__hash__",
        failure="incompatible",
    ),
    "hash_of_frozen_dataclass__undecided": _against(
        _with_dunder("def __hash__(self) -> int: ..."),
        """
        @dataclass(frozen=True)
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            x: int = 0
        """,
        accepts=True,
    ),
    "hash_after_eq__undecided": _against(
        _with_dunder("def __hash__(self) -> int: ..."),
        """
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            def __eq__(self, other: object) -> bool:
                return True
        """,
        accepts=False,
        member="__hash__",
        failure="incompatible",
    ),
    "hash_over_inherited_one_by_dataclass__undecided": _against(
        _with_dunder("def __hash__(self) -> int: ..."),
        """
        class B:
            def __hash__(self) -> int:
                return 1

        @dataclass
        class C(B):
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
        """,
        accepts=False,
        member="__hash__",
        failure="incompatible",
    ),
    "lt_of_ordered_dataclass__undecided": _against(
        _with_dunder("def __lt__(self, other: Any) -> bool: ..."),
        """
        @dataclass(order=True)
        class C:
            def run(self) -> int:
                return 1
            def go(self) -> int:
                return 1
            x: int = 0
        """,
        accepts=True,
    ),
    # A Callable attribute is settable: a read-only member of the class is not compared with it.
    "callable_for_classvar__undecided": _against(
        _CALLABLE_RUN,
        """
        class C:
            run: ClassVar[Callable[[int], int]]
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "callable_for_final__undecided": _against(
        _CALLABLE_RUN,
        """
        class C:
            run: Final[Callable[[int], int]] = lambda x: x
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "callable_for_property__undecided": _against(
        _CALLABLE_RUN,
        """
        class C:
            @property
            def run(self) -> Callable[[int], int]:
                return lambda x: x
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "callable_for_namedtuple_field__undecided": _against(
        _CALLABLE_RUN,
        """
        class C(NamedTuple):
            run: Callable[[int], int]
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "callable_for_frozen_dataclass_field__undecided": _against(
        _CALLABLE_RUN,
        """
        @dataclass(frozen=True)
        class C:
            run: Callable[[int], int]
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "callable_for_callable__structural": _against(
        _CALLABLE_RUN,
        """
        class C:
            run: Callable[[int], int]
        """,
    ),
    "classvar_callable_for_attribute__mismatch": _against(
        _CLASSVAR_CALLABLE_RUN,
        """
        class C:
            run: Callable[[int], int]
        """,
        member="run",
    ),
    "final_member_for_attribute__structural": _against(
        _FINAL_NAME,
        """
        class C:
            name: str = ""
        """,
    ),
    "final_member_for_classvar__undecided": _against(
        _FINAL_NAME,
        """
        class C:
            name: ClassVar[str] = ""
        """,
        accepts=True,
    ),
    # A type parameter with a bound, constraints or a default is no ``Any`` in ``P[Any]``.
    "bound_type_param__undecided": _against(
        _BOUND_PARAM,
        """
        class C:
            def get(self) -> object:
                return 1
        """,
        type_params=1,
        accepts=False,
        member="get",
        failure="incompatible",
    ),
    "bound_type_param_met_by_subclass__undecided": _against(
        _BOUND_PARAM,
        """
        class C:
            def get(self) -> Sub:
                return Sub()
        """,
        type_params=1,
        accepts=True,
    ),
    "constrained_type_param__undecided": _against(
        _CONSTRAINED_PARAM,
        """
        class C:
            def get(self) -> bytes:
                return b""
        """,
        type_params=1,
        accepts=False,
        member="get",
        failure="incompatible",
    ),
    "pep695_bound_type_param__undecided": _against(
        _PEP695_BOUND_PARAM,
        """
        class C:
            def get(self) -> str:
                return ""
        """,
        type_params=1,
        accepts=False,
        member="get",
        failure="incompatible",
    ),
    "defaulted_type_param__undecided": _against(
        _DEFAULTED_PARAM,
        """
        class C:
            def get(self) -> str:
                return ""
        """,
        type_params=1,
        accepts=True,
    ),
    "generic_method_for_int__undecided": _against(
        _GENERIC_METHOD,
        """
        class C:
            def get(self, x: int) -> int:
                return x
        """,
        accepts=True,
    ),
    "keyword_only_met_by_positional_only__mismatch": _against(
        _KEYWORD_ONLY_X,
        """
        class C:
            def run(self, x: int, /) -> None: ...
        """,
        member="run",
    ),
    "keyword_only_beside_positional_only__mismatch": _against(
        _KEYWORD_ONLY_X,
        """
        class C:
            def run(self, x: int = 0, /, *, y: int = 0) -> None: ...
        """,
        member="run",
    ),
    # ``*args`` and ``**kwargs`` of a ParamSpec, a TypeVarTuple or an ``Unpack`` are not compared.
    "paramspec_args__undecided": _against(
        _VARIADIC,
        """
        class C:
            def run[**Q](self, *args: Q.args, **kwargs: Q.kwargs) -> None: ...
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "unpacked_kwargs__undecided": _against(
        _VARIADIC,
        """
        from typing import TypedDict, Unpack

        class KW(TypedDict):
            a: int

        class C:
            def run(self, *args: int, **kwargs: Unpack[KW]) -> None: ...
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    "typevartuple_args__undecided": _against(
        _VARIADIC,
        """
        from typing import TypeVarTuple

        Ts = TypeVarTuple("Ts")

        class C:
            def run(self, *args: *Ts, **kwargs: int) -> None: ...
        """,
        accepts=True,
    ),
    "protocol_paramspec_args__undecided": _against(
        _PARAMSPEC_METHOD,
        """
        class C:
            def run(self) -> None: ...
        """,
        accepts=False,
        member="run",
        failure="incompatible",
    ),
    # A base that inherits ``Any`` makes ty accept the class whatever its members.
    "class_decorated_to_any__undecided": _against(
        _TWO_INT_METHODS,
        """
        def deco(cls: type) -> Any:
            return cls

        @deco
        class C:
            def run(self, x: int) -> str:
                return ""
            def go(self) -> int:
                return 1
        """,
        accepts=True,
    ),
    "base_decorated_to_any__undecided": _against(
        _TWO_INT_METHODS,
        """
        def deco(cls: type) -> Any:
            return cls

        @deco
        class B: ...

        class C(B):
            def run(self, x: int) -> str:
                return ""
            def go(self) -> int:
                return 1
        """,
        accepts=True,
    ),
    "any_base__undecided": _against(
        _TWO_INT_METHODS,
        """
        class C(Any):
            def run(self, x: str) -> int:
                return 1
            def go(self) -> int:
                return 1
        """,
        accepts=True,
    ),
    "mock_base__undecided": _against(
        _TWO_INT_METHODS,
        """
        from unittest.mock import MagicMock

        class C(MagicMock):
            def run(self, x: str) -> int:
                return 1
            def go(self) -> int:
                return 1
        """,
        accepts=True,
    ),
}

UNDECIDED: dict[str, str] = {
    "callable_attribute__undecided": "a Callable attribute for a method: ty rejects it, mypy and pyright accept it",
    "untyped_decorator__undecided": "the decorator's result is not read",
    "getattr_for_members__undecided": "__getattr__ standing in for members: ty rejects it, mypy accepts it",
    "union_for_overloads__undecided": "the Protocol's member is overloaded",
    "one_signature_for_overloads__undecided": "the Protocol's member is overloaded",
    "star_args_may_fill_a_default__undecided": "the Protocol's *args may fill a positional parameter of the class",
    "member_after_unresolved_base__undecided": "ty accepts a class with a base it cannot resolve",
    "base_missing_from_its_module__undecided": "ty accepts a class with a base it cannot resolve",
    "getattr_with_members__undecided": "__getattr__ standing in for a member: ty rejects it, mypy accepts it",
    "class_and_self_values_differ__undecided": "the class body and a method assign the attribute different types",
    "value_declared_by_base__undecided": "an attribute assigned without a declaration that a base declares",
    "property_setter_for_attribute__undecided": "a property setter's parameter type is not read",
    "recursive_protocol__undecided": "whether the class implements the Protocol depends on itself; ty accepts it",
    "frozen_by_metaclass_transform__undecided": "a metaclass or class keyword can make a field read-only",
    "str_returning_int_for_object_members__undecided": (
        "object defines every member of the Protocol: ty accepts any class, whatever its members"
    ),
    "format_from_object__undecided": "a member only object defines, whose typeshed signature is not compared",
    "repr_set_to_none__undecided": "a dunder assigned None, which is not read as a method",
    "hash_set_to_none__undecided": "a dunder assigned None, which is not read as a method",
    "hash_of_plain_dataclass__undecided": "@dataclass sets __hash__ to None or generates it",
    "hash_of_frozen_dataclass__undecided": "@dataclass sets __hash__ to None or generates it",
    "hash_after_eq__undecided": "__eq__ without __hash__ sets __hash__ to None",
    "hash_over_inherited_one_by_dataclass__undecided": "@dataclass sets __hash__ to None or generates it",
    "lt_of_ordered_dataclass__undecided": "@dataclass(order=True) generates the comparisons",
    "callable_for_classvar__undecided": "a read-only member against a settable Callable attribute is not compared",
    "callable_for_final__undecided": "a read-only member against a settable Callable attribute is not compared",
    "callable_for_property__undecided": "a read-only member against a settable Callable attribute is not compared",
    "callable_for_namedtuple_field__undecided": (
        "a read-only member against a settable Callable attribute is not compared"
    ),
    "callable_for_frozen_dataclass_field__undecided": (
        "a read-only member against a settable Callable attribute is not compared"
    ),
    "final_member_for_classvar__undecided": "a ClassVar against a Final member of the Protocol is not compared",
    "bound_type_param__undecided": "a type parameter with a bound is compared only when identical",
    "bound_type_param_met_by_subclass__undecided": "a type parameter with a bound is compared only when identical",
    "constrained_type_param__undecided": "a constrained type parameter is compared only when identical",
    "pep695_bound_type_param__undecided": "a PEP 695 type parameter is not read",
    "defaulted_type_param__undecided": "a type parameter with a default is compared only when identical",
    "generic_method_for_int__undecided": "a method's own type parameter is not solved",
    "paramspec_args__undecided": "*args of a ParamSpec is not compared",
    "unpacked_kwargs__undecided": "**kwargs of an Unpack is not compared",
    "typevartuple_args__undecided": "*args of a TypeVarTuple is not compared",
    "protocol_paramspec_args__undecided": "the Protocol's *args of a ParamSpec is not compared",
    "class_decorated_to_any__undecided": "a class decorator whose result is not read may make the class Any",
    "base_decorated_to_any__undecided": "a class decorator whose result is not read may make the base Any",
    "any_base__undecided": "a base that inherits Any: ty accepts the class whatever its members",
    "mock_base__undecided": "a base that inherits Any: ty accepts the class whatever its members",
}
