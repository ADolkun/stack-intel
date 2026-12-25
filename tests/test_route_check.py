"""``route-check``: a change that leaves a frontend call with no backend route."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli, route_check, ts_bridge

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


def test_an_unchanged_call_without_a_route_is_silent(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(repo, "backend/svc/items.py", "return 1", "return 2")
    assert _check(repo, capsys) == (0, "")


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


def test_a_renamed_variable_is_the_same_call(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(repo, "frontend/src/api.ts", "read(id: string)", "read(itemId: string)")
    _edit(repo, "frontend/src/api.ts", "${id}", "${itemId}")
    assert _check(repo, capsys) == (0, "")


def test_a_route_the_analysis_cannot_read_is_named_not_failed(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(
        repo,
        "backend/svc/main.py",
        'app.include_router(router, prefix="/api")\n',
        'from vendor import build\n\napp.include_router(build(), prefix="/api")\n',
    )
    code, calls = _calls(repo, capsys)
    assert code == 0
    assert calls == [("unproven", "GET", "/api/items/{id}"), ("unproven", "POST", "/api/items")]


def test_a_call_only_a_catch_all_takes_now_is_named(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    catch_all = '\n\n@app.get("/{rest:path}")\ndef spa(rest: str):\n    return rest\n'
    _put(repo, "backend/svc/main.py", MAIN + catch_all)
    _commit(repo, "spa")
    _edit(repo, "backend/svc/items.py", READ_ROUTE, '@router.get("/things/{item_id}")')
    assert _calls(repo, capsys) == (0, [("unproven", "GET", "/api/items/{id}")])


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
    monkeypatch.setattr(route_check, "_routes_at", pytest.fail)
    _put(repo, "README.md", "words\n")
    assert _check(repo, capsys) == (0, "")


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


def test_a_base_that_cannot_be_read_is_a_usage_error(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["route-check", "--repo-root", str(repo), "--base", "nowhere"]) == 2
    assert "fetch-depth: 0" in capsys.readouterr().err
