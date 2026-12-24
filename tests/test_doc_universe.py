"""The docs check's plain-list readers (``doc_universe``) and the in-memory caches of what they read.

A reader must accept a stored row exactly when the typed decoder does and give what the typed path
derives from it; the fuzz tests hold them to that on every row the encoder writes for the fixture
sources and on tens of thousands of mutations of those rows. The cache tests check that a
long-running process keeps what it read by stamp, under the racy rule, and never keeps a racy
TypeScript file's rows.
"""

from __future__ import annotations

import json
import os
import random
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import pytest

from stack_intel import code_paths, code_words, doc_universe, fact_store, symbol_resolve, ts_facts
from stack_intel.code_paths import RACY_WINDOW_NS, FileStamp, SourceFile
from stack_intel.doc_report import symbol_rows
from stack_intel.fact_store import DECODE_ERRORS, CodeIdentity, FactStore
from stack_intel.problems import Problem
from stack_intel.symbol_resolve import PY_FACTS, SymbolIndex, SymbolLayout
from stack_intel.ts_bridge import Toolchain

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

NOW = 1_000_000_000_000_000_000
OLD = 1_000_000_000

PYTHON = {
    "pkg/__init__.py": "from .core import *\nfrom .models import Record as Row\n__all__ = ['Row', 'helper']\n",
    "pkg/core.py": """\
import os.path
from typing import Protocol

__all__ = ["helper"] + EXTRA


class Base(Protocol):
    kind: str

    def run(self) -> None: ...


class Store(Base, os.PathLike):
    \"\"\"Docstring.\"\"\"

    LIMIT = 3

    def __init__(self) -> None:
        self.rows = []
        self.loaded_at, self.size = 0, 0

    class Inner:
        def deep(self) -> None:
            self.flag = True

    async def fetch(self, *, key: str = "a.b.c") -> list[int]:
        return [len(key)]


def helper(value: int) -> int:
    def nested() -> int:
        return value

    return nested()


if os.name == "nt":
    WINDOWS = True
else:
    WINDOWS = False

for index in range(3):
    pass

type Alias = dict[str, int]


def __getattr__(name: str) -> object:
    raise AttributeError(name)
""",
    "pkg/models.py": "from ..other import thing\nfrom . import core\n\n\nclass Record:\n    id: int = 0\n",
    "empty.py": "",
}

PLAIN = {
    "web/app.ts": "export const itemsUrl = api.items.list;\nfunction go(a: number) { return a.b.c.d; }\n",
    "Makefile": "build:\n\tuv run stack-intel doc-check\n",
    "web/data.json": '{"a.b": 1, "camelCase": [1, 2]}\n',
}


def store_at(path: Path) -> FactStore:
    return FactStore(path, identity=CodeIdentity("code", {}), imported={}, python="py")


def source_at(root: Path, rel: str, stamp_ns: int = OLD) -> SourceFile:
    path = root / rel
    os.utime(path, ns=(stamp_ns, stamp_ns))
    return SourceFile(path, rel, FileStamp.from_stat(path.stat()))


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(OLD, OLD))


def _facts(
    status: Literal["ok", "parse_failed"] = "ok",
    syntax_errors: int = 0,
    elements: tuple[ts_facts.JsxElement, ...] = (),
    decls: tuple[ts_facts.TsDecl, ...] = (),
) -> ts_facts.FileFacts:
    first = {"line": 2, "column": 5, "message": "'>' expected."} if syntax_errors else None
    return ts_facts.FileFacts("", status, None if status == "ok" else "failed", syntax_errors, first, elements, decls)


ROUTE = ts_facts.JsxElement("Route", 3, 5, "open", "Layout", "<Route path='/a'>", {"path": "/a"}, ("element", "..."))
LAYOUT = ts_facts.JsxElement("Layout", 1, 1, "self_close", None, "<Layout />", ancestor=(3, 5))
DECLS = (
    ts_facts.TsDecl("Routes", "function", 1, 9, 0, "module", None, True, "function Routes(): JSX.Element"),
    ts_facts.TsDecl("load", "method", 4, 6, 2, "class", "Store", False, "load(): void"),
)
# As ``FactsCache._store_facts`` keeps them: written by the store's encoder.
TS_ROWS = {
    rel: fact_store.encoder(ts_facts.FileFacts)(facts)
    for rel, facts in {
        "web/routes.tsx": _facts(elements=(ROUTE, LAYOUT), decls=DECLS),
        "web/broken.ts": _facts(syntax_errors=2, decls=DECLS[:1]),
        "web/failed.ts": _facts("parse_failed"),
    }.items()
}


