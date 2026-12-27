"""``route-check``: a change that leaves a frontend call with no backend route."""

from __future__ import annotations

import ast
import json
import os
import posixpath
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git
from linked_packages import link_package

from stack_intel import cli, git_history, route_check, route_judgement, route_map, ts_bridge

CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[frontend]
root = "frontend"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1
"""

MAIN = """\
from fastapi import FastAPI

from svc.items import router

app = FastAPI()
app.include_router(router, prefix="/api")
"""

ITEMS = """\
from fastapi import APIRouter

router = APIRouter()


@router.get("/items/{item_id}")
def read_item(item_id: str):
    return item_id


@router.post("/items")
def create_item():
    return 1
"""

API = """\
export function read(id: string) {
  return fetch(`/api/items/${id}`);
}

export function create() {
  return fetch("/api/items", { method: "POST" });
}

export function missing() {
  return fetch("/api/never");
}
"""

READ_ROUTE = '@router.get("/items/{item_id}")'


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _edit(repo: Path, rel: str, old: str, new: str) -> None:
    text = (repo / rel).read_text(encoding="utf-8")
    assert old in text
    _put(repo, rel, text.replace(old, new))


def _commit(repo: Path, message: str = "c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    # The install is found before the hermetic HOME moves its cache.
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(ts_bridge.cache_dir()))
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "backend/svc/__init__.py", "")
    _put(root, "backend/svc/main.py", MAIN)
    _put(root, "backend/svc/items.py", ITEMS)
    _put(root, "frontend/src/api.ts", API)
    _commit(root, "base")
    return root


def _check(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = cli.main(["route-check", "--repo-root", str(repo), *args])
    return code, capsys.readouterr().out


def _calls(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[tuple[str, str, str]]]:
    code, out = _check(repo, capsys, "--json", *args)
    return code, [(call["cls"], call["method"], call["path"]) for call in json.loads(out)["calls"]]


MAIN_FILE = "backend/svc/main.py"
ITEMS_FILE = "backend/svc/items.py"
API_FILE = "frontend/src/api.ts"
INCLUDE = 'app.include_router(router, prefix="/api")\n'
MOVED_ROUTE = '@router.get("/things/{item_id}")'
CATCH_ALL = '\n\n@app.get("/{rest:path}")\ndef spa(rest: str):\n    return rest\n'
LOST_READ = ("lost", "GET", "/api/items/{id}")
LOST_CREATE = ("lost", "POST", "/api/items")
CONDITIONAL = f"import os\n\nif os.environ.get('X'):\n    {INCLUDE}"
SIBLING = '\n\n@router.get("/items/export")\ndef export():\n    return 1\n'
INSTALL = 'from vendor import install\n\ninstall(app, ["svc.users"])\n'


def _more(call: str) -> str:
    return f"{API}\nexport const more = (name: string) => {call};\n"


READ_HANDLER = '@router.get("/items/{item_id}")\ndef read_item(item_id: str):\n    return item_id\n'
SPLIT = '@router.get("/items/daily")\ndef daily():\n    return 1\n\n\n@router.get("/items/weekly")\ndef weekly():\n    return 2\n'
LISTED = 'from vendor import install\n\nMODULES = ["svc.users"]\ninstall(app, MODULES)\n'
IMPORTED = "from vendor import install\n\nfrom svc.modules import MODULES\n\ninstall(app, MODULES)\n"
AUTOLOAD = 'from vendor import autoload\n\nautoload(app, "svc.plugins")\n'
FACTORY = """\
from fastapi import FastAPI

from svc.items import router
from vendor import install


def create_app():
    app = FastAPI()
    install(app)
    app.include_router(router, prefix="/api")
    return app


