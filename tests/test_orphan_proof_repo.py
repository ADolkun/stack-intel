"""Strings that name a route outside the frontend's calls (a deployment file, a
template, `url_for`), and the findings that keep the backend-only list from
being confirmed, through the real analyzers behind `route_unmatched`.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git, write
from test_orphan_proof import CLIENT_TS, CONFIG

from stack_intel import analysis_runtime, tool_answers, ts_bridge
from stack_intel import server as mcp_server
from stack_intel.config import ConfigFile

MAIN_PY = """\
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

app = FastAPI(redirect_slashes=False)


@app.get("/api/orders")
def list_orders():
    return []


@app.get("/api/health")
def health():
    return {}


@app.get("/api/auth/start")
def oidc_start(request: Request):
    return RedirectResponse(request.url_for("oidc_callback"))


@app.get("/api/auth/callback")
def oidc_callback():
    return None


@app.get("/api/auth/verify")
def verify():
    return None


@app.get("/api/gen/thing")
def gen_thing():
    return None
"""

CALLS_TS = """\
import { api } from "./client";
export const start = () => api.get("/auth/start");
"""

COMPOSE_YML = """\
services:
  api:
    healthcheck:
      test: ["CMD", "curl", "-f", "http://127.0.0.1:8000/api/health"]
