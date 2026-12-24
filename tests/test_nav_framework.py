"""Framework lines: `symbol_refs` joins a proven answer with the DI and routes models (the routes a
dependency guards and where its sites are, the routes a handler handles, the routes a frontend
function calls), and `route_match consumers=true` follows each matched call's function through one
`nav` helper request. Every line joins two answers that are each proven; a side that is not
available is named as not checked, and the other lines stay.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import statistics
import time
from pathlib import Path
from typing import Any, override

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import analysis_runtime, nav, nav_python, queries, tool_answers, ts_bridge
from stack_intel import server as mcp_server
from stack_intel.config import ConfigFile

CONFIG = """\
[backend]
root = "api"
package = "app"
app = "app.main:app"
python_version_file = ".python-version"

[frontend]
root = "web"
tsconfig = "web/tsconfig.json"

[[frontend.clients]]
kind = "instance"
module = "web/lib/client.ts"
export = "api"
base_path = "/api"
"""

DEPS_PY = """\
from fastapi import Depends


def current_space():
    return "space"


def writable_space(space=Depends(current_space)):
    return space
"""

# `current_space` guards five routes: two through the notes router's `dependencies=[…]`, two as a
# handler parameter, one through `writable_space`. `POST /api/items/copy-month` is registered
# before `POST /api/items/{item_id}`, so a request a hole fills with `copy-month` reaches it.
MAIN_PY = """\
from fastapi import APIRouter, Depends, FastAPI

from app.deps import current_space, writable_space

app = FastAPI()
notes = APIRouter(prefix="/api/notes", dependencies=[Depends(current_space)])
items = APIRouter(prefix="/api/items")


@notes.get("")
def list_notes():
    return []


@notes.post("")
def create_note(space=Depends(writable_space)):
    return {}


@notes.get("/export")
def export_notes():
    return []


@items.get("")
def list_items(space=Depends(current_space)):
    return []


@items.get("/{item_id}")
def get_item(item_id: int, space=Depends(current_space)):
    return {}


@items.delete("/{item_id}")
def drop_item(item_id: int, space=Depends(writable_space)):
    return None


@items.post("/copy-month")
def copy_month():
    return {}


@items.post("/{item_id}")
def act_on_item(item_id: str):
    return {}


app.include_router(notes)
app.include_router(items)
"""

CLIENT_TS = """\
declare const axios: { create(options: { baseURL: string }): any };
export const api = axios.create({ baseURL: "/api" });
"""

CALLS_TS = """\
import { api } from "./client";

export function getItem(id: number) {
  return api.get(`/items/${id}`);
}

export async function loadAll() {
  await api.get("/items");
  return api.get("/notes");
}

export function act(action: string) {
  return api.post(`/items/${action}`);
}
"""

PAGE_A_TS = """\
import { getItem, loadAll } from "../lib/calls";

export function showItem() {
  return getItem(1);
}

export const boot = () => loadAll();
"""

PAGE_B_TS = """\
import { act, getItem } from "../lib/calls";

export function refresh() {
  getItem(2);
  return act("copy-month");
}
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    files = {
        "api/app/deps.py": DEPS_PY,
        "api/app/main.py": MAIN_PY,
        "web/lib/calls.ts": CALLS_TS,
        "web/pages/a.ts": PAGE_A_TS,
        "web/pages/b.ts": PAGE_B_TS,
    }
    return make_repo(tmp_path, monkeypatch, typescript_toolchain, files)


def make_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toolchain: ts_bridge.Toolchain, files: dict[str, str]
) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    common = {
        ".stack-intel/config.toml": CONFIG,
        ".python-version": "3.14\n",
        "api/pyproject.toml": "[project]\nname = 'x'\n",
        "api/app/__init__.py": "",
        "web/tsconfig.json": '{"compilerOptions": {"strict": true, "noEmit": true, "target": "es2022"}}\n',
        "web/lib/client.ts": CLIENT_TS,
    }
    for rel, text in {**common, **files}.items():
        write(root / rel, text)
    use(monkeypatch, root, toolchain)
    return root


def use(
    monkeypatch: pytest.MonkeyPatch, root: Path, toolchain: ts_bridge.Toolchain
) -> analysis_runtime.AnalysisRuntime:
    found = dataclasses.replace(toolchain, repo_root=root)
    rt = analysis_runtime.AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=lambda: 10**19, find_toolchain=lambda _root, **_: found
    )
    monkeypatch.setattr(tool_answers, "runtime", rt)
    return rt


def j(text: str) -> Any:
    return json.loads(text)


def refs(name: str, **arguments: Any) -> str:
    return mcp_server.symbol_refs(name=name, **arguments)


