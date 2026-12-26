"""``stack-intel verify``: each relation broken once on plain data, the report
and exit codes, and the whole command over a real git checkout.
"""

from __future__ import annotations

import ast
import io
import subprocess
import sys
from contextlib import redirect_stdout
from itertools import product
from pathlib import Path
from textwrap import indent
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from fixture_repo import BACKEND_ONLY_CONFIG, DOCS_ONLY_CONFIG, git_init, hermetic_git, write
from mcp_fixtures import (
    LAYOUT,
    NO_CLIENTS_LAYOUT,
    FakeAnalyzers,
    config_toml,
    doc_lookup_report,
    make_repo,
    make_runtime,
    write_config,
)
from no_clients_repo import no_clients_repo, no_clients_runtime

from stack_intel import cli, code_paths, doc_queries, symbol_resolve, tool_answers, ts_bridge, verify
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.doc_refs import reference_message
from stack_intel.oracles import compare_facts

if TYPE_CHECKING:
    from stack_intel.doc_report import Reference


def test_lost_content_lists_content_lost_diagnostics_only() -> None:
    rows = [
        {"kind": "read_failed", "category": "content_lost", "file": "a.py", "message": "could not read"},
        {"kind": "unresolved_app", "category": "resolver", "file": None, "message": "no app"},
    ]
    assert verify.lost_content(rows) == ["a.py: [read_failed] could not read"]
    assert verify.lost_content([]) == []


def test_unregistered_limitations_names_the_unknown_kinds() -> None:
    assert verify.unregistered_limitations(["asgi_mount", "made_up", "made_up"]) == ["made_up"]


def route(handler: str = "list_items", line: int = 2, **overrides: Any) -> dict[str, Any]:
    return {
        "method": "GET",
        "path": "/items",
        "handler": handler,
        "handler_id": f"pkg.api:{handler}",
        "file": "backend/pkg/api.py",
        "line": line,
        **overrides,
    }


API_LINES = ["", "def list_items():", "    pass", "", "async def other():"]


def read_api_line(rel: str, line: int) -> str:
    return API_LINES[line - 1]


def resolves_at(line: int) -> Any:
    return lambda module, qualname: [("backend/pkg/api.py", SimpleNamespace(lineno=line))]


def no_registrations(rel: str) -> dict[int, list[str | None]]:
    return {}


def test_a_handler_on_its_def_line_that_resolves_there_passes() -> None:
    assert verify.handler_location_problems([route()], read_api_line, resolves_at(2), no_registrations) == []


def test_a_route_whose_line_is_not_a_def_of_its_handler_is_reported() -> None:
    wrong = verify.handler_location_problems([route(line=3)], read_api_line, resolves_at(3), no_registrations)
    assert wrong == ["GET /items: backend/pkg/api.py:3 is 'pass'"]


def test_a_handler_id_that_resolves_elsewhere_is_reported() -> None:
    [row] = verify.handler_location_problems([route()], read_api_line, resolves_at(5), no_registrations)
    assert "handler_id pkg.api:list_items does not resolve to backend/pkg/api.py:2" in row
    [row] = verify.handler_location_problems([route()], read_api_line, lambda module, qualname: [], no_registrations)
    assert "does not resolve" in row


def test_a_lambda_endpoint_is_judged_by_the_line_its_id_names() -> None:
    lines = ["", 'app.add_api_route("/p", lambda: 1)', "x = 1"]
    ok = route(handler="<lambda>", handler_id="pkg.api:<lambda>@L2", line=2)
    assert (
        verify.handler_location_problems([ok], lambda rel, line: lines[line - 1], resolves_at(0), no_registrations)
        == []
    )
    off = route(handler="<lambda>", handler_id="pkg.api:<lambda>@L2", line=3)
    [row] = verify.handler_location_problems([off], lambda rel, line: lines[line - 1], resolves_at(0), no_registrations)
    assert "lambda pkg.api:<lambda>@L2 at backend/pkg/api.py:3" in row


def definition_lines(tmp_path: Path, source: str, qualname: str) -> list[int]:
    write(tmp_path / "backend" / "pkg" / "api.py", source)
    found = verify.find_definitions(tmp_path / "backend", "pkg.api", qualname, tmp_path)
    assert {file for file, _ in found} <= {"backend/pkg/api.py"}
    return sorted(node.lineno for _, node in found)


def test_find_definitions_follows_locals_and_instances(tmp_path: Path) -> None:
    source = (
        "class Routes:\n    def handle(self):\n        pass\n\n\ndef make():\n    def inner():\n        pass\n"
        "    return inner\n"
    )
    assert definition_lines(tmp_path, source, "Routes().handle") == [2]
    assert definition_lines(tmp_path, source, "make.<locals>.inner") == [7]
    assert definition_lines(tmp_path, source, "Routes.absent") == []
    assert verify.find_definitions(tmp_path / "backend", "pkg.missing", "x", tmp_path) == []


# `{d4}` and `{d8}` are the definition indented for one block and for two.
BLOCKS = {
    "if": "if x:\n{d4}",
    "elif": "if x:\n    pass\nelif y:\n{d4}",
    "else": "if x:\n    pass\nelse:\n{d4}",
    "try": "try:\n{d4}finally:\n    pass\n",
    "except": "try:\n    pass\nexcept E:\n{d4}",
    "except-star": "try:\n    pass\nexcept* E:\n{d4}",
    "try-else": "try:\n    pass\nexcept E:\n    pass\nelse:\n{d4}",
    "finally": "try:\n    pass\nfinally:\n{d4}",
    "with": "with x:\n{d4}",
    "for": "for y in x:\n{d4}",
    "for-else": "for y in x:\n    pass\nelse:\n{d4}",
    "while": "while x:\n{d4}",
    "while-else": "while x:\n    pass\nelse:\n{d4}",
    "match": "match x:\n    case 1:\n        pass\n    case _:\n{d8}",
    "nested": "if x:\n    with y:\n{d8}",
}
ASYNC_BLOCKS = {"async-with": "async with x:\n{d4}", "async-for": "async for y in x:\n{d4}"}
# The scope's header line, then the qualname of an `f` in that scope.
SCOPES = {
    "module": ("", "f"),
    "class": ("class C:\n", "C.f"),
    "function": ("async def make():\n", "make.<locals>.f"),
}


@pytest.mark.parametrize(
    ("block", "scope"),
    [*product(BLOCKS, SCOPES), *product(ASYNC_BLOCKS, ["function"])],
)
def test_find_definitions_looks_into_the_blocks_of_a_scope(tmp_path: Path, block: str, scope: str) -> None:
    definition = "def f():\n    pass\n"
    body = (BLOCKS | ASYNC_BLOCKS)[block].format(d4=indent(definition, " " * 4), d8=indent(definition, " " * 8))
    header, qualname = SCOPES[scope]
    source = header + (indent(body, " " * 4) if header else body)
    line = source.splitlines().index(next(x for x in source.splitlines() if x.lstrip() == "def f():")) + 1
    assert definition_lines(tmp_path, source, qualname) == [line]


