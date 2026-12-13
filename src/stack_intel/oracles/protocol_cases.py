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
) -> ProtocolCase:
    """A case of one module ``m``: the prelude, ``protocol``'s text and ``impl``."""
    text = f"{_PRELUDE}\n{protocol.text}\n{textwrap.dedent(impl)}"
    return ProtocolCase(
        {"__init__.py": "", "m.py": text},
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

_TWO_MEMBERS = _protocol(
    "P",
    """
    class P(Protocol):
        def zed(self) -> int: ...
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

_SELF_ATTR = _protocol(
    "P",
    """
    class P(Protocol):
        def run(self) -> int:
            self.hidden = 1
            return 1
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
    # Two failing members: ty names the first by name, here the missing one declared last.
    "incompatible_and_missing__mismatch": _against(
        _TWO_MEMBERS,
        """
        class C:
            def zed(self) -> str:
                return ""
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
}

UNDECIDED: dict[str, str] = {
    "callable_attribute__undecided": "a Callable attribute for a method: ty rejects it, mypy and pyright accept it",
    "untyped_decorator__undecided": "the decorator's result is not read",
    "getattr_for_members__undecided": "__getattr__ standing in for members: ty rejects it, mypy accepts it",
    "union_for_overloads__undecided": "the Protocol's member is overloaded",
    "one_signature_for_overloads__undecided": "the Protocol's member is overloaded",
}