app = create_app()
"""
UNPROVEN_BOTH = [("unproven", "GET", "/api/items/{id}"), ("unproven", "POST", "/api/items")]
HANDLER = "export const GET = () => new Response();\n"
READ_USER = '@router.get("/{user_id}")\ndef read_user(user_id: str):\n    return user_id\n'
USERS = f"from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n{READ_USER}"
INCLUDE_USERS = 'from svc import users\n\napp.include_router(users.router, prefix="/api/users")\n'
GENERATED = 'import { OLD } from "./generated";\n' + API.replace('"/api/never"', "OLD")
GENERATED_URL = ("frontend/src/generated.ts", 'export const OLD = "/api/legacy";\n')
GENERATED_BASE = (("frontend/.gitignore", "generated.ts\n"), (API_FILE, GENERATED))
Edit = tuple[str, str, str] | tuple[str, str | None]
Calls = list[tuple[str, str, str]]


def _apply(repo: Path, edits: tuple[Edit, ...]) -> None:
    """``(file, old, new)`` replaces text, ``(file, text)`` writes a file and ``(file, None)`` removes it."""
    for edit in edits:
        if len(edit) == 3:
            _edit(repo, edit[0], edit[1], edit[2])
        elif edit[1] is None:
            (repo / edit[0]).unlink()
        else:
            _put(repo, edit[0], edit[1])


def _case(name: str, *change: Edit, code: int = 0, calls: Calls | None = None, before: tuple[Edit, ...] = ()) -> object:
    return pytest.param(before, change, code, calls or [], id=name)


@pytest.mark.parametrize(
    ("before", "change", "code", "calls"),
    [
        _case("nothing that matters", (ITEMS_FILE, "return 1", "return 2")),
        _case("route path changed", (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE), code=1, calls=[LOST_READ]),
        _case("router prefix changed", (MAIN_FILE, '"/api"', '"/v2"'), code=1, calls=[LOST_READ, LOST_CREATE]),
        _case("include removed", (MAIN_FILE, INCLUDE, ""), code=1, calls=[LOST_READ, LOST_CREATE]),
        _case("route's method changed", (ITEMS_FILE, "@router.post", "@router.put"), code=1, calls=[LOST_CREATE]),
        _case(
            "route moved to another module",
            (ITEMS_FILE, None),
            ("backend/svc/moved.py", ITEMS),
            (MAIN_FILE, "svc.items", "svc.moved"),
        ),
        _case(
            "router's module deleted",
            (ITEMS_FILE, None),
            code=0,
            calls=[("unproven", "GET", "/api/items/{id}"), ("unproven", "POST", "/api/items")],
        ),
        _case("route parameter renamed", (ITEMS_FILE, ITEMS.replace("item_id", "key"))),
        _case("call moved to another file", (API_FILE, None), ("frontend/src/moved.ts", API)),
        _case("call parameter renamed", (API_FILE, API.replace("id", "key"))),
        _case("query added to a call", (API_FILE, "`/api/items/${id}`", "`/api/items/${id}?full=1`")),
        _case("call already without a route", (API_FILE, '"/api/never"', '"/api/never"  ')),
        _case("new call with a route", (API_FILE, _more("fetch(`/api/items/${name}`)"))),
        _case(
            "new call without a route",
            (API_FILE, _more('fetch("/api/nothing")')),
            code=1,
            calls=[("new", "GET", "/api/nothing")],
        ),
        _case(
            "new call in a JavaScript file",
            ("frontend/src/plain.js", 'export const go = () => fetch("/api/nothing");\n'),
            code=1,
            calls=[("new", "GET", "/api/nothing")],
        ),
        _case(
            "new call with a method the path is not served for",
            (API_FILE, _more('fetch("/api/items", { method: "DELETE" })')),
            code=1,
            calls=[("new", "DELETE", "/api/items")],
        ),
        _case(
            "new call under an include that cannot be read",
            (API_FILE, _more('fetch("/api/nothing")')),
            (MAIN_FILE, INCLUDE, f"{INCLUDE}from vendor import build\n\napp.include_router(build())\n"),
            calls=[("unproven", "GET", "/api/nothing")],
        ),
        _case(
            "include that cannot be read replaces the router",
            (MAIN_FILE, INCLUDE, 'from vendor import build\n\napp.include_router(build(), prefix="/api")\n'),
            calls=[("unproven", "GET", "/api/items/{id}"), ("unproven", "POST", "/api/items")],
        ),
        _case(
            "include now under a condition",
            (MAIN_FILE, INCLUDE, CONDITIONAL),
            calls=[("unproven", "GET", "/api/items/{id}"), ("unproven", "POST", "/api/items")],
        ),
        _case(
            "include under a condition already",
            (ITEMS_FILE, "return 1", "return 2"),
            before=((MAIN_FILE, INCLUDE, CONDITIONAL),),
        ),
        _case(
            "route lost beside a literal sibling",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            before=((ITEMS_FILE, ITEMS + SIBLING),),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "literal route lost to a parameter route",
            (ITEMS_FILE, SIBLING, ""),
            before=(
                (ITEMS_FILE, READ_ROUTE, f"{SIBLING.lstrip()}\n\n{READ_ROUTE}"),
                (API_FILE, _more('fetch("/api/items/export")')),
            ),
            calls=[("unproven", "GET", "/api/items/export")],
        ),
        _case(
            "route lost to a catch-all under a prefix",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            before=((MAIN_FILE, MAIN + CATCH_ALL.replace('"/{', '"/api/{')),),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "router moved behind a gap the base had",
            (MAIN_FILE, INCLUDE, ""),
            (MAIN_FILE, 'install(app, ["svc.users"])', 'install(app, ["svc.users", "svc.items"])'),
            before=((MAIN_FILE, MAIN + INSTALL),),
            calls=[("unproven", "GET", "/api/items/{id}"), ("unproven", "POST", "/api/items")],
        ),
        _case(
            "route dropped beside a gap the base had",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            before=((MAIN_FILE, MAIN + INSTALL),),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "new call the frontend serves from a route file",
            ("frontend/app/api/session/route.ts", "export const GET = () => new Response();\n"),
            (API_FILE, _more('fetch("/api/session")')),
            calls=[("unproven", "GET", "/api/session")],
        ),
        _case(
            "new call the frontend serves from a public file",
            ("frontend/public/config.json", "{}\n"),
            (API_FILE, _more('fetch("/config.json")')),
            calls=[("unproven", "GET", "/config.json")],
        ),
        _case(
            "old call the base could not read",
            (ITEMS_FILE, "return 1", "return 2"),
            before=(("frontend/.gitignore", "generated.ts\n"), (API_FILE, GENERATED)),
        ),
        _case(
            "parameter route split into literal routes",
            (ITEMS_FILE, READ_HANDLER, SPLIT),
            calls=[("unproven", "GET", "/api/items/{id}")],
        ),
        _case(
            "file with a request the base could not read renamed",
            (API_FILE, None),
            ("frontend/src/usage.ts", GENERATED),
            GENERATED_URL,
            before=GENERATED_BASE,
            calls=[("unproven", "GET", "/api/legacy")],
        ),
        _case(
            "request the base could not read moved to another file",
            (API_FILE, API.replace('return fetch("/api/never");', "return null;")),
            ("frontend/src/other.ts", GENERATED),
            GENERATED_URL,
            before=(*GENERATED_BASE, ("frontend/src/other.ts", "export const other = 1;\n")),
            calls=[("unproven", "GET", "/api/legacy")],
        ),
        _case(
            "router moved into a list the unread call is given",
            (MAIN_FILE, INCLUDE, ""),
            (MAIN_FILE, '["svc.users"]', '["svc.users", "svc.items"]'),
            before=((MAIN_FILE, MAIN + LISTED),),
            calls=UNPROVEN_BOTH,
        ),
        _case(
            "router moved into an imported list the unread call is given",
            (MAIN_FILE, INCLUDE, ""),
            ("backend/svc/modules.py", 'MODULES = ["svc.users"]\nMODULES.append("svc.items")\n'),
            before=((MAIN_FILE, MAIN + IMPORTED), ("backend/svc/modules.py", 'MODULES = ["svc.users"]\n')),
            calls=UNPROVEN_BOTH,
        ),
        _case(
            "router's handler moved into a file outside the package",
            (ITEMS_FILE, READ_HANDLER, ""),
            ("backend/shared/routes.py", READ_HANDLER),
            before=((MAIN_FILE, MAIN + LISTED), ("backend/shared/routes.py", "router = None\n")),
            calls=[("unproven", "GET", "/api/items/{id}")],
        ),
        _case(
            "handler the other file held before it parsed",
            (ITEMS_FILE, READ_HANDLER, ""),
            ("backend/shared/routes.py", READ_HANDLER),
            before=((MAIN_FILE, MAIN + LISTED), ("backend/shared/routes.py", READ_HANDLER + "def broken(:\n")),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "another service's handler of the same name at parameters alone",
            ("backend/svc/users.py", USERS.replace(READ_USER, "")),
            ("backend/billing/app.py", READ_USER.replace("user_id", "invoice_id")),
            before=(
                (MAIN_FILE, MAIN + LISTED + INCLUDE_USERS),
                ("backend/svc/users.py", USERS),
                ("backend/billing/app.py", "router = None\n"),
                (API_FILE, _more("fetch(`/api/users/${name}`)")),
            ),
            code=1,
            calls=[("lost", "GET", "/api/users/{name}")],
        ),
        _case(
            "include dropped beside an unread call with an unchanged list",
            (MAIN_FILE, INCLUDE, ""),
            before=((MAIN_FILE, MAIN + LISTED),),
            code=1,
            calls=[LOST_READ, LOST_CREATE],
        ),
        _case(
            "include dropped in a factory app with an unread call",
            (MAIN_FILE, '    app.include_router(router, prefix="/api")\n', ""),
            before=((MAIN_FILE, FACTORY),),
            code=1,
            calls=[LOST_READ, LOST_CREATE],
        ),
        *[
            _case(
                f"include dropped beside an unread call while {name} names the module",
                (MAIN_FILE, '    app.include_router(router, prefix="/api")\n', ""),
                (file, text),
                before=((MAIN_FILE, FACTORY),),
                code=1,
                calls=[LOST_READ, LOST_CREATE],
            )
            for name, file, text in (
                ("a query key", "frontend/src/keys.ts", 'export const KEY = ["items", 1];\n'),
                ("a test import", "backend/tests/test_items.py", "from svc.items import create_item\n"),
                ("a changelog", "CHANGELOG.md", "- items\n"),
                ("a translation", "frontend/public/en.json", '{"items": "Items"}\n'),
                ("a backend import", "backend/svc/extra.py", "from svc.items import create_item\n"),
                ("a table name", "backend/svc/models.py", '__tablename__ = "items"\n'),
            )
        ],
        _case(
            "route renamed beside an unread call and a list that names the module",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            ("backend/svc/names.py", 'TABLES = ["items"]\n'),
            before=((MAIN_FILE, MAIN + INSTALL),),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "router moved where an unread call may look",
            (ITEMS_FILE, None),
            ("backend/svc/plugins/__init__.py", ""),
            ("backend/svc/plugins/items.py", ITEMS),
            (MAIN_FILE, f"from svc.items import router\n\napp = FastAPI()\n{INCLUDE}", "app = FastAPI()\n"),
            before=((MAIN_FILE, MAIN + AUTOLOAD),),
            calls=UNPROVEN_BOTH,
        ),
        _case(
            "new call beside a same-named file under src/app",
            ("frontend/src/app/api/nothing.ts", 'export const go = () => fetch("/api/nothing");\n'),
            code=1,
            calls=[("new", "GET", "/api/nothing")],
        ),
        _case(
            "new call a frontend catch-all handler serves",
            ("frontend/app/(site)/api/auth/[...all]/route.ts", HANDLER),
            (API_FILE, _more('fetch("/api/auth/session")')),
            calls=[("unproven", "GET", "/api/auth/session")],
        ),
        _case(
            "new call beside a catch-all page",
            (API_FILE, _more('fetch("/api/nothing")')),
            before=(("frontend/app/[[...slug]]/page.tsx", "export default () => null;\n"),),
            code=1,
            calls=[("new", "GET", "/api/nothing")],
        ),
        _case(
            "route moved to a frontend handler",
            (ITEMS_FILE, READ_HANDLER, ""),
            ("frontend/app/api/items/[id]/route.ts", HANDLER),
            calls=[("unproven", "GET", "/api/items/{id}")],
        ),
        _case(
            "route lost behind a proxy the frontend had",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            before=(("frontend/app/api/[...path]/route.ts", HANDLER),),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "route lost to a catch-all the base had",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            before=((MAIN_FILE, MAIN + CATCH_ALL),),
            code=1,
            calls=[LOST_READ],
        ),
        _case(
            "route replaced by a new catch-all",
            (ITEMS_FILE, READ_ROUTE, MOVED_ROUTE),
            (MAIN_FILE, MAIN + CATCH_ALL),
            calls=[("unproven", "GET", "/api/items/{id}")],
        ),
        _case(
            "new call only a catch-all takes",
            (API_FILE, _more('fetch("/api/nothing")')),
            before=((MAIN_FILE, MAIN + CATCH_ALL),),
            calls=[("unproven", "GET", "/api/nothing")],
        ),
        _case(
            "call a catch-all took already",
            (ITEMS_FILE, "return 1", "return 2"),
            before=((MAIN_FILE, MAIN + CATCH_ALL),),
        ),
    ],
)
def test_what_fails_and_what_is_only_named(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    before: tuple[Edit, ...],
    change: tuple[Edit, ...],
    code: int,
    calls: Calls,
) -> None:
    if before:
        _apply(repo, before)
        _commit(repo, "before")
    _apply(repo, change)
    assert _calls(repo, capsys) == (code, calls)


def test_a_request_the_analysis_cannot_read_is_named(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(repo, API_FILE, "return fetch(`/api/items/${id}`);", "return fetch(window.name);")
    code, out = _check(repo, capsys)
    assert code == 0
    assert "not checked: the frontend requests in 1 place that could not be read" in out


def test_a_removed_route_fails_and_names_what_served_the_call(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(repo, "backend/svc/items.py", READ_ROUTE, '@router.get("/things/{item_id}")')
    code, out = _check(repo, capsys)
    assert code == 1
    assert "1 frontend call left with no backend route" in out
    assert "lost GET /api/items/{id}  frontend/src/api.ts:2 (read)  was served by backend/svc/items.py:" in out


def test_an_include_dropped_by_a_merge_fails_every_call_under_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _edit(repo, "backend/svc/main.py", 'app.include_router(router, prefix="/api")\n', "")
    _commit(repo, "merge")
    code, calls = _calls(repo, capsys, "--base", base)
    assert (code, calls) == (1, [("lost", "GET", "/api/items/{id}"), ("lost", "POST", "/api/items")])


def test_a_new_call_without_a_route_fails_and_says_which_method_is_served(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit(
        repo,
        "frontend/src/api.ts",
        "export function missing",
        'export const drop = () => fetch("/api/items", { method: "DELETE" });\n\nexport function missing',
    )
    code, out = _check(repo, capsys)
    assert code == 1
    assert "new  DELETE /api/items" in out
    assert "no backend route; the path is served for POST" in out


def test_an_accepted_call_passes_and_an_entry_that_accepts_nothing_is_named(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit(repo, "backend/svc/items.py", READ_ROUTE, '@router.get("/things/{item_id}")')
    accept = (
        '\n[[route_check.ignore]]\nmethod = "get"\npath = "/api/items/{anything}"\nreason = "a proxy serves it"\n'
        '\n[[route_check.ignore]]\nmethod = "GET"\npath = "/api/gone"\nreason = "old"\n'
    )
    _put(repo, ".stack-intel/config.toml", CONFIG + accept)
    code, out = _check(repo, capsys)
    assert code == 0
    assert "/api/gone accepts no call without a route; remove it" in out
    assert "/api/items" not in out


def test_without_a_client_entry_it_is_off_in_one_line(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, ".stack-intel/config.toml", CONFIG.partition("[frontend]")[0])
    assert _check(repo, capsys) == (0, "route-check: off: .stack-intel/config.toml has no [[frontend.clients]] entry\n")


def test_a_change_that_cannot_matter_is_not_analyzed(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(route_check, "_base_of", pytest.fail)
    _put(repo, "README.md", "words\n")
    code, out = _check(repo, capsys)
    assert code == 0
    assert out.startswith("route-check: no call lost")


def test_a_check_that_lost_nothing_says_what_it_compared(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _check(repo, capsys)
    assert code == 0
    assert out.startswith("route-check: no call lost: nothing a route or a call is read from differs from ")
    _edit(repo, API_FILE, "export function missing", "export const extra = 1;\n\nexport function missing")
    code, out = _check(repo, capsys)
    assert code == 0
    assert "frontend calls compared with " in out
    assert out.rstrip().endswith("none lost")


def test_an_accepted_call_is_not_counted_as_kept(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ignore = '\n[[route_check.ignore]]\nmethod = "GET"\npath = "/api/items/{id}"\nreason = "gone on purpose"\n'
    _put(repo, ".stack-intel/config.toml", CONFIG + ignore)
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    code, out = _check(repo, capsys)
    assert code == 0
    assert "none newly lost (1 call without a route not counted" in out


def test_pushed_compares_with_the_remote_s_default_branch(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["route-check", "--repo-root", str(repo), "--pushed"]) == 0
    assert "no remote branch to compare the push with" in capsys.readouterr().err
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _edit(repo, "backend/svc/items.py", READ_ROUTE, '@router.get("/things/{item_id}")')
    _commit(repo, "unpushed")
    assert _calls(repo, capsys, "--pushed") == (1, [("lost", "GET", "/api/items/{id}")])


def test_pushed_says_that_git_could_not_compare_with_the_remote_branches(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    (repo / ".git" / "refs" / "remotes" / "origin" / "lost").write_text(f"{'1' * 40}\n", encoding="utf-8")
    assert cli.main(["route-check", "--repo-root", str(repo), "--pushed"]) == 0
    said = "git rev-list failed, so what the remote branches hold of HEAD is unknown"
    assert f"route-check: not checked: {said}" in capsys.readouterr().err


def test_pushed_reads_the_commit_being_pushed_not_the_work_tree(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _edit(repo, "backend/svc/items.py", READ_ROUTE, '@router.get("/things/{item_id}")')
    assert cli.main(["route-check", "--repo-root", str(repo), "--pushed"]) == 0
    assert "not the uncommitted changes" in capsys.readouterr().err
    _commit(repo, "broken")
    _edit(repo, "backend/svc/items.py", '@router.get("/things/{item_id}")', READ_ROUTE)
    assert _calls(repo, capsys, "--pushed") == (1, [("lost", "GET", "/api/items/{id}")])


def _push_a_base_then_commit_a_lost_call(repo: Path, tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    _commit(repo, "broken")


ACCEPTS_IT = '\n[[route_check.ignore]]\nmethod = "GET"\npath = "/api/items/{id}"\nreason = "not committed"\n'
CONFIG_FILE = ".stack-intel/config.toml"


@pytest.mark.parametrize("given", [None, "relative", "absolute", "outside"])
def test_pushed_takes_the_config_of_the_commit_unless_it_is_outside_the_repository(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, given: str | None
) -> None:
    _push_a_base_then_commit_a_lost_call(repo, tmp_path)
    # Read for the analysis, this finds no call; read for what to accept, it passes the lost one.
    _put(repo, CONFIG_FILE, CONFIG.replace('name = "fetch"', 'name = "apiFetch"') + ACCEPTS_IT)
    monkeypatch.chdir(repo)
    outside = tmp_path / "outside.toml"
    outside.write_text(CONFIG, encoding="utf-8")
    named = {None: None, "relative": CONFIG_FILE, "absolute": str(repo / CONFIG_FILE), "outside": str(outside)}[given]
    args = [] if named is None else ["--config", named]
    code, out = _check(repo, capsys, "--pushed", *args)
    assert code == 1
    assert f"to {named or CONFIG_FILE}." in out


def test_pushed_asks_a_version_manager_where_its_ignored_pin_is(
    repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    typescript_toolchain: ts_bridge.Toolchain,
) -> None:
    shims = tmp_path / "shims"
    node = shims / "node"
    _put(
        shims,
        "node",
        f"""\
