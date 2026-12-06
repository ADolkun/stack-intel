"""Framework lines: `symbol_refs` joins a proven answer with the DI and routes models (the routes a
dependency guards and where its sites are, the routes a handler handles, the routes a frontend
function calls), and `route_match consumers=true` follows each matched call's function through one
`nav` helper request. Every line joins two answers that are each proven; a side that is not
available is named as not checked, and the other lines stay."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import statistics
import time
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import analysis_runtime, nav, nav_python, queries, ts_bridge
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
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    files = {
        ".stack-intel/config.toml": CONFIG,
        ".python-version": "3.14\n",
        "api/pyproject.toml": "[project]\nname = 'x'\n",
        "api/app/__init__.py": "",
        "api/app/deps.py": DEPS_PY,
        "api/app/main.py": MAIN_PY,
        "web/tsconfig.json": '{"compilerOptions": {"strict": true, "noEmit": true, "target": "es2022"}}\n',
        "web/lib/client.ts": CLIENT_TS,
        "web/lib/calls.ts": CALLS_TS,
        "web/pages/a.ts": PAGE_A_TS,
        "web/pages/b.ts": PAGE_B_TS,
    }
    for rel, text in files.items():
        write(root / rel, text)
    use(monkeypatch, root, typescript_toolchain)
    return root


def use(
    monkeypatch: pytest.MonkeyPatch, root: Path, toolchain: ts_bridge.Toolchain
) -> analysis_runtime.AnalysisRuntime:
    found = dataclasses.replace(toolchain, repo_root=root)
    rt = analysis_runtime.AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=lambda: 10**19, find_toolchain=lambda _root: found
    )
    monkeypatch.setattr(mcp_server, "runtime", rt)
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
        'FastAPI dependency: guards 6 routes (5 direct, 1 transitive); di_reverse "current_space" lists them\n'
        "  route handlers: 2 sites, 2 routes\n"
        "  dependencies using it: writable_space api/app/deps.py:8 (1 site, 2 routes)\n"
        "  router or app dependencies=[…]: api/app/main.py:6\n"
        "5 references in 2 files"
    ) in text
    found = j(refs("current_space", output_format="json"))["framework"]["dependencies"]
    assert [(d["routes"], d["direct"], d["transitive"], d["handler_sites"], d["handler_routes"]) for d in found] == [
        (6, 5, 1, 2, 2)
    ]
    assert [(t["name"], t["sites"], t["routes"]) for t in found[0]["through"]] == [("writable_space", 1, 2)]
    assert found[0]["router_sites"] == [{"file": "api/app/main.py", "line": 6}]


def test_the_route_count_is_the_di_models_own(repo: Path) -> None:
    di = j(mcp_server.di_reverse("current_space", output_format="json"))
    framework = j(refs("current_space", output_format="json"))["framework"]["dependencies"][0]
    assert framework["routes"] == di["groups"][0]["route_count"]


def test_a_dependency_used_only_by_handlers_has_no_other_group(repo: Path) -> None:
    text = refs("writable_space")
    assert (
        'guards 2 routes (2 direct, 0 transitive); di_reverse "writable_space" lists them\n  route handlers: 2 sites, 2 routes\n3 references'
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


def test_an_annotated_alias_and_a_use_inside_the_dependency_itself_are_in_no_group(repo: Path) -> None:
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
    # The alias line is a `direct` use in the DI model, at module level: not a router's `dependencies=[…]`.
    assert "  router or app dependencies=[…]: api/app/main.py:6\n" in text
    assert "  dependencies using it: writable_space api/app/deps.py:8 (1 site, 2 routes)\n" in text
    assert "7 references in 2 files" in text


def test_a_site_whose_file_was_not_read_is_in_no_group(repo: Path) -> None:
    answer = mcp_server._runtime().symbol_refs("current_space", view="references", at=None, file_hint=None, side="both")
    di = mcp_server._runtime().get_di()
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


def test_a_frontend_function_lists_the_routes_of_the_calls_in_its_body(repo: Path) -> None:
    text = refs("loadAll")
    assert (
        "calls GET /api/notes → list_notes() api/app/main.py:11\ncalls GET /api/items → list_items() api/app/main.py:26\n"
    ) in text


def test_a_route_registered_before_the_exact_one_is_a_possible_call(repo: Path) -> None:
    assert (
        "calls POST /api/items/{item_id} → act_on_item() api/app/main.py:46\n"
        "calls POST /api/items/copy-month  (possible: hole_on_literal, registered first) → copy_month() api/app/main.py:41\n"
    ) in refs("act")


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
    data = mcp_server._runtime().get_routes()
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


# ── symbol_refs: one side unavailable ────────────────────────────────────


def test_without_the_di_model_the_answer_says_so_and_keeps_its_sites(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> dict:
        raise analysis_runtime.AnalysisFailed("di_map", "resolve dependencies", "boom")

    monkeypatch.setattr(mcp_server._runtime(), "get_di", broken)
    text = refs("current_space")
    assert "not checked: FastAPI lines: di_map failed at step 'resolve dependencies': boom" in text or (
        "not checked: FastAPI lines:" in text and "boom" in text
    )
    assert "FastAPI dependency" not in text
    assert "5 references in 2 files" in text


def test_without_the_frontend_a_handler_says_its_calls_are_not_checked(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    missing = dataclasses.replace(typescript_toolchain, repo_root=repo, runtime=None)
    rt = analysis_runtime.AnalysisRuntime(
        repo, ConfigFile.locate(repo), [], clock=lambda: 10**19, find_toolchain=lambda _r: missing
    )
    monkeypatch.setattr(mcp_server, "runtime", rt)
    text = refs("get_item")
    assert "FastAPI route handler: handles GET /api/items/{item_id}\n" in text
    assert "not checked: frontend calls: " in text


def test_a_frontend_function_whose_routes_cannot_be_read_says_so(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> dict:
        raise analysis_runtime.AnalysisFailed("route_map", "match routes", "boom")

    monkeypatch.setattr(mcp_server._runtime(), "get_routes", broken)
    text = refs("loadAll")
    assert "not checked: route lines:" in text and "boom" in text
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


def test_consumers_of_a_route_a_call_reaches_by_registration_order(repo: Path) -> None:
    text = mcp_server.route_match(path="/api/items/copy-month", consumers=True)
    assert (
        "Possible callers of a route registered before the one their call matches exactly:\n"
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
        repo, ConfigFile.locate(repo), [], clock=lambda: 10**19, find_toolchain=lambda _r: missing
    )
    monkeypatch.setattr(mcp_server, "runtime", rt)
    plain = mcp_server.route_match(path="/api/items/{item_id}")
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    assert text.startswith(plain + "\n\nnot checked: consumers need the TypeScript helper (")


def test_consumers_when_the_toolchain_goes_after_the_routes_were_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    rt = mcp_server._runtime()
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

    held = mcp_server._runtime().get_routes()
    monkeypatch.setattr(ts_bridge, "run_helper", run)
    monkeypatch.setattr(mcp_server._runtime(), "get_routes", lambda: held)
    text = mcp_server.route_match(path="/api/items/{item_id}", consumers=True)
    # Both rows and the earlier pair below them.
    assert text.count("  Used by:  not checked: engine_failed: ") == 3


def test_one_nav_request_per_route_match_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp_server._runtime().get_routes()
    made = nav_requests(monkeypatch)
    mcp_server.route_match(path="/api/items", match="contains", consumers=True)
    assert len(made) == 1
    assert sorted(item["name"] for item in made[0]["batch"]) == ["act", "getItem", "loadAll"]
    mcp_server.route_match(path="/api/items/{item_id}")
    assert len(made) == 1


def test_consumers_follow_at_most_ten_rows(repo: Path) -> None:
    many = "".join(f'export const call{i} = () => api.get("/items");\n' for i in range(12))
    write(repo / "web" / "lib" / "many.ts", 'import { api } from "./client";\n' + many)
    found = j(mcp_server.route_match(path="/api/items", consumers=True, output_format="json"))
    assert found["consumers"]["followed"] == queries.CONSUMER_ROWS
    assert len(found["consumers"]["wrappers"]) == queries.CONSUMER_ROWS
    text = mcp_server.route_match(path="/api/items", consumers=True)
    assert "Consumers followed for the first 10 matches; narrow with path, handler or frontend_func." in text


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
    assert [found["m.py", s.line, s.column] for s in sites] == [(2,), (2,), (3, 2), (3, 2), ()]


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


def test_a_literal_route_after_an_exact_one_is_not_an_earlier_reading() -> None:
    # `{id:int}` does not take every value, so `copy-month` is reachable after it; the reading stays
    # dropped, as the exact-wins rule drops it: fewer possible consumers, never a false one.
    assert _readings(("POST", "/items/{id:int}"), ("POST", "/items/copy-month")) == (["/items/{id:int}"], [])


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


# ── The batch request ────────────────────────────────────────────────────


def test_a_batch_whose_scan_ran_out_of_time_answers_each_definition_as_not_proven(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    from stack_intel import nav_ts

    visible = mcp_server._runtime()._repo_files("route_map").files
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=repo)
    wanted = [nav_ts.Definition("getItem", "web/lib/calls.ts", 3), nav_ts.Definition("act", "web/lib/calls.ts", 12)]
    answers = nav_ts.navigate_many(
        repo, wanted, visible, toolchain=toolchain, frontend_root="web", tsconfig="web/tsconfig.json", deadline_s=0
    )
    assert [(a.status, a.cause) for a in answers] == [("not_proven", "scan_timeout")] * 2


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
