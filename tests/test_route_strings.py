"""Raw-text string evidence for backend routes (`route_strings`): each way a
string may name a route, and the strings that must not count.
"""

from __future__ import annotations

from pathlib import Path
from typing import Unpack

import pytest
from fixture_repo import write
from typing_extensions import TypedDict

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


class SiteOptions(TypedDict, total=False, closed=True):
    base_paths: tuple[str, ...]
    names: frozenset[str]


def named(root: Path, files: dict[str, str], path: str, **kw: Unpack[SiteOptions]) -> list[tuple[str, int, str]]:
    return sites(root, files, [path], **kw).get(path, [])


@pytest.mark.parametrize(
    "line",
    [
        "window.location.href = '/api/auth/login'",
        "new URL('/api/auth/login', origin)",
        "new URL('api/auth/login', origin)",  # no leading "/"
        "api.get('auth/login')",  # relative to an axios baseURL
        "location.href = `${API}/auth/login`",  # a base held by a hole
        "const AUTH = `${API}/auth`;\nlocation.href = `${AUTH}/login`",  # a constant that holds more than the base
        'const AUTH = config.PREFIX + "/auth";\nlocation.href = `${AUTH}/login`',
        "location.href = `${window.location.origin}${API}/auth/login`",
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


@pytest.mark.parametrize(
    "rel",
    [
        "api/.test_durations",
        "web/package-lock.json",
    ],
)
def test_test_data_and_lockfiles_are_not_searched(tmp_path: Path, rel: str) -> None:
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


@pytest.mark.parametrize(
    ("file", "text", "mention"),
    [
        ("docs/api.md", "## GET /api/auth/login\n", True),
        ("AGENTS.md", "Sign in through `/api/auth/login`.\n", True),
        ("web/lib/login.test.ts", "fetch('/api/auth/login')\n", True),
        ("api/tests/test_login.py", 'client.get("/api/auth/login")\n', True),
        ("openapi.json", '{"openapi": "3.1.0", "paths": {"/api/auth/login": {}}}\n', True),
        ("swagger.yaml", 'swagger: "2.0"\npaths:\n  "/api/auth/login": {}\n', True),
        ("web/lib/schema.ts", 'export interface paths {\n  "/api/auth/login": { get: never };\n}\n', True),
        ("web/types.d.ts", 'type Url = "/api/auth/login";\n', True),
        (".env.example", "# Sign-in goes to /api/auth/login\n", True),
        ("api/app/x.py", "# POST /api/auth/login signs in\n", True),
        ("api/app/x.py", 'def f():\n    """Served at `/api/auth/login`."""\n', True),
        ("web/lib/x.ts", "/**\n * Calls /api/auth/login.\n */\n", True),
        ("web/lib/x.ts", "location.href = '/api/auth/login'\n", False),
        ("web/content/x.mdx", '<a href="/api/auth/login">Sign in</a>\n', False),
        ("web/content/x.mdx", '* <a href="/api/auth/login">Sign in</a>\n', False),
        ("web/content/x.mdx", "* [Sign in](/api/auth/login)\n", False),
        ("web/app.component.html", '*ngIf="u" href="/api/auth/login"\n', False),
        ("web/lib/x.ts", "*login() { yield call(get, '/api/auth/login') }\n", False),
        ("web/lib/x.ts", "/* @vite-ignore */ go('/api/auth/login')\n", False),
        ("web/x.html", '<!-- sso --><a href="/api/auth/login">x</a>\n', False),
        ("web/x.html", '<!-- <a href="/api/auth/login">x</a> -->\n', True),
        ("firmware/main.ino", '#define LOGIN_URL "http://10.0.0.2:8000/api/auth/login"\n', False),
        ("api/app/templates/verify.txt", "Confirm: {{ base_url }}/api/auth/login\n", False),
        ("firmware/main.h", '#  define LOGIN_URL "http://10.0.0.2/api/auth/login"\n', False),
        ("docs/api.rst", "``GET /api/auth/login``\n", True),
        ("requests.http", "GET http://localhost:8000/api/auth/login\n", True),
        ("api/app/x.py", 'URL = "/api/auth/login"  # the sign-in page\n', False),
        ("scripts/sign_in.sh", "curl $HOST/api/auth/login\n", False),
        ("docker-compose.yaml", "test: curl -f localhost:8000/api/auth/login\n", False),
        ("vercel.json", '{"crons": [{"path": "/api/auth/login"}]}\n', False),
    ],
)
def test_a_string_that_sends_nothing_is_a_mention(tmp_path: Path, file: str, text: str, *, mention: bool) -> None:
    write(tmp_path / file, text)
    inner, outer = route_strings.search_files([file], ROOTS)
    found = route_strings.find(tmp_path, ["/api/auth/login"], inner=inner, outer=outer, base_paths=("/api",))
    assert {site.mention for site in found.sites["/api/auth/login"]} == {mention}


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


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("<a href={`/api/auth/${provider}`}>Sign in</a>", "/api/auth/google"),
        ("window.location.href = `/api/export/${format}`;", "/api/export/csv"),
        ("location.href = `/api/export/${format}?inline=1`;", "/api/export/csv"),
        ("location.href = `/api/export/${kind}`;", "/api/export/csv/all"),
        ("location.href = `${API}/export/${format}`;", "/api/export/csv"),
    ],
)
def test_a_hole_that_ends_the_string_names_every_route_under_its_head(tmp_path: Path, line: str, path: str) -> None:
    assert named(tmp_path, {"web/a.tsx": line + "\n"}, path) == [("web/a.tsx", 1, "prefix")]