def nav_requests(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """The `nav` helper requests made from now on."""
    real = ts_bridge.run_helper
    made: list[dict] = []

    def run(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
        if mode == "nav":
            made.append(request)
        return real(toolchain, mode, request, **arguments)

    monkeypatch.setattr(ts_bridge, "run_helper", run)
    return made


# ── symbol_refs: a dependency ───────────────────────────────────────────


def test_a_dependency_counts_its_routes_and_groups_its_sites_by_what_holds_them(repo: Path) -> None:
    text = refs("current_space")
    assert (
        "current_space  api/app/deps.py:4\n"
        "  def current_space():\n"
        'FastAPI dependency: guards 6 routes (2 direct, 3 router, 1 transitive); di_reverse "current_space" lists them\n'
        "  route handlers: 2 sites, 2 routes\n"
        "  dependencies using it: writable_space api/app/deps.py:8 (1 site, 2 routes)\n"
        "  router or app dependencies=[…]: api/app/main.py:6\n"
        "5 references in 2 files"
    ) in text
    found = j(refs("current_space", output_format="json"))["framework"]["dependencies"]
    assert [(d["routes"], d["via_counts"], d["handler_sites"], d["handler_routes"]) for d in found] == [
        (6, {"direct": 2, "router": 3, "transitive": 1}, 2, 2)
    ]
    assert [(t["name"], t["sites"], t["routes"]) for t in found[0]["through"]] == [("writable_space", 1, 2)]
    assert found[0]["router_sites"] == [{"file": "api/app/main.py", "line": 6}]


def test_the_route_count_and_its_breakdown_are_di_reverses_own(repo: Path) -> None:
    di = j(mcp_server.di_reverse("current_space", output_format="json"))["groups"][0]
    framework = j(refs("current_space", output_format="json"))["framework"]["dependencies"][0]
    assert (framework["routes"], framework["via_counts"]) == (di["route_count"], di["via_counts"])
    assert "Routes using it (6: 2 direct, 3 router, 1 transitive):" in mcp_server.di_reverse("current_space")


def test_a_dependency_used_only_by_handlers_has_no_other_group(repo: Path) -> None:
    text = refs("writable_space")
    assert (
        'guards 2 routes (2 direct); di_reverse "writable_space" lists them\n  route handlers: 2 sites, 2 routes\n3 references'
        in text
    )


def test_a_site_in_a_function_the_di_model_does_not_know_is_in_no_group(repo: Path) -> None:
    write(
        repo / "api" / "app" / "util.py",
        "from app.deps import current_space\n\n\ndef helper():\n    return current_space()\n",
    )
    text = refs("current_space")
    assert "route handlers: 2 sites, 2 routes" in text
    assert "7 references in 3 files" in text


def test_a_plain_call_in_a_handler_or_a_dependency_body_is_in_no_group(repo: Path) -> None:
    write(
        repo / "api" / "app" / "main.py",
        MAIN_PY.replace(
            "def list_items(space=Depends(current_space)):\n    return []",
            "def list_items(space=Depends(current_space)):\n    return [current_space()]",
        )
        .replace(
            "from app.deps import current_space, writable_space",
            "from app.deps import current_space, peek, writable_space",
        )
        .replace(
            "app.include_router(notes)\n",
            '@items.patch("")\ndef patch_items(fn=Depends(peek)):\n    return None\n\n\napp.include_router(notes)\n',
        ),
    )
    write(
        repo / "api" / "app" / "deps.py",
        DEPS_PY.replace("    return space\n", "    return space or current_space()\n")
        + "\n\ndef peek(fn=current_space):\n    return fn\n",
    )
    text = refs("current_space")
    assert "  route handlers: 2 sites, 2 routes\n" in text
    assert "  dependencies using it: writable_space api/app/deps.py:8 (1 site, 2 routes)\n" in text
    assert "8 references in 2 files" in text
    functions = tool_answers.current_runtime().get_di()["dependency_functions"].values()
    assert [f["sub_deps"] for f in functions if f["name"] == "peek"] == [[]]


def test_a_route_decorators_dependencies_are_route_handler_sites(repo: Path) -> None:
    write(
        repo / "api" / "app" / "main.py",
        MAIN_PY.replace(
            "app.include_router(notes)\n",
            '@items.put("/x", dependencies=[Depends(current_space)])\ndef put_x():\n    return None\n\n\n'
            "app.include_router(notes)\n",
        ),
    )
    text = refs("current_space")
    assert "FastAPI dependency: guards 7 routes (2 direct, 1 route decorator, 3 router, 1 transitive)" in text
    assert "  route handlers: 3 sites, 3 routes\n" in text


def test_a_module_level_alias_is_its_own_group(repo: Path) -> None:
    aliased = MAIN_PY.replace(
        "items = APIRouter(",
        "_space = current_space\nitems = APIRouter(",
    ).replace("def export_notes():", "def export_notes(space=Depends(_space)):")
    write(repo / "api" / "app" / "main.py", aliased)
    text = refs("current_space")
    assert "  route handlers: 2 sites, 2 routes\n" in text
    assert "  aliases: _space api/app/main.py:7 (1 route of its file)\n" in text
    found = j(refs("current_space", output_format="json"))["framework"]["dependencies"][0]
    assert found["aliases"] == [{"alias": "_space", "file": "api/app/main.py", "line": 7, "routes": 1}]


def test_an_annotated_alias_is_where_its_routes_use_it_and_a_use_inside_the_dependency_is_in_no_group(
    repo: Path,
) -> None:
    aliased = MAIN_PY.replace(
        "items = APIRouter(",
        "from typing import Annotated\nSpace = Annotated[str, Depends(current_space)]\nitems = APIRouter(",
    )
    write(
        repo / "api" / "app" / "main.py",
        aliased + '\n\n@items.put("")\ndef put_items(space: Space):\n    return None\n',
    )
    write(repo / "api" / "app" / "deps.py", DEPS_PY.replace('    return "space"', "    return current_space.__name__"))
    text = refs("current_space")
    # The DI model's direct use of `put_items` is at the alias line.
    assert "  route handlers: 3 sites, 3 routes\n" in text
    assert "  router or app dependencies=[…]: api/app/main.py:6\n" in text
    assert "  dependencies using it: writable_space api/app/deps.py:8 (1 site, 2 routes)\n" in text
    assert "7 references in 2 files" in text


def test_a_site_whose_file_was_not_read_is_in_no_group(repo: Path) -> None:
    answer = tool_answers.current_runtime().symbol_refs(
        "current_space", view="references", at=None, file_hint=None, side="both"
    )
    di = tool_answers.current_runtime().get_di()
    read = nav_python.enclosing_definitions(repo, answer.sites)
    whole = queries.framework(answer, di=di, routes=None, enclosing=read, conditions={})
    assert (whole.dependencies[0].handler_sites, whole.dependencies[0].router_sites) == (2, (("api/app/main.py", 6),))
    unread = queries.framework(answer, di=di, routes=None, enclosing={}, conditions={})
    assert (unread.dependencies[0].handler_sites, unread.dependencies[0].router_sites) == (0, ())
    assert unread.dependencies[0].guarded.routes == 6


# ── symbol_refs: a handler and a frontend function ───────────────────────


def test_a_handler_names_its_route_and_its_matched_calls(repo: Path) -> None:
    text = refs("get_item")
    assert "FastAPI route handler: handles GET /api/items/{item_id} (1 matched frontend call)\n" in text
    rows = j(refs("get_item", output_format="json"))["framework"]["handles"]
    assert [(r["method"], r["path"], r["frontend_calls"]) for r in rows] == [("GET", "/api/items/{item_id}", 1)]


def test_a_handler_a_call_reaches_only_by_registration_order_counts_it_as_possible(repo: Path) -> None:
    assert "handles POST /api/items/copy-month (0 matched frontend calls, 1 more possible)" in refs("copy_month")


def test_a_handler_counts_exact_and_possible_calls_apart(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\n'
        "export const pick = (what: string) => api.get(`/notes/${what}`);\n"
        'export const exportAll = () => api.get("/notes/export");\n'
        'export const either = (on: boolean, what: string) => api.get(on ? "/notes/export" : `/notes/${what}`);\n',
    )
    assert "handles GET /api/notes/export (2 matched frontend calls, 1 more possible)" in refs("export_notes")
    rows = j(refs("export_notes", output_format="json"))["framework"]["handles"]
    assert [(r["frontend_calls"], r["more_possible_calls"]) for r in rows] == [(2, 1)]


def test_two_calls_on_one_line_count_as_two(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\nexport const both = () => [api.get("/items"), api.get("/items")];\n',
    )
    assert "handles GET /api/items (3 matched frontend calls)" in refs("list_items")


def test_a_frontend_function_lists_the_routes_of_the_calls_in_its_body(repo: Path) -> None:
    text = refs("loadAll")
    assert (
        "calls GET /api/notes → list_notes() api/app/main.py:11\ncalls GET /api/items → list_items() api/app/main.py:26\n"
    ) in text


def test_a_route_a_hole_holding_its_literal_reaches_is_a_possible_call(repo: Path) -> None:
    assert (
        "calls POST /api/items/{item_id} → act_on_item() api/app/main.py:46\n"
        "calls POST /api/items/copy-month  (possible: hole_on_literal) → copy_month() api/app/main.py:41\n"
    ) in refs("act")


def test_a_function_of_an_object_literal_lists_only_the_calls_in_its_own_body(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\n'
        'export const items = { a: () => api.get("/notes"), c: () => api.get("/items") };\n',
    )
    text = refs("items.a")
    assert "calls GET /api/notes → list_notes() api/app/main.py:11\n" in text
    assert "calls GET /api/items" not in text
    assert "calls GET /api/items → list_items() api/app/main.py:26\n" in refs("items.c")


def test_a_class_field_function_is_known_by_its_name(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\nexport class Api {\n  static load = () => api.get("/notes");\n}\n',
    )
    assert "calls GET /api/notes → list_notes() api/app/main.py:11\n" in refs("Api.load")


def test_functions_whose_calls_cannot_be_told_apart_get_no_calls_line(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\n'
        'export const twin = { a: () => api.get("/notes"), b: () => api.get("/notes") };\n',
    )
    assert "calls " not in refs("twin.a")
    assert "calls " not in refs("twin.b")
    text = mcp_server.route_match(path="/api/notes", consumers=True)
    assert "  Used by:  not followed: calls in two functions share this line and path" in text


def test_a_call_in_an_export_default_function_is_not_followed(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\nexport default () => api.get("/notes/export");\n',
    )
    text = mcp_server.route_match(path="/api/notes/export", consumers=True)
    assert "  Used by:  not followed: the function's name is not written in the source (`export default`)" in text


def test_a_function_declared_over_two_lines_gets_its_calls_line(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\nexport const fetchB =\n  () => api.get("/notes/export");\n',
    )
    assert "calls GET /api/notes/export → export_notes() api/app/main.py:21\n" in refs("fetchB")


def test_more_routes_than_shown_are_counted_without_a_pointer(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\n'
        "export async function sweep(id: number, x: string) {\n"
        '  await api.get("/items");\n  await api.get("/notes");\n  await api.get("/notes/export");\n'
        "  await api.delete(`/items/${id}`);\n  return api.post(`/items/${x}`);\n}\n",
    )
    text = refs("sweep")
    assert text.count("\ncalls ") == 3
    assert "\n  … 3 routes more (1 possible)\n" in text
    assert "route_match" not in text


def test_a_literal_route_registered_after_the_parameter_route_is_shadowed(repo: Path) -> None:
    moved = MAIN_PY.replace(
        '@items.post("/copy-month")\ndef copy_month():\n    return {}\n\n\n@items.post("/{item_id}")\ndef act_on_item(item_id: str):\n    return {}\n',
        '@items.post("/{item_id}")\ndef act_on_item(item_id: str):\n    return {}\n\n\n@items.post("/copy-month")\ndef copy_month():\n    return {}\n',
    )
    assert moved != MAIN_PY
    write(repo / "api" / "app" / "main.py", moved)
    assert "copy-month" not in refs("act")
    assert (
        j(mcp_server.route_match(output_format="json", path="/api/items/copy-month", consumers=True))["consumers"][
            "earlier_matches"
        ]
        == []
    )


def test_the_routes_json_keeps_earlier_readings_apart_from_its_pairs(repo: Path) -> None:
    data = tool_answers.current_runtime().get_routes()
    assert [(m["backend"]["path"], m["reason"]) for m in data["earlier_matches"]] == [
        ("/api/items/copy-month", "hole_on_literal")
    ]
    assert all(m["backend"]["path"] != "/api/items/copy-month" for m in data["matches"])


def test_a_conditional_mount_shows_on_the_route_line(repo: Path) -> None:
    write(
        repo / "api" / "app" / "main.py",
        MAIN_PY.replace(
            "app.include_router(notes)\n",
            "import os\n\nif os.environ.get('NOTES_ON'):\n    app.include_router(notes)\n",
        ),
    )
    assert "calls GET /api/notes  (mounted only when NOTES_ON) → list_notes()" in refs("loadAll")


def test_an_earlier_pair_keeps_its_mount_condition(repo: Path) -> None:
    write(
        repo / "api" / "app" / "main.py",
        MAIN_PY.replace(
            "app.include_router(items)\n",
            "import os\n\nif os.environ.get('ITEMS_ON'):\n    app.include_router(items)\n",
        ),
    )
    text = mcp_server.route_match(path="/api/items/copy-month", consumers=True)
    assert "  Backend:  copy_month()  [api/app/main.py:41]  (mounted only when ITEMS_ON)\n" in text


def test_the_limitations_of_an_earlier_pairs_route_join_the_reply(repo: Path) -> None:
    apart = MAIN_PY.replace('@items.post("/copy-month")', '@later.post("/copy-month")').replace(
        'items = APIRouter(prefix="/api/items")\n',
        'items = APIRouter(prefix="/api/items")\nlater = APIRouter(prefix="/api/items")\n',
    )
    write(
        repo / "api" / "app" / "main.py",
        apart.replace(
            "app.include_router(items)\n",
            "import os\n\nif os.environ.get('LATER_ON'):\n    app.include_router(later)\napp.include_router(items)\n",
        ),
    )
    plain = mcp_server.route_match(frontend_func="act")
    text = mcp_server.route_match(frontend_func="act", consumers=True)
    assert "LATER_ON" not in plain
    assert "LATER_ON" in text.splitlines()[0]
    assert "  Backend:  copy_month()  [api/app/main.py:42]  (mounted only when LATER_ON)\n" in text


def test_two_answers_over_one_analysis_show_the_limitations_of_either() -> None:
    limitations = ({"kind": "a"}, {"kind": "b"}, {"kind": "c"})
    left = queries.Relevance(limitations, (True, False, False), {("k",): "x"})
    right = queries.Relevance(limitations, (False, True, False), {("j",): "y"})
    joined = left.joined(right)
    assert (joined.flags, dict(joined.mounts)) == ((True, True, False), {("k",): "x", ("j",): "y"})
    assert left.joined(queries.Relevance()) is left
    assert queries.Relevance().joined(right) is right


# ── symbol_refs: one side unavailable ────────────────────────────────────


def test_without_the_di_model_the_answer_says_so_and_keeps_its_sites(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> dict:
        raise analysis_runtime.AnalysisFailed("di_map", "resolve dependencies", "boom")

    monkeypatch.setattr(tool_answers.current_runtime(), "get_di", broken)
    text = refs("current_space")
    assert "not checked: FastAPI lines: di_map failed at step 'resolve dependencies': boom" in text or (
        "not checked: FastAPI lines:" in text and "boom" in text
    )
    assert "FastAPI dependency" not in text
    assert "5 references in 2 files" in text


def test_a_captured_app_has_no_framework_lines_and_no_note(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def captured() -> dict:
        raise analysis_runtime.NotAnalysed(".stack-intel/config.toml")

    monkeypatch.setattr(tool_answers.current_runtime(), "get_di", captured)
    text = refs("current_space")
    assert "FastAPI" not in text
    assert "not checked" not in text
    assert "5 references in 2 files" in text


def test_without_the_frontend_a_handler_says_its_calls_are_not_checked(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    missing = dataclasses.replace(typescript_toolchain, repo_root=repo, runtime=None)
    rt = analysis_runtime.AnalysisRuntime(
        repo, ConfigFile.locate(repo), [], clock=lambda: 10**19, find_toolchain=lambda _r, **_: missing
    )
    monkeypatch.setattr(tool_answers, "runtime", rt)
    text = refs("get_item")
    assert "FastAPI route handler: handles GET /api/items/{item_id}\n" in text
    assert "not checked: frontend calls: " in text


def test_a_frontend_function_whose_routes_cannot_be_read_says_so(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> dict:
        raise analysis_runtime.AnalysisFailed("route_map", "match routes", "boom")

    monkeypatch.setattr(tool_answers.current_runtime(), "get_routes", broken)
    text = refs("loadAll")
    assert "not checked: route lines:" in text
    assert "boom" in text
    assert "calls GET" not in text
    assert "2 references in 1 file" in text


def test_an_answer_that_is_not_proven_gets_no_framework_lines(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = nav_python.navigate

    def unproven(*arguments: Any, **keywords: Any) -> nav.NavAnswer:
        found = real(*arguments, **keywords)
        return nav.failure(
            found.name,
            found.view,
            "engine_failed",
            "stopped",
            "none",
            target=found.target,
            engine="ty",
            identifiers=found.sites,
            strings=(),
            comments=0,
        )

    monkeypatch.setattr(nav_python, "navigate", unproven)
    text = refs("current_space")
    assert text.startswith("not proven: engine_failed: stopped")
    assert "FastAPI" not in text
    assert j(refs("current_space", output_format="json"))["framework"] is None


# ── route_match consumers ────────────────────────────────────────────────


def test_consumers_follow_a_wrapper_used_in_two_files(repo: Path) -> None:
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert (
        "GET /api/items/{item_id}\n"
        "  Backend:  get_item()  [api/app/main.py:31]\n"
        "  Frontend: GET `/items/${id}`  getItem()  [web/lib/calls.ts def 3 · call 4] via api\n"
        "  Used by:  2 sites in 2 files: showItem() web/pages/a.ts:4, refresh() web/pages/b.ts:4\n"
    ) in text
    wrappers = j(mcp_server.route_match(path="/api/items/{item_id}", consumers=True, output_format="json"))[
        "consumers"
    ]["wrappers"]
    assert {(w["function"], w["sites"], w["files"]) for w in wrappers} == {("getItem", 2, 2), ("act", 1, 1)}


def test_a_wrapper_site_that_is_not_proven_is_counted_apart(repo: Path) -> None:
    write(
        repo / "web" / "pages" / "c.ts",
        'import * as calls from "../lib/calls";\nconst loose: any = calls;\nexport const viaAny = () => loose.getItem(3);\n',
    )
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert (
        "  Used by:  2 sites in 2 files: showItem() web/pages/a.ts:4, refresh() web/pages/b.ts:4; "
        '1 more site not proven (symbol_refs "getItem" at="web/lib/calls.ts:3")\n'
    ) in text


def test_consumers_of_a_route_a_hole_holding_its_literal_reaches(repo: Path) -> None:
    text = mcp_server.route_match(path="/api/items/copy-month", consumers=True)
    assert (
        "Possible callers of a route their call reaches when a hole holds the route's literal segment:\n"
        "POST /api/items/copy-month  (possible: hole_on_literal)\n"
        "  Backend:  copy_month()  [api/app/main.py:41]\n"
        "  Frontend: POST `/items/${action}`  act()  [web/lib/calls.ts def 12 · call 13] via api\n"
        "  Used by:  1 site in 1 file: refresh() web/pages/b.ts:5"
    ) in text


def test_consumers_of_a_route_with_no_frontend_call(repo: Path) -> None:
    plain = mcp_server.route_match(path="/api/notes/export")
    text = mcp_server.route_match(path="/api/notes/export", consumers=True)
    assert text == f"{plain}\n\nConsumers: no matched frontend call in this answer to follow."


def test_consumers_without_a_toolchain_name_the_helper_and_keep_the_rows(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    missing = dataclasses.replace(typescript_toolchain, repo_root=repo, runtime=None)
    rt = analysis_runtime.AnalysisRuntime(
        repo, ConfigFile.locate(repo), [], clock=lambda: 10**19, find_toolchain=lambda _r, **_: missing
    )
    monkeypatch.setattr(tool_answers, "runtime", rt)
    plain = mcp_server.route_match(path="/api/items/{item_id}")
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert text.startswith(plain + "\n\nnot checked: consumers need the TypeScript helper (")


def test_consumers_when_the_toolchain_goes_after_the_routes_were_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    rt = tool_answers.current_runtime()
    plain = mcp_server.route_match(path="/api/notes")
    held = rt.get_routes()
    missing = dataclasses.replace(typescript_toolchain, repo_root=repo, runtime=None)
    monkeypatch.setattr(rt, "toolchain", lambda: missing)
    monkeypatch.setattr(rt, "get_routes", lambda: held)
    text = mcp_server.route_match(path="/api/notes", consumers=True)
    assert text.startswith(plain + "\n\nnot checked: consumers need the TypeScript helper (")
    assert "Used by" not in text


def test_a_wrapper_the_helper_cannot_prove_is_not_checked(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = ts_bridge.run_helper

    def run(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
        response = real(toolchain, mode, request, **arguments)
        if mode == "nav":
            response["answers"][0]["engine"].append(["/elsewhere.ts", 1, 1, "getItem", True])
            response["answers"][0]["outside"] = -1
        return response

    monkeypatch.setattr(ts_bridge, "run_helper", run)
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert "  Used by:  not checked: engine_failed: " in text
    assert "Used by:  1 site in 1 file: refresh() web/pages/b.ts:5" in text


def test_a_failed_batch_leaves_every_wrapper_not_checked(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
        return {"status": "ok", "answers": []}

    held = tool_answers.current_runtime().get_routes()
    monkeypatch.setattr(ts_bridge, "run_helper", run)
    monkeypatch.setattr(tool_answers.current_runtime(), "get_routes", lambda: held)
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    # Both rows and the earlier pair below them.
    assert text.count("  Used by:  not checked: engine_failed: ") == 3


def test_one_nav_request_per_route_match_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool_answers.current_runtime().get_routes()
    made = nav_requests(monkeypatch)
    mcp_server.route_match(path="/api/items", match="contains", consumers=True)
    assert len(made) == 1
    assert sorted(item["name"] for item in made[0]["batch"]) == ["act", "getItem", "loadAll"]
    mcp_server.route_match(path="/api/items/{item_id}")
    assert len(made) == 1


def test_consumers_follow_at_most_ten_functions(repo: Path) -> None:
    many = "".join(f'export const call{i} = () => api.get("/items");\n' for i in range(12))
    write(repo / "web" / "lib" / "many.ts", 'import { api } from "./client";\n' + many)
    found = j(mcp_server.route_match(path="/api/items", consumers=True, limit=None, output_format="json"))
    assert found["consumers"]["followed"] == queries.CONSUMER_WRAPPERS
    assert len(found["consumers"]["wrappers"]) == queries.CONSUMER_WRAPPERS
    text = mcp_server.route_match(path="/api/items", consumers=True, limit=None)
    assert text.count("  Used by:  ") == 10
    assert text.endswith(
        "Used by: followed for the first 10 functions the pairs name; 3 more pairs not followed; "
        "narrow with path, handler or frontend_func."
    )


def test_the_cap_counts_the_functions_of_earlier_pairs_too(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    many = "".join(f"export const act{i} = (x: string) => api.post(`/items/${{x}}`);\n" for i in range(12))
    write(repo / "web" / "lib" / "many.ts", 'import { api } from "./client";\n' + many)
    tool_answers.current_runtime().get_routes()
    made = nav_requests(monkeypatch)
    text = mcp_server.route_match(path="/api/items/copy-month", consumers=True, limit=None)
    assert len(made[0]["batch"]) == queries.CONSUMER_WRAPPERS
    assert text.count("  Used by:  ") == 10
    assert "; 3 more pairs not followed;" in text


def test_only_the_functions_of_the_pairs_that_fit_are_followed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    many = "".join(f"export const act{i} = (x: string) => api.post(`/items/${{x}}`);\n" for i in range(12))
    write(repo / "web" / "lib" / "many.ts", 'import { api } from "./client";\n' + many)
    tool_answers.current_runtime().get_routes()
    made = nav_requests(monkeypatch)
    text = mcp_server.route_match(path="/api/items/copy-month", consumers=True)
    followed = len(made[0]["batch"])
    assert 0 < followed < queries.CONSUMER_WRAPPERS
    assert len(text) <= 3_000
    assert text.count("  Used by:  ") == followed
    shown = text.count("\nPOST /api/items/copy-month  (possible: hole_on_literal)\n")
    assert (shown, "not followed" in text) == (followed, False)
    assert text.endswith(f"\n… {13 - shown} more possible pairs; narrow with path, handler or frontend_func")
    found = j(mcp_server.route_match(path="/api/items/copy-month", consumers=True, output_format="json"))
    assert (found["consumers"]["followed"], len(found["consumers"]["earlier_matches"])) == (followed, 13)


def test_a_function_assigned_to_a_member_is_not_followed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(
        repo / "web" / "lib" / "more.ts",
        'import { api } from "./client";\n'
        "export const host: { list?: () => unknown } = {};\n"
        'host.list = () => api.get("/notes/export");\n',
    )
    tool_answers.current_runtime().get_routes()
    made = nav_requests(monkeypatch)
    text = mcp_server.route_match(path="/api/notes/export", consumers=True)
    assert "  Used by:  not followed: the function is assigned to a member, which the checker cannot name" in text
    assert made == []


def test_a_function_assigned_to_a_member_in_checked_javascript_is_not_followed(repo: Path) -> None:
    write(
        repo / "web" / "tsconfig.json",
        '{"compilerOptions": {"strict": true, "noEmit": true, "target": "es2022", "allowJs": true, "checkJs": true}}\n',
    )
    write(
        repo / "web" / "lib" / "more.js",
        'import { api } from "./client";\nexport const client = {};\nclient.list = () => api.get("/notes/export");\n',
    )
    text = mcp_server.route_match(path="/api/notes/export", consumers=True)
    assert "list()  [web/lib/more.js:3] via api\n" in text
    assert "  Used by:  not followed: the function is assigned to a member, which the checker cannot name" in text


def test_a_used_by_line_names_fewer_callers_rather_than_pass_its_length() -> None:
    from types import SimpleNamespace

    from stack_intel import presenters

    wrapper = queries.Wrapper("list", "web/lib/api.ts", 3, 14)
    callers = [nav.Caller(f"caller{i}", "web/pages/" + "p" * 40 + f"{i}.ts", 1, (2,)) for i in range(4)]
    answer = SimpleNamespace(
        status="proven",
        sites=tuple(nav.Site(c.file, 2, 1) for c in callers),
        callers=tuple(callers),
        residual_count=lambda status: 1 if status == "not_proven" else 0,
    )

    class Holding(queries.Consumers):
        @override
        def holder(self, m: Any) -> queries.Wrapper:
            return wrapper

    line, left_out = presenters._used_by({}, Holding(answers={wrapper: answer}))
    assert line is not None
    assert not left_out
    assert len(line) <= 200
    assert line.startswith("  Used by:  4 sites in 4 files: caller0() ")
    assert ", … 3 more callers; 1 more site not proven (symbol_refs" in line
    failed = SimpleNamespace(status="not_proven", cause="engine_failed", detail="d" * 200, fix="f" * 400)
    line, _ = presenters._used_by({}, Holding(answers={wrapper: failed}))
    assert line is not None
    assert len(line) == 200


def test_only_the_functions_of_the_matches_that_fit_are_followed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    many = "".join(f'export const call{i} = () => api.get("/items");\n' for i in range(12))
    write(repo / "web" / "lib" / "many.ts", 'import { api } from "./client";\n' + many)
    tool_answers.current_runtime().get_routes()
    made = nav_requests(monkeypatch)
    text = mcp_server.route_match(path="/api/items", consumers=True)
    assert 0 < len(made[0]["batch"]) < queries.CONSUMER_WRAPPERS
    assert text.count("  Used by:  ") == text.count("\nGET /api/items\n") + 1 == len(made[0]["batch"])
    assert "not followed" not in text


# ── What stays as it was ─────────────────────────────────────────────────

# sha256 (first 16) of each reply on main before this change, the repository path written `<repo>`.
MAIN_REPLIES = {
    '[{}, "text"]': "f2960f7c13f88b91",
    '[{}, "json"]': "f80f69a282921803",
    '[{"path": "/api/items/{item_id}"}, "text"]': "2058fd0cc85a656e",
    '[{"path": "/api/items/{item_id}"}, "json"]': "6db08d8be3e3cc6c",
    '[{"path": "/api/items/copy-month"}, "text"]': "04b2c3882f973bc5",
    '[{"path": "/api/items/copy-month"}, "json"]': "c46bfc4e29ed2463",
    '[{"path": "/api/notes/export"}, "text"]': "224cf3a7e1f72360",
    '[{"path": "/api/notes/export"}, "json"]': "b42e796d592393ee",
    '[{"path": "/api/notes"}, "text"]': "ccdb729cf0bbe19c",
    '[{"path": "/api/notes"}, "json"]': "d71995d95520c082",
    '[{"handler": "get_item"}, "text"]': "554f1a84e8445b5b",
    '[{"handler": "get_item"}, "json"]': "f9717d932775ea82",
    '[{"frontend_func": "act"}, "text"]': "fbd30c9407fa7294",
    '[{"frontend_func": "act"}, "json"]': "e87dd786c655c080",
    '[{"path": "/api/items", "match": "contains"}, "text"]': "66f16fb0ef98d696",
    '[{"path": "/api/items", "match": "contains"}, "json"]': "891199c36cfce9fd",
    '[{"path": "/nothing"}, "text"]': "6771b4ea090a86c6",
    '[{"path": "/nothing"}, "json"]': "ad34f926a250bfad",
}


def test_route_match_without_consumers_is_byte_for_byte_what_it_was(repo: Path) -> None:
    for key, digest in MAIN_REPLIES.items():
        query, output_format = json.loads(key)
        reply = mcp_server.route_match(**query, output_format=output_format).replace(str(repo), "<repo>")
        assert hashlib.sha256(reply.encode()).hexdigest()[:16] == digest, key


# The route_match listing (name, description, input schema) on main before this change.
MAIN_SCHEMA_CHARS = 1683


def test_the_route_match_schema_grows_by_at_most_200_characters() -> None:
    listed = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}["route_match"]
    size = len(json.dumps(listed.model_dump(mode="json", exclude_none=True), sort_keys=True))
    assert size - MAIN_SCHEMA_CHARS <= 200


def test_the_replies_stay_within_their_budgets(repo: Path) -> None:
    assert len(mcp_server.route_match(path="/api/items", match="contains", consumers=True)) <= 3_000
    many = "".join(f"export const act{i} = (x: string) => api.post(`/items/${{x}}`);\n" for i in range(30))
    write(repo / "web" / "lib" / "many.ts", 'import { api } from "./client";\n' + many)
    text = mcp_server.route_match(path="/api/items", match="contains", consumers=True)
    assert len(text) <= 3_000
    earlier = j(mcp_server.route_match(path="/api/items", match="contains", consumers=True, output_format="json"))
    assert f"literal segment: {len(earlier['consumers']['earlier_matches'])} pairs, not shown; narrow with" in text
    text = mcp_server.route_match(path="/api/items/copy-month", consumers=True)
    assert len(text) <= 3_000
    listed = text.count("\nPOST /api/items/copy-month  (possible: hole_on_literal)\n")
    assert 0 < listed < 31
    assert f"\n… {31 - listed} more possible pairs; narrow with" in text
    for name in ("current_space", "get_item", "loadAll", "act"):
        assert len(refs(name)) <= 2_000, name


# ── Enclosing definitions ────────────────────────────────────────────────


def test_a_definition_holds_its_decorators_parameters_and_body(tmp_path: Path) -> None:
    write(
        tmp_path / "m.py",
        "@deco(x)\ndef outer(a=x):\n    def inner(é=1, b=x):\n        return x\n    return inner\n\n\nX = x\n",
    )
    sites = [
        nav.Site("m.py", 1, 7),
        nav.Site("m.py", 2, 13),
        nav.Site("m.py", 3, 22),
        nav.Site("m.py", 4, 16),
        nav.Site("m.py", 8, 5),
    ]
    found = nav_python.enclosing_definitions(tmp_path, sites)
    assert [found["m.py", s.line, s.column] for s in sites] == [
        nav.Enclosing((2,), header=True),
        nav.Enclosing((2,), header=True),
        nav.Enclosing((3, 2), header=True),
        nav.Enclosing((3, 2)),
        nav.Enclosing((), binds="X"),
    ]


def test_a_signature_line_that_holds_the_body_is_not_a_header(tmp_path: Path) -> None:
    write(tmp_path / "m.py", "def f(a=x): return x\n")
    found = nav_python.enclosing_definitions(tmp_path, [nav.Site("m.py", 1, 9)])
    assert found["m.py", 1, 9] == nav.Enclosing((1,))


def test_a_binding_is_named_at_the_last_name_of_its_value_only(tmp_path: Path) -> None:
    write(tmp_path / "m.py", "é = deps.x\nY: T = x\nZ = x()\nA = B = x\n")
    sites = [nav.Site("m.py", 1, 10), nav.Site("m.py", 1, 5), nav.Site("m.py", 2, 8), nav.Site("m.py", 3, 5)]
    sites.append(nav.Site("m.py", 4, 9))
    found = nav_python.enclosing_definitions(tmp_path, sites)
    assert [found["m.py", s.line, s.column].binds for s in sites] == ["é", None, "Y", None, None]


def test_a_file_that_does_not_parse_says_nothing_about_its_sites(tmp_path: Path) -> None:
    write(tmp_path / "bad.py", "def broken(:\n    x\n")
    assert nav_python.enclosing_definitions(tmp_path, [nav.Site("bad.py", 2, 5)]) == {}


# ── Budgets ──────────────────────────────────────────────────────────────


@pytest.mark.budget
def test_consumers_answer_within_their_time_budget(repo: Path) -> None:
    mcp_server.route_match(path="/api/items", match="contains", consumers=True)
    took = []
    for _ in range(9):
        started = time.perf_counter()
        mcp_server.route_match(path="/api/items", match="contains", consumers=True)
        took.append(time.perf_counter() - started)
    assert statistics.median(took) <= 1.0
    assert max(took) <= 1.5


# ── The matcher's earlier readings ───────────────────────────────────────


def _readings(*specs: tuple[str, str]) -> tuple[list[str], list[str]]:
    from test_route_matching import compile_, hole, routes, text, url

    found, earlier = compile_(routes(*specs)).readings(url(text("/items/"), hole("action"), method="POST"))
    return [m.route.path for m in found], [m.route.path for m in earlier]


def test_a_literal_route_registered_first_is_an_earlier_reading() -> None:
    assert _readings(("POST", "/items/copy-month"), ("POST", "/items/{id}")) == (["/items/{id}"], ["/items/copy-month"])


def test_a_literal_route_after_a_convertor_that_refuses_it_is_an_earlier_reading() -> None:
    assert _readings(("POST", "/items/{id:int}"), ("POST", "/items/copy-month")) == (
        ["/items/{id:int}"],
        ["/items/copy-month"],
    )


def test_a_literal_route_after_a_parameter_route_that_takes_it_is_not_an_earlier_reading() -> None:
    assert _readings(("POST", "/items/{id}"), ("POST", "/items/copy-month")) == (["/items/{id}"], [])


def test_a_literal_another_route_takes_first_is_not_that_literals_reading() -> None:
    from test_route_matching import compile_, hole, routes, text, url

    compiled = compile_(
        routes(("POST", "/s3/{kind}/copy-month"), ("POST", "/s3/items/copy-month"), ("POST", "/s3/items/{id}"))
    )
    found, earlier = compiled.readings(url(text("/s3/items/"), hole("x"), method="POST"))
    assert ([m.route.path for m in found], [m.route.path for m in earlier]) == (
        ["/s3/items/{id}"],
        ["/s3/{kind}/copy-month"],
    )


def test_a_literal_route_of_another_method_is_not_an_earlier_reading() -> None:
    assert _readings(("GET", "/items/copy-month"), ("POST", "/items/{id}")) == (["/items/{id}"], [])


def test_a_reading_with_no_exact_one_beside_it_is_a_pair_and_not_an_earlier_reading() -> None:
    assert _readings(("POST", "/items/copy-month")) == (["/items/copy-month"], [])


def test_a_route_for_every_method_registered_first_takes_the_literal() -> None:
    assert _readings(("ANY", "/items/{any}"), ("POST", "/items/copy-month"), ("POST", "/items/{id}")) == (
        ["/items/{id}"],
        [],
    )


def test_an_earlier_reading_of_a_path_route_fills_the_segments_around_the_path() -> None:
    from test_route_matching import compile_, hole, routes, text, url

    compiled = compile_(routes(("GET", "/f/copy/{p:path}"), ("GET", "/f/{a}/{b}/{c}")))
    found, earlier = compiled.readings(url(text("/f/"), hole("x"), text("/a/b")))
    assert ([m.route.path for m in found], [m.route.path for m in earlier]) == (
        ["/f/{a}/{b}/{c}"],
        ["/f/copy/{p:path}"],
    )


def test_a_filled_request_with_holes_left_may_reach_the_route_it_fits() -> None:
    from test_route_matching import compile_, hole, routes, text, url

    compiled = compile_(routes(("GET", "/r/copy/v{n:int}"), ("GET", "/r/{a:int}/{b}")))
    found, earlier = compiled.readings(url(text("/r/"), hole("x"), text("/"), hole("y")))
    assert ([m.route.path for m in found], [(m.route.path, m.reason) for m in earlier]) == (
        ["/r/{a:int}/{b}"],
        [("/r/copy/v{n:int}", "hole_on_literal")],
    )


def test_an_earlier_reading_fills_a_hole_after_a_path_segment() -> None:
    from test_route_matching import compile_, hole, routes, text, url

    compiled = compile_(routes(("GET", "/f/{p:path}/copy"), ("GET", "/f/{a}/{b}/{c}")))
    found, earlier = compiled.readings(url(text("/f/a/b/"), hole("x")))
    assert ([m.route.path for m in found], [m.route.path for m in earlier]) == (
        ["/f/{a}/{b}/{c}"],
        ["/f/{p:path}/copy"],
    )


def test_an_earlier_reading_a_spanning_hole_also_reaches_is_listed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel import route_matching

    real = route_matching.CompiledRoutes._spanned

    def spanned(self: route_matching.CompiledRoutes, url: route_matching.FrontendUrl) -> list[route_matching.Match]:
        first = self.routes[0].route
        return [*real(self, url), route_matching.Match(first, "possible", "multi_segment_hole")]

    monkeypatch.setattr(route_matching.CompiledRoutes, "_spanned", spanned)
    found, earlier = _readings(("POST", "/items/copy-month"), ("POST", "/items/{id}"))
    assert "/items/copy-month" in found
    assert earlier == []


# Each `sN` scenario's `POST /api/sN/copy-month`, as FastAPI 0.120 / Starlette dispatched it through
# TestClient: the handler that answered (`s8_par` answers 422, its parameter is an int).
STARLETTE_APP = """\
from fastapi import APIRouter, FastAPI

app = FastAPI()
r = APIRouter(prefix="/api")


@r.post("/s1/copy-month")
def s1_lit(): return "s1_lit"
@r.post("/s1/{id}")
def s1_par(id: str): return "s1_par"
@r.post("/s2/{id:int}")
def s2_int(id: int): return "s2_int"
@r.post("/s2/copy-month")
def s2_lit(): return "s2_lit"
@r.post("/s2/{id}")
def s2_par(id: str): return "s2_par"
@r.post("/s3/{kind}/copy-month")
def s3_kind(kind: str): return "s3_kind"
@r.post("/s3/items/copy-month")
def s3_lit(): return "s3_lit"
@r.post("/s3/items/{id}")
def s3_par(id: str): return "s3_par"
@r.get("/s5/copy-month")
def s5_get(): return "s5_get"
@r.post("/s5/{id}")
def s5_par(id: str): return "s5_par"
@r.post("/s8/{id}")
def s8_par(id: int): return "s8_par"
@r.post("/s8/copy-month")
def s8_lit(): return "s8_lit"

b7 = APIRouter(prefix="/api/s7")
a7 = APIRouter(prefix="/api/s7")
@a7.post("/copy-month")
def s7_lit(): return "s7_lit"
@b7.post("/{id}")
def s7_par(id: str): return "s7_par"

app.include_router(r)
app.include_router(b7)
app.include_router(a7)
"""
STARLETTE_ANSWERS = {
    "s1": "s1_lit",
    "s2": "s2_lit",
    "s3": "s3_kind",
    "s5": "s5_par",
    "s7": "s7_par",
    "s8": "s8_par",
}


def test_earlier_readings_are_the_handlers_starlette_dispatches_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    prefix = {"s3": "/s3/items"}
    calls = "".join(
        f"export const {key} = (x: string) => api.post(`{prefix.get(key, '/' + key)}/${{x}}`);\n"
        for key in STARLETTE_ANSWERS
    )
    make_repo(
        tmp_path,
        monkeypatch,
        typescript_toolchain,
        {"api/app/main.py": STARLETTE_APP, "web/lib/calls.ts": 'import { api } from "./client";\n' + calls},
    )
    data = tool_answers.current_runtime().get_routes()
    exact = {m["frontend"]["function"]: m["backend"]["handler"] for m in data["matches"]}
    earlier = {m["frontend"]["function"]: m["backend"]["handler"] for m in data["earlier_matches"]}
    reached = {key: earlier.get(key, exact.get(key)) for key in STARLETTE_ANSWERS}
    assert reached == STARLETTE_ANSWERS
    assert sorted(earlier) == ["s1", "s2", "s3"]


# ── The batch request ────────────────────────────────────────────────────


def test_a_batch_whose_scan_ran_out_of_time_answers_each_definition_as_not_proven(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    from stack_intel import nav_ts

    visible = tool_answers.current_runtime()._repo_files("route_map").files
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=repo)
    wanted = [nav_ts.Definition("getItem", "web/lib/calls.ts", 3), nav_ts.Definition("act", "web/lib/calls.ts", 12)]
    answers = nav_ts.navigate_many(
        repo, wanted, visible, toolchain=toolchain, frontend_root="web", tsconfig="web/tsconfig.json", deadline_s=0
    )
    assert [(a.status, a.cause) for a in answers] == [("not_proven", "scan_timeout")] * 2


def test_a_batch_the_deadline_stops_keeps_the_answers_it_finished(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = ts_bridge.run_helper

    def run(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
        response = real(toolchain, mode, request, **arguments)
        if mode == "nav":
            first = response["answers"][0]
            return {**response, "status": "timeout", "detail": "reading web/pages/b.ts", "answers": [first]}
        return response

    held = tool_answers.current_runtime().get_routes()
    monkeypatch.setattr(ts_bridge, "run_helper", run)
    monkeypatch.setattr(tool_answers.current_runtime(), "get_routes", lambda: held)
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert "  Used by:  2 sites in 2 files: showItem() web/pages/a.ts:4, refresh() web/pages/b.ts:4\n" in text
    assert text.count("  Used by:  not checked: engine_timeout: ") == 2


def test_a_stopped_batch_that_names_no_answers_leaves_every_wrapper_timed_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
        return {"status": "timeout", "detail": "opening the projects"}

    held = tool_answers.current_runtime().get_routes()
    monkeypatch.setattr(ts_bridge, "run_helper", run)
    monkeypatch.setattr(tool_answers.current_runtime(), "get_routes", lambda: held)
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert text.count("  Used by:  not checked: engine_timeout: ") == 3


def test_the_helper_answers_a_batch_it_stops_with_the_answers_it_finished(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=repo)
    item = {"name": "getItem", "targets": [{"file": str(repo / "web/lib/calls.ts"), "line": 3}], "files": []}
    request = {
        "frontendRoot": str(repo / "web"),
        "repoRoot": str(repo),
        "configs": [str(repo / "web/tsconfig.json")],
        "batch": [item, item],
        "deadline_at_ms": 1,
    }
    response = ts_bridge.run_helper(toolchain, "nav", request, timeout_s=30)
    assert (response["status"], response["answers"]) == ("timeout", [])


def test_the_helper_refuses_an_empty_batch(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=repo)
    request = {
        "frontendRoot": str(repo / "web"),
        "repoRoot": str(repo),
        "configs": [str(repo / "web/tsconfig.json")],
        "batch": [],
    }
    with pytest.raises(ts_bridge.HelperError, match="batch must be a non-empty array"):
        ts_bridge.run_helper(toolchain, "nav", request, timeout_s=30)


def test_a_call_outside_any_function_is_not_followed(repo: Path) -> None:
    write(repo / "web" / "lib" / "boot.ts", 'import { api } from "./client";\napi.get("/notes/export");\n')
    text = mcp_server.route_match(path="/api/notes/export", consumers=True)
    assert "  Used by:  not followed: the call is not inside a named function" in text