@pytest.fixture
def rows(tmp_path: Path) -> dict[str, list[tuple[str, Any]]]:
    """Every row the encoder writes for the fixture sources, by kind: ``python`` (``PY_FACTS``),
    ``words`` (``PYTHON_WORDS`` and ``PLAIN_WORDS``) and ``typescript`` (``FileFacts``).
    """
    root = tmp_path / "repo"
    write(root, PYTHON | PLAIN)
    store = store_at(tmp_path / "facts.sqlite")
    found: dict[str, list[tuple[str, Any]]] = {"python": [], "words": [], "typescript": []}
    for rel in PYTHON:
        indexed = symbol_resolve._index_python_file(source_at(root, rel), words=True, store=store)
        assert indexed.problem is None
        assert indexed.content_hash is not None
        found["python"].append((rel, store.get(PY_FACTS.extractor, indexed.content_hash)))
        found["words"].append((rel, store.get(code_words.PYTHON_WORDS.extractor, indexed.content_hash)))
    for rel in PLAIN:
        data = (root / rel).read_bytes()
        code_words.code_words_from_bytes(rel, data, store=store)
        found["words"].append((rel, store.get(code_words.PLAIN_WORDS.extractor, code_paths.bytes_digest(data))))
    found["typescript"] = list(TS_ROWS.items())
    store.close()
    assert all(row is not None for kind in found.values() for _, row in kind)
    return found


def typed(tp: Any, data: Any) -> Any:
    try:
        return fact_store.decoder(tp)(data)
    except DECODE_ERRORS:
        return None


def python_agrees(rel: str, data: Any) -> None:
    facts = typed(symbol_resolve._PyFacts, data)
    plain = doc_universe.python_rows(data, rel)
    if facts is None:
        assert plain is None, data
        return
    by_name = {name: list(symbols) for name, symbols in facts.symbols}
    assert plain is not None, data
    assert tuple(plain) == symbol_rows((rel, symbol) for group in by_name.values() for symbol in group), data


def words_agree(data: Any) -> None:
    words = typed(code_words.CodeWords, data)
    plain = doc_universe.plain_words(data)
    if words is None:
        assert plain is None, data
        return
    assert plain is not None, data
    assert (frozenset(plain.words), frozenset(plain.dotted), plain.top) == (words.words, words.dotted, words.top)


def typescript_agrees(rel: str, data: Any) -> None:
    facts = typed(ts_facts.FileFacts, data)
    plain = doc_universe.typescript_rows(data, rel)
    if facts is None or facts.status != "ok" or facts.syntax_errors != 0:
        assert plain is None, data
        return
    assert plain is not None, data
    assert tuple(plain) == symbol_rows((rel, decl) for decl in facts.decls), data


FOREIGN: list[Any] = [None, 0, 7, -1, True, False, "", "x", "ok", "open", 1.5, [], [0], ["x"], [[]], {}, {"a": 1}]


def nodes(data: Any, at: tuple[int, ...] = ()) -> Iterator[tuple[int, ...]]:
    yield at
    if type(data) is list:
        for index, item in enumerate(data):
            yield from nodes(item, (*at, index))


def mutated(data: Any, rng: random.Random) -> Any:
    """``data`` with one node replaced by a value of another shape, or one list shortened, lengthened
    or given a copy of one of its own items (a group named twice, a symbol listed twice).
    """
    out = json.loads(json.dumps(data))
    at = rng.choice(list(nodes(out)))
    if not at:
        return rng.choice(FOREIGN)
    parent = out
    for index in at[:-1]:
        parent = parent[index]
    last = at[-1]
    node = parent[last]
    move = rng.randrange(4)
    if move == 0 or type(node) is not list:
        parent[last] = rng.choice(FOREIGN) if rng.random() < 0.8 else [node]
    elif move == 1 and node:
        del node[rng.randrange(len(node))]
    elif move == 2:
        node.insert(rng.randrange(len(node) + 1), rng.choice(FOREIGN))
    elif node:
        node.insert(rng.randrange(len(node) + 1), json.loads(json.dumps(rng.choice(node))))
    return out


MUTATIONS = 15_000