@pytest.mark.parametrize(
    "line",
    [
        "location.href = `/api/export/${format}/raw`;",  # the hole is not the end
        "location.href = `/api/${section}`;",  # the base path alone
        "location.href = `/api/exports/${format}`;",
    ],
)
def test_a_hole_that_ends_the_string_names_nothing_off_its_head(tmp_path: Path, line: str) -> None:
    assert named(tmp_path, {"web/a.tsx": line + "\n"}, "/api/export/csv") == []


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("Dockerfile", "HEALTHCHECK CMD curl -f localhost:8000/api/health || exit 1\n"),
        ("Makefile", "smoke:\n\tcurl -sf 127.0.0.1:8000/api/health|grep ok\n"),
        ("tools/a.sh", "curl -s app.internal:80/api/health&& echo up\n"),
        ("docs/ops.md", "Probe it with GET /api/health.\n"),
        ("tools/b.sh", "curl $HOST/api/health*\n"),
    ],
)
def test_a_schemeless_host_and_shell_punctuation(tmp_path: Path, rel: str, text: str) -> None:
    assert named(tmp_path, {rel: text}, "/api/health")


@pytest.mark.parametrize(
    "text",
    [
        "curl -f localhost:8000/api/healthz\n",
        "curl -f localhost:8000/api/health.json\n",
        "ratio 3:2/api/health\n",  # no host before the port
    ],
)
def test_a_host_s_other_paths_name_nothing(tmp_path: Path, text: str) -> None:
    assert named(tmp_path, {"Dockerfile": text}, "/api/health") == []


def test_a_prefix_argument_after_a_closed_router_call_counts(tmp_path: Path) -> None:
    text = 'router = APIRouter()\nstore = Storage(prefix="/api/blobs/")\n'
    assert named(tmp_path, {"api/app/main.py": text}, "/api/blobs/{key}") == [("api/app/main.py", 2, "prefix")]
    opened = 'router = APIRouter(\n    tags=dict(a=1),\n    prefix="/api/blobs",\n)\n'
    assert named(tmp_path, {"api/app/r.py": opened}, "/api/blobs/{key}") == []


def test_a_base_relative_path_counts_outside_the_roots(tmp_path: Path) -> None:
    files = {"mobile/api.ts": 'export const register = (c: any) => c.post("/devices/register");\n'}
    assert named(tmp_path, files, "/api/devices/register") == [("mobile/api.ts", 1, "path")]


