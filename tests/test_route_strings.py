"""Raw-text string evidence for backend routes (`route_strings`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fixture_repo import write

from stack_intel import route_strings


def sites(root: Path, files: dict[str, str], paths: list[str], base_paths: tuple[str, ...] = ("/api",)) -> dict:
    for rel, text in files.items():
        write(root / rel, text)
    found = route_strings.find(
        root, route_strings.search_files(files, ["web", "api/app"]), paths, base_paths=base_paths
    )
    return {path: [(s.file, s.line, s.kind) for s in hits] for path, hits in found.items()}


def test_a_prefix_constant_names_every_route_under_it(tmp_path: Path) -> None:
    logos = 'URL_PREFIX = "/api/plugins/logos/"\n\n\ndef url(sha256: str) -> str:\n    return f"{URL_PREFIX}{sha256}"\n'
    assert sites(tmp_path, {"api/app/logos.py": logos}, ["/api/plugins/logos/{sha256}"]) == {
        "/api/plugins/logos/{sha256}": [("api/app/logos.py", 1, "prefix")]
    }


def test_a_base_path_alone_names_nothing(tmp_path: Path) -> None:
    files = {"web/client.ts": 'export const API = "/api/";\nexport const ROOT = `/api/${rest}`;\n'}
    assert sites(tmp_path, files, ["/api/items/{item_id}", "/api/items"]) == {}
    assert sites(tmp_path, {"web/b.ts": 'const p = "/items/";\n'}, ["/api/items/{item_id}"]) == {
        "/api/items/{item_id}": [("web/b.ts", 1, "prefix")]
    }, "one segment past the base path is enough"


@pytest.mark.parametrize(
    "rel",
    ["web/login.test.tsx", "web/__tests__/login.tsx", "api/app/tests/test_auth.py", "api/app/test_auth.py"],
)
def test_strings_in_test_files_are_no_evidence(tmp_path: Path, rel: str) -> None:
    assert sites(tmp_path, {rel: 'go("/api/auth/login")\n'}, ["/api/auth/login"]) == {}


def test_a_route_definition_names_nothing(tmp_path: Path) -> None:
    routes = (
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/tokens")\n'
        '@router.get("/api/health")\n'
        "def health(): ...\n"
        "@router.post(\n"
        '    "/api/auth/logout",\n'
        ")\n"
        "def logout(): ...\n"
        'app.include_router(router, prefix = "/api/tokens")\n'
        'router.add_api_route("/api/ping", ping)\n'
    )
    assert (
        sites(tmp_path, {"api/app/main.py": routes}, ["/api/health", "/api/auth/logout", "/api/tokens", "/api/ping"])
        == {}
    )


def test_a_template_literal_names_the_whole_path(tmp_path: Path) -> None:
    builder = "export const pdfUrl = (token: string): string => `/api/invoices/${token}/pdf`\n"
    assert sites(tmp_path, {"web/api.ts": builder}, ["/api/invoices/{token}/pdf", "/api/invoices/{token}"]) == {
        "/api/invoices/{token}/pdf": [("web/api.ts", 1, "path"), ("web/api.ts", 1, "prefix")],
        "/api/invoices/{token}": [("web/api.ts", 1, "prefix")],
    }


def test_location_href_and_server_supplied_urls(tmp_path: Path) -> None:
    files = {
        "web/pages/login.tsx": "window.location.href = '/api/auth/oidc/login'\n",
        "api/app/assets.py": 'def logo(asset_id):\n    return {"logo_url": f"/api/assets/{asset_id}/logo"}\n',
        "api/app/oidc.py": 'def redirect_uri(base):\n    return f"{base}/api/auth/oidc/callback"\n',
    }
    found = sites(tmp_path, files, ["/api/auth/oidc/login", "/api/assets/{asset_id}/logo", "/api/auth/oidc/callback"])
    assert found["/api/auth/oidc/login"] == [("web/pages/login.tsx", 1, "path")]
    assert ("api/app/assets.py", 2, "path") in found["/api/assets/{asset_id}/logo"]
    assert found["/api/auth/oidc/callback"] == [("api/app/oidc.py", 2, "path")], "a host hole before the path"


def test_the_base_path_may_be_left_out_and_a_query_may_follow(tmp_path: Path) -> None:
    files = {"web/api.ts": "api.get('/export/backup?full=1')\n"}
    assert sites(tmp_path, files, ["/api/export/backup"]) == {"/api/export/backup": [("web/api.ts", 1, "path")]}


def test_a_longer_path_or_a_sibling_names_nothing(tmp_path: Path) -> None:
    files = {"web/api.ts": "api.get('/export/backup-v2')\napi.get('/export/backup/x')\nconst r = 'export/backup'\n"}
    assert sites(tmp_path, files, ["/api/export/backup"]) == {}


def test_files_outside_the_roots_are_not_searched(tmp_path: Path) -> None:
    files = {"docs/api.ts": "go('/api/auth/login')\n", "scripts/x.py": "go('/api/auth/login')\n"}
    assert sites(tmp_path, files, ["/api/auth/login"]) == {}