def fuzz(kind: list[tuple[str, Any]], agrees: Callable[[str, Any], None]) -> None:
    rng = random.Random(f"doc-universe-{len(kind)}")
    for rel, data in kind:
        agrees(rel, data)
    for _ in range(MUTATIONS):
        rel, data = rng.choice(kind)
        once = mutated(data, rng)
        agrees(rel, once)
        agrees(rel, mutated(once, rng))


def test_the_python_reader_agrees_with_the_typed_decoder(rows: dict[str, list[tuple[str, Any]]]) -> None:
    fuzz(rows["python"], python_agrees)


def test_the_words_reader_agrees_with_the_typed_decoder(rows: dict[str, list[tuple[str, Any]]]) -> None:
    fuzz(rows["words"], lambda _rel, data: words_agree(data))


def test_the_typescript_reader_agrees_with_the_typed_decoder(rows: dict[str, list[tuple[str, Any]]]) -> None:
    fuzz(rows["typescript"], typescript_agrees)


def test_the_fixture_rows_cover_every_field_the_readers_check(rows: dict[str, list[tuple[str, Any]]]) -> None:
    python = dict(rows["python"])
    core = typed(symbol_resolve._PyFacts, python["pkg/core.py"])
    symbols = [symbol for _, group in core.symbols for symbol in group]
    assert any(symbol.instance_attrs for symbol in symbols)
    assert any(symbol.bases for symbol in symbols)
    assert any(symbol.container for symbol in symbols)
    assert any(symbol.end_line for symbol in symbols)
    init = typed(code_words.CodeWords, dict(rows["words"])["pkg/__init__.py"])
    assert init.top.stars
    assert init.top.all
    core_words = typed(code_words.CodeWords, dict(rows["words"])["pkg/core.py"])
    assert core_words.top.all_dynamic
    assert core_words.top.getattr
    assert core_words.dotted
    assert typed(code_words.CodeWords, dict(rows["words"])["web/app.ts"]).top is None
    assert doc_universe.typescript_rows(TS_ROWS["web/routes.tsx"], "web/routes.tsx")
    assert doc_universe.typescript_rows(TS_ROWS["web/broken.ts"], "web/broken.ts") is None
    assert typed(ts_facts.FileFacts, TS_ROWS["web/broken.ts"]).first_syntax_error


def test_a_group_named_twice_reads_as_the_typed_path_reads_it() -> None:
    symbol: list[object] = ["f", "function", 1, 2, 0, "module", None, [1, 0], [], []]
    later: list[object] = ["f", "function", 5, 6, 0, "module", None, [5, 0], [], []]
    data: list[object] = [
        [["f", [symbol]], ["g", [["g", "function", 3, 4, 0, "module", None, [3, 0], [], []]]], ["f", [later]]],
        [],
    ]
    python_agrees("m.py", data)
    assert [(row.name, row.line) for row in doc_universe.python_rows(data, "m.py") or []] == [("f", 5), ("g", 3)]


def test_a_syntax_error_key_that_is_a_list_is_a_miss_as_for_the_typed_decoder() -> None:
    data: list[object] = ["", "ok", None, 0, [[["line"], 2]], [], []]
    assert typed(ts_facts.FileFacts, data) is None
    assert doc_universe.typescript_rows(data, "a.ts") is None


