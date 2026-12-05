"""Raw-text string evidence for backend routes (`route_strings`): each way a
string may name a route, and the strings that must not count."""

from __future__ import annotations

from pathlib import Path

import pytest
from fixture_repo import write

from stack_intel import route_strings

ROOTS = ["web", "api/app"]


def sites(
    root: Path,
    files: dict[str, str],
    paths: list[str],
    *,
    base_paths: tuple[str, ...] = ("/api",),
    names: frozenset[str] = frozenset(),
) -> dict[str, list[tuple[str, int, str]]]:
    for rel, text in files.items():
        write(root / rel, text)
    inner, outer = route_strings.search_files(files, ROOTS)
    found = route_strings.find(root, paths, inner=inner, outer=outer, base_paths=base_paths, names=names)
    return {key: [(s.file, s.line, s.kind) for s in hits] for key, hits in found.sites.items()}


def named(root: Path, files: dict[str, str], path: str, **kw) -> list[tuple[str, int, str]]:
    return sites(root, files, [path], **kw).get(path, [])


# ── Whole paths ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        "window.location.href = '/api/auth/login'",
        "new URL('/api/auth/login', origin)",
        "new URL('api/auth/login', origin)",  # no leading "/"
        "api.get('auth/login')",  # relative to an axios baseURL
        "location.href = `${API}/auth/login`",  # a base held by a hole
        "location.href = `${AUTH}/login`",  # a hole holding more than the base
        "a.href = 'https://app.example.test/api/auth/login'",
        "a.href = '/api/auth/login/'",
        "a.href = '/api/auth/login#top'",
        "a.href = `/api/auth/login?${new URLSearchParams({ next })}`",
        "location.href = '/api/auth' +\n  '/login'",
        "location.href = API + '/auth/login'",
        "['', 'api', 'auth', 'login'].join('/')",
    ],
)
def test_frontend_spellings_of_a_whole_path(tmp_path: Path, line: str) -> None:
    assert named(tmp_path, {"web/a.ts": line + "\n"}, "/api/auth/login")


@pytest.mark.parametrize(
    "line",
    [
        "a.href = `/api/files/${encodeURIComponent(name)}/download`",
        "a.href = `/api/files/${encodeURIComponent(f({ n: name }))}/download`",
        "a.href = '/api/files/' + encodeURIComponent(name) + '/download'",
        'client.GET("/api/files/{name}/download", { params })',
    ],
)
def test_a_param_may_be_written_as_a_hole_a_placeholder_or_an_expression(tmp_path: Path, line: str) -> None:
    assert named(tmp_path, {"web/a.ts": line + "\n"}, "/api/files/{name}/download")


def test_server_supplied_urls(tmp_path: Path) -> None:
    files = {
        "api/app/assets.py": 'def logo(asset_id):\n    return {"logo_url": f"/api/assets/{asset_id}/logo"}\n',
        "api/app/oidc.py": 'def redirect_uri(base):\n    return f"{base}/api/auth/oidc/callback"\n',
        "api/app/v1.py": 'u = f"{settings.API_V1_STR}/auth/oidc/callback"\n',
        "api/app/templates/mail.html": '<a href="{{ base }}/api/auth/verify?token={{ t }}">x</a>\n',
    }
    found = sites(tmp_path, files, ["/api/assets/{asset_id}/logo", "/api/auth/oidc/callback", "/api/auth/verify"])
    assert found["/api/assets/{asset_id}/logo"][0] == ("api/app/assets.py", 2, "path")
    assert found["/api/auth/oidc/callback"] == [("api/app/oidc.py", 2, "path"), ("api/app/v1.py", 1, "path")]
    assert found["/api/auth/verify"] == [("api/app/templates/mail.html", 1, "path")]


def test_url_for_names_a_route_by_its_handler(tmp_path: Path) -> None:
    files = {"api/app/x.py": 'def f(request):\n    return RedirectResponse(request.url_for("oidc_callback"))\n'}
    found = sites(tmp_path, files, ["/api/auth/callback"], names=frozenset({"oidc_callback", "other"}))
    assert found == {"oidc_callback": [("api/app/x.py", 2, "name")]}


def test_files_outside_the_roots_name_whole_paths_unquoted(tmp_path: Path) -> None:
    files = {
        "deploy/k8s.yaml": "livenessProbe:\n  httpGet:\n    path: /api/health\n",
        "docker-compose.yml": 'test: ["CMD", "curl", "-f", "http://127.0.0.1:8000/api/health"]\n',
        "install.sh": "curl -fsS $URL/api/health || exit 1\n",
    }
    assert named(tmp_path, files, "/api/health") == [
        ("deploy/k8s.yaml", 3, "path"),
        ("docker-compose.yml", 1, "path"),
        ("install.sh", 1, "path"),
    ]


@pytest.mark.parametrize("rel", ["web/a.vue", "web/a.mdx", "web/a.mts", "web/.env", "web/index.html", "web/r.json"])
def test_every_text_file_under_the_roots_is_searched(tmp_path: Path, rel: str) -> None:
    assert named(tmp_path, {rel: "LOGIN=/api/auth/login\n"}, "/api/auth/login")


def test_a_longer_path_or_a_sibling_names_nothing(tmp_path: Path) -> None:
    files = {"web/api.ts": "api.get('/export/backup-v2')\napi.get('/export/backup/x')\nconst r = 'export/backups'\n"}
    assert named(tmp_path, files, "/api/export/backup") == []


def test_outside_the_roots_only_the_full_path_counts(tmp_path: Path) -> None:
    assert named(tmp_path, {"tools/run.sh": "curl $HOST/health\n"}, "/api/health") == []