@pytest.mark.parametrize(
    "text",
    [
        'c.post("/devices/register-v2")\n',
        'c.post("/devices")\n',
        "const k = 'register'\n",
        "curl $HOST/devices/register\n",  # unquoted, only the whole path counts
    ],
)
def test_outside_the_roots_a_base_relative_path_needs_its_quotes_and_its_end(tmp_path: Path, text: str) -> None:
    assert named(tmp_path, {"mobile/api.ts": text}, "/api/devices/register") == []


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("api/app/a.py", 'URL = (\n    "/api/"\n    "devices/register"\n)\n'),
        ("api/app/a.py", 'u = f"/api/" f"devices/{action}"\n'),
        ("api/app/a.py", 'u = "/".join(["", "api", "devices", "register"])\n'),
        ("api/app/a.py", 'u = "/".join(("", "api", DEVICES, "register"))\n'),
        ("api/app/a.py", 'u = posixpath.join("/api", "devices", "register")\n'),
        ("api/app/a.py", 'u = os.path.join("/api/", "devices/", "register")\n'),
        ("api/app/a.py", 'u = urljoin(settings.BASE_URL, "/api/devices/register")\n'),
        ("web/a.ts", "const u = ['', 'api', 'devices', 'register'].join(\"/\");\n"),
        ("web/a.ts", "const u = [API, 'devices', 'register'].join('/');\n"),
        ("web/a.ts", "const u = path.posix.join('/api', 'devices', 'register');\n"),
    ],
)
def test_assembled_urls_name_their_route(tmp_path: Path, rel: str, text: str) -> None:
    assert named(tmp_path, {rel: text}, "/api/devices/{action}" if "action" in text else "/api/devices/register")


@pytest.mark.parametrize(
    "text",
    [
        'parts = ("/api/devices", "/register")\n',  # a tuple, not one string
        'u = " ".join(["api", "devices", "register"])\n',
        'x = " "\ny = "devices/register-v2"\n',
        '# "/api/" "devices"\nu = "register"\n',
    ],
)
def test_strings_that_are_not_joined(tmp_path: Path, text: str) -> None:
    assert named(tmp_path, {"api/app/a.py": text}, "/api/devices/register") == []


@pytest.mark.parametrize("rel", ["web/ab-test.ts", "web/test-utils.ts", "web/latest.ts", "api/app/contest.py"])
def test_a_name_with_test_in_it_is_not_a_test_file(tmp_path: Path, rel: str) -> None:
    assert named(tmp_path, {rel: 'go("/api/auth/login")\n'}, "/api/auth/login")


def test_a_hole_after_a_path_is_not_its_end(tmp_path: Path) -> None:
    assert named(tmp_path, {"web/a.ts": "location.href = `/api/widgets/${id}`\n"}, "/api/widgets") == []
    assert named(tmp_path, {"run.sh": "curl $HOST/api/widgets$SUFFIX\n"}, "/api/widgets")


def test_a_regex_anchor_opens_a_path(tmp_path: Path) -> None:
    conf = "location ~ ^/api/health$ {\n    return 200;\n}\n"
    assert named(tmp_path, {"deploy/nginx.conf": conf}, "/api/health") == [("deploy/nginx.conf", 1, "path")]
    assert named(tmp_path, {"deploy/x.conf": "location ~ ^/api/healthz$ {}\n"}, "/api/health") == []


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("fetch(`${API}/auth/login`)\n", "/api/auth/login"),
        ('const LOGOS = "/api/logos/";\n', "/api/logos/{sha}"),
        ("location.href = `/api/auth/${step}`\n", "/api/auth/login"),
    ],
)
def test_outside_the_roots_holes_and_prefixes_count_too(tmp_path: Path, text: str, path: str) -> None:
    assert named(tmp_path, {"mobile/api.ts": text}, path)


