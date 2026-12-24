"""The Protocol matcher on a repository: listing threshold, answer order, confidence, ``via``, Protocols
extending one, cycles, the cached class table, and the cost of a query. What ty decides for each rule is
pinned by the oracle (``tests/test_protocol_oracle.py``).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
import scaling_check
from fixture_repo import git_init

from stack_intel import symbol_resolve, ts_bridge, ts_facts
from stack_intel.problems import Problem
from stack_intel.protocol_match import ClassRec, ClassTable, Implementers, Matcher, ProtocolVerdict, listing_threshold
from stack_intel.py_members import ClassShape

pytestmark = pytest.mark.usefixtures("module_git")

LAYOUT = symbol_resolve.SymbolLayout(None, None, ())

PROTOCOLS = """\
from typing import Protocol


class Runner(Protocol):
    def run(self, request: int) -> int: ...

    def stop(self) -> None: ...

    def name(self) -> str: ...


class Streaming(Runner, Protocol):
    def stream(self) -> None: ...


class Deeper(Streaming, Protocol):
    def flush(self) -> None: ...


class Single(Protocol):
    def ping(self) -> int: ...
"""

IMPLS = """\
from typing import Any

from .protocols import Deeper, Runner, Streaming


class Explicit(Runner):
    pass


class ViaStreaming(Streaming):
    pass


class ViaDeeper(Deeper):
    pass


class Mid(Runner):
    pass


class BelowMid(Mid):
    pass


class Proven:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None

    def name(self) -> str:
        return ""


class Unannotated:
    def run(self, request):
        return request

    def stop(self):
        return None

    def name(self):
        return ""


class OneWrong:
    def run(self, request: int) -> str:
        return ""

    def stop(self) -> None:
        return None

    def name(self) -> str:
        return ""


class TwoWrong:
    def run(self, request: str) -> int:
        return 1

    def stop(self) -> int:
        return 1

    def name(self) -> str:
        return ""


class Partial:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None


class OneName:
    def run(self, request: int) -> str:
        return ""


class Decorated:
    @staticmethod
    def run(request: int) -> int:
        return request

    def stop(self) -> None:
        return None

    @some_decorator
    def name(self) -> str:
        return ""


class Pings:
    def ping(self) -> int:
        return 1
"""

FAKE = """\
class FakeRunner:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None

    def name(self) -> str:
        return ""