@pytest.mark.parametrize(
    ("source", "qualname", "lines"),
    [
        ("if x:\n    class C:\n        def f(self):\n            pass\n", "C.f", [3]),
        (
            (
                "if x:\n    class C:\n        def f(self):\n            pass\n"
                "else:\n    class C:\n        def f(self):\n            pass\n"
            ),
            "C.f",
            [3, 7],
        ),
        ("try:\n    async def f():\n        pass\nfinally:\n    pass\n", "f", [2]),
        ("def f():\n    pass\n\n\ndef f():\n    pass\n", "f", [1, 5]),
        ("if x:\n    def g():\n        def f():\n            pass\n", "f", []),
        ("with x:\n    class C:\n        def f(self):\n            pass\n", "f", []),
    ],
    ids=["class-in-block", "class-twice", "async-def", "redefined", "inside-a-function", "inside-a-class"],
)
def test_find_definitions_returns_every_definition_of_the_name_in_its_scope(
    tmp_path: Path, source: str, qualname: str, lines: list[int]
) -> None:
    assert definition_lines(tmp_path, source, qualname) == lines


TWO_DEFINITIONS = """\
if DEBUG:
    def f():
        pass
else:
    def f():
        pass


def g():
    def f():
        pass
"""


@pytest.mark.parametrize(("line", "passes"), [(2, True), (5, True), (10, False)], ids=["first", "second", "neither"])
def test_a_handler_defined_twice_resolves_at_either_definition_and_nowhere_else(
    tmp_path: Path, line: int, passes: bool
) -> None:
    write(tmp_path / "backend" / "pkg" / "api.py", TWO_DEFINITIONS)
    wrong = verify.handler_location_problems(
        [route(handler="f", line=line)],
        lambda rel, at: TWO_DEFINITIONS.splitlines()[at - 1],
        lambda module, qualname: verify.find_definitions(tmp_path / "backend", module, qualname, tmp_path),
        no_registrations,
    )
    expected = f"GET /items: handler_id pkg.api:f does not resolve to backend/pkg/api.py:{line}"
    assert wrong == ([] if passes else [expected])


OTHER_MODULE = """\
def imported():
    return 1


class Held:
    def __call__(self):
        return 1


instance = Held()
"""

ENDPOINT_PRELUDE = """\
import functools

from fastapi import FastAPI

from service_backend import other

app = FastAPI()


def wrapping(fn):
    @functools.wraps(fn)
    def wrapper():
        return fn()

    return wrapper


class K:
    def __call__(self):
        return 1

    def method(self):
        return 1


class Plain:
    pass


def base(q: int = 0):
    return q


@wrapping
def decorated():
    return 1


k = K()
held = functools.partial(base, q=1)
"""

# Endpoints the route map reads to no `def`: it reports them where they are registered.
UNREAD = [
    "k",
    "K()",
    "held",
    "functools.partial(base, q=2)",
    "functools.partial(base, q=10000000000000000000000000000000000000)",
    "other.instance",
]
# Endpoints it reads to a `def`, by the file and the line of it.
READ = {
    "k.method": ("main.py", "    def method(self):"),
    "K().method": ("main.py", "    def method(self):"),
    "k.__call__": ("main.py", "    def __call__(self):"),
    "other.imported": ("other.py", "def imported():"),
    "decorated": ("main.py", "def decorated():"),
    "Plain": ("main.py", "class Plain:"),
}
WAYS = ['app.add_api_route("/add{n}", {e})', 'app.get("/get{n}")({e})']
# Other ways to write a registration, by the endpoint the route map names.
REGISTRATIONS = [
    ("k", 'app.add_api_route("/keyword", endpoint=k)'),
    ("k", 'app.add_api_websocket_route("/ws", k)'),
    ("k", 'app.get(\n    "/split-factory"\n)(k)'),
    (
        "functools.partial( base, q=3, )",
        'app.add_api_route(\n    "/split",\n    functools.partial(\n        base,\n        q=3,\n    ),\n)',
    ),
    ("?", 'app.add_api_route("/spread", **{"endpoint": k})'),
]


DECORATED_CLASSES = """\
from dataclasses import dataclass

from fastapi import FastAPI

app = FastAPI()


@app.get("/plain")
class Plain:
    pass


@app.websocket("/socket")
class Socket:
    pass


@app.post("/data")
@dataclass
class Data:
    key: str = ""


def build() -> None:
    @app.put("/made")
    class Made:
        pass


build()
"""


def test_a_route_decorator_on_a_class_registers_the_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel" / "config.toml", BACKEND_ONLY_CONFIG)
    write(root / "backend" / "service_backend" / "__init__.py", "")
    write(root / "backend" / "service_backend" / "main.py", DECORATED_CLASSES)
    subject = verify.Subject(AnalysisRuntime(root, ConfigFile.locate(root), []))

    lines = DECORATED_CLASSES.splitlines()
    assert [(r.path, r.handler, r.handler_id, lines[r.line - 1]) for r in subject.model.routes] == [
        ("/plain", "Plain", "service_backend.main:Plain", "class Plain:"),
        ("/socket", "Socket", "service_backend.main:Socket", "class Socket:"),
        ("/data", "Data", "service_backend.main:Data", "class Data:"),
        ("/made", "Made", "service_backend.main:build.<locals>.Made", "    class Made:"),
    ]
    assert subject.model.limitations == ()
    assert verify.check_handler_locations(subject).rows == []


def test_a_route_passes_only_where_its_endpoint_is_defined_or_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    registered = [(e, way.format(n=n, e=e)) for n, e in enumerate([*UNREAD, *READ]) for way in WAYS] + REGISTRATIONS
    source = ENDPOINT_PRELUDE
    lines: dict[str, set[int]] = {}
    for endpoint, registration in registered:
        lines.setdefault(endpoint, set()).add(source.count("\n") + 1)
        source += registration + "\n"
    texts = {"main.py": source.splitlines(), "other.py": OTHER_MODULE.splitlines()}
    write(root / ".stack-intel" / "config.toml", BACKEND_ONLY_CONFIG)
    write(root / "backend" / "service_backend" / "__init__.py", "")
    write(root / "backend" / "service_backend" / "other.py", OTHER_MODULE)
    write(root / "backend" / "service_backend" / "main.py", source)
    subject = verify.Subject(AnalysisRuntime(root, ConfigFile.locate(root), []))

    assert verify.check_handler_locations(subject).rows == []
    assert len(subject.model.routes) == len(registered)
    fields = ("method", "path", "handler", "handler_id", "file", "line", "library")
    for live in subject.model.routes:
        row = {name: getattr(live, name) for name in fields}
        name = Path(live.file).name
        accepted = {
            line
            for line in range(1, len(texts[name]) + 1)
            if not verify.handler_location_problems(
                [{**row, "line": line}],
                subject.read_line,
                lambda module, qualname: verify.find_definitions(subject.backend_dir, module, qualname, root),
                lambda rel: verify.find_registrations(root / rel, root),
            )
        }
        if live.handler_id.startswith("unresolved:"):
            written = next(e for e in lines if live.handler in (e, e[: len(live.handler) - 1] + "…"))
            assert accepted == lines[written], live.path
        else:
            assert (name, texts[name][live.line - 1]) in READ.values(), live.path
            assert accepted == {live.line}, live.path