class Reads:
    """Counts the bytes read through the source-read seam, by file name, and the files parsed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.read: list[str] = []
        self.parsed: list[str] = []
        real_read, real_index = code_paths.read_file_bytes, symbol_resolve._index_python_file

        def read(path: Path) -> bytes:
            self.read.append(Path(path).name)
            return real_read(path)

        def index(source: SourceFile, **kwargs: Any) -> Any:
            self.parsed.append(source.path.name)
            return real_index(source, **kwargs)

        monkeypatch.setattr(code_paths, "read_file_bytes", read)
        monkeypatch.setattr(symbol_resolve, "_index_python_file", index)

    def take(self) -> tuple[list[str], list[str]]:
        found = (sorted(self.read), sorted(self.parsed))
        self.read.clear()
        self.parsed.clear()
        return found


@pytest.fixture
def python_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    write(root, {"pkg/__init__.py": "", "pkg/a.py": "def alpha():\n    pass\n", "pkg/b.py": "class Beta:\n    x = 1\n"})
    monkeypatch.setattr(
        SymbolIndex, "_visible_files", lambda self: frozenset({"pkg/__init__.py", "pkg/a.py", "pkg/b.py"})
    )
    return root


def python_index(root: Path, store: FactStore, clock: Callable[[], int] = lambda: NOW) -> SymbolIndex:
    facts = ts_facts.FactsCache(root, lambda: pytest.fail("no toolchain"))
    return SymbolIndex(root, facts, SymbolLayout(None, None, ()), clock=clock, store=store)


def universe(index: SymbolIndex) -> tuple[list[tuple[str, int]], list[str]]:
    problems: list[Problem] = []
    found, words = index.python_universe(problems)
    assert problems == []
    return [(row.name, row.line) for row in found], sorted(rel for rel, _, _ in words)


def test_a_server_reads_each_stored_file_once_until_it_changes(
    python_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_at(tmp_path / "facts.sqlite")
    cold = universe(python_index(python_repo, store))
    reads = Reads(monkeypatch)
    server = python_index(python_repo, store)
    assert universe(server) == cold
    assert reads.take() == (["__init__.py", "a.py", "b.py"], [])
    assert universe(server) == cold
    assert reads.take() == ([], [])
    (python_repo / "pkg/a.py").write_text("def alpha():\n    pass\n\n\ndef again():\n    pass\n", encoding="utf-8")
    os.utime(python_repo / "pkg/a.py", ns=(OLD + 1, OLD + 1))
    assert universe(server)[0] == [("alpha", 1), ("again", 5), ("Beta", 1), ("x", 2)]
    assert reads.take() == (["a.py", "a.py"], ["a.py"])
    assert universe(server)[0] == [("alpha", 1), ("again", 5), ("Beta", 1), ("x", 2)]
    assert reads.take() == ([], [])
    (python_repo / "pkg/b.py").unlink()
    assert universe(server)[0] == [("alpha", 1), ("again", 5)]
    assert all("b.py" not in key for key in server._plain)


def test_a_racy_file_read_from_the_store_is_checked_by_its_bytes(
    python_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_at(tmp_path / "facts.sqlite")
    other = "def omega():\n    pass\n"
    path = python_repo / "pkg/a.py"
    write(python_repo, {"pkg/a.py": other})
    universe(python_index(python_repo, store))
    stamp = NOW - 1
    os.utime(path, ns=(stamp, stamp))
    now = [NOW]
    server = python_index(python_repo, store, clock=lambda: now[0])
    racy, words = universe(server)
    assert racy[0] == ("omega", 1)
    assert "pkg/a.py" not in words
    held = server._plain[code_paths.cache_key(path)]
    assert held.racy
    assert held.content_hash is not None
    reads = Reads(monkeypatch)
    # The same size and stamp with other bytes: only the content check can tell.
    path.write_text(other.replace("omega", "gamma"), encoding="utf-8")
    os.utime(path, ns=(stamp, stamp))
    assert universe(server)[0][0] == ("gamma", 1)
    assert reads.take()[1] == ["a.py"]
    now[0] = NOW + RACY_WINDOW_NS
    assert universe(server)[0][0] == ("gamma", 1)
    assert reads.take() == (["a.py"], [])
    assert universe(server)[1] == ["pkg/__init__.py", "pkg/a.py", "pkg/b.py"]
    assert reads.take() == ([], [])


def test_without_a_store_the_universe_is_the_typed_index(python_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = python_index(python_repo, fact_store.NO_STORE)
    reads = Reads(monkeypatch)
    found = universe(index)
    assert found[0] == [("alpha", 1), ("Beta", 1), ("x", 2)]
    assert reads.take()[1] == ["__init__.py", "a.py", "b.py"]
    assert universe(index) == found
    assert reads.take() == ([], [])


def helper_toolchain() -> Toolchain:
    return Toolchain(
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


class DeclHelper:
    """Stands in for ``ts_bridge.run_helper``: one exported function per file, named by the file's text."""

    def __init__(self) -> None:
        self.files: list[str] = []

    def __call__(self, toolchain: object, mode: str, request: dict[str, Any], *, timeout_s: float) -> dict[str, object]:
        self.files += [Path(path).name for path in request["files"]]
        entries = []
        for path in request["files"]:
            name = Path(path).read_text(encoding="utf-8").strip()
            decl = {
                "name": name,
                "kind": "function",
                "line": 1,
                "end_line": 1,
                "column": 0,
                "scope": "module",
                "container": None,
                "exported": True,
                "signature": f"function {name}()",
            }
            entries.append(
                {
                    "path": path,
                    "status": "ok",
                    "error": None,
                    "syntax_errors": 0,
                    "first_syntax_error": None,
                    "elements": list[object](),
                    "decls": [decl],
                }
            )
        return {"protocol": 1, "mode": "facts", "facts_schema": ts_facts.FACTS_SCHEMA, "files": entries}


