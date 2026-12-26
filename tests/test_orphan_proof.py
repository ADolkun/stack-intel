"""A backend-only route is a confirmed orphan only when no call reaches it under
any reading of its holes and no string names it (the real analyzers behind
`route_unmatched` and `route_match`).
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import analysis_runtime, tool_answers, ts_bridge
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

MAIN_PY = """\
from fastapi import FastAPI

app = FastAPI(redirect_slashes=False)
LOGOS = "/api/logos/"


@app.get("/api/items")
def list_items():
    return []


@app.get("/api/orders")
def list_orders():
    return []


@app.get("/api/auth/login")
def login():
    return None


@app.get("/api/invoices/{token}/pdf")
def invoice_pdf(token: str):
    return None


@app.get("/api/assets/{asset_id}")
def read_asset(asset_id: int):
    return {"logo_url": f"/api/assets/{asset_id}/logo"}


@app.get("/api/assets/{asset_id}/logo")
def asset_logo(asset_id: int):
    return None


@app.get("/api/logos/{sha256}")
def logo(sha256: str):
    return None


def logo_url(sha256: str) -> str:
    return f"{LOGOS}{sha256}"


@app.get("/api/plugins/{owner}/{name}")
def plugin(owner: str, name: str):
    return None


@app.get("/api/plugins/{owner}/{name}/plan")
def plugin_plan(owner: str, name: str):
    return None