def test_handler_locations_reads_a_module_once_however_many_routes_it_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel" / "config.toml", BACKEND_ONLY_CONFIG)
    write(root / "backend" / "service_backend" / "__init__.py", "")
    handlers = "".join(f"def h{n}():\n    return {n}\n\n\napp.add_api_route('/r{n}', h{n})\n" for n in range(20))
    unread = "\n\nclass Held:\n    def __call__(self):\n        return 1\n\n\napp.add_api_route('/held', Held())\n"
    source = "from fastapi import FastAPI\n\napp = FastAPI()\n" + handlers + unread
    write(root / "backend" / "service_backend" / "main.py", source)
    subject = verify.Subject(AnalysisRuntime(root, ConfigFile.locate(root), []))
    assert len(subject.model.routes) == 21
    assert any(found.handler_id.startswith("unresolved:") for found in subject.model.routes)
    split: list[str] = []
    read_lines = subject.read_lines
    monkeypatch.setattr(subject, "read_lines", lambda rel: split.append(rel) or read_lines(rel))
    parse = code_paths.parse_python
    parsed: list[str] = []
    monkeypatch.setattr(code_paths, "parse_python", lambda source: parsed.append(source) or parse(source))
    assert verify.check_handler_locations(subject).rows == []
    assert (len(parsed), len(split)) == (1, 1)


def test_handler_locations_reads_a_module_in_the_encoding_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel" / "config.toml", BACKEND_ONLY_CONFIG)
    write(root / "backend" / "service_backend" / "__init__.py", "")
    source = "# -*- coding: latin-1 -*-\r\nfrom fastapi import FastAPI\r\n\r\napp = FastAPI()\r\n\r\n\r\n"
    source += '@app.get("/a")\r\ndef a():\r\n    return "\u00e9"\r\n'
    (root / "backend" / "service_backend" / "main.py").write_bytes(source.encode("latin-1"))
    subject = verify.Subject(AnalysisRuntime(root, ConfigFile.locate(root), []))
    assert verify.check_handler_locations(subject).rows == []

    (root / "page.tsx").write_bytes('fetch("/a");\n'.encode("utf-16"))
    assert subject.read_lines("page.tsx")[0] == 'fetch("/a");'
    (root / "doc.py").write_bytes("# coding: nosuch\ncaf\u00e9\n".encode())
    assert subject.read_doc_lines("doc.py")[1] == "caf\u00e9"


TOO_DEEP_TO_PARSE = "X = " + " + ".join(["1"] * 100_000) + "\n"


def test_find_definitions_skips_a_module_too_deep_to_parse(tmp_path: Path) -> None:
    write(tmp_path / "backend" / "pkg" / "gen.py", TOO_DEEP_TO_PARSE)
    assert verify.find_definitions(tmp_path / "backend", "pkg.gen", "f", tmp_path) == []


def test_the_python_index_check_skips_a_module_too_deep_to_parse(tmp_path: Path) -> None:
    subject = subject_for(tmp_path, docs=True)
    git_init(subject.repo_root)
    write(subject.repo_root / "backend" / "service_backend" / "gen.py", TOO_DEEP_TO_PARSE)
    assert verify.run_check(verify.Check("python-index", verify.check_python_index), subject).status != "error"


def python_index_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> verify.Outcome:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel" / "config.toml", DOCS_ONLY_CONFIG)
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    return verify.run_check(verify.Check("python-index", verify.check_python_index), verify.Subject(runtime))


def test_a_python_file_python_itself_rejects_is_a_limitation_of_the_index_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = python_index_outcome(
        tmp_path,
        monkeypatch,
        {
            "pkg/api.py": b"def handler():\n    pass\n",
            "template/client.py": b"{% if async %}\nasync def get(): ...\n{% endif %}\n",
            "fixtures/latin.py": b"a = '\xe9'\n",
        },
    )
    assert (outcome.status, outcome.rows) == ("pass", ())
    assert outcome.detail == "1 module-level definitions; files Python rejects, counted as limitations: 2"


def test_a_python_file_python_parses_but_the_index_does_not_fails_the_index_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_api(text: str, filename: str = "<unknown>") -> ast.Module:
        if filename == "pkg/api.py":
            raise SyntaxError("invalid syntax")
        return ast.parse(text, filename=filename)

    monkeypatch.setattr(symbol_resolve, "parse_python", refuse_api)
    outcome = python_index_outcome(
        tmp_path,
        monkeypatch,
        {"pkg/api.py": b"def handler():\n    pass\n", "template/client.py": b"{{ name }}\n"},
    )
    assert outcome.status == "fail"
    assert [row.split(": [")[0] for row in outcome.rows] == ["pkg/api.py", "pkg/api.py:1: handler"]


@pytest.mark.parametrize("files", [{}, {"tools/hello.py": b"print('hi')\n"}])
def test_the_index_check_is_skipped_without_a_module_level_python_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]
) -> None:
    outcome = python_index_outcome(tmp_path, monkeypatch, {"docs/a.md": b"# A\n", **files})
    assert (outcome.status, outcome.detail) == (
        "skipped",
        "git lists no Python file with a module-level function or class",
    )


def test_the_index_check_fails_when_its_scan_and_the_index_both_miss_every_python_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_paths, "iter_source_files", lambda *args, **kwargs: [])
    monkeypatch.setattr(symbol_resolve, "iter_source_files", lambda *args, **kwargs: [])
    outcome = python_index_outcome(tmp_path, monkeypatch, {"pkg/api.py": b"def a(): pass\nclass B: pass\n"})
    assert (outcome.status, outcome.rows) == (
        "fail",
        ("git lists Python files with module-level definitions, the check's scan found none",),
    )


