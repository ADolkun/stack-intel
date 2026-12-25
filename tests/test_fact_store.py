"""The fact store: what a key is made of (each part changed alone is a miss),
two processes sharing one file, and every way the file can be damaged, none
of which may crash a reader or hand it a row that is not its own.
"""

from __future__ import annotations

import collections
import dataclasses
import importlib.metadata
import itertools
import json
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import textwrap
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Unpack

import pytest
from typing_extensions import TypedDict

from stack_intel import code_paths, code_words, fact_store, markdown_facts, symbol_resolve, ts_bridge, ts_facts
from stack_intel.code_paths import RACY_WINDOW_NS, bytes_digest
from stack_intel.fact_store import NO_STORE, CodeIdentity, Fact, FactStore
from stack_intel.problems import Problem

pytestmark = pytest.mark.os_dependent

DAY = 86_400
CONTENT = "c" * 64


class Clock:
    def __init__(self, now: float = 400 * DAY) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class StoreOptions(TypedDict, total=False, closed=True):
    clock: Callable[[], float]
    monotonic: Callable[[], float]
    max_bytes: int


def open_store(path: Path, *, code: str = "code-a", python: str = "py-a", **kw: Unpack[StoreOptions]) -> FactStore:
    return FactStore(path, identity=CodeIdentity(code, {}), imported={}, python=python, **kw)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "cache" / fact_store.FILE_NAME


def written(path: Path, rows: dict[tuple[str, str], object] | None = None, **kw: Unpack[StoreOptions]) -> None:
    store = open_store(path, **kw)
    for (extractor, content), value in (rows or {("x", CONTENT): {"a": 1}}).items():
        store.put(extractor, content, value)
    store.close()


def test_a_written_row_is_read_by_the_same_process_and_by_the_next(path: Path) -> None:
    store = open_store(path)
    assert store.get("x", CONTENT) is None
    store.put("x", CONTENT, {"a": [1, "b"]})
    assert store.get("x", CONTENT) == {"a": [1, "b"]}
    store.close()
    again = open_store(path)
    assert again.get("x", CONTENT) == {"a": [1, "b"]}
    assert (again.hits, again.misses) == (1, 0)


class KeyParts(TypedDict, total=False, closed=True):
    code: str
    python: str


@pytest.mark.parametrize(
    ("reader", "extractor", "content"),
    [
        ({}, "x", "d" * 64),
        ({}, "y", CONTENT),
        ({"code": "code-b"}, "x", CONTENT),
        ({"python": "py-b"}, "x", CONTENT),
    ],
    ids=["content", "extractor", "package-code", "python"],
)
def test_changing_one_part_of_the_key_is_a_miss(path: Path, reader: KeyParts, extractor: str, content: str) -> None:
    written(path)
    assert open_store(path).get("x", CONTENT) == {"a": 1}
    assert open_store(path, **reader).get(extractor, content) is None


def test_the_code_digest_covers_every_module_of_the_package(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    (package / "sub").mkdir(parents=True)
    (package / "a.py").write_text("A = 1\n", encoding="utf-8")
    (package / "sub" / "helper.py").write_text("B = 1\n", encoding="utf-8")
    before = CodeIdentity.of_package(package)
    assert CodeIdentity.of_package(package).digest == before.digest
    (package / "sub" / "helper.py").write_text("B = 2\n", encoding="utf-8")
    assert CodeIdentity.of_package(package).digest != before.digest
    (package / "sub" / "helper.py").write_text("B = 1\n", encoding="utf-8")
    (package / "sub" / "helper.py").rename(package / "helper.py")
    assert CodeIdentity.of_package(package).digest != before.digest


def test_the_code_digest_covers_the_installed_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Messages quote the version (an unknown region kind's fix), and a release can change nothing else."""
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "a.py").write_text("A = 1\n", encoding="utf-8")
    before = CodeIdentity.of_package(package)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "99.0.0")
    after = CodeIdentity.of_package(package)
    assert after.digest != before.digest
    assert after.files == before.files


def test_the_python_identity_is_the_full_version() -> None:
    version = sys.version_info
    assert f"{version.major}.{version.minor}.{version.micro}" in fact_store.python_identity()
    assert FactStore(None).python == fact_store.python_identity()