"""


def no_toolchain() -> ts_bridge.Toolchain:
    raise AssertionError("the layout has no frontend")


def index_of(root: Path, files: dict[str, str]) -> symbol_resolve.SymbolIndex:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    return symbol_resolve.SymbolIndex(git_init(root), ts_facts.FactsCache(root, no_toolchain), LAYOUT)


REPO = {
    "pkg/__init__.py": "",
    "pkg/protocols.py": PROTOCOLS,
    "pkg/impls.py": IMPLS,
    "tests/test_fakes.py": FAKE,
}


@pytest.fixture
def repo(tmp_path: Path) -> symbol_resolve.SymbolIndex:
    return index_of(tmp_path, REPO)


def matcher_of(index: symbol_resolve.SymbolIndex) -> tuple[Matcher, ClassTable, list[Problem]]:
    problems: list[Problem] = []
    table = index.class_table(problems)
    return Matcher(table, index, problems), table, problems


def cls(table: ClassTable, class_id: str) -> ClassRec:
    found = table.by_id(class_id)
    assert found is not None, class_id
    return found


def answer(index: symbol_resolve.SymbolIndex, protocol: str = "pkg.protocols:Runner") -> Implementers:
    matcher, table, problems = matcher_of(index)
    found = matcher.implementers(cls(table, protocol))
    assert problems == []
    return found


def names(verdicts: list[ProtocolVerdict]) -> list[str]:
    return [v.cls.name for v in verdicts]


@pytest.mark.parametrize(("members", "need"), [(0, 1), (1, 1), (2, 2), (3, 2), (4, 2), (5, 3), (6, 3), (9, 5)])
def test_the_listing_threshold(members: int, need: int) -> None:
    assert listing_threshold(members) == need


def test_implementers_come_explicit_then_proven_then_unannotated_and_tests_last(
    repo: symbol_resolve.SymbolIndex,
) -> None:
    found = answer(repo)
    assert names(found.implementers) == [
        "Explicit",
        "ViaStreaming",
        "ViaDeeper",
        "Mid",
        "BelowMid",
        "Proven",
        "Unannotated",
        "FakeRunner",
    ]
    assert [(v.match, v.confidence) for v in found.implementers] == [
        *[("explicit", None)] * 5,
        ("structural", "high"),
        ("structural", "low"),
        ("structural", "high"),
    ]


def test_near_misses_come_fewest_failed_members_first(repo: symbol_resolve.SymbolIndex) -> None:
    found = answer(repo)
    assert names(found.near_misses) == ["OneWrong", "Partial", "TwoWrong"]
    assert [v.match for v in found.near_misses] == ["mismatch", "partial", "mismatch"]
    one_wrong = found.near_misses[0]
    assert [(c.member, c.reason) for c in one_wrong.mismatches] == [
        ("run", "returns str, protocol returns int"),
    ]
    assert [c.member for c in found.near_misses[1].missing] == ["name"]


def test_a_class_below_the_threshold_is_not_listed(repo: symbol_resolve.SymbolIndex) -> None:
    found = answer(repo)
    listed = {v.cls.name for v in (*found.implementers, *found.near_misses, *found.undecided, *found.extending)}
    assert "OneName" not in listed, "one of three members is below the threshold of two"
    matcher, table, _ = matcher_of(repo)
    verdict = matcher.verdict(cls(table, "pkg.impls:OneName"), cls(table, "pkg.protocols:Runner"))
    assert (verdict.match, verdict.defined) == ("unlisted", 1)
    raw = matcher.raw_verdict(cls(table, "pkg.impls:OneName"), cls(table, "pkg.protocols:Runner"))
    assert raw.match == "mismatch"


def test_a_one_member_protocol_lists_a_class_defining_it(repo: symbol_resolve.SymbolIndex) -> None:
    found = answer(repo, "pkg.protocols:Single")
    assert names(found.implementers) == ["Pings"]


def test_undecided_classes_carry_a_reason_per_member(repo: symbol_resolve.SymbolIndex) -> None:
    found = answer(repo)
    [decorated] = found.undecided
    assert decorated.cls.name == "Decorated"
    assert [(c.member, c.reason) for c in decorated.undecided] == [
        ("name", "decorated by @some_decorator, whose result is not read")
    ]
    assert {c.member: c.outcome for c in decorated.checks}["run"] == "ok"


def test_via_names_the_protocol_a_class_reaches_the_protocol_through(repo: symbol_resolve.SymbolIndex) -> None:
    found = answer(repo)
    via = {v.cls.name: v.via.name if v.via else None for v in found.implementers if v.match == "explicit"}
    assert via == {"Explicit": None, "ViaStreaming": "Streaming", "ViaDeeper": "Deeper", "Mid": None, "BelowMid": None}
    deeper = answer(repo, "pkg.protocols:Streaming")
    assert {v.cls.name: v.via and v.via.name for v in deeper.implementers} == {
        "ViaStreaming": None,
        "ViaDeeper": "Deeper",
    }


def test_protocols_extending_it_are_listed_apart(repo: symbol_resolve.SymbolIndex) -> None:
    found = answer(repo)
    assert names(found.extending) == ["Streaming", "Deeper"]
    assert {v.match for v in found.extending} == {"extending"}
    assert "Streaming" not in names(found.implementers)


def test_protocols_for_method_lists_every_listed_verdict_and_none_for_a_protocol(
    repo: symbol_resolve.SymbolIndex,
) -> None:
    matcher, table, _ = matcher_of(repo)
    assert matcher.protocols_for_method(cls(table, "pkg.protocols:Streaming"), "run") == []
    [proven] = matcher.protocols_for_method(cls(table, "pkg.impls:Proven"), "run")
    assert (proven.protocol.name, proven.match) == ("Runner", "structural")
    assert matcher.protocols_for_method(cls(table, "pkg.impls:OneName"), "run") == []
    [wrong] = matcher.protocols_for_method(cls(table, "pkg.impls:OneWrong"), "run")
    assert wrong.match == "mismatch"


def test_inheritance_cycles_end_and_decide_nothing(tmp_path: Path) -> None:
    source = (
        "from typing import Protocol\n\n\n"
        "class P(Protocol):\n    def a(self) -> int: ...\n\n    def b(self) -> int: ...\n\n\n"
        "class A(B):\n    def a(self) -> str:\n        return ''\n\n\n"
        "class B(A):\n    def b(self) -> int:\n        return 1\n"
    )
    index = index_of(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": source})
    matcher, table, problems = matcher_of(index)
    a, protocol = cls(table, "pkg.m:A"), cls(table, "pkg.m:P")
    assert not table.ancestry(a).consistent
    verdict = matcher.verdict(a, protocol)
    assert verdict.match == "undecided"
    assert verdict.reason == "its bases have no consistent order"
    assert problems == []


def test_protocols_naming_each_other_end_undecided(tmp_path: Path) -> None:
    source = (
        "from __future__ import annotations\n\nfrom typing import Protocol\n\n\n"
        "class Left(Protocol):\n    def other(self) -> Right: ...\n\n\n"
        "class Right(Protocol):\n    def other(self) -> Left: ...\n\n\n"
        "class L:\n    def other(self) -> R:\n        return R()\n\n\n"
        "class R:\n    def other(self) -> L:\n        return L()\n"
    )
    index = index_of(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": source})
    matcher, table, _ = matcher_of(index)
    verdict = matcher.verdict(cls(table, "pkg.m:L"), cls(table, "pkg.m:Left"))
    assert verdict.match == "undecided"
    assert "depends on itself" in verdict.undecided[0].reason


def test_a_protocol_extending_one_outside_the_repository_has_no_structural_implementer(tmp_path: Path) -> None:
    source = (
        "from typing import Protocol\n\nfrom somewhere import Base\n\n\n"
        "class P(Base, Protocol):\n    def a(self) -> int: ...\n\n\n"
        "class C:\n    def a(self) -> int:\n        return 1\n"
    )
    index = index_of(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": source})
    found = answer(index, "pkg.m:P")
    assert names(found.undecided) == ["C"]
    assert found.undecided[0].reason == "the protocol extends somewhere.Base, outside the repository"


def test_a_near_miss_with_a_library_base_is_undecided(tmp_path: Path) -> None:
    source = (
        "from typing import Protocol\n\nfrom somewhere import Base\n\n\n"
        "class P(Protocol):\n    def a(self) -> int: ...\n\n\n"
        "class C(Base):\n    def a(self) -> str:\n        return ''\n"
    )
    index = index_of(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": source})
    [verdict] = answer(index, "pkg.m:P").undecided
    assert [c.outcome for c in verdict.checks] == ["mismatch"]
    assert "somewhere.Base is outside the repository" in verdict.reason


def test_the_class_table_is_kept_until_an_entry_changes(repo: symbol_resolve.SymbolIndex) -> None:
    problems: list[Problem] = []
    first = repo.class_table(problems)
    assert repo.class_table(problems) is first
    path = repo.repo_root / "pkg/impls.py"
    path.write_text(IMPLS + "\n\nclass Late:\n    def ping(self) -> int:\n        return 1\n", encoding="utf-8")
    os.utime(path, ns=(2_000_000_000, 2_000_000_000))
    second = repo.class_table(problems)
    assert second is not first
    assert second.by_id("pkg.impls:Late") is not None
    (repo.repo_root / "tests/test_fakes.py").unlink()
    third = repo.class_table(problems)
    assert third is not second
    assert third.by_id("test_fakes:FakeRunner") is None
    assert problems == []


def test_a_query_reads_only_the_classes_sharing_a_member_name(
    repo: symbol_resolve.SymbolIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[str] = []
    real = repo.class_shape

    def counting(rec: ClassRec, problems: list[Problem]) -> ClassShape | None:
        read.append(rec.name)
        return real(rec, problems)

    monkeypatch.setattr(repo, "class_shape", counting)
    answer(repo, "pkg.protocols:Single")
    assert sorted(set(read)) == ["Pings", "Single"]


def _scaled(tmp_path: Path, n: int) -> tuple[Matcher, ClassRec]:
    body = [PROTOCOLS]
    for i in range(n):
        body.append(
            f"\n\nclass Impl{i}:\n    def run(self, request: int) -> int:\n        return request\n\n"
            f"    def stop(self) -> None:\n        return None\n\n    def name(self) -> str:\n        return ''\n"
        )
        body.append(
            f"\n\nclass Miss{i}:\n    def run(self, request: str) -> int:\n        return 1\n\n"
            "    def stop(self): ...\n"
        )
        body.append(f"\n\nclass Other{i}:\n    def unrelated(self) -> int:\n        return 1\n")
    index = index_of(tmp_path / str(n), {"pkg/__init__.py": "", "pkg/protocols.py": "".join(body)})
    matcher, table, problems = matcher_of(index)
    protocol = cls(table, "pkg.protocols:Runner")
    matcher.implementers(protocol)
    assert problems == []
    return Matcher(table, index, []), protocol


@pytest.mark.scaling
def test_a_protocol_query_scales_linearly_with_the_classes(tmp_path: Path) -> None:
    def run(made: tuple[Matcher, ClassRec]) -> Implementers:
        matcher, protocol = made
        return Matcher(matcher.table, matcher.shapes, []).implementers(protocol)

    scaling_check.assert_scales_linearly(lambda n: _scaled(tmp_path, n), run, 400)


def _chained(tmp_path: Path, n: int) -> tuple[Matcher, ClassRec]:
    """A chain of ``n`` subclasses, each redefining ``run`` and inheriting ``stop`` and ``name``."""
    body = [PROTOCOLS, "\n\nclass Chain0:\n    def run(self, request: int) -> int:\n        return request\n"]
    body.append("\n    def stop(self) -> None:\n        return None\n\n    def name(self) -> str:\n        return ''\n")
    body.extend(
        f"\n\nclass Chain{i}(Chain{i - 1}):\n    def run(self, request: int) -> int:\n        return {i}\n"
        for i in range(1, n)
    )
    index = index_of(tmp_path / f"chain{n}", {"pkg/__init__.py": "", "pkg/protocols.py": "".join(body)})
    matcher, table, problems = matcher_of(index)
    protocol = cls(table, "pkg.protocols:Runner")
    assert len(matcher.implementers(protocol).implementers) == n
    assert problems == []
    return Matcher(table, index, []), protocol


@pytest.mark.scaling
def test_a_protocol_query_scales_linearly_along_a_chain_of_subclasses(tmp_path: Path) -> None:
    def run(made: tuple[Matcher, ClassRec]) -> Implementers:
        matcher, protocol = made
        return Matcher(matcher.table, matcher.shapes, []).implementers(protocol)

    for n in (200, 400, 800):
        scaling_check.assert_scales_linearly(lambda size: _chained(tmp_path, size), run, n)


def test_a_chain_deeper_than_the_recursion_limit_is_read(tmp_path: Path) -> None:
    matcher, protocol = _chained(tmp_path, 1500)
    deepest = cls(matcher.table, "pkg.protocols:Chain1499")
    assert matcher.verdict(deepest, protocol).match == "structural"


def test_one_class_table_answers_queries_from_several_threads(tmp_path: Path) -> None:
    files = dict(REPO)
    files["pkg/chain.py"] = "".join(
        ["from .impls import Proven\n"]
        + [f"\n\nclass Link{i}({'Proven' if i == 0 else f'Link{i - 1}'}):\n    pass\n" for i in range(300)]
    )
    alone, alone_table, _ = matcher_of(index_of(tmp_path / "alone", files))
    wanted = names(alone.implementers(cls(alone_table, "pkg.protocols:Runner")).implementers)
    assert "Link299" in wanted
    index = index_of(tmp_path / "shared", files)
    problems: list[Problem] = []
    table = index.class_table(problems)
    protocol = cls(table, "pkg.protocols:Runner")
    start = threading.Barrier(8)
    found: list[list[str]] = []

    def query() -> None:
        start.wait()
        found.append(names(Matcher(table, index, []).implementers(protocol).implementers))

    workers = [threading.Thread(target=query) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert found == [wanted] * 8
    assert problems == []