def test_the_index_check_fails_when_only_its_scan_misses_every_python_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_paths, "iter_source_files", lambda *args, **kwargs: [])
    outcome = python_index_outcome(tmp_path, monkeypatch, {"pkg/api.py": b"def a(): pass\nclass B: pass\n"})
    assert (outcome.status, outcome.rows) == (
        "fail",
        ("pkg/api.py: in the index, but the check's scan did not read it",),
    )


def test_route_sets_that_differ_are_reported_both_ways() -> None:
    di = [route(), route(handler="gone", handler_id="pkg.api:gone", path="/gone")]
    scan = [route(), route(handler="new", handler_id="pkg.api:new", path="/new")]
    assert verify.route_set_differences(di, scan) == [
        "only in the dependency map: GET /gone pkg.api:gone",
        "only in the routes scan: GET /new pkg.api:new",
    ]
    assert verify.route_set_differences(di, di) == []


def test_a_matched_backend_row_that_is_not_live_is_reported() -> None:
    live = {"method": "GET", "path": "/items", "handler": "list_items", "file": "a.py", "line": 2}
    stale = {**live, "line": 9}
    data = {"backend_routes": [live], "matches": [{"backend": live}, {"backend": stale}]}
    assert verify.stray_matched_backends(data) == ["GET /items -> a.py:9"]
    assert verify.stray_matched_backends({**data, "matches": [{"backend": live}]}) == []


def test_a_module_level_definition_missing_from_the_index_is_reported() -> None:
    indexed = {("a.py", "f", 1)}
    expected = {("a.py", "f", 1), ("a.py", "g", 5)}
    assert verify.unindexed_definitions(indexed, expected) == ["a.py:5: g"]
    assert verify.unindexed_definitions(expected, expected) == []


SOURCE = {
    "ping.ts": [
        'import { apiFetch as rawFetch } from "@/lib/api";',
        'export const ping = () => rawFetch("/ping");',
        "export function pong() {",
        "  return api",
        '    .get("/pong");',
        "}",
        'const ws = new WebSocket(getWsBaseUrl() + "/ws/items/" + id);',
    ]
}


def read_ping(rel: str, line: int) -> str:
    return SOURCE[rel][line - 1]


def call_row(**overrides: Any) -> dict[str, Any]:
    return {
        "file": "ping.ts",
        "line": 2,
        "kind": "call",
        "client": "apiFetch",
        "builder": None,
        "column": 27,
        "callee": "rawFetch",
        "callee_line": 2,
        "callee_column": 27,
        **overrides,
    }


def test_call_sites_accept_aliases_wrapped_member_calls_and_concatenated_websocket_urls() -> None:
    assert verify.call_site_problem(call_row(), read_ping) is None
    wrapped = call_row(line=4, kind="instance", client="api", callee="get", callee_line=5, callee_column=6)
    assert verify.call_site_problem(wrapped, read_ping) is None
    socket = {"file": "ping.ts", "line": 7, "kind": "websocket", "client": None, "builder": None, "column": 26}
    assert verify.call_site_problem(socket, read_ping) is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"callee_column": 35}, "callee 'rawFetch' is not at 2:35"),
        ({"callee": "apiFetch"}, "callee 'apiFetch' is not at 2:27"),
        ({"callee_line": None}, "call row without callee/callee_line/callee_column"),
        ({"client": None}, "call row without a client"),
        ({"callee_line": 1}, "callee_line 1 is before the call's line 2"),
        ({"callee_column": 400}, "callee_column 400 is outside line 2"),
        ({"kind": "builder", "builder": None}, "builder row without a builder"),
    ],
)
def test_a_call_row_that_does_not_point_at_a_call_of_its_kind_is_reported(
    overrides: dict[str, Any], expected: str
) -> None:
    problem = verify.call_site_problem(call_row(**overrides), read_ping)
    assert problem is not None
    assert problem.startswith(expected)
    [row] = verify.call_site_problems([call_row(**overrides)], read_ping)
    assert row.startswith("ping.ts:2:27 (")


def test_a_websocket_row_into_the_middle_of_a_line_is_reported() -> None:
    socket = {"file": "ping.ts", "line": 7, "kind": "websocket", "client": None, "builder": None, "column": 40}
    problem = verify.call_site_problem(socket, read_ping)
    assert problem is not None
    assert problem.startswith("column 40 does not start a URL expression")
    attributed = {**socket, "client": "api"}
    assert verify.call_site_problem(attributed, read_ping) == "websocket row attributed to a client or builder"


def reference(**overrides: Any) -> Reference:
    fields: dict[str, Any] = {
        "doc": "docs/a.md",
        "line": 1,
        "kind": "route",
        "text": "GET /items",
        "context": "prose",
        "target": "GET /items",
        "status": "ok",
        "detail": None,
        "checked": True,
        "defined_in": ("backend/pkg/api.py:2",),
        "broken": False,
    }
    return cast("Reference", SimpleNamespace(**{**fields, **overrides}))


def test_a_reference_must_start_on_its_reported_line() -> None:
    lines = ["Call GET /items now.", "Other text."]
    assert verify.misplaced_references({"docs/a.md": SimpleNamespace(references=[reference()])}, lambda d: lines) == []
    moved = reference(line=2)
    [row] = verify.misplaced_references({"docs/a.md": SimpleNamespace(references=[moved])}, lambda d: lines)
    assert row == "docs/a.md:2: route 'GET /items'"
    beyond = reference(line=9)
    assert len(verify.misplaced_references({"docs/a.md": SimpleNamespace(references=[beyond])}, lambda d: lines)) == 1


def test_a_wrapped_code_span_starts_on_the_line_that_opens_it() -> None:
    lines = ["Hidden means `GET", "/assets/{id}/tax-lots` reports nothing.", "Elsewhere."]
    wrapped = reference(text="GET /assets/{id}/tax-lots", line=1)
    assert verify.reference_on_its_line(wrapped, lines)
    assert not verify.reference_on_its_line(reference(text="GET /assets/{id}/tax-lots", line=3), lines)


def test_symbols_and_paths_must_sit_between_backticks_on_their_line() -> None:
    lines = ["Use `Widget` here.", "Widget in prose."]
    assert verify.reference_on_its_line(reference(kind="symbol", text="Widget", line=1), lines)
    assert not verify.reference_on_its_line(reference(kind="symbol", text="Widget", line=2), lines)


def test_a_link_may_hold_its_target_percent_encoded() -> None:
    lines = ["[x](a%20b.md)"]
    assert verify.reference_on_its_line(reference(kind="link", text="a b.md"), lines)


LINK_FORMS = """\
# Links

A [link that wraps its
text](#what-ships) and an inline [one](docs/one.md) beside a ![wrapped image
alt](img/one.png).

A [publisher registry][npm] and ![a diagram][fig] and a [reference link that wraps
its text][npm], then [Shortcut] and [collapsed][].

## What ships

[npm]: https://registry.npmjs.org/somepkg
[fig]: <img/a diagram.png>
[shortcut]: docs/two.md
[collapsed]: docs/three.md
"""