@pytest.mark.parametrize(
    ("text", "path", "spelled"),
    [
        (
            "fetch(`/onboarding/admin/users/${id}/status`)",
            "/api/onboarding/status",
            "/api/onboarding/admin/users/{id}/status",
        ),
        ("fetch(`/users/${id}/status`)", "/api/setup/status", "/api/users/{id}/status"),
        ("fetch(`/users/${id}/status`)", "/status", "/users/{id}/status"),
        (
            'const USAGE = "/analytics";\nfetch(`${USAGE}/export?${query}`)',
            "/api/admin/reports/export",
            "/api/analytics/export",
        ),
        (
            'const USAGE = "/analytics";\nconst CSV = USAGE + "/csv";\nfetch(`${CSV}/export`)',
            "/api/analytics/export",
            "/api/analytics/csv/export",
        ),
        ("fetch(`${API}/knowledge/${id}/export`)", "/api/v1/models/export", "/api/v1/knowledge/{id}/export"),
        ("fetch(`/users/${id}/status/`)", "/api/setup/status", "/api/users/{id}/status"),
    ],
)
def test_a_string_that_spells_another_route_names_no_route_it_only_ends_like(
    tmp_path: Path, text: str, path: str, spelled: str
) -> None:
    found = sites(tmp_path, {"web/a.ts": text + "\n"}, [path, spelled])
    assert path not in found
    assert spelled in found


@pytest.mark.parametrize(
    ("text", "path", "other"),
    [
        ("fetch(`/vehicles/${id}/status`)", "/api/vehicles/{vehicle_id}/status", "/status"),
        ("fetch(`/api/${kind}/status`)", "/api/vehicles/status", "/api/{kind}/status"),
        # No route is spelled in full, so what comes before the end may be a base URL, a wrapper's or a proxy's prefix.
        ("fetch(`${anything}/export`)", "/api/v1/usage/export", "/api/export"),
        ("fetch(`/users/${id}/status`)", "/api/setup/status", "/api/setup/{step}"),
        ("fetch(`/api/users/${id}/avatar`)", "/users/{id}/avatar", "/avatar"),
        ("new WebSocket(`${proto}//${window.location.host}${PREFIX}/ws/chat`)", "/api/v1/ws/chat", "/ws/{room}"),
        (
            'const API = "/api/v1";\nfetch(`${API}/${kind}/view`)',
            "/api/v1/chats/{id}/view",
            "/api/v1/chats/view",
        ),
        ("fetch(`/repos/${owner}/${name}/files`)", "/api/repos/{repo_id:path}/files", "/files"),
        ("fetch(`${x}/files/${y}/a/b`)", "/api/a/b", "/{rest:path}"),
        ('const API = "/api/";\nfetch(`${API}/auth/login`)', "/api/auth/login", "/auth/login"),
        ('const API = "/api";\nlocation.href = `${API}/auth/${provider}`', "/api/auth/google", "/api/auth"),
        ("const t = f\nconst w = f + 'px'\nfetch(`${w}/teams/${id}`)", "/api/teams/{id}", "/api/{id}"),
        # A name a block binds, or binds again, holds no one value in the file.
        (
            'function a() {\n  const path = "/users";\n}\nfunction b(path: string) {\n  get(`${path}/search`);\n}',
            "/api/teams/search",
            "/users/search",
        ),
        ('let path = "/users";\npath = other;\nfetch(`${path}/search`)', "/api/teams/search", "/users/search"),
        (
            'const API = process.env.API || "/api/v1";\nfetch(`${API}/auth/login`)',
            "/api/v2/auth/login",
            "/api/v1/auth/login",
        ),
    ],
)
def test_a_string_no_route_spells_keeps_naming_what_it_ends_like(
    tmp_path: Path, text: str, path: str, other: str
) -> None:
    assert path in sites(tmp_path, {"web/a.ts": text + "\n"}, [path, other])


@pytest.mark.parametrize(
    ("rel", "text", "path"),
    [
        (
            "web/a.ts",
            'const prefix = "/api";\nexport const d = prefix + "/books/bulk/delete";',
            "/api/books/bulk/delete",
        ),
        ("web/a.ts", 'const u = this.prefix + "/utils/download?token=" + token;', "/api/utils/download"),
        ("web/a.ts", 'fetch(`${BASE}/authors/export${q ? `?${q}` : ""}`)', "/api/authors/export"),
        ("web/a.ts", "fetch(`/api/authors/export${query}`)", "/api/authors/export"),
        ("api/app/client.py", 'requests.get(f"{base}/authors/export{query}")', "/api/authors/export"),
        ("web/a.ts", 'const d = prefix +\n  "/books/bulk/delete";', "/api/books/bulk/delete"),
        ("api/app/client.py", 'requests.get(base + f"/jobs/{id}/run")', "/api/jobs/{id}/run"),
    ],
    ids=[
        "added-to-a-name",
        "added-to-a-member",
        "glued-after-a-tail",
        "glued-after-a-path",
        "glued-in-python",
        "added-on-the-next-line",
        "added-f-string",
    ],
)
def test_a_tail_added_to_a_name_or_ending_at_a_glued_hole_names_the_route(
    tmp_path: Path, rel: str, text: str, path: str
) -> None:
    assert named(tmp_path, {rel: text + "\n"}, path)