# ── Static prefixes ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        'URL_PREFIX = "/api/plugins/logos/"\n',
        'prefix = "/api/plugins/logos/"\n',
        'class S:\n    def __init__(self):\n        self.prefix = "/api/plugins/logos/"\n',
        'store = Storage(prefix="/api/plugins/logos/")\n',
        'LOGOS = "/api/plugins/logos"\n',  # the trailing "/" dropped
        'u = f"/api/plugins/logos/{sha}"\n',  # a hole that ends the string
    ],
)
def test_a_prefix_names_every_route_under_it(tmp_path: Path, text: str) -> None:
    assert named(tmp_path, {"api/app/logos.py": text}, "/api/plugins/logos/{sha256}")


def test_a_prefix_closed_by_a_hole_mid_string_names_nothing(tmp_path: Path) -> None:
    # `/assets/${id}/history` is another route's call, not the logo route's prefix.
    assert named(tmp_path, {"web/a.ts": "api.get(`/assets/${id}/history`)\n"}, "/api/assets/{asset_id}/logo") == []


def test_a_base_path_alone_names_nothing(tmp_path: Path) -> None:
    files = {"web/client.ts": 'export const API = "/api/";\nexport const ROOT = "/api";\n'}
    assert sites(tmp_path, files, ["/api/items/{item_id}"]) == {}
    assert named(tmp_path, {"web/b.ts": 'const p = "/items/";\n'}, "/api/items/{item_id}") == [
        ("web/b.ts", 1, "prefix")
    ], "one segment past the base path is enough"


def test_a_collection_path_names_its_items_only_with_the_full_prefix(tmp_path: Path) -> None:
    # `'/items'` (base left out) is usually the collection's own call.
    assert named(tmp_path, {"web/b.ts": "api.get('/items')\n"}, "/api/items/{item_id}") == []


# ── Strings that do not count ────────────────────────────────────────────


@pytest.mark.parametrize(
    "rel",
    [
        "web/login.test.tsx",
        "web/__tests__/login.tsx",
        "api/app/tests/test_auth.py",
        "api/app/test_auth.py",
        "api/.test_durations",
        "e2e/login.spec.ts",
        "web/package-lock.json",
    ],
)
def test_test_files_and_lockfiles_are_not_searched(tmp_path: Path, rel: str) -> None:
    assert named(tmp_path, {rel: 'go("/api/auth/login")\n'}, "/api/auth/login") == []


def test_a_route_definition_names_nothing(tmp_path: Path) -> None:
    routes = (
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/tokens", tags=["t"])\n'
        '@router.get("/api/health")\n'
        "def health(): ...\n"
        "@router.post(\n"
        '    "/api/auth/logout",\n'
        ")\n"
        "def logout(): ...\n"
        'app.include_router(router, prefix = "/api/tokens")\n'
        'router.add_api_route("/api/ping", ping)\n'
    )
    paths = ["/api/health", "/api/auth/logout", "/api/tokens", "/api/ping"]
    assert sites(tmp_path, {"api/app/main.py": routes}, paths) == {}


def test_another_decorator_s_string_counts(tmp_path: Path) -> None:
    assert named(tmp_path, {"api/app/x.py": '@cached(\n    "/api/auth/login")\ndef f(): ...\n'}, "/api/auth/login")


def test_binary_files_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "logo.png").write_bytes(b"\x89PNG\0\0'/api/auth/login'")
    inner, outer = route_strings.search_files(["web/logo.png"], ROOTS)
    found = route_strings.find(tmp_path, ["/api/auth/login"], inner=inner, outer=outer)
    assert (found.sites, found.limitations) == ({}, [])


def test_an_unreadable_file_is_a_limitation(tmp_path: Path) -> None:
    found = route_strings.find(tmp_path, ["/api/auth/login"], inner=["web/gone.ts"])
    assert [(lim["kind"], lim["file"]) for lim in found.limitations] == [("string_search_unread", "web/gone.ts")]


def test_an_import_of_a_file_git_does_not_show_is_searched_and_reported(tmp_path: Path) -> None:
    write(tmp_path / "web/lib/calls.ts", 'export { genThing } from "../generated/sdk";\nimport "./missing";\n')
    write(tmp_path / "web/generated/sdk.ts", 'export const genThing = () => api.get("/gen/thing");\n')
    found = route_strings.find(
        tmp_path,
        ["/api/gen/thing"],
        inner=["web/lib/calls.ts"],
        base_paths=("/api",),
        visible=frozenset({"web/lib/calls.ts"}),
        frontend_root="web",
    )
    assert [(s.file, s.line) for s in found.sites["/api/gen/thing"]] == [("web/generated/sdk.ts", 1)]
    assert [(lim["kind"], lim["line"]) for lim in found.limitations] == [
        ("unscanned_import", 1),
        ("unscanned_import", 2),
    ]


def test_site_labels_put_whole_paths_first() -> None:
    rows = [
        {"file": "b.py", "line": 2, "kind": "prefix"},
        {"file": "c.ts", "line": 1, "kind": "path"},
        {"file": "a.py", "line": 9, "kind": "name"},
        {"file": "d.ts", "line": 4, "kind": "path"},
    ]
    assert route_strings.site_labels(rows) == "c.ts:1 (path), d.ts:4 (path), b.py:2 (prefix) and 1 more"


def test_one_segment_without_its_slash_names_nothing(tmp_path: Path) -> None:
    files = {"api/app/x.py": 'router = APIRouter(tags=["health"])\n', "api/app/c.json": '{"health": {}}\n'}
    assert named(tmp_path, files, "/api/health") == []