def test_a_process_running_other_code_than_the_files_on_disk_uses_no_store(tmp_path: Path, path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    module = package / "a.py"
    module.write_text("A = 1\n", encoding="utf-8")
    loaded = {module.resolve(): CodeIdentity.of_package(package).files[module.resolve()]}
    written(path)
    module.write_text("A = 2\n", encoding="utf-8")
    store = FactStore(path, identity=CodeIdentity.of_package(package), imported=loaded, python="py-a")
    store.put("x", CONTENT, {"a": 2})
    assert store.get("x", CONTENT) is None
    assert store.state == "off"
    assert "changed while this process was running" in (store.reason or "")


def test_a_module_reloaded_after_the_first_read_stops_the_writes(tmp_path: Path, path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    module = (package / "a.py").resolve()
    module.write_text("A = 1\n", encoding="utf-8")
    identity = CodeIdentity.of_package(package)
    loaded = dict(identity.files)
    store = FactStore(path, identity=identity, imported=loaded, python="py-a")
    assert store.get("x", CONTENT) is None
    store.put("x", CONTENT, {"a": 1})
    loaded[module] = "another digest"
    store.close()
    assert store.state == "off"
    assert open_store(path, code=identity.digest).get("x", CONTENT) is None


def test_no_store_never_holds_anything() -> None:
    NO_STORE.put("x", CONTENT, {"a": 1})
    assert NO_STORE.get("x", CONTENT) is None
    assert NO_STORE.stats()["state"] == "off"


def test_the_same_bytes_at_two_paths_share_one_row(path: Path) -> None:
    store = open_store(path)
    data = b"import os\n\n\ndef handler():\n    return os.sep\n"
    first, problems = code_words.code_words_from_bytes("a/one.py", data, store=store)
    assert problems == []
    second, _ = code_words.code_words_from_bytes("b/two.py", data, store=store)
    assert second == first
    assert second == code_words.code_words_from_bytes("b/two.py", data)[0]
    store.close()
    assert rows(path) == [(code_words.PYTHON_WORDS.extractor, bytes_digest(data))]


def test_the_same_bytes_read_as_python_and_as_typescript_are_two_rows(path: Path) -> None:
    store = open_store(path)
    data = b"value = other.name\n"
    as_python, _ = code_words.code_words_from_bytes("a.py", data, store=store)
    as_plain, _ = code_words.code_words_from_bytes("a.ts", data, store=store)
    assert as_python != as_plain
    store.close()
    assert sorted(rows(path)) == sorted(
        [
            (code_words.PYTHON_WORDS.extractor, bytes_digest(data)),
            (code_words.PLAIN_WORDS.extractor, bytes_digest(data)),
        ]
    )
    warm = open_store(path)
    assert code_words.code_words_from_bytes("b.py", data, store=warm)[0] == as_python
    assert code_words.code_words_from_bytes("b.ts", data, store=warm)[0] == as_plain
    assert (warm.hits, warm.misses) == (2, 0)


def test_a_result_with_a_problem_is_not_stored(path: Path) -> None:
    store = open_store(path)
    _, problems = code_words.code_words_from_bytes("a.py", b"# -*- coding: nope -*-\n", store=store)
    # A limitation too: words read back from the store would carry none, and count as a parsed file's.
    assert [(p.kind, p.is_diagnostic) for p in problems] == [("undecodable_code_file", False)]
    store.close()
    assert rows(path) == []


def test_the_markdown_parser_version_is_part_of_its_facts_name() -> None:
    from markdown_it import __version__

    assert f"markdown-it-py={__version__}" in markdown_facts.DOC_FACTS.extractor


def rows(path: Path) -> list[tuple[str, str]]:
    db = sqlite3.connect(path)
    try:
        return list(db.execute("SELECT extractor, content FROM facts"))
    finally:
        db.close()


@dataclasses.dataclass(frozen=True)
class Inner:
    name: str
    line: int | None


@dataclasses.dataclass(frozen=True)
class Outer:
    kind: Literal["a", "b"]
    inner: tuple[Inner, ...]
    names: frozenset[str]
    pairs: tuple[tuple[str, int], ...]
    flag: bool = False


OUTER = Fact("test.outer", Outer)
VALUE = Outer("a", (Inner("x", 3), Inner("y", None)), frozenset({"p", "q"}), (("k", 1),), True)


def altered(**fields: Any) -> Outer:
    return dataclasses.replace(VALUE, **fields)


def test_a_dataclass_reads_back_equal(path: Path) -> None:
    store = open_store(path)
    OUTER.save(store, CONTENT, VALUE)
    store.close()
    assert OUTER.load(open_store(path), CONTENT) == VALUE


@pytest.mark.parametrize(
    "value",
    [
        altered(kind="c"),
        altered(pairs=(("k", 1.5),)),
        altered(flag=1),
        altered(names=frozenset({"p", 2})),
    ],
    ids=["literal", "float", "int-for-bool", "mixed-set"],
)
def test_a_value_that_would_not_read_back_equal_is_not_stored(path: Path, value: Outer) -> None:
    store = open_store(path)
    OUTER.save(store, CONTENT, value)
    assert OUTER.load(store, CONTENT) is None
    store.close()
    assert rows(path) == []


@dataclasses.dataclass(frozen=True)
class Derived:
    name: str
    upper: str = dataclasses.field(init=False, default="")


@dataclasses.dataclass(frozen=True)
class Normalised:
    name: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", self.name.strip())


# The store reads this at run time, where a bare `dict` is a form of its own.
if TYPE_CHECKING:
    Extra = dict[object, object]
else:
    Extra = dict


@dataclasses.dataclass(frozen=True)
class Loose:
    extra: Extra
    anything: Any


class OuterChild(Outer):
    pass


@pytest.mark.parametrize(
    ("tp", "value"),
    [
        (Derived, Derived("a")),
        (Normalised, Normalised(" a ")),
        (Outer, OuterChild("a", (), frozenset(), ())),
        (Loose, Loose({1: "a"}, None)),
        (Loose, Loose({}, (1, 2))),
        (Loose, Loose({"k": (1,)}, None)),
        (Loose, Loose({}, float("nan"))),
        (Loose, Loose({}, {1: 2})),
        (tuple[str, int], ("a", 1, 2)),
        (list[str], ("a",)),
        (tuple[str, ...], ["a"]),
        (dict[str, int], {"a": True}),
        (int | str, 1),
        (float, 1.5),
    ],
    ids=[
        "field-not-in-init",
        "post-init",
        "subclass",
        "int-key",
        "tuple-in-any",
        "tuple-in-dict",
        "nan",
        "int-key-in-any",
        "long-tuple",
        "tuple-for-list",
        "list-for-tuple",
        "bool-for-int",
        "union",
        "float",
    ],
)
def test_a_value_its_type_does_not_describe_exactly_is_not_stored(path: Path, tp: Any, value: Any) -> None:
    store = open_store(path)
    fact = Fact("test.fact", tp)
    fact.save(store, CONTENT, value)
    assert fact.load(store, CONTENT) is None
    store.close()
    assert rows(path) == []


@pytest.mark.parametrize(
    ("tp", "value"),
    [
        (Loose, Loose({"k": [1, {"n": None}], "f": 1.5}, [True, "x", {"a": [2]}])),
        (dict[str, tuple[int, ...]], {"b": (2, 1), "a": ()}),
        (tuple[str, int | None], ("a", None)),
        (frozenset[tuple[str, int]], frozenset({("b", 2), ("a", 1)})),
        (list[Inner], [Inner("x", 1), Inner("\ud800 lone", None)]),
        (Outer, VALUE),
    ],
    ids=["untyped", "dict-of-tuples", "optional", "set-of-tuples", "list-of-dataclasses", "nested"],
)
def test_what_is_stored_reads_back_equal_with_the_same_types(path: Path, tp: Any, value: Any) -> None:
    store = open_store(path)
    fact = Fact("test.fact", tp)
    fact.save(store, CONTENT, value)
    store.close()
    loaded = fact.load(open_store(path), CONTENT)
    assert loaded == value
    assert repr(loaded) == repr(value) or isinstance(value, (frozenset, dict))
    if isinstance(value, dict):
        assert isinstance(loaded, dict)
        assert list(loaded) == list(value)


def test_every_fact_of_this_repository_is_stored_and_reads_back_equal(path: Path) -> None:
    """The real fact types on real files: each one passes the typed encoder
    (a hit for every file) and comes back equal to what an uncached read gives.
    """
    root = Path(__file__).resolve().parent.parent
    sources = sorted((root / "src" / "stack_intel").glob("*.py")) + sorted((root / "tests").glob("test_*.py"))
    docs = sorted((root / "docs").glob("*.md"))

    def read(store: FactStore) -> list[object]:
        found: list[object] = []
        for source in sources:
            rel = source.relative_to(root).as_posix()
            data = source.read_bytes()
            found.append(code_words.code_words_from_bytes(rel, data, store=store))
            found.append(code_words.code_words_from_bytes(rel + ".txt", data, store=store))
            stamp = code_paths.FileStamp.from_stat(source.stat())
            found.append(
                symbol_resolve._index_python_file(code_paths.SourceFile(source, rel, stamp), digest=True, store=store)
            )
        found.extend(markdown_facts.read_doc_facts(doc, doc.relative_to(root).as_posix(), store=store) for doc in docs)
        return found

    expected = read(NO_STORE)
    cold = open_store(path)
    assert read(cold) == expected
    cold.close()
    warm = open_store(path)
    assert read(warm) == expected
    assert (warm.hits, warm.misses) == (3 * len(sources) + len(docs), 0)


def test_markdown_facts_with_file_claims_read_back_equal(path: Path, tmp_path: Path) -> None:
    doc = tmp_path / "a.md"
    doc.write_text(
        "# Layout\n\n`Settings` is defined in `./app/config.py`, e.g. here.\n\n"
        "See `app/x.py::test_a` and [infra](https://github.com/acme/infra): `Box` (`web/box.ts`).\n\n"
        "```sh\nmake lint\n```\n",
        encoding="utf-8",
    )
    expected, _, _ = markdown_facts.read_doc_facts(doc, "a.md")
    assert expected is not None
    assert {claim.form for claim in expected.file_claims} >= {"lives_in", "node_id", "parens"}
    cold = open_store(path)
    assert markdown_facts.read_doc_facts(doc, "a.md", store=cold)[0] == expected
    cold.close()
    warm = open_store(path)
    assert markdown_facts.read_doc_facts(doc, "a.md", store=warm)[0] == expected
    assert (warm.hits, warm.misses) == (1, 0)


SUPERSEDED_ADR = """\
# Ledger sync

Status: Superseded

## Context

The ledger synced nightly.

## Decision

Sync on write.
"""


def test_adr_marks_and_a_type_alias_binding_are_stored_and_read_back_equal(path: Path, tmp_path: Path) -> None:
    doc = tmp_path / "ledger-decision.md"
    doc.write_text(SUPERSEDED_ADR, encoding="utf-8")

    def read(store: FactStore) -> list[Any]:
        return [
            code_words.code_words_from_bytes("mods/kinds.py", b"type RowId = int\n", store=store),
            markdown_facts.read_doc_facts(doc, "docs/ledger-decision.md", store=store),
        ]

    expected = read(NO_STORE)
    (words, _), (facts, _, _) = expected
    assert words.top is not None
    assert "RowId" in words.top.names
    assert (facts.adr.structured, facts.adr.status) == (True, "superseded")
    cold = open_store(path)
    assert read(cold) == expected
    cold.close()
    warm = open_store(path)
    assert read(warm) == expected
    assert (warm.hits, warm.misses) == (2, 0)


@pytest.mark.parametrize(
    "stored",
    [{}, [], ["a"], ["a", [["x", "3"]], [], [], False], ["z", [], [], [], False], ["a", [], [], [], False, 1], "text"],
    ids=["object", "empty", "short", "wrong-type", "bad-literal", "long", "string"],
)
def test_a_row_of_another_shape_is_a_miss(path: Path, stored: object) -> None:
    store = open_store(path)
    store.put(OUTER.extractor, CONTENT, stored)
    assert OUTER.load(store, CONTENT) is None


WRITER = """
import sys
from pathlib import Path
from stack_intel.fact_store import CodeIdentity, FactStore

path, name, count = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
store = FactStore(path, identity=CodeIdentity("code-a", {}), imported={}, python="py-a")
for i in range(count):
    store.put("x", f"{name}-{i}", {"writer": name, "i": i, "pad": "p" * 200})
    store.put("shared", f"row-{i}", {"i": i})
    if i % 50 == 0:
        store.flush()
        assert store.get("shared", f"row-{i}") == {"i": i}
"""


def run_script(script: str, *args: object) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(script), *map(str, args)], stderr=subprocess.PIPE, text=True
    )


def test_concurrent_writers_leave_every_row_whole(path: Path) -> None:
    writers = [run_script(WRITER + "store.close()\n", path, name, 400) for name in ("a", "b", "c", "d")]
    for proc in writers:
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
    store = open_store(path)
    assert sqlite3.connect(path).execute("PRAGMA quick_check").fetchone() == ("ok",)
    found = 0
    for name in "abcd":
        for i in range(400):
            value = store.get("x", f"{name}-{i}")
            # A writer that found the database busy at its last flush loses that batch, never half a row.
            assert value is None or value == {"writer": name, "i": i, "pad": "p" * 200}
            found += value is not None
    assert found >= 400
    for i in range(400):
        assert store.get("shared", f"row-{i}") in (None, {"i": i})
    assert store.resets == 0


def test_a_writer_killed_mid_batch_keeps_its_earlier_batches(path: Path) -> None:
    proc = run_script(WRITER + "import os\nos._exit(9)\n", path, "a", 130)
    _, err = proc.communicate(timeout=120)
    assert proc.returncode == 9, err
    store = open_store(path)
    assert store.get("x", "a-0") == {"writer": "a", "i": 0, "pad": "p" * 200}
    assert store.get("x", "a-100") == {"writer": "a", "i": 100, "pad": "p" * 200}
    assert store.get("x", "a-129") is None
    assert store.resets == 0


def test_a_writer_killed_inside_a_transaction_leaves_no_part_of_it(path: Path) -> None:
    written(path)
    script = """
    import os, sqlite3, sys
    db = sqlite3.connect(sys.argv[1], isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE facts SET value = '[1' ")
    db.execute("INSERT INTO facts VALUES ('x', 'code-a', 'py-a', 'half', '{}', x'00', 0)")
    os._exit(9)
    """
    proc = run_script(script, path)
    proc.communicate(timeout=60)
    assert proc.returncode == 9
    store = open_store(path)
    assert store.get("x", CONTENT) == {"a": 1}
    assert store.get("x", "half") is None