@pytest.fixture
def frontend(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    write(root, {"web/a.ts": "alpha", "web/b.ts": "beta"})
    return root


def decl_names(cache: ts_facts.FactsCache, root: Path) -> list[str]:
    problems: list[Problem] = []
    files = code_paths.iter_source_files(root / "web", code_paths.TS_SUFFIXES, root, problems)
    assert problems == []
    found = cache.decl_rows_for(files, root=root / "web", suffixes=code_paths.TS_SUFFIXES)
    names: list[str] = []
    for source in files:
        item = found[source.rel]
        names += [decl.name for decl in item.decls] if isinstance(item, ts_facts.FileFacts) else [r.name for r in item]
    return names


def facts_cache(root: Path, store: FactStore, helper: DeclHelper, now: list[int]) -> ts_facts.FactsCache:
    chain = helper_toolchain()
    return ts_facts.FactsCache(root, lambda: chain, clock=lambda: now[0], run_helper=helper, store=store)


def test_typescript_rows_are_read_from_the_store_and_kept_by_stamp(
    frontend: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_at(tmp_path / "facts.sqlite")
    now = [NOW]
    helper = DeclHelper()
    assert decl_names(facts_cache(frontend, store, helper, now), frontend) == ["alpha", "beta"]
    assert helper.files == ["a.ts", "b.ts"]
    reads = Reads(monkeypatch)
    server = facts_cache(frontend, store, helper, now)
    assert decl_names(server, frontend) == ["alpha", "beta"]
    assert (reads.take()[0], helper.files) == (["a.ts", "b.ts"], ["a.ts", "b.ts"])
    assert decl_names(server, frontend) == ["alpha", "beta"]
    assert reads.take()[0] == []
    assert server.stats()["entries"] == 2
    (frontend / "web/b.ts").unlink()
    assert decl_names(server, frontend) == ["alpha"]
    assert server.stats()["entries"] == 1


def test_a_racy_typescript_files_rows_are_never_kept(
    frontend: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_at(tmp_path / "facts.sqlite")
    now = [NOW]
    helper = DeclHelper()
    decl_names(facts_cache(frontend, store, helper, now), frontend)
    path = frontend / "web/a.ts"
    path.write_text("gamma", encoding="utf-8")
    os.utime(path, ns=(OLD, OLD))
    decl_names(facts_cache(frontend, store, helper, now), frontend)
    # Back to the stored bytes, with a stamp inside the racy window.
    path.write_text("alpha", encoding="utf-8")
    os.utime(path, ns=(NOW - 1, NOW - 1))
    server = facts_cache(frontend, store, helper, now)
    reads = Reads(monkeypatch)
    assert decl_names(server, frontend) == ["alpha", "beta"]
    assert reads.take()[0] == ["a.ts", "b.ts"]
    # Other bytes under the same stamp: the rows were not kept, so the file is hashed again.
    path.write_text("gamma", encoding="utf-8")
    os.utime(path, ns=(NOW - 1, NOW - 1))
    assert decl_names(server, frontend) == ["gamma", "beta"]
    assert reads.take()[0] == ["a.ts"]
    assert helper.files == ["a.ts", "b.ts", "a.ts"]


def test_an_edit_right_after_the_read_is_seen_by_the_next_call(
    frontend: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows go with the walk's stamp and the digest of the bytes read, so a write after the
    walk changes the stamp the next call compares.
    """
    store = store_at(tmp_path / "facts.sqlite")
    now = [NOW]
    helper = DeclHelper()
    decl_names(facts_cache(frontend, store, helper, now), frontend)
    path = frontend / "web/a.ts"
    real = code_paths.read_file_bytes
    edits: list[Path] = []

    def read_then_edit(read: Path) -> bytes:
        data = real(read)
        if Path(read) == path and not edits:
            edits.append(path)
            path.write_text("delta", encoding="utf-8")
            os.utime(path, ns=(OLD + 5, OLD + 5))
        return data

    monkeypatch.setattr(code_paths, "read_file_bytes", read_then_edit)
    server = facts_cache(frontend, store, helper, now)
    assert decl_names(server, frontend) == ["alpha", "beta"]
    assert decl_names(server, frontend) == ["delta", "beta"]
    assert helper.files[-1:] == ["a.ts"]