"""

MAIL_HTML = '<a href="{{ base }}/api/auth/verify?token={{ token }}">Verify</a>\n'


def j(text: str) -> Any:
    return json.loads(text)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel" / "config.toml", CONFIG)
    write(root / ".python-version", "3.14\n")
    write(root / "api" / "pyproject.toml", "[project]\nname = 'x'\n")
    write(root / "api" / "app" / "__init__.py", "")
    write(root / "api" / "app" / "main.py", MAIN_PY)
    write(root / "api" / "app" / "templates" / "mail.html", MAIL_HTML)
    write(root / "docker-compose.yml", COMPOSE_YML)
    write(root / "web" / "tsconfig.json", '{"compilerOptions": {"jsx": "preserve"}}\n')
    write(root / "web" / "lib" / "client.ts", CLIENT_TS)
    write(root / "web" / "lib" / "calls.ts", CALLS_TS)
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=root)
    rt = analysis_runtime.AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=lambda: 10**19, find_toolchain=lambda _root, **_: toolchain
    )
    monkeypatch.setattr(tool_answers, "runtime", rt)
    return root


def orphans() -> dict[str, Any]:
    return j(mcp_server.route_unmatched(side="both", output_format="json"))


def named(data: dict[str, Any]) -> dict[str, list[tuple[str, int, str]]]:
    return {
        r["path"]: [(s["file"], s["line"], s["kind"]) for s in r["strings"]]
        for r in data["backend_only_string_referenced"]
    }


def test_a_deployment_file_a_template_and_url_for_name_routes(repo: Path) -> None:
    data = orphans()
    assert [r["path"] for r in data["backend_only"]] == ["/api/orders", "/api/gen/thing"]
    assert data["backend_only_confirmed"] is True
    assert named(data) == {
        "/api/health": [("docker-compose.yml", 4, "path")],
        "/api/auth/callback": [("api/app/main.py", 19, "name")],
        "/api/auth/verify": [("api/app/templates/mail.html", 1, "path")],
    }


def test_an_import_of_an_ignored_generated_client_is_searched_and_a_gap(repo: Path) -> None:
    write(repo / ".gitignore", "web/generated/\n")
    write(
        repo / "web" / "generated" / "sdk.ts",
        'import { api } from "../lib/client";\nexport const g = () => api.get("/gen/thing");\n',
    )
    write(repo / "web" / "lib" / "calls.ts", CALLS_TS + 'export { g } from "../generated/sdk";\n')
    data = orphans()
    assert [r["path"] for r in data["backend_only"]] == ["/api/orders"]
    assert named(data)["/api/gen/thing"] == [("web/generated/sdk.ts", 2, "path")]
    assert data["backend_only_confirmed"] is False
    assert [(g["kind"], g["file"], g["line"]) for g in data["backend_only_gaps"]] == [
        ("unscanned_import", "web/lib/calls.ts", 3),
        ("backend_only_string_referenced", None, None),
    ]


def test_a_call_whose_hole_may_hold_a_slash_is_a_gap(repo: Path) -> None:
    write(
        repo / "web" / "lib" / "calls.ts", CALLS_TS + "export const blob = (key: string) => api.get(`/blobs/${key}`);\n"
    )
    data = orphans()
    assert [c["path"] for c in data["frontend_only"]] == ["/api/blobs/{key}"]
    assert data["backend_only_confirmed"] is False
    assert [(g["kind"], g["file"], g["line"]) for g in data["backend_only_gaps"]] == [
        ("unplaced_hole_call", "web/lib/calls.ts", 3),
        ("backend_only_string_referenced", None, None),
    ]


def test_the_split_is_reused_until_a_searched_file_changes(repo: Path) -> None:
    rt = tool_answers.runtime
    assert rt is not None
    routes = rt.get_routes()
    assert rt.get_routes() is routes
    write(repo / "docker-compose.yml", "services: {}\n")
    assert [r["path"] for r in orphans()["backend_only"]] == ["/api/orders", "/api/health", "/api/gen/thing"]


def test_a_call_s_url_is_no_prefix_evidence_but_a_link_is(repo: Path) -> None:
    write(
        repo / "api" / "app" / "main.py",
        MAIN_PY + '\n\n@app.post("/api/orders/archive")\ndef archive():\n    return None\n',
    )
    calls = CALLS_TS + "export const drop = (id: string) => api.delete(`/orders/${id}`);\n"
    write(repo / "web" / "lib" / "calls.ts", calls)
    data = orphans()
    assert "/api/orders/archive" in [r["path"] for r in data["backend_only"]]
    write(
        repo / "web" / "lib" / "link.tsx",
        "export const L = ({ id }: { id: string }) => <a href={`/api/orders/${id}`} />;\n",
    )
    assert named(orphans())["/api/orders/archive"] == [("web/lib/link.tsx", 1, "prefix")]


def test_a_call_with_a_fitting_method_keeps_its_prefix_as_evidence(repo: Path) -> None:
    """Matching reports `/budgets/{budget_id}` only, though the hole may hold
    `copy-month`: the call's own prefix is the route's evidence.
    """
    main = MAIN_PY + (
        '\n\n@app.post("/api/budgets/copy-month")\ndef copy_month():\n    return None\n'
        '\n\n@app.post("/api/budgets/{budget_id}")\ndef update_budget(budget_id: int):\n    return None\n'
    )
    write(repo / "api" / "app" / "main.py", main)
    calls = CALLS_TS + "export const act = (action: string) => api.post(`/budgets/${action}`);\n"
    write(repo / "web" / "lib" / "calls.ts", calls)
    assert named(orphans())["/api/budgets/copy-month"] == [("web/lib/calls.ts", 3, "prefix")]


def test_an_unrelated_call_on_the_line_does_not_hide_a_link(repo: Path) -> None:
    main = MAIN_PY + '\n\n@app.get("/api/auth/google")\ndef google():\n    return None\n'
    main += '\n\n@app.post("/api/track")\ndef track():\n    return None\n'
    write(repo / "api" / "app" / "main.py", main)
    link = (
        'import { api } from "../lib/client";\n'
        "export const S = ({ p }: { p: string }) => "
        '<a href={`/api/auth/${p}`} onClick={() => api.post("/track")}>x</a>;\n'
    )
    write(repo / "web" / "pages" / "social.tsx", link)
    assert named(orphans())["/api/auth/google"] == [("web/pages/social.tsx", 2, "prefix")]


_BUDGET_ROUTES = (
    '\n\n@app.post("/api/budgets/copy-month")\ndef copy_month():\n    return None\n'
    '\n\n@app.put("/api/budgets/{budget_id}")\ndef put_budget(budget_id: int):\n    return None\n'
    '\n\n@app.post("/api/budgets/{budget_id}")\ndef post_budget(budget_id: int):\n    return None\n'
)


def test_a_fitting_call_keeps_the_evidence_beside_one_that_does_not_fit(repo: Path) -> None:
    write(repo / "api" / "app" / "main.py", MAIN_PY + _BUDGET_ROUTES)
    save = (
        "export const save = (id: string | null, action: string, d: unknown) => "
        "id ? api.put(`/budgets/${id}`, d) : api.post(`/budgets/${action}`, d);\n"
    )
    write(repo / "web" / "lib" / "calls.ts", CALLS_TS + save)
    assert named(orphans())["/api/budgets/copy-month"] == [("web/lib/calls.ts", 3, "prefix")]


def test_a_link_beside_a_call_of_another_method_keeps_its_evidence(repo: Path) -> None:
    routes = (
        '\n\n@app.get("/api/reports/export")\ndef export():\n    return None\n'
        '\n\n@app.delete("/api/reports/{report_id}")\ndef drop(report_id: str):\n    return None\n'
    )
    write(repo / "api" / "app" / "main.py", MAIN_PY + routes)
    row = (
        'import { api } from "../lib/client";\n'
        "export const Row = ({ kind, id }: { kind: string; id: string }) => "
        "<a href={`/api/reports/${kind}`} onClick={() => api.delete(`/reports/${id}`)}>open</a>;\n"
    )
    write(repo / "web" / "pages" / "row.tsx", row)
    assert named(orphans())["/api/reports/export"] == [("web/pages/row.tsx", 2, "prefix")]


def test_a_lone_call_of_another_method_is_no_evidence(repo: Path) -> None:
    write(repo / "api" / "app" / "main.py", MAIN_PY + _BUDGET_ROUTES)
    put = "export const put = (id: string, d: unknown) => api.put(`/budgets/${id}`, d);\n"
    write(repo / "web" / "lib" / "calls.ts", CALLS_TS + put)
    assert "/api/budgets/copy-month" in [r["path"] for r in orphans()["backend_only"]]