def test_a_held_write_lock_is_a_wait_for_the_next_batch_and_never_a_reset(path: Path) -> None:
    written(path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        store = open_store(path)
        assert store.get("x", CONTENT) == {"a": 1}
        store.put("x", "new", {"b": 2})
        store.flush()
        assert (store.busy, store.written, store.resets, store.state) == (1, 0, 0, "ok")
        assert store.get("x", "new") == {"b": 2}
        assert open_store(path).get("x", "new") is None
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    store.flush()
    assert store.written == 1
    assert open_store(path).get("x", "new") == {"b": 2}
    assert not path.with_name(path.name + ".corrupt").exists()


def test_an_exclusively_locked_database_is_a_miss(path: Path) -> None:
    written(path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        store = open_store(path)
        assert store.get("x", CONTENT) is None
        assert store.resets == 0
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert open_store(path).get("x", CONTENT) == {"a": 1}


def test_a_write_lock_held_for_a_whole_run_costs_a_few_waits_not_one_per_row(path: Path) -> None:
    written(path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        store = open_store(path)
        start = time.monotonic()
        for i in range(1_000):
            store.put("x", f"row-{i}", {"i": i})
            assert store.get("x", CONTENT) == {"a": 1}, "a writer does not block a reader"
        elapsed = time.monotonic() - start
        assert 1 <= store.busy <= 3
        assert elapsed < 0.5, f"{elapsed:.2f} s for 1,000 rows under a held lock"
        assert (store.written, store.resets, store.state) == (0, 0, "ok")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    store.close()
    assert open_store(path).get("x", "row-999") == {"i": 999}


def test_after_a_busy_flush_the_next_one_waits_longer_each_time(path: Path) -> None:
    written(path)
    now = Clock(1_000.0)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        store = open_store(path, monotonic=now)
        tried: list[float] = []
        for step in range(400):
            before = store.busy
            store.put("x", f"row-{step}", {"i": step})
            if store.busy != before:
                tried.append(now.now)
            now.now += 0.1
        gaps = [round(later - earlier, 1) for earlier, later in itertools.pairwise(tried)]
        assert [round(gap) for gap in gaps[2:]] == [1, 2, 4, 8, 8, 8]
        assert all(gap >= fact_store.BATCH_SECONDS for gap in gaps)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    now.now += 10
    store.put("x", "last", {"i": -1})
    assert store.written > 0


def test_a_database_that_stays_locked_on_open_is_not_used_by_the_process(path: Path) -> None:
    written(path)
    now = Clock(1_000.0)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        store = open_store(path, monotonic=now)
        for _ in range(50):
            assert store.get("x", CONTENT) is None
        assert (store.busy, store.state) == (1, "unopened")
        for busy in range(2, fact_store.MAX_BUSY_OPENS):
            now.now += 10
            assert store.get("x", CONTENT) is None
            assert (store.busy, store.state) == (busy, "unopened")
        now.now += 10
        assert store.get("x", CONTENT) is None
        assert (store.busy, store.state) == (fact_store.MAX_BUSY_OPENS, "off")
        assert "stayed locked" in (store.reason or "")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert not path.with_name(path.name + ".corrupt").exists()
    assert open_store(path).get("x", CONTENT) == {"a": 1}


def test_a_flush_asked_for_while_waiting_after_a_busy_open_writes_the_rows(path: Path) -> None:
    """A short process, such as a hook, that found the database busy on its
    first open still writes its rows at exit, without waiting out the pause.
    """
    written(path)
    now = Clock(1_000.0)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    store = open_store(path, monotonic=now)
    try:
        store.put("x", "early", {"i": 0})
        assert (store.busy, store.written, store.state) == (1, 0, "unopened")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    store.put("x", "late", {"i": 1})
    assert (store.written, store.state) == (0, "unopened"), "a queued row does not open the database during the pause"
    store.close()
    assert store.written == 2
    assert open_store(path).get("x", "late") == {"i": 1}


def test_flushes_asked_for_during_the_pause_do_not_turn_the_store_off(path: Path) -> None:
    """A process that flushes in a loop tries an open each time while the lock
    is held, and none of those tries counts toward ``MAX_BUSY_OPENS``.
    """
    written(path)
    now = Clock(1_000.0)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    store = open_store(path, monotonic=now)
    try:
        store.put("x", "queued", {"i": 0})
        for _ in range(3 * fact_store.MAX_BUSY_OPENS):
            store.flush()
        assert (store.busy, store.written, store.state) == (1 + 3 * fact_store.MAX_BUSY_OPENS, 0, "unopened")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    store.flush()
    assert (store.written, store.state) == (1, "ok")
    assert open_store(path).get("x", "queued") == {"i": 0}


def big(path: Path) -> dict[tuple[str, str], object]:
    values: dict[tuple[str, str], object] = {("x", f"row-{i}"): {"i": i, "pad": f"{i:04}" * 100} for i in range(300)}
    written(path, values)
    # Fold the write-ahead log into the main file, so that the damage below is to the rows.
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    return values


@pytest.mark.usefixtures("stored_as_written")
@pytest.mark.parametrize("keep", [0, 1, 100, 4096, 5000, 40_000, 100_000])
def test_a_truncated_file_gives_misses_or_true_rows_and_works_again(path: Path, keep: int) -> None:
    values = big(path)
    assert path.stat().st_size > 100_000
    with path.open("r+b") as handle:
        handle.truncate(keep)
    store = open_store(path)
    for (extractor, content), value in values.items():
        assert store.get(extractor, content) in (None, value)
    store.put("x", "after", {"ok": True})
    store.close()
    assert open_store(path).get("x", "after") == {"ok": True}


@pytest.mark.usefixtures("stored_as_written")
@pytest.mark.parametrize("offset", [0, 20, 100, 4096 + 10, 8192 + 500, 50_000, 90_001])
def test_overwritten_bytes_give_misses_or_true_rows(path: Path, offset: int) -> None:
    values = big(path)
    with path.open("r+b") as handle:
        handle.seek(offset)
        handle.write(b"\xff\x00garbage\x01" * 40)
    store = open_store(path)
    for (extractor, content), value in values.items():
        assert store.get(extractor, content) in (None, value)
    store.put("x", "after", {"ok": True})
    store.close()
    fresh = open_store(path)
    assert fresh.get("x", "after") in (None, {"ok": True})
    for (extractor, content), value in values.items():
        assert fresh.get(extractor, content) in (None, value)


def test_a_file_that_is_no_database_is_moved_aside_and_replaced(path: Path) -> None:
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database at all, but longer than a header would be" * 40)
    store = open_store(path)
    assert store.get("x", CONTENT) is None
    assert (store.resets, store.state) == (1, "ok")
    store.put("x", CONTENT, {"a": 1})
    store.close()
    assert open_store(path).get("x", CONTENT) == {"a": 1}
    assert path.with_name(path.name + ".corrupt").read_bytes().startswith(b"not a database")


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE facts SET value = x'789cab564a54b232aa0500082c020a'",
        "UPDATE facts SET value = substr(value, 1, 3)",
        "UPDATE facts SET content = 'other'",
        "UPDATE facts SET extractor = 'y'",
        "UPDATE facts SET checksum = x'00'",
        "UPDATE facts SET value = x'7b7d'",
        "UPDATE facts SET value = '{\"a\":1}'",
        "UPDATE facts SET value = 'null', checksum = x'00'",
    ],
    ids=["value", "cut-value", "moved-content", "moved-extractor", "bad-checksum", "bytes", "text", "null"],
)
def test_a_row_that_is_not_what_was_written_under_its_key_is_a_miss(path: Path, damage: str) -> None:
    written(path)
    db = sqlite3.connect(path)
    db.execute(damage)
    db.commit()
    db.close()
    store = open_store(path)
    for extractor in ("x", "y"):
        for content in (CONTENT, "other"):
            assert store.get(extractor, content) is None
    assert store.state == "ok"


@pytest.mark.parametrize("data", [b'{"a":1}', zlib.compress(b"[1")], ids=["not-deflated", "not-json"])
def test_a_row_with_a_true_checksum_that_holds_no_value_is_a_miss(path: Path, data: bytes) -> None:
    written(path)
    db = sqlite3.connect(path)
    key = db.execute("SELECT extractor, code, python, content FROM facts").fetchone()
    checksum = fact_store._checksum(*key, value=data)
    db.execute("UPDATE facts SET value = ?, checksum = ?", (data, checksum))
    db.commit()
    db.close()
    store = open_store(path)
    assert store.get("x", CONTENT) is None
    assert (store.misses, store.state) == (1, "ok")


def test_a_value_is_kept_compressed(path: Path) -> None:
    value = {"rows": ["the same row"] * 1000}
    written(path, {("x", CONTENT): value})
    stored = sqlite3.connect(path).execute("SELECT length(value) FROM facts").fetchone()[0]
    assert stored < len(json.dumps(value)) / 10
    assert open_store(path).get("x", CONTENT) == value


def test_a_cache_directory_that_cannot_be_made_turns_the_store_off(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    store = open_store(blocker / "cache" / fact_store.FILE_NAME)
    store.put("x", CONTENT, {"a": 1})
    assert store.get("x", CONTENT) is None
    assert store.state == "off"


def test_the_database_is_private_to_the_user(path: Path) -> None:
    written(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o077 == 0


def test_rows_unread_for_thirty_days_are_dropped_once_a_day(path: Path) -> None:
    clock = Clock()
    store = open_store(path, clock=clock)
    store.put("x", "old", {"a": 1})
    store.put("x", "read", {"a": 2})
    store.close()
    clock.now += 20 * DAY
    assert store.get("x", "read") == {"a": 2}
    store.close()
    clock.now += 20 * DAY
    store.put("x", "new", {"a": 3})
    store.close()
    assert (store.get("x", "old"), store.get("x", "read"), store.get("x", "new")) == (None, {"a": 2}, {"a": 3})


@pytest.fixture
def stored_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test of the size cap, which counts the bytes a row takes."""
    monkeypatch.setattr(fact_store, "COMPRESSION_LEVEL", 0)


KB = 1024
PAD = "p" * (100 * KB)


def file_bytes(path: Path) -> int:
    return sum(
        path.with_name(path.name + suffix).stat().st_size
        for suffix in ("", "-wal")
        if path.with_name(path.name + suffix).exists()
    )


def used_bytes(path: Path) -> int:
    db = sqlite3.connect(path)
    try:
        pages, free, size = (
            db.execute(f"PRAGMA {name}").fetchone()[0] for name in ("page_count", "freelist_count", "page_size")
        )
    finally:
        db.close()
    return (pages - free) * size


def traced(store: FactStore, statements: list[str]) -> None:
    """Opens the store and records every statement its connection runs from then on."""
    store.get("x", "open")
    assert store._db is not None
    store._db.set_trace_callback(statements.append)


@pytest.mark.usefixtures("stored_as_written")
def test_beyond_the_size_cap_the_least_recently_read_rows_go_first(path: Path) -> None:
    clock = Clock()
    store = open_store(path, clock=clock, max_bytes=350 * KB)
    for i in range(3):
        store.put("x", f"row-{i}", {"pad": PAD})
        store.close()
    clock.now += DAY
    assert store.get("x", "row-0") is not None
    store.close()
    clock.now += DAY
    for i in (3, 4):
        store.put("x", f"row-{i}", {"pad": PAD})
        store.close()
    kept = [i for i in range(5) if store.get("x", f"row-{i}") is not None]
    assert kept == [0, 3, 4]
    assert used_bytes(path) <= 350 * KB


@pytest.mark.usefixtures("stored_as_written")
def test_growth_past_the_cap_within_a_day_is_trimmed_and_the_file_shrinks(path: Path) -> None:
    """The case the daily collection missed: worktrees filling the store in one
    day kept it growing until the next, and the file never gave space back.
    """
    clock = Clock()
    unbounded = open_store(path, clock=clock, max_bytes=10**12)
    for i in range(30):
        unbounded.put("x", f"row-{i}", {"pad": PAD, "i": i})
        unbounded.flush()
    unbounded.close()
    before = file_bytes(path)
    assert before > 3_000 * KB
    capped = open_store(path, clock=clock, max_bytes=1_000 * KB)
    sizes = []
    for i in range(30, 60):
        capped.put("x", f"row-{i}", {"pad": PAD, "i": i})
        capped.flush()
        sizes.append(path.stat().st_size)
    capped.close()
    after = file_bytes(path)
    print(f"fact store file: {before} bytes before, {after} after, {max(sizes)} at most after a flush")
    # The first flush takes TRIM_STEPS of the excess and the next the rest.
    assert max(sizes[1:]) <= 1_100 * KB + len(PAD), sizes
    assert after < before / 2
    kept = sorted(int(content.removeprefix("row-")) for _, content in rows(path))
    assert kept == list(range(60 - len(kept), 60))
    assert len(kept) >= 7
    for i in kept:
        assert capped.get("x", f"row-{i}") == {"pad": PAD, "i": i}


@pytest.mark.usefixtures("stored_as_written")
def test_after_a_trim_small_writes_do_not_trim_again_until_the_margin_is_used(path: Path) -> None:
    clock = Clock()
    cap = 1_000 * KB
    store = open_store(path, clock=clock, max_bytes=cap)
    for i in range(15):
        store.put("x", f"row-{i}", {"pad": PAD})
        store.flush()
    store.close()
    trims = 0
    for i in range(200):
        process = open_store(path, clock=clock, max_bytes=cap)
        statements: list[str] = []
        traced(process, statements)
        process.put("x", f"small-{i}", {"pad": "s" * 2_000})
        process.close()
        trims += any(statement.startswith("DELETE") for statement in statements)
    # 200 rows of 2 KB are 400 KB, four times the margin of a tenth: a few trims, not one per process.
    assert 1 <= trims <= 6, trims


def test_measuring_the_size_after_a_flush_does_not_read_the_rows(path: Path) -> None:
    def steps_of_one_flush(rows_before: int) -> int:
        target = path.with_name(f"{rows_before}.sqlite")
        clock = Clock()
        store = open_store(target, clock=clock)
        for i in range(rows_before):
            store.put("x", f"row-{i}", {"pad": "p" * 500, "i": i})
        store.close()
        clock.now += DAY
        statements: list[str] = []
        steps = [0]

        def step() -> int:
            steps[0] += 1
            return 0

        traced(store, statements)
        assert store._db is not None
        store._db.set_progress_handler(step, 1)
        store.put("x", "last", {"pad": "p" * 500})
        store.flush()
        assert not any("SUM(" in statement for statement in statements), statements
        return steps[0]

    small, large = steps_of_one_flush(10), steps_of_one_flush(5_000)
    assert large < small * 1.5, (small, large)


def write_transactions(statements: list[str]) -> list[list[str]]:
    transactions: list[list[str]] = []
    inside = False
    for statement in statements:
        if statement == "BEGIN IMMEDIATE":
            transactions.append([])
            inside = True
        elif not inside:
            continue
        transactions[-1].append(statement)
        if statement in ("COMMIT", "ROLLBACK"):
            inside = False
    return transactions


def deleted_rowids(transaction: list[str]) -> list[int]:
    prefix = "DELETE FROM facts WHERE rowid = "
    return [int(statement.removeprefix(prefix)) for statement in transaction if statement.startswith(prefix)]


def is_trim(transaction: list[str]) -> bool:
    return bool(deleted_rowids(transaction)) or any(s.startswith("PRAGMA incremental_vacuum") for s in transaction)


def assert_bounded_steps(statements: list[str], sizes: dict[int, int], flushes: int) -> None:
    """Every write transaction of a trim is within its budget: at most
    ``TRIM_BYTES`` of values beyond its last row, or one ``VACUUM_PAGES`` step,
    and no read of a value under the lock; a flush takes at most ``TRIM_STEPS``.
    """
    trims = [t for t in write_transactions(statements) if is_trim(t)]
    for transaction in trims:
        assert not any("value" in s for s in transaction if not s.startswith("PRAGMA")), transaction
        if not deleted_rowids(transaction):
            assert transaction == ["BEGIN IMMEDIATE", f"PRAGMA incremental_vacuum({fact_store.VACUUM_PAGES})", "COMMIT"]
            continue
        values = [sizes[rowid] for rowid in deleted_rowids(transaction)]
        assert sum(values[:-1]) < fact_store.TRIM_BYTES, values
    assert len(trims) <= fact_store.TRIM_STEPS * flushes


def row_sizes(path: Path) -> dict[int, int]:
    db = sqlite3.connect(path)
    try:
        return dict(db.execute("SELECT rowid, LENGTH(value) FROM facts"))
    finally:
        db.close()


@pytest.mark.usefixtures("stored_as_written")
def test_collection_deletes_in_short_transactions(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fact_store, "TRIM_BYTES", 150 * KB)
    monkeypatch.setattr(fact_store, "VACUUM_PAGES", 16)
    clock = Clock()
    store = open_store(path, clock=clock, max_bytes=300 * KB)
    for i in range(10):
        store.put("x", f"old-{i}", {"pad": "p" * (20 * KB)})
    store.close()
    old = row_sizes(path)
    clock.now += 40 * DAY
    statements: list[str] = []
    traced(store, statements)
    for i in range(10):
        store.put("x", f"new-{i}", {"pad": "p" * (100 * KB)})
    store.flush()
    new_size = len('{"pad":""}') + 100 * KB
    sizes = collections.defaultdict(lambda: new_size, old)
    for flush in range(1, 20):
        if file_bytes(path) <= 330 * KB:
            break
        store.put("x", "again", flush)
        store.flush()
    store.close()
    assert_bounded_steps(statements, sizes, flush)
    swept = [rowid for t in write_transactions(statements) for rowid in deleted_rowids(t) if rowid in old]
    assert sorted(swept) == sorted(old), "ten unused rows, in steps of 150 KB"
    kept = sorted(int(c.removeprefix("new-")) for x, c in rows(path) if c.startswith("new-"))
    assert kept == list(range(10 - len(kept), 10))
    assert len(kept) >= 2
    assert used_bytes(path) <= 300 * KB


@pytest.mark.usefixtures("stored_as_written")
def test_a_store_far_beyond_the_cap_is_trimmed_over_the_next_flushes(path: Path) -> None:
    written(path, {("x", f"row-{i}"): {"pad": "p" * 9_000, "i": i} for i in range(1_500)}, max_bytes=10**12)
    sizes = row_sizes(path)
    store = open_store(path, max_bytes=2_000 * KB)
    statements: list[str] = []
    traced(store, statements)
    store.put("x", "more", 0)
    store.flush()
    first = len(statements)
    assert len([t for t in write_transactions(statements) if is_trim(t)]) == (fact_store.TRIM_STEPS), (
        "13 MB beyond the cap take more steps than one flush may"
    )
    flushes = 1
    while path.stat().st_size > 2_200 * KB:
        assert flushes < 20, f"{path.stat().st_size} bytes after {flushes} flushes"
        store.put("x", "more", flushes)
        store.flush()
        flushes += 1
    assert first < len(statements)
    assert_bounded_steps(statements, sizes, flushes)
    assert used_bytes(path) <= 2_000 * KB
    store.close()


@pytest.mark.usefixtures("stored_as_written")
def test_two_processes_trimming_at_once_delete_the_excess_once(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # One step takes the whole excess.
    monkeypatch.setattr(fact_store, "TRIM_BYTES", 1024 * KB)
    written(path, {("x", f"row-{i}"): {"pad": "p" * 9_000, "i": i} for i in range(300)}, max_bytes=10**12)
    first, second = open_store(path), open_store(path)
    first.get("x", "open"), second.get("x", "open")
    assert first._db is not None
    assert second._db is not None
    page_size = fact_store._pragma(first._db, "page_size")

    def excess_of(db: sqlite3.Connection) -> int:
        return (
            fact_store._pragma(db, "page_count") - fact_store._pragma(db, "freelist_count")
        ) * page_size - 2_000 * KB

    asked: list[int] = []

    def other_trims_meanwhile() -> int:
        """The second trimmer chooses its rows while the first deletes its own."""
        assert first._db is not None
        assert second._db is not None
        asked.append(excess_of(second._db))
        if len(asked) == 1:
            assert fact_store._delete_rows(first._db, fact_store._LEAST_USED, (), lambda: excess_of(first._db)) > 0
        return asked[-1]

    assert fact_store._delete_rows(second._db, fact_store._LEAST_USED, (), other_trims_meanwhile) == 0
    assert len(asked) == 2
    assert asked[0] > 0 >= asked[1]
    assert used_bytes(path) <= 2_000 * KB


def test_a_trim_step_deletes_no_more_facts_than_a_mebibyte_of_json_holds(path: Path) -> None:
    """A step's work under the write lock grows with its rows, and `TRIM_BYTES`
    counts them as stored, deflated: the same limit takes several times the rows.
    """
    values: dict[tuple[str, str], object] = {
        ("x", f"row-{i}"): {"pad": random.Random(i).randbytes(3_000).hex() + "p" * 3_000} for i in range(1_500)
    }
    written(path, values, max_bytes=10**12)
    sizes = row_sizes(path)
    as_json = len(json.dumps(values["x", "row-0"], separators=(",", ":")))
    assert max(sizes.values()) < as_json / 2, "facts that barely deflate would prove nothing"
    store = open_store(path, max_bytes=2 * KB * KB)
    statements: list[str] = []
    traced(store, statements)
    store.put("x", "more", 0)
    store.flush()
    store.close()
    deletes = [len(rowids) for t in write_transactions(statements) if (rowids := deleted_rowids(t))]
    assert deletes
    assert (max(deletes) - 1) * as_json < KB * KB, deletes


def test_a_trim_step_s_work_stays_within_its_designed_bounds() -> None:
    """The trace tests check the steps against these constants; raising one is
    a decision about how long a step may hold the write lock, not a tweak.
    """
    assert fact_store.TRIM_BYTES <= 256 * 1024
    assert fact_store.VACUUM_PAGES <= 256
    assert fact_store.COLLECT_ROWS <= 500
    assert fact_store.TRIM_STEPS <= 8


def test_a_new_store_returns_freed_pages_to_the_disk(path: Path) -> None:
    written(path)
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
    db.close()


@pytest.mark.usefixtures("stored_as_written")
def test_an_error_while_trimming_turns_the_store_off_and_keeps_the_rows(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written(path, {("x", f"row-{i}"): {"pad": PAD} for i in range(3)})

    def broken(*args: object) -> int:
        raise sqlite3.DatabaseError("disk I/O error")

    monkeypatch.setattr(fact_store, "_delete_rows", broken)
    store = open_store(path, max_bytes=100 * KB)
    store.put("x", "more", {"pad": PAD})
    store.flush()
    assert store.state == "off"
    assert "disk I/O error" in (store.reason or "")
    assert open_store(path).get("x", "row-0") == {"pad": PAD}


TRIMMER = """
import sqlite3, sys, time
from contextlib import closing
from pathlib import Path
from stack_intel import fact_store
from stack_intel.fact_store import CodeIdentity, FactStore

# The cap counts the bytes a row takes.
fact_store.COMPRESSION_LEVEL = 0
path, name, cap = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
store = FactStore(path, identity=CodeIdentity("code-a", {}), imported={}, python="py-a", max_bytes=cap)
for i in range(60):
    for j in range(20):
        store.put("x", f"{name}-{i}-{j}", {"pad": "p" * 9_000, "j": j})
    store.flush()
# Given a file that appears once the other writers are done: a trimmer that gave way to
# them on every flush has trimmed nothing yet, and each flush trims at most TRIM_STEPS
# steps, so it flushes on until the database is within the cap's tenth. The file's own
# size lags behind it until the log is folded in.
if len(sys.argv) > 4:
    deadline = time.monotonic() + 120
    while not Path(sys.argv[4]).exists():
        assert time.monotonic() < deadline, "the writers never finished"
        time.sleep(0.01)
    for i in range(64):
        with closing(sqlite3.connect(path)) as db:
            pages, page_size = db.execute("PRAGMA page_count").fetchone()[0], db.execute("PRAGMA \
page_size").fetchone()[0]
        if pages * page_size <= cap + cap // 10:
            break
        store.put("x", f"{name}-after-{i}", {"pad": "p" * 9_000})
        store.flush()
store.close()
assert (store.resets, store.state) == (0, "unopened"), (store.resets, store.state, store.reason)
"""

# Run before TRIMMER in the trimming process: counts the rows each trim transaction
# deletes and the pages it gives back, and times it from
# the moment BEGIN IMMEDIATE has the lock, so waiting for it is not counted, to
# the start of COMMIT (``work``: the statements the code runs, kept in SQLite's
# page cache, in wall time and in this thread's CPU time, which a descheduled
# step does not stretch) and to its end (``holds``: with the commit's writes to
# the log).
# The auto-checkpoint is left to the other writers: it runs inside COMMIT but
# after the lock is released, so it would be counted as a hold it is not. A
# 1 MiB insert into a file beside the store, timed the same way before and
# after, is what this machine's page cache makes of a short transaction (with
# ``synchronous = NORMAL`` a WAL commit does not wait for the disk).
MEASURED = """
import atexit, json, sqlite3, sys, time
from pathlib import Path

holds, work, work_cpu, reference, deleted, released = [], [], [], [], [], []

class Measured(sqlite3.Connection):
    began = None
    began_cpu = None
    kind = None

    def execute(self, sql, *args):
        if sql == "COMMIT" and self.began is not None and self.kind == "trim":
            work.append(time.perf_counter() - self.began)
            work_cpu.append(time.thread_time() - self.began_cpu)
            deleted.append(self.rows)
            released.append(self.pages - self.page_count())
        result = super().execute(sql, *args)
        now = time.perf_counter()
        if sql == "BEGIN IMMEDIATE":
            self.began, self.began_cpu, self.kind = now, time.thread_time(), None
            self.rows, self.pages = 0, self.page_count()
        elif sql.startswith(("DELETE FROM facts WHERE rowid", "PRAGMA incremental_vacuum")):
            self.kind = "trim"
        elif sql == "COMMIT" and self.began is not None:
            if self.kind == "trim":
                holds.append(now - self.began)
            self.began = None
        return result

    def executemany(self, sql, *args):
        if sql.startswith("DELETE FROM facts WHERE rowid"):
            self.kind = "trim"
            args = (list(args[0]),)
            self.rows += len(args[0])
        return super().executemany(sql, *args)

    def page_count(self):
        return super().execute("PRAGMA page_count").fetchone()[0]

connect = sqlite3.connect

def measured(*args, **kwargs):
    db = connect(*args, factory=Measured, **kwargs)
    db.execute("PRAGMA wal_autocheckpoint = 0")
    return db

def calibrate():
    db = connect(Path(sys.argv[1]).with_name("calibration.sqlite"), isolation_level=None)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA synchronous = NORMAL")
    db.execute("CREATE TABLE IF NOT EXISTS t (value TEXT)")
    for _ in range(7):
        db.execute("BEGIN IMMEDIATE")
        began = time.perf_counter()
        db.executemany("INSERT INTO t VALUES (?)", [("p" * 9_000,)] * 117)
        db.execute("COMMIT")
        reference.append(time.perf_counter() - began)
        db.execute("DELETE FROM t")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()

def report():
    calibrate()
    steps = {"holds": holds, "work": work, "work_cpu": work_cpu, "deleted": deleted, "released": released}
    print(json.dumps(steps | {"reference": reference}))

calibrate()
sqlite3.connect = measured
atexit.register(report)
"""

# What a step may touch, which is the same on every machine: the rows of 256 KiB at this test's 9 KB each,
# and 1 MiB of pages with the pointer-map page that can go with them.
STEP_ROWS = 30
STEP_PAGES = 257
# "Well under the busy timeout": the step limits keep a step's work to about a millisecond of CPU time,
# while steps without them take a quarter to a third of it here, on this test's 30 MB of excess.
WORK_CPU_S = fact_store.BUSY_TIMEOUT_S / 5
# Far past any step on a loaded runner, which has stalled one for 5 s, and well inside the 120 s each process has.
HANG_S = 30


@pytest.mark.usefixtures("stored_as_written")
@pytest.mark.scaling
def test_writers_and_a_trimming_process_share_the_file_without_long_locks(path: Path) -> None:
    """At a cap of 20 MB with 30 MB beyond it, rows the size of the real
    store's average and two other writers, every trim step deletes at most
    ``STEP_ROWS`` rows or gives back at most ``STEP_PAGES`` pages, the work of
    a delete and of a release under the write lock takes in the median at most a fifth of
    ``BUSY_TIMEOUT_S`` in CPU time, and with its commit a step holds the lock,
    in the median, within three times what a 1 MiB write takes on this machine.

    All of it is measured by the trimming process, inside its transactions. A
    probe that watches the lock from outside also counts the other writers'
    transactions back to back and its own scheduling, and a loaded runner's disk
    can stall any commit for longer than ``BUSY_TIMEOUT_S``; another process
    then gets a miss, or keeps its rows for its next batch, which is how the
    store is meant to give way. So a step that does too much is told by what it
    touches, and the times, which one stall on a runner stretches many times
    over, are held to the median and to a hang guard. Giving way can leave the
    trimmer no step at all while the writers run, so the size is checked once
    they are done and its flushes, each a bounded trim, have brought the file
    within a tenth of the cap.
    """
    written(path, {("x", f"row-{i}"): {"pad": "p" * 9_000, "i": i} for i in range(5_500)}, max_bytes=10**12)
    assert used_bytes(path) > 48 * 1024 * KB
    cap = 20 * 1024 * KB
    writers_done = path.with_name("writers-done")
    script = MEASURED + textwrap.dedent(TRIMMER)
    trimmer = subprocess.Popen(
        [sys.executable, "-c", script, str(path), "trim", str(cap), str(writers_done)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    writers = [run_script(TRIMMER, path, name, 10**12) for name in ("a", "b")]
    for proc in writers:
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
    writers_done.touch()
    out, err = trimmer.communicate(timeout=120)
    assert trimmer.returncode == 0, err
    assert sqlite3.connect(path).execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert path.stat().st_size <= cap + cap // 10
    measured = json.loads(out)
    holds, work, work_cpu = measured["holds"], measured["work"], measured["work_cpu"]
    reference = statistics.median(measured["reference"])
    print(
        f"trim steps: {len(holds)}, at most {max(measured['deleted'])} rows deleted"
        f" and {max(measured['released'])} pages given back, work at most {max(work_cpu) * 1000:.1f} ms of CPU"
        f" and {max(work) * 1000:.1f} ms of wall time,"
        f" held median {statistics.median(holds) * 1000:.1f} ms, longest {max(holds) * 1000:.1f} ms;"
    )
    print(f"a 1 MiB write: median {reference * 1000:.1f} ms")
    assert len(holds) == len(work) == len(work_cpu) >= 10
    deleted, released = measured["deleted"], measured["released"]
    assert 0 < max(deleted) <= STEP_ROWS, deleted
    assert 0 < max(released) <= STEP_PAGES, released
    # Apart: a release takes far less, and would hide deletes that take too long in a median of both.
    for kind, times in {
        "delete": [cpu for cpu, rows in zip(work_cpu, deleted, strict=True) if rows],
        "release": [cpu for cpu, rows in zip(work_cpu, deleted, strict=True) if not rows],
    }.items():
        print(f"{kind} steps: {len(times)}, CPU median {statistics.median(times) * 1000:.1f} ms")
        assert statistics.median(times) < WORK_CPU_S, (kind, times)
    assert max(work) < HANG_S, "a trim step's work hung"
    assert statistics.median(holds) <= 3 * reference + 0.002, (holds, measured["reference"])
    assert max(holds) < HANG_S, "a trim step hung"


def old_store(cache: Path, name: str = "facts-v1.sqlite") -> Path:
    old = cache / name
    db = sqlite3.connect(old, isolation_level=None)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("CREATE TABLE facts (value TEXT)")
    db.execute("INSERT INTO facts VALUES ('old')")
    db.close()
    (cache / f"{name}.corrupt").write_bytes(b"moved aside")
    return old


def days_later(days: int) -> Clock:
    """A clock for which files written now were last written ``days`` ago."""
    return Clock(time.time() + days * DAY)


def store_files(cache: Path) -> set[str]:
    return {entry.name for entry in cache.iterdir() if entry.name.startswith(("facts-v1", "facts-v2"))}


@pytest.mark.parametrize("name", ["facts-v1.sqlite", "facts-v2.sqlite"])
def test_an_old_store_file_unused_for_a_week_and_not_held_is_deleted(path: Path, name: str) -> None:
    path.parent.mkdir(parents=True)
    old_store(path.parent, name)
    written(path, clock=days_later(fact_store.OLD_FILE_DAYS))
    assert store_files(path.parent) == set()


def test_an_old_store_file_used_yesterday_is_kept(path: Path) -> None:
    """An older install's hooks open it for a moment each day; between runs nothing holds it."""
    path.parent.mkdir(parents=True)
    old_store(path.parent)
    written(path, clock=days_later(1))
    assert store_files(path.parent) == {"facts-v1.sqlite"}
    written(path, {("x", "later"): 1}, clock=days_later(fact_store.OLD_FILE_DAYS - 1))
    assert store_files(path.parent) == {"facts-v1.sqlite"}
    assert sqlite3.connect(path.parent / "facts-v1.sqlite").execute("SELECT value FROM facts").fetchall() == [("old",)]


HOLDER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
assert db.execute("SELECT value FROM facts").fetchall() == [("old",)]
print("open", flush=True)
sys.stdin.readline()
assert db.execute("SELECT value FROM facts").fetchall() == [("old",)]
db.execute("INSERT INTO facts VALUES ('still written')")
"""


def test_an_old_store_file_another_process_holds_is_kept_until_another_day(path: Path) -> None:
    path.parent.mkdir(parents=True)
    old = old_store(path.parent)
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(old)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout is not None
    assert holder.stdout.readline() == "open\n"
    clock = days_later(fact_store.OLD_FILE_DAYS)
    try:
        written(path, clock=clock)
        assert store_files(path.parent) == {"facts-v1.sqlite", "facts-v1.sqlite-wal", "facts-v1.sqlite-shm"}
    finally:
        holder.communicate("\n", timeout=60)
    assert holder.returncode == 0
    written(path, {("x", "same day"): 1}, clock=clock)
    assert "facts-v1.sqlite" in store_files(path.parent)
    clock.now += DAY
    written(path, {("x", "next day"): 1}, clock=clock)
    assert store_files(path.parent) == set()


LATE_OPENER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=0.05)
print("connected", flush=True)
sys.stdin.readline()
try:
    db.execute("PRAGMA journal_mode = WAL")
except sqlite3.Error as exc:
    print(exc.sqlite_errorname)
else:
    print("wrote")
print(db.execute("SELECT value FROM facts").fetchall())
"""


def test_a_process_that_opened_the_old_file_before_it_was_deleted_cannot_write_it(path: Path) -> None:
    """Between its connect and its first statement the file is deleted: SQLite
    refuses its writes, as the version that used the file turns its store off on
    such an error, and it reads the rows that were folded in.
    """
    path.parent.mkdir(parents=True)
    old = old_store(path.parent)
    opener = subprocess.Popen(
        [sys.executable, "-c", LATE_OPENER, str(old)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert opener.stdout is not None
    assert opener.stdout.readline() == "connected\n"
    try:
        written(path, clock=days_later(fact_store.OLD_FILE_DAYS))
        assert store_files(path.parent) == set()
    finally:
        out, _ = opener.communicate("\n", timeout=60)
    assert opener.returncode == 0
    assert out.splitlines() == ["SQLITE_READONLY_DBMOVED", "[('old',)]"]
    assert store_files(path.parent) == set()


def test_the_store_is_one_file_in_the_cache_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    cache = tmp_path / "cache"
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(cache))
    assert fact_store.default_path() == cache / fact_store.FILE_NAME


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_a_store_file_that_is_a_symlink_is_not_opened(tmp_path: Path, path: Path, suffix: str) -> None:
    written(path)
    victim = tmp_path / "victim"
    victim.write_bytes(b"someone else's file")
    linked = path.with_name(path.name + suffix)
    linked.unlink(missing_ok=True)
    linked.symlink_to(victim)
    store = open_store(path)
    store.put("x", "new", {"b": 2})
    assert store.get("x", CONTENT) is None
    store.close()
    assert store.state == "off"
    assert store.reason == f"{linked} is a symlink"
    assert victim.read_bytes() == b"someone else's file"
    assert linked.is_symlink()


def test_a_cache_directory_inside_the_repository_is_not_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / ".cache").mkdir(parents=True)
    (tmp_path / "repo-cache").mkdir()
    (tmp_path / "link").symlink_to(repo / ".cache", target_is_directory=True)

    def store_for(cache: Path) -> FactStore:
        monkeypatch.setattr(fact_store, "default_path", lambda: cache / fact_store.FILE_NAME)
        return fact_store.shared(repo)

    for cache in (repo / ".cache", repo, tmp_path / "link"):
        store = store_for(cache)
        store.put("x", CONTENT, {"a": 1})
        assert store.get("x", CONTENT) is None
        store.close()
        assert store.stats()["state"] == "off"
        assert "is inside the repository" in store.stats()["reason"]
        assert ts_bridge.CACHE_ENV in store.stats()["reason"]
    assert list((repo / ".cache").iterdir()) == []
    assert [entry.name for entry in repo.iterdir()] == [".cache"]
    outside = store_for(tmp_path / "repo-cache")
    outside.put("x", CONTENT, {"a": 1})
    assert outside.get("x", CONTENT) == {"a": 1}
    assert outside is store_for(tmp_path / "repo-cache")
    assert fact_store.shared().state != "off"


def test_no_key_can_name_a_file_outside_the_cache_directory(tmp_path: Path) -> None:
    """Keys are column values, never path parts: whatever a repository's file
    names and bytes are, the only files written are the database's own.
    """
    cache = tmp_path / "cache"
    outside = tmp_path / "outside"
    outside.mkdir()
    store = open_store(cache / fact_store.FILE_NAME)
    hostile = ["../outside/x", "/etc/passwd", f"{outside}/y", "a\x00b", "..", "x' OR 1=1 --"]
    for name in hostile:
        store.put(name, name, {"name": "ok"})
        code_words.code_words_from_bytes(f"{name}.py", name.encode("utf-8", "replace"), store=store)
    store.close()
    again = open_store(cache / fact_store.FILE_NAME)
    assert [again.get(name, name) for name in hostile] == [{"name": "ok"}] * len(hostile)
    again.put("\ud800", "\ud800", {"name": "dropped"})
    assert again.get("\ud800", "\ud800") is None
    again.close()
    assert list(outside.iterdir()) == []
    assert {entry.name for entry in tmp_path.iterdir()} == {"cache", "outside"}
    names = {entry.name for entry in cache.iterdir()}
    assert names <= {fact_store.FILE_NAME, fact_store.FILE_NAME + "-wal", fact_store.FILE_NAME + "-shm"}
    assert not any((cache / name).is_symlink() for name in names)


NOW_NS = 1_000_000_000_000_000_000


def helper_toolchain(**changes: Any) -> ts_bridge.Toolchain:
    base = ts_bridge.Toolchain(
        runtime="/usr/bin/node",
        runtime_kind="node",
        runtime_version="24.0.0",
        runtime_source="path",
        typescript_dir=Path("/ts"),
        typescript_version="7.1.0",
        typescript_source="helper",
        lockfile_typescript_version="7.1.0",
        problem=None,
        warnings=(),
        compiler_stamp="compiler-1",
        runtime_stamp="runtime-1",
    )
    return dataclasses.replace(base, **changes)


class CountingHelper:
    """Stands in for ``ts_bridge.run_helper``: one element per file, tagged with the file's text."""

    def __init__(self, status: str = "ok") -> None:
        self.files: list[str] = []
        self.status = status

    def __call__(self, toolchain: object, mode: str, request: dict[str, Any], *, timeout_s: float) -> dict[str, object]:
        self.files += request["files"]
        return {
            "protocol": 1,
            "mode": "facts",
            "typescript_version": "7.1.0",
            "facts_schema": ts_facts.FACTS_SCHEMA,
            "files": [self.entry(path) for path in request["files"]],
        }

    def entry(self, path: str) -> dict[str, object]:
        tag = Path(path).read_text(encoding="utf-8").strip()
        element = {"tag": tag, "line": 1, "column": 1, "kind": "self_close", "parent": None, "snippet": f"<{tag} />"}
        ok = self.status == "ok"
        return {
            "path": path,
            "status": self.status,
            "error": None if ok else "failed",
            "syntax_errors": 0,
            "first_syntax_error": None,
            "elements": [element] if ok else [],
            "decls": [],
        }


@pytest.fixture
def frontend(tmp_path: Path, ctime_follows_mtime: None) -> Path:
    source = tmp_path / "repo" / "frontend" / "a.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("Alpha", encoding="utf-8")
    os.utime(source, ns=(1_000_000_000, 1_000_000_000))
    return tmp_path / "repo"


class FactsOptions(TypedDict, total=False, closed=True):
    attribute_tags: list[str]
    snippet_max: int
    signature_max: int


def read_facts(
    repo: Path,
    path: Path,
    *,
    toolchain: ts_bridge.Toolchain | None = None,
    status: str = "ok",
    **kw: Unpack[FactsOptions],
) -> tuple[dict[str, ts_facts.FileFacts], list[str]]:
    """One process: a new facts cache over a new view of the store. Returns the facts and the files the helper read."""
    helper = CountingHelper(status)
    store = open_store(path)
    chain = toolchain or helper_toolchain()
    cache = ts_facts.FactsCache(repo, lambda: chain, clock=lambda: NOW_NS, run_helper=helper, store=store, **kw)
    problems: list[Problem] = []
    files = code_paths.iter_source_files(repo / "frontend", code_paths.TS_SUFFIXES, repo, problems)
    assert problems == []
    facts = cache.facts_for(files)
    store.close()
    return facts, [Path(file).name for file in helper.files]


def test_typescript_facts_are_read_from_the_store_by_the_next_process(frontend: Path, path: Path) -> None:
    cold, read = read_facts(frontend, path)
    assert read == ["a.tsx"]
    warm, read = read_facts(frontend, path)
    assert read == []
    assert warm == cold
    assert warm["frontend/a.tsx"].elements[0].tag == "Alpha"


@pytest.mark.parametrize(
    "change",
    [
        {"toolchain": helper_toolchain(runtime_version="24.0.1")},
        {"toolchain": helper_toolchain(runtime_kind="bun")},
        {"toolchain": helper_toolchain(typescript_version="7.1.1", lockfile_typescript_version="7.1.1")},
        {"toolchain": helper_toolchain(compiler_stamp="compiler-2")},
        {"toolchain": helper_toolchain(runtime_stamp="runtime-2")},
        {"attribute_tags": ["Route"]},
        {"snippet_max": 7},
        {"signature_max": 7},
    ],
    ids=[
        "runtime-version",
        "runtime-kind",
        "typescript-version",
        "patched-or-reinstalled-compiler",
        "reinstalled-runtime",
        "attribute-tags",
        "snippet-length",
        "signature-length",
    ],
)
def test_typescript_facts_miss_when_one_thing_that_read_them_changes(
    frontend: Path, path: Path, change: dict[str, Any]
) -> None:
    assert read_facts(frontend, path)[1] == ["a.tsx"]
    assert read_facts(frontend, path)[1] == []
    assert read_facts(frontend, path, **change)[1] == ["a.tsx"]


def test_typescript_facts_miss_when_the_helper_script_changes(
    frontend: Path, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert read_facts(frontend, path)[1] == ["a.tsx"]
    monkeypatch.setattr(ts_bridge, "helper_digest", lambda: "another helper")
    assert read_facts(frontend, path)[1] == ["a.tsx"]


def test_typescript_facts_miss_when_the_file_changes(frontend: Path, path: Path) -> None:
    assert read_facts(frontend, path)[1] == ["a.tsx"]
    source = frontend / "frontend" / "a.tsx"
    source.write_text("Other", encoding="utf-8")
    os.utime(source, ns=(1_000_000_000, 1_000_000_000))
    facts, read = read_facts(frontend, path)
    assert read == ["a.tsx"]
    assert facts["frontend/a.tsx"].elements[0].tag == "Other"


def test_typescript_facts_follow_the_bytes_to_another_path_but_not_to_another_suffix(
    frontend: Path, path: Path
) -> None:
    cold, _ = read_facts(frontend, path)
    source = frontend / "frontend" / "a.tsx"
    moved = frontend / "frontend" / "deep" / "b.tsx"
    moved.parent.mkdir()
    source.rename(moved)
    facts, read = read_facts(frontend, path)
    assert read == []
    assert facts == {"frontend/deep/b.tsx": dataclasses.replace(cold["frontend/a.tsx"], rel="frontend/deep/b.tsx")}
    moved.rename(frontend / "frontend" / "b.ts")
    assert read_facts(frontend, path)[1] == ["b.ts"]


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("a.ts", ".ts"),
        ("a.TSX", ".TSX"),
        ("a.d.ts", ".d.ts"),
        ("a.D.mts", ".D.mts"),
        ("a.d.json.ts", ".d.json.ts"),
        ("a.d.b.c.ts", ".d.b.c.ts"),
        ("index.test.tsx", ".tsx"),
        ("d.ts", ".ts"),
    ],
)
def test_the_part_of_a_name_the_helper_reads_is_in_the_key(name: str, kind: str) -> None:
    assert ts_facts._name_kind(name) == kind


def test_typescript_facts_of_a_module_are_not_those_of_a_declaration_file(frontend: Path, path: Path) -> None:
    source = frontend / "frontend" / "a.tsx"
    module = source.rename(frontend / "frontend" / "mod.ts")
    assert read_facts(frontend, path)[1] == ["mod.ts"]
    declaration = module.rename(frontend / "frontend" / "mod.d.ts")
    assert read_facts(frontend, path)[1] == ["mod.d.ts"]
    assert read_facts(frontend, path)[1] == []
    declaration.rename(frontend / "frontend" / "other.d.ts")
    assert read_facts(frontend, path)[1] == []
    (frontend / "frontend" / "other.d.ts").rename(frontend / "frontend" / "other.d.mts")
    assert read_facts(frontend, path)[1] == ["other.d.mts"]


DECLARATIONS = """\
export function fooFn(a: number): string;
export declare function bodyless(): void;
export class CThing {
  mm(): void;
}
"""


def test_the_real_helper_reads_a_declaration_file_the_same_cold_and_warm(
    tmp_path: Path, path: Path, typescript_toolchain: ts_bridge.Toolchain, ctime_follows_mtime: None
) -> None:
    """The same bytes as ``mod.ts`` and then as ``mod.d.ts``: in a declaration
    file a function without a body is a definition.
    """
    repo = tmp_path / "repo"
    source = repo / "frontend" / "src" / "mod.ts"
    source.parent.mkdir(parents=True)
    source.write_text(DECLARATIONS, encoding="utf-8")
    os.utime(source, ns=(1_000_000_000, 1_000_000_000))
    # Stored as the pinned install's facts are, whichever TypeScript this test run found.
    pinned = dataclasses.replace(
        typescript_toolchain,
        typescript_source="helper",
        lockfile_typescript_version=typescript_toolchain.typescript_version,
    )

    def names(store: FactStore) -> dict[str, list[str]]:
        cache = ts_facts.FactsCache(repo, lambda: pinned, store=store)
        problems: list[Problem] = []
        files = code_paths.iter_source_files(repo / "frontend", code_paths.TS_SUFFIXES, repo, problems)
        facts = cache.facts_for(files)
        store.close()
        return {rel: sorted(decl.name for decl in found.decls) for rel, found in facts.items()}

    as_module = names(open_store(path))
    assert names(open_store(path)) == as_module == names(NO_STORE)
    source.rename(source.with_name("mod.d.ts"))
    uncached = names(NO_STORE)
    assert names(open_store(path)) == uncached
    assert names(open_store(path)) == uncached
    assert uncached["frontend/src/mod.d.ts"] != as_module["frontend/src/mod.ts"]
    assert {"fooFn", "bodyless", "mm"} <= set(uncached["frontend/src/mod.d.ts"])


@pytest.mark.parametrize(
    "toolchain",
    [
        helper_toolchain(typescript_source="env"),
        helper_toolchain(typescript_version="7.2.0"),
        helper_toolchain(typescript_version=None, lockfile_typescript_version=None),
        helper_toolchain(compiler_stamp=None),
    ],
    ids=["a-typescript-named-by-the-environment", "not-the-pinned-version", "no-version", "no-compiler-stamp"],
)
def test_typescript_facts_of_an_unpinned_compiler_are_not_kept(
    frontend: Path, path: Path, toolchain: ts_bridge.Toolchain
) -> None:
    assert read_facts(frontend, path, toolchain=toolchain)[1] == ["a.tsx"]
    assert read_facts(frontend, path, toolchain=toolchain)[1] == ["a.tsx"]
    assert not path.exists() or rows(path) == []


def test_typescript_facts_of_a_file_that_failed_are_not_kept(frontend: Path, path: Path) -> None:
    assert read_facts(frontend, path, status="parse_failed")[1] == ["a.tsx"]
    facts, read = read_facts(frontend, path)
    assert read == ["a.tsx"]
    assert facts["frontend/a.tsx"].status == "ok"


def test_typescript_facts_of_a_file_written_just_now_are_not_kept(frontend: Path, path: Path) -> None:
    source = frontend / "frontend" / "a.tsx"
    os.utime(source, ns=(NOW_NS - 1, NOW_NS - 1))
    assert read_facts(frontend, path)[1] == ["a.tsx"]
    assert read_facts(frontend, path)[1] == ["a.tsx"]


class Process:
    """One long-lived process over a store another process filled: a facts cache with its own clock."""

    def __init__(self, repo: Path, path: Path, clock: Any = lambda: NOW_NS) -> None:
        self.repo = repo
        self.helper = CountingHelper()
        self.store = open_store(path)
        chain = helper_toolchain()
        self.cache = ts_facts.FactsCache(repo, lambda: chain, clock=clock, run_helper=self.helper, store=self.store)

    def tags(self) -> dict[str, str]:
        problems: list[Problem] = []
        files = code_paths.iter_source_files(self.repo / "frontend", code_paths.TS_SUFFIXES, self.repo, problems)
        assert problems == []
        return {rel: facts.elements[0].tag for rel, facts in self.cache.facts_for(files).items()}


@pytest.fixture
def stored(frontend: Path, path: Path) -> Path:
    """``frontend``, its facts written to the store by another process."""
    assert read_facts(frontend, path)[1] == ["a.tsx"]
    return frontend


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """How many store reads and file reads (``content_digest`` among them) happen from here on."""
    counts = {"store": 0, "file": 0}
    get, read = FactStore.get, code_paths.read_file_bytes

    def counted_get(store: FactStore, extractor: str, content: str) -> Any:
        counts["store"] += 1
        return get(store, extractor, content)

    def counted_read(target: Path) -> bytes:
        counts["file"] += 1
        return read(target)

    monkeypatch.setattr(FactStore, "get", counted_get)
    monkeypatch.setattr(code_paths, "read_file_bytes", counted_read)
    return counts


def keep_stamp_rewrite(source: Path, text: str) -> None:
    """Same size, same mtime and inode; ctime follows mtime here, as within one ctime tick."""
    before = source.stat()
    source.write_text(text, encoding="utf-8")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))