def test_every_markdown_link_form_is_reported_on_the_line_it_opens(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write(root / "docs" / "links.md", LINK_FORMS)
    docs = doc_lookup_report(root).docs
    reported = sorted((ref.line, ref.text) for ref in docs["docs/links.md"].references)
    assert reported == [
        (3, "#what-ships"),
        (4, "docs/one.md"),
        (4, "img/one.png"),
        (7, "https://registry.npmjs.org/somepkg"),
        (7, "https://registry.npmjs.org/somepkg"),
        (7, "img/a diagram.png"),
        (8, "docs/three.md"),
        (8, "docs/two.md"),
    ]
    assert (
        verify.misplaced_references({"docs/links.md": docs["docs/links.md"]}, lambda doc: LINK_FORMS.split("\n")) == []
    )


WRAPPED = ["Intro", "See [What", "ships](#what-ships) now.", "", "## What ships"]
REFERENCE_STYLE = [
    "Intro",
    "Read the [publisher registry][npm] and ![a diagram][fig].",
    "A [wrapped",
    "label][npm] and [npm][] and [Npm].",
    "",
    "[npm]: https://registry.npmjs.org/somepkg",
    "[fig]:",
    "  <img/a diagram.png>",
]


@pytest.mark.parametrize(
    ("lines", "text", "line"),
    [
        (WRAPPED, "#what-ships", 2),
        (REFERENCE_STYLE, "https://registry.npmjs.org/somepkg", 2),
        (REFERENCE_STYLE, "img/a diagram.png", 2),
        (REFERENCE_STYLE, "https://registry.npmjs.org/somepkg", 3),
        (REFERENCE_STYLE, "https://registry.npmjs.org/somepkg", 4),
    ],
)
def test_a_link_split_over_lines_or_defined_elsewhere_sits_on_the_line_it_opens(
    lines: list[str], text: str, line: int
) -> None:
    assert verify.reference_on_its_line(reference(kind="link", text=text, line=line), lines)


@pytest.mark.parametrize(
    ("lines", "text", "line"),
    [
        (WRAPPED, "#what-ships", 1),
        (REFERENCE_STYLE, "https://registry.npmjs.org/somepkg", 1),
        (REFERENCE_STYLE, "https://registry.npmjs.org/somepkg", 5),
        (REFERENCE_STYLE, "https://registry.npmjs.org/other", 2),
        (REFERENCE_STYLE, "img/a diagram.png", 3),
        (["Intro", "A [link](a.md).", "More"], "a.md", 1),
        (["Intro", "A [link](a.md).", "More"], "a.md", 3),
        (["A [link][x].", "More", "", "[x]: a.md"], "a.md", 2),
    ],
)
def test_a_link_on_the_wrong_line_is_still_reported(lines: list[str], text: str, line: int) -> None:
    assert not verify.reference_on_its_line(reference(kind="link", text=text, line=line), lines)


def test_a_failing_reference_with_a_generic_message_is_reported() -> None:
    generic = reference(broken=True, status="missing", detail=None)
    specific = reference(broken=True, status="missing", detail="gone", line=2)
    passing = reference(line=3)
    assert verify.generic_failures([generic, specific, passing], lambda ref: "route not found: x") == [
        "docs/a.md:1: route missing"
    ]
    assert verify.generic_failures([specific], lambda ref: "route missing") == ["docs/a.md:2: route missing"]
    assert verify.generic_failures([specific], reference_message_stub) == []


def reference_message_stub(ref: Any) -> str:
    return f"{ref.kind} not found: {ref.text}"


def test_an_ok_route_reference_must_be_a_live_route_at_its_location() -> None:
    di = [route()]
    ok = reference(defined_in=("backend/pkg/api.py:2",))
    assert verify.stray_route_references(di, [ok]) == []
    moved = reference(defined_in=("backend/pkg/api.py:9",))
    [row] = verify.stray_route_references(di, [moved])
    assert row.startswith("docs/a.md:1: GET /items -> GET /items")
    other = reference(target="POST /items")
    assert len(verify.stray_route_references(di, [other])) == 1
    assert verify.stray_route_references(di, [reference(status="missing", defined_in=())]) == []


def test_the_lookups_agree_with_a_report_and_disagree_when_they_find_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = doc_lookup_report(tmp_path / "repo")
    assert verify.lookup_disagreements(report) == []

    empty = SimpleNamespace(definitions=None, mentions=None, inbound=None)
    monkeypatch.setattr(doc_queries, "doc_refs_lookup", lambda *args, **kwargs: empty)
    rows = verify.lookup_disagreements(report)
    assert any(row.startswith("route ") and "no live route" in row for row in rows)
    assert any(row.startswith("symbol ") for row in rows)
    assert any(row.startswith("doc ") for row in rows)


def test_reference_message_is_what_generic_failures_compares_against() -> None:
    ref = reference(kind="route", status="missing", broken=True, detail="x", text="GET /nope")
    assert verify.generic_failures([ref], reference_message) == []


def test_oracle_differences_are_reported_as_missing_extra_and_field_rows() -> None:
    oracle = [
        {"file": "a.tsx", "tag": "A", "line": 1, "column": 1, "kind": "open", "parent": "X", "is_test": False},
        {"file": "a.tsx", "tag": "B", "line": 2, "column": 1, "kind": "open", "parent": "X", "is_test": False},
        {"file": "a.tsx", "tag": "C", "line": 3, "column": 1, "kind": "open", "parent": "X", "is_test": False},
    ]
    tool = [
        {**oracle[0], "parent": "Y"},
        oracle[1],
        {**oracle[2], "line": 4},
    ]
    result = compare_facts.compare(oracle, tool, ("file", "line", "column", "tag"), compare_facts.JSX_FIELDS)
    assert verify.comparison_rows(result) == [
        "only in the oracle: ('a.tsx', 3, 1, 'C')",
        "only in the tool: ('a.tsx', 4, 1, 'C')",
        "('a.tsx', 1, 1, 'A'): parent oracle 'X', tool 'Y'",
    ]
    same = compare_facts.compare(oracle, oracle, ("file", "line", "column", "tag"), compare_facts.JSX_FIELDS)
    assert verify.comparison_rows(same) == []


def test_an_oracle_that_fails_to_run_cannot_run_and_names_its_exit_code(tmp_path: Path) -> None:
    script = tmp_path / "oracle.py"
    script.write_text("import sys\nsys.stderr.write('boom')\nsys.exit(3)\n", encoding="utf-8")
    with pytest.raises(verify.CannotRun, match=r"oracle\.py exited with code 3: boom"):
        verify.run_oracle([sys.executable], script, [])
    with pytest.raises(verify.CannotRun, match="could not run"):
        verify.run_oracle([str(tmp_path / "missing")], script, [])


def test_an_oracle_is_not_started_in_the_callers_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bun follows settings from the directory it is started in, and the caller's is the repository."""
    script = tmp_path / "oracle.py"
    script.write_text("import os, sys\nopen(sys.argv[1], 'w').write(os.getcwd())\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    verify.run_oracle([sys.executable], script, [str(tmp_path / "cwd.txt")])
    assert (tmp_path / "cwd.txt").read_text() == str(ts_bridge.NEUTRAL_DIR)


def test_a_python_definition_that_is_not_a_code_word_of_its_file_is_reported() -> None:
    rows = [
        SimpleNamespace(language="python", file="a.py", name="present"),
        SimpleNamespace(language="python", file="a.py", name="absent"),
        SimpleNamespace(language="typescript", file="a.ts", name="ignored"),
    ]
    assert verify.absent_code_words(rows, lambda rel: b"def present(): pass\n") == ["a.py: absent"]
    assert verify.absent_code_words(rows[:1], lambda rel: b"def present(): pass\n") == []
    [row] = verify.absent_code_words(rows[:1], lambda rel: b"\xff\xfe not python")
    assert row.startswith("a.py: [undecodable_code_file]")


def outcome(name: str, status: Any, detail: str = "d", rows: tuple[str, ...] = ()) -> verify.Outcome:
    return verify.Outcome(name, status, detail, rows)


@pytest.mark.parametrize(
    ("statuses", "code"),
    [
        (["pass", "skipped"], 0),
        (["pass", "fail"], 1),
        (["pass", "error"], 2),
        (["error", "fail"], 1),
        ([], 0),
    ],
)
def test_exit_codes_put_a_failure_before_a_check_that_could_not_run(statuses: list[str], code: int) -> None:
    assert verify.exit_code([outcome(f"c{i}", status) for i, status in enumerate(statuses)]) == code


def test_a_failing_check_lists_its_first_rows_and_counts_the_rest() -> None:
    rows = tuple(f"row {i}" for i in range(verify.SHOWN + 3))
    text = verify.render([outcome("alpha", "pass", "3 routes"), outcome("beta", "fail", "9 refs", rows)])
    lines = text.splitlines()
    assert lines[0] == "PASS    alpha  3 routes"
    assert lines[1] == "FAIL    beta   9 refs"
    assert lines[2] == "          row 0"
    assert "          ... 3 more" in lines
    assert lines[-1] == "verify: 2 checks, 1 passed, 1 failed, 0 could not run, 0 skipped"


def subject_for(tmp_path: Path, *, docs: bool) -> verify.Subject:
    repo = make_repo(tmp_path / "repo")
    if not docs:
        write_config(repo, LAYOUT)
    return verify.Subject(make_runtime(repo, FakeAnalyzers()))


def test_a_check_that_raises_cannot_run_is_an_error_not_a_failure(tmp_path: Path) -> None:
    def cannot(subject: verify.Subject) -> verify.Verdict:
        raise verify.CannotRun("the frontend toolchain is unavailable. Fix: stack-intel setup")

    result = verify.run_check(verify.Check("needs-node", cannot), subject_for(tmp_path, docs=True))
    assert (result.status, result.detail) == ("error", "the frontend toolchain is unavailable. Fix: stack-intel setup")


def test_a_check_that_crashes_is_an_error_naming_the_crash_site(tmp_path: Path) -> None:
    def crash(subject: verify.Subject) -> verify.Verdict:
        raise KeyError("missing")

    result = verify.run_check(verify.Check("crashing", crash), subject_for(tmp_path, docs=True))
    assert result.status == "error"
    assert (
        result.detail
        == f"failed unexpectedly at test_verify.py:{crash.__code__.co_firstlineno + 1} in crash: KeyError: 'missing'"
    )


def test_a_docs_check_is_skipped_without_a_docs_table(tmp_path: Path) -> None:
    check = verify.Check("docs-x", lambda subject: verify.Verdict("never"), ("docs",))
    assert verify.run_check(check, subject_for(tmp_path, docs=False)).status == "skipped"
    assert verify.run_check(check, subject_for(tmp_path / "again", docs=True)).status == "pass"


def test_the_docs_checks_cannot_run_on_a_scope_that_matches_no_file(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", '[docs]\nscope = ["handbook/**/*.md"]\n')
    checks = [check for check in verify.CHECKS if check.name.startswith("docs-") and "backend" not in check.needs]
    outcomes = verify.verify(make_runtime(repo, FakeAnalyzers()), checks)
    assert {outcome.status for outcome in outcomes} == {"error"}
    assert all("scope matches no file" in outcome.detail and "Fix: " in outcome.detail for outcome in outcomes)
    assert verify.exit_code(outcomes) == 2


def test_no_backend_check_passes_over_an_app_that_did_not_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    config = '[backend]\nroot = "backend"\npackage = "app"\napp = "app.main:create_app()"\n\n[backend.capture]\npython = "python"\n\n[docs]\nscope = ["*.md"]\n'
    write(root / ".stack-intel" / "config.toml", config)
    write(root / "backend" / "app" / "__init__.py", "")
    write(root / "backend" / "app" / "main.py", "def create_app():\n    return 1\n")
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    outcomes = verify.verify(runtime)
    needs_backend = {check.name for check in verify.CHECKS if "backend" in check.needs}
    needs_backend.add("library-capture")
    ran = [outcome for outcome in outcomes if outcome.name in needs_backend and outcome.status != "skipped"]
    assert {outcome.status for outcome in ran} == {"error"}
    assert all("create_app()" in outcome.detail and "Fix: " in outcome.detail for outcome in ran)
    assert {outcome.name for outcome in ran} >= {
        "backend-content",
        "handler-locations",
        "docs-routes-are-live",
        "library-capture",
    }
    assert verify.exit_code(outcomes) == 2


def test_every_check_has_a_unique_name() -> None:
    names = [check.name for check in verify.CHECKS]
    assert len(names) == len(set(names))
    assert {c.name for c in verify.CHECKS if "docs" in c.needs} == {n for n in names if n.startswith("docs-")}


CONFIG = """\
[backend]
root = "backend"
package = "service_backend"
app = "service_backend.main:app"
python_version_file = ".python-version"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"

[[frontend.clients]]
kind = "instance"
module = "frontend/lib/http.ts"
export = "api"
base_path = "/api"

[docs]
scope = ["docs/**/*.md"]
route_prefixes = ["/api"]

[docs.reachability]
root = "docs/README.md"
include = ["docs/**/*.md"]
exclude = []
"""

MAIN = """\
from fastapi import APIRouter, FastAPI

app = FastAPI()
router = APIRouter(prefix="/api")


@router.get("/items")
async def list_items() -> list[int]:
    return []


@router.delete("/items/{item_id}")
def delete_item(item_id: int) -> None:
    return None


class Holder:
    pass


app.include_router(router)
"""

HTTP_TS = """\
declare const axios: { create(options: { baseURL: string }): any };
export const api = axios.create({ baseURL: "/api" });
"""

ITEMS_TSX = """\
import { api } from "../lib/http";

export const loadItems = () => api.get("/items");

export function Items() {
  return <ul><li>{String(loadItems)}</li></ul>;
}
"""

GUIDE = """\
# Guide

List items with `GET /api/items`, which `list_items` handles.

Remove one with `DELETE /items/{item_id}`.
"""


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def checkout(root: Path) -> Path:
    files = {
        ".stack-intel/config.toml": CONFIG,
        ".python-version": "3.14\n",
        "backend/service_backend/__init__.py": "",
        "backend/service_backend/main.py": MAIN,
        "frontend/tsconfig.json": '{"compilerOptions": {"jsx": "react-jsx", "module": "esnext"}}\n',
        "frontend/lib/http.ts": HTTP_TS,
        "frontend/components/Items.tsx": ITEMS_TSX,
        "docs/README.md": "# Docs\n\n- [Guide](guide.md)\n",
        "docs/guide.md": GUIDE,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    # Hermetic git moves HOME, and with it the user cache the toolchain is found in.
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    return checkout(tmp_path / "repo")


def outcomes_of(repo: Path) -> dict[str, verify.Outcome]:
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    return {o.name: o for o in verify.verify(runtime)}


def test_a_clean_checkout_passes_every_check(repo: Path) -> None:
    results = outcomes_of(repo)
    assert {name: (o.status, o.rows) for name, o in results.items()} == {
        check.name: (("skipped", ()) if "backend.capture" in check.needs else ("pass", ())) for check in verify.CHECKS
    }
    assert results["library-capture"].detail == "the config has no [backend.capture] table"
    assert results["handler-locations"].detail == "2 routes"
    assert results["call-sites"].detail == "1 frontend calls"
    assert results["python-index"].detail == "3 module-level definitions"


def test_a_stale_doc_reference_does_not_fail_verify_but_a_lost_file_does(repo: Path) -> None:
    (repo / "docs" / "guide.md").write_text(GUIDE + "\nGone: `backend/service_backend/gone.py`.\n", encoding="utf-8")
    git(repo, "add", "-A")
    assert {o.status for o in outcomes_of(repo).values()} == {"pass", "skipped"}
    (repo / "backend" / "service_backend" / "broken.py").write_text("def (:\n", encoding="utf-8")
    git(repo, "add", "-A")
    results = outcomes_of(repo)
    assert results["backend-content"].status == "fail"
    assert any("broken.py" in row for row in results["backend-content"].rows)


def test_a_python_file_over_the_parse_limit_is_a_limitation_not_a_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "def generated():\n    pass\n" + "X = 1\n" * 2000
    (repo / "backend" / "service_backend" / "big_pb2.py").write_text(big, encoding="utf-8")
    (repo / "tools").mkdir()
    (repo / "tools" / "big_table.py").write_text(big, encoding="utf-8")
    git(repo, "add", "-A")
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(big) - 1)
    results = outcomes_of(repo)
    assert {name: o.status for name, o in results.items() if o.status not in ("pass", "skipped")} == {}


def test_a_missing_toolchain_is_a_could_not_run_with_the_fix(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "no-cache"))
    monkeypatch.delenv(ts_bridge.TS_DIR_ENV)
    results = outcomes_of(repo)
    assert results["jsx-oracle"].status == "error"
    assert "stack-intel setup" in results["jsx-oracle"].detail
    assert results["handler-locations"].status == "pass"
    assert verify.exit_code(results.values()) == 2


def run_cli(repo: Path, *args: str) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = cli.main(["verify", "--repo-root", str(repo), *args])
    return code, out.getvalue()


def test_the_command_prints_one_line_per_check_and_exits_0(repo: Path) -> None:
    code, text = run_cli(repo)
    assert code == 0
    assert (
        text.splitlines()[-1]
        == f"verify: {len(verify.CHECKS)} checks, {len(verify.CHECKS) - 1} passed, 0 failed, 0 could not run, 1 skipped"
    )
    code, text = run_cli(repo, "handler-locations", "call-sites")
    assert code == 0
    assert text.count("PASS") == 2


# Calls whose callee has no name of its own: their rows point at the first name in it.
UNNAMED_CALLEES_TS = """\
import { api } from "./http";

export async function load(m: "get", flag: boolean) {
  await api[m]("/items");
  await (typeof window !== "undefined" ? window.fetch : undefined)!("/api/items");
  await fetch.bind(window)("/api/items");
  await (0, fetch)("/api/items");
  await (window.fetch ?? undefined)("/api/items");
  await (window && window.fetch)("/api/items");
  await (flag ? fetch : window.fetch)("/api/items");
}
"""


def test_calls_whose_callee_has_no_name_pass_the_call_sites_check(repo: Path) -> None:
    (repo / "frontend" / "lib" / "unnamed.ts").write_text(UNNAMED_CALLEES_TS, encoding="utf-8")
    (repo / ".stack-intel" / "config.toml").write_text(
        CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\n', encoding="utf-8"
    )
    git(repo, "add", "-A")
    code, text = run_cli(repo, "call-sites")
    assert code == 0, text
    assert "8 frontend calls" in text


def test_a_handler_defined_inside_a_block_passes_the_handler_locations_check(repo: Path) -> None:
    main = repo / "backend" / "service_backend" / "main.py"
    block = (
        'if Path("dist").is_dir():\n\n    @app.get("/{path:path}")\n    def frontend(path: str) -> None:\n'
        "        pass\n"
    )
    main.write_text("from pathlib import Path\n" + MAIN + "\n\n" + block, encoding="utf-8")
    code, text = run_cli(repo, "handler-locations")
    assert code == 0, text
    assert "3 routes" in text


def test_an_unknown_check_name_is_a_usage_error(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(repo, "nope")[0] == 2
    assert "unknown check 'nope'" in capsys.readouterr().err


def test_the_command_is_listed_by_the_cli() -> None:
    args = cli.build_parser().parse_args(["verify", "handler-locations"])
    assert (args.command, args.only) == ("verify", ["handler-locations"])


NEEDS = {
    "backend-content": "[backend]",
    "handler-locations": "[backend]",
    "routes-content": "[backend] or [frontend]",
    "di-matches-routes": "[backend] or [frontend]",
    "call-sites": "[backend] or [frontend]",
    "matched-backends-are-live": "[backend] or [frontend]",
    "library-capture": "[backend]",
    "jsx-oracle": "[frontend]",
    "declaration-oracle": "[frontend]",
    "docs-routes-are-live": "[backend]",
    "docs-code-words": "[backend]",
}


def test_a_check_whose_tables_are_missing_is_skipped_and_never_runs(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo / "docs" / "a.md", "# A\n")
    write_config(repo, DOCS_ONLY_CONFIG)
    write(repo / "backend" / "service_backend" / "api.py", "def handler():\n    pass\n")
    fakes = FakeAnalyzers()
    runtime = make_runtime(repo, fakes)
    outcomes = {o.name: o for o in verify.verify(runtime)}
    assert {name: o.detail for name, o in outcomes.items() if o.status == "skipped"} == {
        name: f"the config has no {tables} table" for name, tables in NEEDS.items()
    }
    assert {o.status for name, o in outcomes.items() if name not in NEEDS | {"python-index": ""}} == {"pass"}
    # It runs on any config; the fake index holds no symbols, so it cannot pass against the repository's files.
    assert outcomes["python-index"].status == "fail"
    assert not {"build_backend_model", "scan_frontend"} & set(fakes.calls)
    assert "python_symbols" in fakes.calls
    assert runtime.toolchain_state["probes"] == 0


def test_the_route_checks_need_both_sides(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo / "docs" / "a.md", "# A\n")
    write_config(repo, BACKEND_ONLY_CONFIG)
    checks = [c for c in verify.CHECKS if c.name in ("routes-content", "docs-routes-are-live")]
    outcomes = {o.name: o for o in verify.verify(make_runtime(repo, FakeAnalyzers()), checks)}
    assert outcomes["routes-content"].detail == "the config has no [frontend] table"
    assert outcomes["docs-routes-are-live"].status == "pass"


def test_the_route_checks_need_a_client(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write_config(repo, config_toml(NO_CLIENTS_LAYOUT))
    fakes = FakeAnalyzers()
    outcomes = {o.name: o for o in verify.verify(make_runtime(repo, fakes), verify.CHECKS)}
    route_checks = [c.name for c in verify.CHECKS if c.needs == verify.BOTH_SIDES]
    assert {name: (outcomes[name].status, outcomes[name].detail) for name in route_checks} == dict.fromkeys(
        route_checks, ("skipped", "the config has no [[frontend.clients]] table")
    )
    assert "scan_frontend" not in fakes.calls


def test_a_real_checkout_without_a_client_skips_the_route_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = no_clients_runtime(no_clients_repo(tmp_path, monkeypatch))
    checks = [c for c in verify.CHECKS if c.needs in (verify.BOTH_SIDES, verify.BACKEND)]
    outcomes = {o.name: (o.status, o.detail) for o in verify.verify(runtime, checks)}
    skipped = ("skipped", "the config has no [[frontend.clients]] table")
    assert {name: outcome for name, outcome in outcomes.items() if outcome == skipped} == {
        c.name: skipped for c in checks if c.needs == verify.BOTH_SIDES
    }
    assert {status for status, _ in outcomes.values()} == {"pass", "skipped"}


def test_every_check_skipped_exits_2() -> None:
    assert verify.exit_code([outcome("a", "skipped"), outcome("b", "skipped")]) == 2


def test_the_command_says_when_no_check_applies(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".stack-intel").mkdir()
    (tmp_path / ".stack-intel" / "config.toml").write_text(DOCS_ONLY_CONFIG, encoding="utf-8")
    assert cli.main(["verify", "jsx-oracle", "declaration-oracle", "--repo-root", str(tmp_path)]) == 2
    out, err = capsys.readouterr()
    assert out.splitlines()[-1] == "verify: 2 checks, 0 passed, 0 failed, 0 could not run, 2 skipped"
    assert err == "verify: no check applies to this config\n"


def test_a_check_that_meets_a_missing_table_is_skipped(tmp_path: Path) -> None:
    from stack_intel.config import NotConfigured

    def needs_backend(subject: verify.Subject) -> verify.Verdict:
        raise NotConfigured(("backend",), ".stack-intel/config.toml")

    result = verify.run_check(verify.Check("late", needs_backend), subject_for(tmp_path, docs=True))
    assert (result.status, result.detail) == ("skipped", "the config has no [backend] table")


def test_library_capture_names_the_capture_table_when_the_backend_is_there(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    write_config(repo, BACKEND_ONLY_CONFIG)
    [result] = verify.verify(
        make_runtime(repo, FakeAnalyzers()), [c for c in verify.CHECKS if c.name == "library-capture"]
    )
    assert result.detail == "the config has no [backend.capture] table"


def test_the_oracles_read_the_dot_directories_the_tool_reads(repo: Path) -> None:
    write(repo / "frontend/.storybook/preview.tsx", "export const Preview = () => <App />;\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    assert cli.main(["verify", "jsx-oracle", "declaration-oracle", "--repo-root", str(repo)]) == 0


def test_only_a_miss_names_the_files_it_never_read(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo / "venv/tool.py", "def vendored():\n    pass\n")
    write(repo / "frontend/build/out.tsx", "export const built = 1;\n")
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    assert "venv/tool.py" in tool_answers.protocol_implementers("Nope")
    assert "frontend/build/out.tsx" in tool_answers.jsx_usage("Nope")
    refs = tool_answers.symbol_refs("list_items", output_format="json")
    assert "list_items" in refs
    assert "files_not_read" not in refs


def test_the_oracles_leave_a_dot_directory_git_shows_nothing_in(repo: Path) -> None:
    write(repo / ".gitignore", ".vercel/\n")
    write(repo / "frontend/.vercel/output/bundle.js", f"var x = {'0, ' * 4000}0;\n")
    assert cli.main(["verify", "jsx-oracle", "declaration-oracle", "--repo-root", str(repo)]) == 0


def test_a_hooks_function_does_not_stop_refs_looking_in_typescript(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo / ".claude/hooks/h.py", "def loadItems():\n    pass\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    answer = tool_answers.symbol_refs("loadItems")
    assert "frontend/components/Items.tsx" in answer
    assert ".claude/hooks/h.py" in answer
    sides: list[str] = []
    real = symbol_resolve.SymbolIndex.resolve

    def resolve(self: symbol_resolve.SymbolIndex, name: str, *, side: str = "both") -> symbol_resolve.SymbolResult:
        sides.append(side)
        return real(self, name, side=side)

    monkeypatch.setattr(symbol_resolve.SymbolIndex, "resolve", resolve)
    assert ".claude/hooks/h.py" in tool_answers.symbol_refs("loadItems", file_hint=".claude")
    assert sides == ["backend"]