"""

CLIENT_TS = """\
declare const axios: { create(options: { baseURL: string }): any };
export const api = axios.create({ baseURL: "/api" });
"""

CALLS_TS = """\
import { api } from "./client";
export const items = () => api.get("/items");
export const asset = (id: number) => api.get(`/assets/${id}`);
export const plan = (pluginId: string) => api.get(`/plugins/${pluginId}/plan`);
export const pdfUrl = (token: string): string => `/api/invoices/${token}/pdf`;
"""

LOGIN_TSX = """\
export function signIn(): void {
  window.location.href = '/api/auth/login'
}
"""

INVOICE_TSX = """\
import { pdfUrl } from "../lib/calls";
export const Download = ({ token }: { token: string }) => <a href={pdfUrl(token)}>PDF</a>;
"""

# A doc or a test naming a route is no caller.
ORDERS_TEST_TS = 'import { api } from "./client";\nexport const t = () => api.get("/orders");\n'


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".stack-intel" / "config.toml", CONFIG)
    write(root / ".python-version", "3.14\n")
    write(root / "api" / "pyproject.toml", "[project]\nname = 'x'\n")
    write(root / "api" / "app" / "__init__.py", "")
    write(root / "api" / "app" / "main.py", MAIN_PY)
    write(root / "web" / "tsconfig.json", '{"compilerOptions": {"jsx": "preserve"}}\n')
    write(root / "web" / "lib" / "client.ts", CLIENT_TS)
    write(root / "web" / "lib" / "calls.ts", CALLS_TS)
    write(root / "web" / "lib" / "orders.test.ts", ORDERS_TEST_TS)
    write(root / "docs" / "api.md", "## GET /api/orders\n")
    write(root / "web" / "pages" / "login.tsx", LOGIN_TSX)
    write(root / "web" / "pages" / "invoice.tsx", INVOICE_TSX)
    toolchain = dataclasses.replace(typescript_toolchain, repo_root=root)
    rt = analysis_runtime.AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=lambda: 10**19, find_toolchain=lambda _root, **_: toolchain
    )
    monkeypatch.setattr(tool_answers, "runtime", rt)


def j(text: str) -> Any:
    return json.loads(text)


def named(payload: dict[str, Any]) -> dict[str, list[tuple[str, int]]]:
    return {
        r["path"]: sorted({(s["file"], s["line"]) for s in r["strings"]})
        for r in payload["backend_only_string_referenced"]
    }


def test_only_unnamed_uncalled_routes_are_confirmed(server: None) -> None:
    data = j(mcp_server.route_unmatched(side="both", output_format="json"))
    assert [r["path"] for r in data["backend_only"]] == ["/api/orders"]
    mentions = {(site["file"], site["line"]) for site in data["backend_only"][0]["mentions"]}
    assert mentions == {("docs/api.md", 1), ("web/lib/orders.test.ts", 2)}
    assert "mentioned at docs/api.md:1 (path)" in mcp_server.route_unmatched(side="backend")
    assert data["backend_only_confirmed"] is True
    assert named(data) == {
        "/api/auth/login": [("web/pages/login.tsx", 2)],
        "/api/invoices/{token}/pdf": [("web/lib/calls.ts", 5)],
        # The backend hands the URL out; the `GET /assets/${id}` call spells its prefix
        # with a method that fits, so it names it too.
        "/api/assets/{asset_id}/logo": [("api/app/main.py", 29), ("web/lib/calls.ts", 3)],
        "/api/logos/{sha256}": [("api/app/main.py", 4)],
    }
    assert data["backend_only_string_referenced_count"] == 4
    assert data["frontend_only"] == []


def test_a_hole_holding_a_slash_reaches_both_plugin_routes(server: None) -> None:
    data = j(mcp_server.route_match(path="/api/plugins/{owner}/{name}/plan", output_format="json"))
    assert [(m["backend"]["path"], m["confidence"], m["reason"]) for m in data["matches"]] == [
        ("/api/plugins/{owner}/{name}/plan", "possible", "multi_segment_hole")
    ]
    plugin = j(mcp_server.route_match(path="/api/plugins/{owner}/{name}", output_format="json"))
    assert [(m["frontend"]["function"], m["reason"]) for m in plugin["matches"]] == [("plan", "multi_segment_hole")]


def test_the_text_lists_named_routes_apart_with_their_evidence(server: None) -> None:
    text = mcp_server.route_unmatched(side="backend")
    # The named routes may be unused, so the list of unnamed ones may lack some orphans.
    assert "Backend-only routes, may be incomplete (1):" in text
    assert "⚠ May be incomplete: a route with no caller may be missing here (backend_only_string_referenced)." in text
    assert "Backend only, but named by a string (4):" in text
    assert "login()  [api/app/main.py:18]  named at web/pages/login.tsx:2 (path)" in text


def test_route_match_reports_a_named_route_apart_from_orphans(server: None) -> None:
    data = j(mcp_server.route_match(handler="logo", output_format="json"))
    assert data["backend_only"] == []
    assert named(data) == {"/api/logos/{sha256}": [("api/app/main.py", 4)]}
    assert "Backend only, but named by a string (1):" in mcp_server.route_match(handler="logo")

    orphan = j(mcp_server.route_match(handler="list_orders", output_format="json"))
    assert [r["path"] for r in orphan["backend_only"]] == ["/api/orders"]
    assert (orphan["backend_only_confirmed"], orphan["backend_only_string_referenced"]) == (True, [])

    summary = j(mcp_server.route_match(output_format="json"))
    assert (summary["summary"]["backend_only"], summary["summary"]["backend_only_string_referenced"]) == (1, 4)
    assert summary["summary_bounds"]["backend_only"] == "at_least"
    assert "  Backend-only, named by a string: 4 (not counted above)" in mcp_server.route_match()


def test_the_json_shape(server: None) -> None:
    data = j(mcp_server.route_unmatched(side="backend", limit=1, output_format="json"))
    row = data["backend_only_string_referenced"][0]
    assert set(row) == {"method", "path", "handler", "file", "line", "library", "strings"}
    assert row["strings"] == [{"file": "web/pages/login.tsx", "line": 2, "kind": "path"}]
    assert (data["backend_only_string_referenced_count"], data["backend_string_referenced_omitted"]) == (4, 3)
    assert data["omitted"] == 3
    frontend = j(mcp_server.route_unmatched(side="frontend", output_format="json"))
    assert frontend["backend_only_string_referenced"] is None