#!/bin/sh
dir=$PWD
while [ "$dir" != / ]; do
    [ -f "$dir/pinned-node" ] && exec "{typescript_toolchain.runtime}" "$@"
    dir=${{dir%/*}}
    dir=${{dir:-/}}
done
exit 1
""",
    )
    node.chmod(0o755)
    _put(repo, ".gitignore", "pinned-node\n")
    _commit(repo, "ignores the pin")
    _push_a_base_then_commit_a_lost_call(repo, tmp_path)
    _put(repo, "pinned-node", "")
    _put(repo, "notes.txt", "not committed\n")
    monkeypatch.delenv(ts_bridge.NODE_ENV, raising=False)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    assert _calls(repo, capsys, "--pushed") == (1, [LOST_READ])


def test_a_base_that_cannot_be_read_is_a_usage_error(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["route-check", "--repo-root", str(repo), "--base", "nowhere"]) == 2
    assert "fetch-depth: 0" in capsys.readouterr().err


def test_a_call_the_base_could_not_read_is_not_new(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "frontend/.gitignore", "generated.ts\n")
    _put(repo, API_FILE, GENERATED)
    _commit(repo, "reads a generated constant")
    _put(repo, "frontend/src/generated.ts", 'export const OLD = "/api/legacy";\n')
    _edit(repo, ITEMS_FILE, "return 1", "return 2")
    assert _calls(repo, capsys) == (0, [("unproven", "GET", "/api/legacy")])
    _put(repo, "frontend/src/other.ts", "export const other = 1;\n")
    assert _calls(repo, capsys) == (0, [("unproven", "GET", "/api/legacy")])


def test_run_from_a_git_hook_it_leaves_the_repository_alone(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    _commit(repo, "moved")
    base = _git(repo, "rev-parse", "HEAD~1")
    index, config = _git(repo, "ls-files", "-s"), (repo / ".git" / "config").read_bytes()
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "index"))
    assert _calls(repo, capsys, "--base", base) == (1, [LOST_READ])
    assert os.environ["GIT_DIR"] == str(repo / ".git")
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert (_git(repo, "ls-files", "-s"), (repo / ".git" / "config").read_bytes()) == (index, config)


def test_a_project_in_a_subfolder_is_compared(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = repo / "apps" / "one"
    project.mkdir(parents=True)
    for name in (".stack-intel", "backend", "frontend"):
        (repo / name).rename(project / name)
    _commit(repo, "moved under apps/one")
    _edit(project, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    assert _calls(project, capsys) == (1, [LOST_READ])


def _below(repo: Path) -> Path:
    project = repo / "apps" / "one"
    project.mkdir(parents=True)
    for name in (".stack-intel", "backend", "frontend"):
        (repo / name).rename(project / name)
    return project


def test_a_config_file_above_a_subfolder_project_is_a_change(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _below(repo)
    _put(repo, "tsconfig.base.json", '{"compilerOptions": {}}\n')
    _put(project, "frontend/tsconfig.json", '{"extends": "../../../tsconfig.base.json"}\n')
    _commit(repo, "moved under apps/one")
    _put(repo, "tsconfig.base.json", '{"compilerOptions": {"strict": true}}\n')
    code, out = _check(project, capsys)
    assert code == 0
    assert "frontend calls compared with " in out


def test_a_sibling_project_s_lines_reach_no_mount(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _below(repo)
    _put(project, MAIN_FILE, MAIN + INSTALL)
    _put(repo, MAIN_FILE, "")
    _commit(repo, "a project at the top and one below")
    _edit(project, MAIN_FILE, INCLUDE, "")
    _put(repo, MAIN_FILE, 'install(app, ["svc.items"])\n')
    assert _calls(project, capsys) == (1, [LOST_READ, LOST_CREATE])


def test_a_moved_submodule_leaves_the_base_unread(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = git_init(tmp_path / "library")
    for name in ("__init__.py", "main.py", "items.py"):
        _put(library, f"svc/{name}", (repo / "backend" / "svc" / name).read_text(encoding="utf-8"))
    _commit(library)
    _git(repo, "rm", "-rq", "backend")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "backend")
    _commit(repo, "backend as a submodule")
    _edit(repo / "backend", "svc/items.py", READ_ROUTE, MOVED_ROUTE)
    _commit(repo / "backend", "moved")
    assert _calls(repo, capsys) == (0, [("unproven", "GET", "/api/items/{id}"), ("unproven", "GET", "/api/never")])


def _submodule(repo: Path, at: str, library: Path) -> None:
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), at)


def test_a_call_in_a_submodule_is_not_new(repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    library = git_init(tmp_path / "library")
    _put(library, "legacy.ts", 'export const legacy = () => fetch("/api/legacy");\n')
    _commit(library)
    _submodule(repo, "frontend/lib", library)
    _commit(repo, "a submodule")
    _put(repo, "frontend/src/other.ts", "export const other = 1;\n")
    assert _calls(repo, capsys) == (0, [("unproven", "GET", "/api/legacy")])


def test_an_unrelated_submodule_does_not_hide_a_lost_route(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = git_init(tmp_path / "library")
    _put(library, "theme.css", "a {}\n")
    _commit(library)
    _submodule(repo, "theme", library)
    _commit(repo, "a theme")
    _put(repo / "theme", "theme.css", "b {}\n")
    _commit(repo / "theme", "restyled")
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    assert _calls(repo, capsys) == (1, [LOST_READ])


def test_pushed_leaves_out_what_a_merged_branch_already_broke(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "checkout", "-q", "-b", "topic")
    for number in (1, 2):
        _put(repo, f"backend/svc/own{number}.py", "OWN = 1\n")
        _commit(repo, f"own {number}")
    _git(repo, "push", "-q", "origin", "topic")
    _git(repo, "checkout", "-q", "-b", "theirs", "HEAD~2")
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    _commit(repo, "broken on main")
    _git(repo, "push", "-q", "origin", "theirs:main")
    _git(repo, "checkout", "-q", "topic")
    _git(repo, "merge", "-q", "--no-edit", "theirs")
    assert _calls(repo, capsys, "--pushed") == (0, [])
    code, out = _check(repo, capsys, "--pushed")
    assert (code, "none lost" in out) == (0, False), out
    assert "none newly lost (" in out
    _edit(repo, ITEMS_FILE, '@router.post("/items")', '@router.put("/items")')
    _commit(repo, "broken here")
    assert _calls(repo, capsys, "--pushed") == (1, [LOST_CREATE])


@pytest.mark.parametrize("setting", ["diff.noprefix", "diff.mnemonicPrefix"])
def test_the_user_s_diff_settings_do_not_hide_an_added_name(
    repo: Path, capsys: pytest.CaptureFixture[str], setting: str
) -> None:
    _put(repo, MAIN_FILE, MAIN + LISTED)
    _commit(repo, "a list")
    _git(repo, "config", setting, "true")
    _edit(repo, MAIN_FILE, INCLUDE, "")
    _edit(repo, MAIN_FILE, '["svc.users"]', '["svc.users", "svc.items"]')
    assert _calls(repo, capsys) == (0, UNPROVEN_BOTH)


def test_pushed_fails_what_a_merge_of_an_older_side_dropped(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The call had no route where the branch forked, main then served it, and the merge dropped it."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "checkout", "-q", "-b", "topic")
    _put(repo, "backend/svc/own.py", "OWN = 1\n")
    _commit(repo, "own")
    _git(repo, "push", "-q", "origin", "topic")
    _git(repo, "checkout", "-q", "-b", "theirs", "HEAD~1")
    _edit(
        repo,
        ITEMS_FILE,
        "def create_item():",
        'def create_item():\n    return 2\n\n\n@router.get("/never")\ndef never():',
    )
    _commit(repo, "serves it")
    _git(repo, "push", "-q", "origin", "theirs:main")
    _git(repo, "checkout", "-q", "topic")
    _git(repo, "merge", "-q", "--no-edit", "--no-commit", "theirs")
    _edit(repo, ITEMS_FILE, '@router.get("/never")', '@router.get("/gone")')
    _commit(repo, "merge")
    assert _calls(repo, capsys, "--pushed") == (1, [("lost", "GET", "/api/never")])


@pytest.mark.os_dependent
def test_a_linked_directory_does_not_hide_a_lost_route(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "docs/readme.md", "x\n")
    _commit(repo, "docs")
    (repo / "skills").symlink_to("docs", target_is_directory=True)
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    assert _calls(repo, capsys) == (1, [LOST_READ])


@pytest.mark.os_dependent
def test_a_workspace_package_is_read_from_the_base(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shared = "frontend/packages/shared/index.ts"
    _put(repo, shared, 'export const LEGACY = "/api/never";\n')
    _put(repo, "frontend/.gitignore", "node_modules\n")
    _put(repo, API_FILE, 'import { LEGACY } from "@org/shared";\n' + API.replace('"/api/never"', "LEGACY"))
    link = repo / "frontend" / "node_modules" / "@org" / "shared"
    link.parent.mkdir(parents=True)
    link.symlink_to(Path("../../packages/shared"), target_is_directory=True)
    _commit(repo, "a workspace package")
    _put(repo, "frontend/src/other.ts", "export const other = 1;\n")
    _edit(repo, ITEMS_FILE, "return 1", "return 2")
    assert _calls(repo, capsys) == (0, [])
    _edit(repo, shared, "/api/never", "/api/nothing")
    assert _calls(repo, capsys) == (1, [("new", "GET", "/api/nothing")])


def test_a_clone_that_lacks_the_base_s_files_fails_nothing(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit(repo, API_FILE, "export function missing", "export const extra = 1;\n\nexport function missing")
    _commit(repo, "second")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", f"file://{repo}", str(clone)], check=True)
    code, out = _check(clone, capsys, "--base", "HEAD~1")
    assert code == 0
    assert "the base could not be read: this clone lacks 1 of its files" in out


@pytest.mark.parametrize("cannot", ["app", "toolchain"])
def test_a_side_that_cannot_be_analyzed_is_not_passed(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cannot: str
) -> None:
    if cannot == "app":
        _edit(repo, ".stack-intel/config.toml", '"svc.main:app"', '"svc.main:create_app()"')
        _commit(repo, "factory")
        said = "unbound"
    else:
        monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(tmp_path / "no-typescript"))
        said = "frontend"
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    code = cli.main(["route-check", "--repo-root", str(repo)])
    captured = capsys.readouterr()
    assert (code, captured.out) == (2, "")
    assert "route-check: could not run" in captured.err
    assert said in captured.err
    assert "Fix: " in captured.err
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit(repo, "moved, not pushed")
    # A push waits for no tool the machine lacks; a fault of the repository still stops it.
    assert cli.main(["route-check", "--repo-root", str(repo), "--pushed"]) == (2 if cannot == "app" else 0)
    assert ("could not run" if cannot == "app" else "not checked") in capsys.readouterr().err


def _scans(monkeypatch: pytest.MonkeyPatch) -> list[tuple[bool, str]]:
    """Each frontend scan from here on: whether of the work tree, and whether the helper ran for it."""
    seen: list[tuple[bool, str]] = []
    real = route_map.scan_frontend

    def spy(root: Path, *args: Any, **kwargs: Any) -> Any:
        scan = real(root, *args, **kwargs)
        work_tree = not root.name.startswith("stack-intel-base-")
        # A kept scan carries no timings.
        assert isinstance(scan, route_map.FrontendScan)
        seen.append((work_tree, "read" if scan.timings_ms else "kept"))
        return scan

    monkeypatch.setattr(route_map, "scan_frontend", spy)
    return seen


@pytest.mark.usefixtures("kept_toolchain")
def test_a_backend_change_reads_the_frontend_once(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    scans = _scans(monkeypatch)
    assert _calls(repo, capsys) == (1, [LOST_READ])
    assert scans == [(True, "read")]
    assert _calls(repo, capsys) == (1, [LOST_READ])
    assert scans == [(True, "read"), (True, "kept")]


@pytest.mark.usefixtures("kept_toolchain")
def test_the_base_takes_the_reading_made_before_a_frontend_edit(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "frontend/src/base.ts", 'export const BASE = "/api/items";\n')
    _put(
        repo, "frontend/src/one.ts", 'import { BASE } from "./base";\n\nexport const one = () => fetch(`${BASE}/1`);\n'
    )
    _put(repo, ".gitignore", "node_modules\n")
    _put(repo, "node_modules/lib/index.d.ts", "export declare const A: string;\n")
    _put(repo, "frontend/src/use.ts", 'import { A } from "lib";\n\nexport const used = A;\n')
    _commit(repo, "a constant another file reads")
    _edit(repo, ITEMS_FILE, "return 1", "return 2")
    scans = _scans(monkeypatch)
    assert _calls(repo, capsys) == (0, [])
    _edit(repo, "frontend/src/base.ts", "/api/items", "/api/item")
    assert _calls(repo, capsys) == (1, [("new", "GET", "/api/item/1")])
    assert scans == [(True, "read"), (True, "read"), (False, "kept")]


def _one(imports: str, url: str) -> str:
    return f"{imports}\n\nexport const one = () => fetch({url});\n"


FROM_GENERATED = 'import { ITEM } from "./generated";'
ITEM_URL = 'export const ITEM = "/api/items/1";\n'


@pytest.mark.parametrize("edits_the_frontend", [False, True], ids=["backend-only", "with-a-frontend-edit"])
@pytest.mark.parametrize(
    ("generated", "one", "expected"),
    [
        pytest.param(ITEM_URL, _one(FROM_GENERATED, "ITEM"), "unproven", id="the-path-is-generated"),
        pytest.param(
            'export const BASE = "/api/items";\n',
            _one('import { BASE } from "./generated";', "`${BASE}/1`"),
            "unproven",
            id="the-prefix-is-generated",
        ),
        pytest.param(
            'export { ITEM } from "./paths";\n',
            _one(FROM_GENERATED, "ITEM"),
            "lost",
            id="passed-on-from-a-tracked-file",
        ),
        pytest.param(
            'export type Paths = "/api/items/1";\n',
            _one('import { ITEM } from "./paths";\nimport type { Paths } from "./generated";', "ITEM as Paths"),
            "lost",
            id="types-of-the-same-paths-beside-it",
        ),
    ],
)
def test_a_call_through_a_file_git_does_not_show_is_lost_only_when_the_path_is_tracked(
    repo: Path, capsys: pytest.CaptureFixture[str], generated: str, one: str, expected: str, edits_the_frontend: bool
) -> None:
    _put(repo, "frontend/.gitignore", "generated.ts\n")
    _put(repo, "frontend/src/paths.ts", ITEM_URL)
    _put(repo, "frontend/src/one.ts", one)
    _put(repo, "frontend/src/generated.ts", generated)
    _commit(repo, "a call through a generated module")
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    if edits_the_frontend:
        _put(repo, "frontend/src/other.ts", "export const other = 1;\n")
    _, out = _check(repo, capsys, "--json")
    found = {(call["file"], call["cls"]) for call in json.loads(out)["calls"]}
    # A base read for itself lacks the ignored module, so what only passes through it is not read there.
    if edits_the_frontend and "./generated" in one and "export {" in generated:
        expected = "unproven"

    assert ("frontend/src/one.ts", expected) in found


def test_an_ignored_file_without_the_path_costs_no_second_reading(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "frontend/.gitignore", "env.d.ts\n")
    _put(repo, "frontend/src/env.d.ts", "declare const BUILD: string;\n")
    _commit(repo, "an ignored declaration")
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    scans = _scans(monkeypatch)

    assert _calls(repo, capsys) == (1, [LOST_READ])
    assert scans == [(True, "read")]


@pytest.mark.parametrize(
    ("generated", "one"),
    [
        pytest.param(
            'export const RES = "items";\n',
            _one('import { RES } from "./generated";', "`/api/${RES}/1`"),
            id="a-name",
        ),
        pytest.param(
            'export const M = "get";\n',
            _one('import { M } from "./generated";', '"/api/items/1", { method: M }'),
            id="the-method",
        ),
    ],
)
def test_a_part_of_a_call_that_is_generated_is_not_proven_lost(
    repo: Path, capsys: pytest.CaptureFixture[str], generated: str, one: str
) -> None:
    _put(repo, "frontend/.gitignore", "generated.ts\n")
    _put(repo, "frontend/src/one.ts", one)
    _put(repo, "frontend/src/generated.ts", generated)
    _commit(repo, "a part of a call is generated")
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)
    _, out = _check(repo, capsys, "--json")

    assert ("frontend/src/one.ts", "unproven") in {(call["file"], call["cls"]) for call in json.loads(out)["calls"]}


def test_a_client_generated_between_two_renames_is_not_silent(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "frontend/.gitignore", "generated.ts\n")
    _put(repo, "frontend/src/one.ts", _one(FROM_GENERATED, "ITEM"))
    _put(repo, "frontend/src/generated.ts", ITEM_URL)
    _commit(repo, "a generated client")
    _put(repo, "frontend/src/generated.ts", 'export const ITEM = "/api/thing/1";\n')
    _edit(repo, ITEMS_FILE, READ_ROUTE, MOVED_ROUTE)

    assert ("unproven", "GET", "/api/thing/1") in _calls(repo, capsys)[1]


def test_an_ignored_client_s_call_that_gained_its_route_is_not_said(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "frontend/.gitignore", "generated.ts\n")
    _put(repo, "frontend/src/one.ts", _one(FROM_GENERATED, "ITEM"))
    _put(repo, "frontend/src/generated.ts", 'export const ITEM = "/api/files/latest";\n')
    _commit(repo, "a generated client ahead of its route")
    _put(
        repo,
        ITEMS_FILE,
        f'{ITEMS}\n\n@router.get("/files/{{name}}")\ndef read_file(name: str):\n    return name\n',
    )

    assert _calls(repo, capsys) == (0, [])


@pytest.mark.os_dependent
def test_a_repointed_link_is_a_frontend_change(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "frontend/src/v1/paths.ts", ITEM_URL)
    _put(repo, "frontend/src/v2/paths.ts", 'export const ITEM = "/api/item";\n')
    link = repo / "frontend" / "src" / "paths"
    link.symlink_to("v1", target_is_directory=True)
    _put(repo, "frontend/src/one.ts", _one('import { ITEM } from "./paths/paths";', "ITEM"))
    _commit(repo, "a call through a linked directory")
    link.unlink()
    link.symlink_to("v2", target_is_directory=True)

    assert _calls(repo, capsys) == (1, [("new", "GET", "/api/item")])


BARREL = {
    "frontend/src/client.ts": 'export const api = { get: (url: string) => fetch(url) };\nexport const made = () => api.get("/api/items/1");\n',
    "frontend/src/index.ts": 'export { api as http } from "./client";\n',
    "frontend/src/T.ts": 'import { http } from "./index";\n\nexport const t = () => http.get("/api/never");\n',
}
BASE_VALUE = {
    "frontend/src/base.ts": 'export const BASE = "/api/item";\nexport const made = () => fetch("/api/items", { method: "POST" });\n',
    "frontend/src/one.ts": 'import { BASE } from "./base";\n\nexport const one = () => fetch(BASE);\n',
}


@pytest.mark.parametrize(
    ("config", "files", "rel", "old", "new", "added"),
    [
        (
            CONFIG.replace("url_arg = 0\ninit_arg = 1\n", "").replace(
                'kind = "global"\nname = "fetch"',
                'kind = "instance"\nmodule = "frontend/src/client.ts"\nexport = "api"',
            ),
            BARREL,
            "frontend/src/T.ts",
            "export const t",
            "export const u",
            None,
        ),
        (
            CONFIG,
            BASE_VALUE,
            "frontend/src/base.ts",
            '"/api/item"',
            '"/api/items/1"',
            'export const two = () => fetch("/api/item");\n',
        ),
    ],
    ids=["client-through-a-barrel", "a-value-corrected-and-used-anew"],
)
def test_a_call_the_base_had_without_a_route_is_never_new(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    config: str,
    files: dict[str, str],
    rel: str,
    old: str,
    new: str,
    added: str | None,
) -> None:
    _put(repo, ".stack-intel/config.toml", config)
    for path, text in files.items():
        _put(repo, path, text)
    _commit(repo, "a call without a route")
    _edit(repo, rel, old, new)
    if added is not None:
        _put(repo, "frontend/src/two.ts", added)
    assert _calls(repo, capsys) == (0, [])


SUFFIXES = '{"compilerOptions": {"moduleSuffixes": [".native", ""]}}\n'


@pytest.mark.parametrize(
    ("extended", "above"),
    [
        ("../../../config/tsconfig.base.json", {"config/tsconfig.base.json": SUFFIXES}),
        ("shared-config/base.json", {"node_modules/shared-config/base.json": SUFFIXES, ".gitignore": "node_modules\n"}),
    ],
    ids=["a-file", "an-installed-package"],
)
def test_the_base_of_a_subfolder_project_reads_the_config_it_extends(
    repo: Path, capsys: pytest.CaptureFixture[str], extended: str, above: dict[str, str]
) -> None:
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    for rel, text in above.items():
        _put(repo, rel, text)
    _put(project, "frontend/tsconfig.json", json.dumps({"extends": extended}))
    _put(project, "frontend/src/client.native.ts", 'export const TARGET = "/api/gone";\n')
    _put(project, "frontend/src/client.ts", 'export const TARGET = "/api/items";\n')
    _put(
        project,
        "frontend/src/gone.ts",
        'import { TARGET } from "./client";\n\nexport const gone = () => fetch(TARGET, { method: "POST" });\n',
    )
    _commit(repo, "moved under apps/one")
    _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
    code, out = _check(project, capsys)
    assert code == 0, out
    assert "none lost" in out


def _target_call(project: Path, imported: str) -> None:
    _put(project, "frontend/src/client.native.ts", 'export const TARGET = "/api/gone";\n')
    _put(project, "frontend/src/client.ts", 'export const TARGET = "/api/items";\n')
    _put(
        project,
        "frontend/src/gone.ts",
        f'import {{ TARGET }} from "{imported}";\n\nexport const gone = () => fetch(TARGET, {{ method: "POST" }});\n',
    )


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("at", "before", "imported", "code"),
    [
        (".", SUFFIXES, "./client", 0),
        ("apps/one/frontend", SUFFIXES, "./client", 0),
        (".", "{}\n", "./client", 1),
        (".", SUFFIXES, "@acme/shared", 0),
        ("apps/one/frontend", SUFFIXES, "@acme/shared", 0),
    ],
    ids=[
        "a-config-linked-at-the-top",
        "a-config-linked-in-the-project",
        "a-config-that-moves-a-call",
        "a-source-linked-at-the-top",
        "a-source-linked-in-the-project",
    ],
)
def test_the_base_of_a_subfolder_project_reads_a_workspace_package_as_it_was(
    repo: Path, capsys: pytest.CaptureFixture[str], at: str, before: str, imported: str, code: int
) -> None:
    """``packages/shared``, linked as ``@acme/shared`` from the ``node_modules`` of the folder ``at``."""
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    package = repo / "packages" / "shared"
    _put(package, "base.json", before)
    _put(package, "index.ts", 'export const TARGET = "/api/gone";\n')
    _put(repo, ".gitignore", "node_modules\n")
    scope = repo / at / "node_modules" / "@acme"
    scope.mkdir(parents=True)
    (scope / "shared").symlink_to(os.path.relpath(package, scope), target_is_directory=True)
    _put(project, "frontend/tsconfig.json", '{"extends": "@acme/shared/base.json"}\n')
    _target_call(project, imported)
    _commit(repo, "moved under apps/one")
    _put(package, "base.json", SUFFIXES)
    _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
    found, out = _check(project, capsys)
    assert (found, "/api/gone" in out) == (code, bool(code)), out


def test_an_unread_file_above_a_subfolder_project_fails_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _below(repo)
    _put(repo, "tsconfig.base.json", SUFFIXES)
    _commit(repo, "moved under apps/one")
    _put(project, API_FILE, API + 'export const gone = () => fetch("/api/gone", { method: "POST" });\n')
    held = git_history.blob_contents

    def lacking(root: Path, rev: str, paths: list[str]) -> dict[str, bytes]:
        return {path: data for path, data in held(root, rev, paths).items() if path != "tsconfig.base.json"}

    monkeypatch.setattr(git_history, "blob_contents", lacking)
    code, out = _check(project, capsys)
    assert code == 0, out
    assert "the base could not be read: 1 of the files around the project could not be read" in out, out


def test_the_base_of_a_subfolder_project_takes_no_scan_another_work_tree_kept(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    _put(repo, ".gitignore", "node_modules\n")
    _put(project, "frontend/tsconfig.json", '{"extends": "shared-config/base.json"}\n')
    _target_call(project, "./client")
    _commit(repo, "moved under apps/one")
    other = tmp_path / "other"
    _git(repo, "worktree", "add", "-q", str(other))
    _put(repo, "node_modules/shared-config/base.json", SUFFIXES)
    _put(other, "node_modules/shared-config/base.json", "{}\n")
    _put(project, API_FILE, API + 'export const extra = () => fetch("/api/never2");\n')
    assert _check(project, capsys)[0] == 1
    _edit(other / "apps" / "one", "frontend/src/client.ts", "/api/items", "/api/gone")
    code, out = _check(other / "apps" / "one", capsys)
    assert (code, "/api/gone" in out) == (1, True), out


LINKS = {
    "a-file": ("frontend/config/base.json", "real.json", "frontend/config/real.json", "./config/base.json"),
    "a-folder": ("frontend/config", "settings", "frontend/settings/base.json", "./config/base.json"),
}


@pytest.mark.os_dependent
@pytest.mark.parametrize(("before", "code"), [(SUFFIXES, 0), ("{}\n", 1)], ids=["as-it-was", "moves-a-call"])
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
@pytest.mark.parametrize("linked", LINKS)
def test_the_base_reads_a_config_through_a_tracked_link(
    repo: Path, capsys: pytest.CaptureFixture[str], linked: str, subfolder: bool, before: str, code: int
) -> None:
    link, target, real, extended = LINKS[linked]
    project = _below(repo) if subfolder else repo
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    _put(project, real, before)
    (project / link).parent.mkdir(parents=True, exist_ok=True)
    (project / link).symlink_to(target, target_is_directory=linked == "a-folder")
    _put(project, "frontend/tsconfig.json", json.dumps({"extends": extended}))
    _target_call(project, "./client")
    _commit(repo, "a linked config")
    _put(project, real, SUFFIXES)
    _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
    found, out = _check(project, capsys)
    assert (found, "/api/gone" in out) == (code, bool(code)), out


GONE = 'export const gone = () => fetch("/api/gone", { method: "POST" });\n'


@pytest.mark.os_dependent
@pytest.mark.parametrize("linked", ["node_modules", "frontend/e2e/node_modules"])
def test_a_tracked_link_to_installed_packages_leaves_them_linked(
    repo: Path, capsys: pytest.CaptureFixture[str], linked: str
) -> None:
    _put(repo, "frontend/node_modules/pkg/index.js", "")
    _put(repo, "frontend/e2e/spec.ts", "export const spec = 1;\n")
    _put(repo, ".gitignore", "node_modules/\n")
    link = repo / linked
    link.symlink_to(os.path.relpath(repo / "frontend" / "node_modules", link.parent), target_is_directory=True)
    _commit(repo, "a linked install")
    _put(repo, API_FILE, API + GONE)
    assert _calls(repo, capsys) == (1, [("new", "POST", "/api/gone")])


@pytest.mark.os_dependent
def test_odd_tracked_links_leave_the_base_read(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    links = {
        "absolute": str(repo / "frontend"),
        "outside": "../elsewhere",
        "dangling": "nowhere",
        "loop": "loop",
        "here": ".",
        "line\nbreak": "frontend",
    }
    for name, target in links.items():
        (repo / name).symlink_to(target)
    _commit(repo, "odd links")
    _put(repo, API_FILE, API + GONE)
    assert _calls(repo, capsys) == (1, [("new", "POST", "/api/gone")])


@pytest.mark.os_dependent
def test_no_package_is_linked_through_a_link_that_leaves_the_copy(tmp_path: Path) -> None:
    project, copy, outside = tmp_path / "project", tmp_path / "copy", tmp_path / "outside"
    (project / "web" / "node_modules" / "pkg").mkdir(parents=True)
    copy.mkdir()
    outside.mkdir()
    (copy / "web").symlink_to(outside, target_is_directory=True)
    route_check.link_packages(project, copy, ["web"])
    assert list(outside.iterdir()) == []


def _with_tsconfig(repo: Path, subfolder: bool, extended: str) -> Path:
    """The project of ``repo``, at the top or below it, whose tsconfig extends ``extended`` and whose one
    call with no route is the one ``moduleSuffixes`` of ``.native`` gives.
    """
    project = _below(repo) if subfolder else repo
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    _put(project, "frontend/tsconfig.json", json.dumps({"extends": extended}))
    _target_call(project, "./client")
    return project


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
@pytest.mark.parametrize("held", ["ignored", "submodule", "submodule-by-path"])
def test_the_base_reads_a_config_in_a_folder_it_tracks_no_file_of(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: str, subfolder: bool
) -> None:
    up = "../../../" if subfolder else "../"
    by_path = f"{up}packages/shared/base.json"
    project = _with_tsconfig(repo, subfolder, by_path if held == "submodule-by-path" else "@acme/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    scope = repo / "node_modules" / "@acme"
    scope.mkdir(parents=True)
    (scope / "shared").symlink_to("../../packages/shared", target_is_directory=True)
    if held == "ignored":
        _put(repo, ".gitignore", "node_modules\npackages/shared\n")
        _commit(repo, "a package git ignores")
        _put(repo, "packages/shared/base.json", SUFFIXES)
    else:
        library = git_init(tmp_path / "library")
        _put(library, "base.json", SUFFIXES)
        _commit(library)
        _submodule(repo, "packages/shared", library)
        _commit(repo, "a package that is a submodule")
    _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
    code, out = _check(project, capsys)
    assert (code, "none lost" in out) == (0, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_the_base_reads_a_moved_submodule_as_it_was(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "@acme/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    scope = repo / "node_modules" / "@acme"
    scope.mkdir(parents=True)
    (scope / "shared").symlink_to("../../packages/shared", target_is_directory=True)
    library = git_init(tmp_path / "library")
    _put(library, "base.json", "{}\n")
    _commit(library)
    _submodule(repo, "packages/shared", library)
    _commit(repo, "a package that is a submodule")
    _put(repo / "packages" / "shared", "base.json", SUFFIXES)
    _commit(repo / "packages" / "shared", "suffixes")
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_a_moved_submodule_s_package_below_its_top_is_read_as_it_was(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "@acme/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    library = git_init(tmp_path / "library")
    _put(library, "packages/shared/base.json", "{}\n")
    _commit(library)
    _submodule(repo, "vendor/lib", library)
    link_package(repo, "vendor/lib/packages/shared")
    _commit(repo, "a package below a submodule's top")
    _put(repo / "vendor/lib", "packages/shared/base.json", SUFFIXES)
    _commit(repo / "vendor/lib", "suffixes")
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
@pytest.mark.parametrize("how", ["renamed", "added"])
def test_a_package_the_change_has_not_added_to_git_is_no_part_of_the_base(
    repo: Path, capsys: pytest.CaptureFixture[str], how: str, subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "@acme/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    if how == "renamed":
        _put(repo, "packages/shared/base.json", "{}\n")
        _commit(repo, "a package")
        (repo / "packages/shared").rename(repo / "packages/common")
        package = "packages/common"
    else:
        _commit(repo, "no package yet")
        _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
        package = "packages/shared"
    _put(repo, f"{package}/base.json", SUFFIXES)
    link_package(repo, package)
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


def _submodule_package(repo: Path, tmp_path: Path, base: str) -> Path:
    """A library whose ``base.json`` holds ``base``, mounted as the package ``@acme/shared``."""
    library = git_init(tmp_path / "library")
    _put(library, "base.json", base)
    _put(library, ".gitignore", "node_modules\n")
    _commit(library)
    _submodule(repo, "packages/shared", library)
    return library


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_a_moved_submodule_whose_base_commit_the_clone_lacks_proves_nothing(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "@acme/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    library = _submodule_package(repo, tmp_path, SUFFIXES)
    link_package(repo, "packages/shared")
    _commit(repo, "a package that is a submodule")
    _put(library, "README.md", "x\n")
    _commit(library, "a readme")
    _shallow(repo, "packages/shared", library)
    code, out = _check(project, capsys)
    assert (code, "what the base held in the submodule packages/shared" in out) == (0, True), out


def _shallow(repo: Path, at: str, library: Path) -> None:
    """``at`` of ``repo`` checked out again with the newest commit of ``library`` alone."""
    mounted = repo / at
    shutil.rmtree(mounted)
    shutil.rmtree(repo / ".git" / "modules" / at)
    _git(repo, "-c", "protocol.file.allow=always", "clone", "-q", "--depth", "1", library.as_uri(), str(mounted))


@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_a_submodule_whose_base_commit_the_clone_lacks_leaves_a_lost_call_failing(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _below(repo) if subfolder else repo
    library = git_init(tmp_path / "library")
    _put(library, "theme.css", "a {}\n")
    _commit(library)
    _submodule(repo, "theme", library)
    _commit(repo, "a theme")
    _put(library, "theme.css", "b {}\n")
    _commit(library, "another colour")
    _shallow(repo, "theme", library)
    _edit(project, MAIN_FILE, INCLUDE, "")
    _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
    assert _calls(project, capsys) == (1, [LOST_READ, LOST_CREATE])


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
@pytest.mark.parametrize("held", ["a-submodule-in-it", "a-link-in-it"])
def test_a_moved_submodule_gives_the_base_what_it_holds_by_way_of(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: str, subfolder: bool
) -> None:
    inner = held == "a-submodule-in-it"
    project = _with_tsconfig(repo, subfolder, f"@acme/shared/{'in/' if inner else ''}base.json")
    _put(repo, ".gitignore", "node_modules\n")
    library = git_init(tmp_path / "library")
    if inner:
        nested = git_init(tmp_path / "nested")
        _put(nested, "base.json", SUFFIXES)
        _commit(nested)
        _submodule(library, "in", nested)
    else:
        _put(library, "real.json", SUFFIXES)
        (library / "base.json").symlink_to("real.json")
    _commit(library)
    _submodule(repo, "packages/shared", library)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", "--recursive")
    link_package(repo, "packages/shared")
    _commit(repo, "a package that is a submodule")
    _put(repo / "packages" / "shared", "README.md", "x\n")
    _commit(repo / "packages" / "shared", "a readme")
    code, out = _check(project, capsys)
    assert (code, "none lost" in out) == (0, True), out


@pytest.mark.os_dependent
def test_no_scan_is_taken_of_the_version_a_package_no_longer_links_to(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _with_tsconfig(repo, False, "@acme/shared/react.json")
    _put(project, API_FILE, "export const read = (id: string) => fetch(`/api/items/${id}`);\n")
    _put(repo, ".gitignore", "node_modules\n")
    _commit(repo, "a shared config")
    for version, base in (("one", SUFFIXES), ("two", "{}\n")):
        _put(repo, f"node_modules/.store/{version}/react.json", '{"extends": "./base.json"}\n')
        _put(repo, f"node_modules/.store/{version}/base.json", base)
    link_package(repo, "node_modules/.store/one")
    _edit(project, ITEMS_FILE, '@router.post("/items")', '@router.post("/things")')
    assert _calls(project, capsys) == (0, [])
    link_package(repo, "node_modules/.store/two")
    assert _calls(project, capsys) == (1, [LOST_CREATE])


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_a_config_of_a_moved_submodule_reaches_the_packages_installed_in_it(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    up = "../../../" if subfolder else "../"
    project = _with_tsconfig(repo, subfolder, f"{up}packages/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    _submodule_package(repo, tmp_path, '{"extends": "vendor-config/base.json"}\n')
    link_package(repo, "packages/shared")
    _commit(repo, "a package that is a submodule")
    _put(repo, "packages/shared/node_modules/vendor-config/base.json", SUFFIXES)
    _put(repo / "packages" / "shared", "README.md", "x\n")
    _commit(repo / "packages" / "shared", "a readme")
    code, out = _check(project, capsys)
    assert (code, "none lost" in out) == (0, True), out


@pytest.mark.os_dependent
def test_a_name_the_base_copy_refuses_in_a_submodule_leaves_its_configs_read(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _with_tsconfig(repo, False, "@acme/shared/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    library = git_init(tmp_path / "library")
    _put(library, "base.json", SUFFIXES)
    _put(library, "a\\b.json", "{}\n")
    _commit(library)
    _submodule(repo, "packages/shared", library)
    link_package(repo, "packages/shared")
    _commit(repo, "a package that is a submodule")
    _put(repo / "packages" / "shared", "README.md", "x\n")
    _commit(repo / "packages" / "shared", "a readme")
    code, out = _check(project, capsys)
    assert (code, "none lost" in out) == (0, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_the_base_takes_no_scan_whose_installed_config_extends_another_work_tree_s(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "shared-config/react.json")
    _put(repo, ".gitignore", "node_modules\n")
    _commit(repo, "a shared config")
    other = tmp_path / "other"
    _git(repo, "worktree", "add", "-q", str(other))
    below = project.relative_to(repo)
    for checkout, base in ((project, SUFFIXES), (other / below, "{}\n")):
        _put(checkout, "node_modules/shared-config/react.json", '{"extends": "./base.json"}\n')
        _put(checkout, "node_modules/shared-config/base.json", base)
    _put(project, API_FILE, API + 'export const extra = () => fetch("/api/never2");\n')
    assert _check(project, capsys)[0] == 1
    _edit(other / below, "frontend/src/client.ts", "/api/items", "/api/gone")
    code, out = _check(other / below, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_a_changed_jsonc_config_that_moves_a_call_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "./base.jsonc")
    _put(project, "frontend/base.jsonc", "// shared\n{}\n")
    _commit(repo, "a jsonc config")
    _put(project, "frontend/base.jsonc", "// shared\n" + SUFFIXES)
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_a_file_name_the_base_copy_refuses_leaves_a_lost_call_failing(
    repo: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _below(repo) if subfolder else repo
    _put(repo, "docs/a\\b.txt", "a name with a backslash\n")
    _put(project, "package.json", "{}\n")
    _commit(repo, "a name")
    _edit(project, MAIN_FILE, INCLUDE, "")
    _put(project, "package.json", '{"private": true}\n')
    assert _calls(project, capsys) == (1, [LOST_READ, LOST_CREATE])


@pytest.mark.parametrize("subfolder", [False, True], ids=["at-the-top", "in-a-subfolder"])
def test_the_base_takes_no_scan_of_a_work_tree_with_other_packages(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], subfolder: bool
) -> None:
    project = _with_tsconfig(repo, subfolder, "shared-config/base.json")
    _put(repo, ".gitignore", "node_modules\n")
    _commit(repo, "a shared config")
    other = tmp_path / "other"
    _git(repo, "worktree", "add", "-q", str(other))
    below = project.relative_to(repo)
    _put(project, "node_modules/shared-config/base.json", SUFFIXES)
    _put(other / below, "node_modules/shared-config/base.json", "{}\n")
    _put(project, API_FILE, API + 'export const extra = () => fetch("/api/never2");\n')
    assert _check(project, capsys)[0] == 1
    _edit(other / below, "frontend/src/client.ts", "/api/items", "/api/gone")
    code, out = _check(other / below, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


PROJECT = "apps/one/frontend"
LAYOUTS = {
    "a-package-s-own-dependency": (
        {
            "packages/shared/base.json": '{"extends": "vendor-config/base.json"}',
            "packages/shared/node_modules/vendor-config/base.json": SUFFIXES,
        },
        [(PROJECT, "shared", "packages/shared")],
    ),
    "another-workspace-package": (
        {"packages/shared/base.json": '{"extends": "@acme/root/base.json"}', "packages/root/base.json": SUFFIXES},
        [(".", "shared", "packages/shared"), ("packages/shared", "root", "packages/root")],
    ),
    "a-config-git-ignores": (
        {"packages/shared/base.json": '{"extends": "./dist/base.json"}', "packages/shared/dist/base.json": SUFFIXES},
        [(PROJECT, "shared", "packages/shared")],
    ),
    "a-config-git-ignores-beside-no-source": (
        {
            "packages/shared/base.json": '{"extends": "../gen/dist/base.json"}',
            "packages/gen/README.md": "Run the build.\n",
            "packages/gen/dist/base.json": SUFFIXES,
        },
        [(PROJECT, "shared", "packages/shared")],
    ),
    "a-package-in-the-project": (
        {
            "apps/one/packages/shared/base.json": '{"extends": "../../../../config/base.json"}',
            "config/base.json": SUFFIXES,
        },
        [(PROJECT, "shared", "apps/one/packages/shared")],
    ),
}


@pytest.mark.os_dependent
@pytest.mark.parametrize("elsewhere", [False, True], ids=["inside", "and-outside"])
@pytest.mark.parametrize("layout", LAYOUTS)
def test_the_base_of_a_subfolder_project_resolves_as_the_work_tree_does(
    repo: Path, capsys: pytest.CaptureFixture[str], layout: str, elsewhere: bool
) -> None:
    files, links = LAYOUTS[layout]
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    for rel, text in files.items():
        _put(repo, rel, text)
    for at, name, package in links:
        scope = repo / at / "node_modules" / "@acme"
        scope.mkdir(parents=True, exist_ok=True)
        (scope / name).symlink_to(os.path.relpath(repo / package, scope), target_is_directory=True)
    _put(repo, ".gitignore", "node_modules\ndist\n")
    _put(project, "frontend/tsconfig.json", '{"extends": "@acme/shared/base.json"}\n')
    _target_call(project, "./client")
    _put(repo, "apps/two/package.json", "{}\n")
    _commit(repo, "moved under apps/one")
    _edit(project, API_FILE, "export function read", "// sibling\nexport function read")
    if elsewhere:
        _put(repo, "apps/two/package.json", '{"private": true}\n')
    code, out = _check(project, capsys)
    assert (code, "none lost" in out) == (0, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("at", "package"),
    [("apps/one/frontend", "packages/shared"), (".", "packages/shared"), ("apps/one/frontend", "apps/one/shared")],
    ids=["linked-from-the-project", "linked-from-the-top", "a-package-inside-the-project"],
)
def test_a_changed_workspace_config_that_moves_a_call_of_a_subfolder_project_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], at: str, package: str
) -> None:
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    _put(repo, f"{package}/base.json", "{}\n")
    scope = repo / at / "node_modules" / "@acme"
    scope.mkdir(parents=True)
    (scope / "shared").symlink_to(os.path.relpath(repo / package, scope), target_is_directory=True)
    _put(repo, ".gitignore", "node_modules\n")
    _put(project, "frontend/tsconfig.json", '{"extends": "@acme/shared/base.json"}\n')
    _target_call(project, "./client")
    _commit(repo, "moved under apps/one")
    _put(repo, f"{package}/base.json", SUFFIXES)
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


@pytest.mark.os_dependent
def test_a_folder_of_leftovers_beside_a_subfolder_project_is_no_crash(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _below(repo)
    _put(repo, ".gitignore", "dist\n.venv\n")
    _put(project, "frontend/package.json", "{}\n")
    _commit(repo, "moved under apps/one")
    _put(repo, "packages/old/dist/built.js", "")
    (repo / "packages/old/.venv").symlink_to("../../gone/.venv")
    _put(project, "frontend/package.json", '{"private": true}\n')
    _put(project, API_FILE, API + 'export const gone = () => fetch("/api/gone", { method: "POST" });\n')
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out
    assert sorted(path.name for path in (repo / "packages" / "old").iterdir()) == [".venv", "dist"]


def test_a_config_a_subfolder_project_extends_instead_that_moves_a_call_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    _put(repo, "config/ok.json", '{"compilerOptions": {"moduleSuffixes": [".ok", ""]}}\n')
    _put(repo, "config/plain.json", "{}\n")
    _put(project, "frontend/tsconfig.json", '{"extends": "../../../config/ok.json"}\n')
    _target_call(project, "./client")
    (project / "frontend/src/client.native.ts").rename(project / "frontend/src/client.ok.ts")
    _put(project, "frontend/src/client.ts", 'export const TARGET = "/api/gone";\n')
    _put(project, "frontend/src/client.ok.ts", 'export const TARGET = "/api/items";\n')
    _commit(repo, "moved under apps/one")
    _put(project, "frontend/tsconfig.json", '{"extends": "../../../config/plain.json"}\n')
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


@pytest.mark.os_dependent
@pytest.mark.parametrize("extended", ["../../config/base.json", "./near.json"], ids=["outside-it", "beside-it"])
def test_a_config_a_workspace_package_extends_that_moves_a_call_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], extended: str
) -> None:
    project = _below(repo)
    _edit(
        project,
        ".stack-intel/config.toml",
        'root = "frontend"',
        'root = "frontend"\ntsconfig = "frontend/tsconfig.json"',
    )
    moved = posixpath.normpath(f"packages/shared/{extended}")
    _put(repo, "packages/shared/base.json", json.dumps({"extends": extended}))
    _put(repo, moved, "{}\n")
    scope = repo / "node_modules" / "@acme"
    scope.mkdir(parents=True)
    (scope / "shared").symlink_to("../../packages/shared", target_is_directory=True)
    _put(repo, ".gitignore", "node_modules\n")
    _put(project, "frontend/tsconfig.json", '{"extends": "@acme/shared/base.json"}\n')
    _target_call(project, "./client")
    _commit(repo, "moved under apps/one")
    _put(repo, moved, SUFFIXES)
    code, out = _check(project, capsys)
    assert (code, "/api/gone" in out) == (1, True), out


def test_each_gap_is_told_apart_by_the_statement_it_stands_at(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("if X:\n    app.include_router(\n        a\n    )\napp.include_router(b)\n")
    (tmp_path / "broken.py").write_text("(\n")
    gaps = [
        {"kind": "unresolved_include", "file": file, "line": line, "message": f"line {line}"}
        for file, line in [("main.py", 3), ("main.py", 5), ("main.py", 2), ("broken.py", 1), ("gone.py", 1)]
    ] + [{"kind": "unresolved_include", "file": "main.py", "message": "no line"}]

    found = [identity[3] for identity in route_judgement.gap_identities(tmp_path, gaps)]

    first, second = (ast.dump(ast.parse(f"app.include_router({name})").body[0]) for name in "ab")
    assert found == [first, second, first, "", "", ""]


@pytest.mark.scaling
def test_the_gaps_of_a_file_are_told_apart_with_one_parse_of_it(tmp_path: Path) -> None:
    import scaling_check

    def made(n: int) -> tuple[Path, list[dict[str, Any]]]:
        root = tmp_path / f"n{n}"
        root.mkdir()
        (root / "main.py").write_text("".join(f"app.include_router(r{i})\n" for i in range(n)))
        gaps = [{"kind": "unresolved_include", "file": "main.py", "line": i + 1, "message": ""} for i in range(n)]
        return root, gaps

    scaling_check.assert_scales_linearly(made, lambda given: route_judgement.gap_identities(*given), 100)