@pytest.mark.parametrize(
    "text",
    [
        "fetch(`${API}/knowledge/${id}/export${query}`)",
        'get(prefix + "/knowledge/" + id + "/export")',
    ],
)
def test_a_glued_or_added_tail_of_another_route_names_only_that_one(tmp_path: Path, text: str) -> None:
    found = sites(tmp_path, {"web/a.ts": text + "\n"}, ["/api/v1/models/export", "/api/v1/knowledge/{id}/export"])
    assert "/api/v1/models/export" not in found
    assert "/api/v1/knowledge/{id}/export" in found


@pytest.mark.parametrize(
    "line",
    [
        '@app.get(API + "/reports/unused")',
        '@app.get(settings.API_V1_STR + "/reports/unused")',
        '@router.get(\n    API + "/reports/unused",\n)',
        'app.add_api_route(PREFIX + "/reports/unused", unused)',
        'app.include_router(router, prefix=API + "/reports/unused")',
        '@app.get(settings.API + settings.V1 + "/reports/unused")',
        '@app.get(path=API + "/reports/unused")',
    ],
    ids=["a-name", "a-member", "multi-line", "add-api-route", "include-router", "two-names", "path-keyword"],
)
def test_a_route_defined_by_adding_to_a_name_does_not_name_itself(tmp_path: Path, line: str) -> None:
    assert named(tmp_path, {"api/app/main.py": line + "\n"}, "/api/v1/reports/unused") == []


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ('window.open(`/api/chats${folder ? `/${folder}` : ""}/list`)', "/api/chats"),
        ("fetch(`/api/reports${n}.pdf`)", "/api/reports"),
        ("fetch(`/api/users/${id}-${v}/raw`)", "/api/users/{id}"),
    ],
)
def test_a_glued_hole_with_more_path_after_it_does_not_end_the_path(tmp_path: Path, text: str, path: str) -> None:
    assert named(tmp_path, {"web/a.ts": text + "\n"}, path) == []


def test_an_added_string_is_one_string_to_the_method_check(tmp_path: Path) -> None:
    text = 'const prefix = "/api";\nfetch(prefix + "/budgets/" + id, { method: "DELETE" });\n'
    assert len(named(tmp_path, {"web/a.ts": text}, "/api/budgets/copy-month")) == 1


def test_a_python_name_assigned_again_in_a_block_is_not_read(tmp_path: Path) -> None:
    text = 'BASE = "/v1"\nif beta:\n    BASE = "/v2"\nrequests.post(f"{BASE}/jobs/run")\n'
    found = sites(tmp_path, {"api/app/client.py": text}, ["/v2/jobs/run", "/v1/jobs/run"])
    assert "/v2/jobs/run" in found


@pytest.mark.parametrize(
    ("importing", "found"),
    [('import { USAGE } from "./constants";\n', False), ("const unrelated = 1;\n", True)],
    ids=["imported", "not-imported"],
)
def test_a_constant_of_another_file_is_read_where_it_is_imported(
    tmp_path: Path, importing: str, *, found: bool
) -> None:
    files = {
        "web/constants.ts": 'export const USAGE = "/analytics";\n',
        "web/a.ts": f"{importing}fetch(`${{USAGE}}/export`);\n",
    }
    found_at = sites(tmp_path, files, ["/api/admin/reports/export", "/api/analytics/export"])
    assert ("/api/admin/reports/export" in found_at) is found