def test_typescript_facts_read_from_the_store_are_kept_by_stamp(
    stored: Path, path: Path, reads: dict[str, int]
) -> None:
    process = Process(stored, path)
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    assert reads == {"store": 1, "file": 1}
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    assert reads == {"store": 1, "file": 1}
    assert process.helper.files == []


def test_a_racy_file_is_read_from_the_store_on_every_call_and_a_same_stamp_edit_is_seen(
    stored: Path, path: Path, reads: dict[str, int]
) -> None:
    source = stored / "frontend" / "a.tsx"
    process = Process(stored, path, clock=lambda: source.stat().st_mtime_ns + RACY_WINDOW_NS // 2)
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    assert reads == {"store": 2, "file": 2}
    keep_stamp_rewrite(source, "Gamma")
    assert process.tags() == {"frontend/a.tsx": "Gamma"}
    assert process.helper.files == [str(source)]


def test_a_file_edited_after_it_was_kept_is_read_again(stored: Path, path: Path) -> None:
    process = Process(stored, path)
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    source = stored / "frontend" / "a.tsx"
    source.write_text("Other", encoding="utf-8")
    os.utime(source, ns=(2_000_000_000, 2_000_000_000))
    assert process.tags() == {"frontend/a.tsx": "Other"}


def test_a_file_replaced_by_a_rename_is_read_again(stored: Path, path: Path) -> None:
    """Same size and mtime, so only the inode tells the new file from the kept one."""
    process = Process(stored, path)
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    source = stored / "frontend" / "a.tsx"
    before = source.stat()
    replacement = source.with_name("a.tsx.new")
    replacement.write_text("Gamma", encoding="utf-8")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(source)
    after = source.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert after.st_ino != before.st_ino
    assert process.tags() == {"frontend/a.tsx": "Gamma"}


@pytest.mark.real_ctime
def test_a_same_size_rewrite_with_its_mtime_restored_is_read_again(
    tmp_path: Path, path: Path, rewrite_keeping_mtime: Any
) -> None:
    source = tmp_path / "repo" / "frontend" / "a.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("Alpha", encoding="utf-8")
    clock = {"now": 0}

    def settle() -> None:
        st = source.stat()
        clock["now"] = max(st.st_mtime_ns, st.st_ctime_ns) + 2 * RACY_WINDOW_NS

    settle()
    repo = tmp_path / "repo"
    first = Process(repo, path, clock=lambda: clock["now"])
    assert first.tags() == {"frontend/a.tsx": "Alpha"}
    first.store.close()
    process = Process(repo, path, clock=lambda: clock["now"])
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    assert process.helper.files == []
    rewrite_keeping_mtime(source, "Gamma")
    settle()
    assert process.tags() == {"frontend/a.tsx": "Gamma"}


def test_the_clock_is_read_before_the_digest(stored: Path, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file is rewritten right after its digest is read, within its stamp's tick, and time moves
    on past the racy window. Measured before the read the stamp was racy, so the store hit is not
    kept; measured after it, the old facts would be served for the new bytes.
    """
    source = stored / "frontend" / "a.tsx"
    mtime = source.stat().st_mtime_ns
    clock = {"now": mtime + RACY_WINDOW_NS // 2}
    real = code_paths.read_file_bytes

    def read_then_rewrite(target: Path) -> bytes:
        data = real(target)
        if target == source and data == b"Alpha":
            keep_stamp_rewrite(source, "Gamma")
            clock["now"] = mtime + 10 * RACY_WINDOW_NS
        return data

    monkeypatch.setattr(code_paths, "read_file_bytes", read_then_rewrite)
    process = Process(stored, path, clock=lambda: clock["now"])
    assert process.tags() == {"frontend/a.tsx": "Alpha"}
    assert process.tags() == {"frontend/a.tsx": "Gamma"}
