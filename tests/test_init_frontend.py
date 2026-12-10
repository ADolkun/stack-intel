"""``[frontend]`` and ``[[frontend.clients]]`` detection: a table is written only when one TypeScript project and
its tsconfig are proven, and a client only when every HTTP client the frontend uses is one a config expresses and
its calls match the proven backend's routes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from bun_shape import write_bun_shape
from fixture_repo import hermetic_git
from init_repos import package_backend, scratch_repo

from stack_intel import cli, repo_init, repo_shape, shape_frontend, ts_bridge
from stack_intel.config import CONFIG_REL, BackendConfig, ClientSpec, FrontendConfig, PagesConfig, load_config
from stack_intel.repo_files import list_repo_files, one_listing
from stack_intel.repo_shape import Absent, LeftOut, Proven, Row, Survey

PACKAGE = '{"name": "web", "private": true}\n'
TSCONFIG = '{\n  // options\n  "compilerOptions": {"strict": true, "jsx": "react-jsx"},\n  "include": ["src"],\n}\n'
SOURCE = "export const x = 1;\n"
FETCH = 'await import("x");\nexport const list = () => fetch("/items");\n'
FETCH_CLIENT = ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True)
BACKEND = BackendConfig(root=".", package="app", app="app.main:app", lock=None, python_version_file=None)
BACKEND_FILES = {
    "app/__init__.py": "",
    "app/main.py": (
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
        '@app.get("/items")\ndef items():\n    return []\n\n\n'
        '@app.post("/items")\ndef add():\n    return {}\n'
    ),
}


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic git, and a TypeScript cache with nothing in it."""
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return tmp_path


@pytest.fixture
def with_toolchain(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic git, keeping the TypeScript install ``stack-intel setup`` made."""
    cache = ts_bridge.cache_dir()
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(cache))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return tmp_path


def frontend_files(root: str = "web", tsconfig: str = TSCONFIG, **sources: str) -> dict[str, str]:
    prefix = f"{root}/" if root else ""
    files = {f"{prefix}package.json": PACKAGE, f"{prefix}tsconfig.json": tsconfig}
    files.update({f"{prefix}{rel}": text for rel, text in (sources or {"src/main.ts": SOURCE}).items()})
    return files


def detect(repo: Path, backend: Row | None = None) -> dict[str, Row]:
    """The frontend detector's rows, after ``backend`` when given."""
    files = list_repo_files(repo)
    with one_listing():
        found = shape_frontend.detect_frontend(Survey(repo, files, (backend,) if backend is not None else ()))
        return {row.label: row for row in found}


def frontend(repo: Path) -> FrontendConfig:
    finding = detect(repo)[shape_frontend.LABEL].finding
    assert isinstance(finding, Proven), finding
    return finding.value


def proven_backend(config: BackendConfig = BACKEND) -> Row:
    return Row("backend", Proven(config), lambda c, _v: c)


def clients(repo: Path, backend: Row | None = None) -> Row:
    return detect(repo, backend if backend is not None else proven_backend())[shape_frontend.CLIENTS_LABEL]


def left_out_clients(repo: Path) -> tuple[str, tuple[str, ...]]:
    row = clients(repo)
    assert isinstance(row.finding, LeftOut), row.finding
    assert row.finding.candidates == ()
    return row.finding.reason, row.notes


# ── [frontend] ───────────────────────────────────────────────────────────


def test_a_plain_tsconfig_is_the_tsconfig(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**frontend_files(), "web/package-lock.json": "{}\n"})
    assert frontend(repo) == FrontendConfig("web", "web/tsconfig.json", "web/package-lock.json", (), PagesConfig())


def test_a_vite_solution_tsconfig_names_tsconfig_app(isolated: Path) -> None:
    solution = (
        '{\n  "files": [],\n  "references": [\n    { "path": "./tsconfig.app.json" },\n'
        '    { "path": "./tsconfig.node.json" },\n  ],\n}\n'
    )
    repo = scratch_repo(
        isolated / "repo",
        {
            **frontend_files(tsconfig=solution),
            "web/tsconfig.app.json": TSCONFIG,
            "web/tsconfig.node.json": '{"compilerOptions": {}, "include": ["vite.config.ts"]}\n',
            "web/vite.config.ts": "export default {};\n",
        },
    )
    assert frontend(repo).tsconfig == "web/tsconfig.app.json"


def test_a_tsconfig_whose_only_reference_is_tool_config_is_the_tsconfig(isolated: Path) -> None:
    app = (
        '{"compilerOptions": {"strict": true}, "include": ["src"], "references": [{"path": "./tsconfig.node.json"}]}\n'
    )
    repo = scratch_repo(
        isolated / "repo",
        {
            **frontend_files(tsconfig=app),
            "web/tsconfig.node.json": '{"compilerOptions": {"composite": true}, "include": ["vite.config.ts"]}\n',
        },
    )
    assert frontend(repo).tsconfig == "web/tsconfig.json"


def test_another_references_shape_is_left_out_with_the_files_as_candidates(isolated: Path) -> None:
    solution = '{"files": [], "references": [{"path": "./tsconfig.lib.json"}, {"path": "./tsconfig.spec.json"}]}\n'
    repo = scratch_repo(
        isolated / "repo",
        {**frontend_files(tsconfig=solution), "web/tsconfig.lib.json": TSCONFIG, "web/tsconfig.spec.json": TSCONFIG},
    )
    finding = detect(repo)[shape_frontend.LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason == (
        "web/tsconfig.json has references (web/tsconfig.lib.json, web/tsconfig.spec.json), "
        "and which one holds the app's options is not known"
    )
    assert [c.tsconfig for c in finding.candidates] == ["web/tsconfig.lib.json", "web/tsconfig.spec.json"]


def test_a_root_tsconfig_for_tooling_only_leaves_the_app_proven(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "package.json": '{"devDependencies": {"eslint": "9"}}\n',
            "tsconfig.json": TSCONFIG,
            "eslint.config.ts": "export default [];\n",
            "types/env.d.ts": "declare const X: string;\n",
            **frontend_files(),
        },
    )
    assert frontend(repo).root == "web"


def test_two_workspace_packages_are_left_out_for_a_choice(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "package.json": '{"workspaces": ["packages/*"]}\n',
            "tsconfig.json": TSCONFIG,
            "package-lock.json": "{}\n",
            **frontend_files("packages/admin"),
            **frontend_files("packages/shop"),
        },
    )
    finding = detect(repo)[shape_frontend.LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason == "2 TypeScript projects (packages/admin/, packages/shop/); pick one"
    assert [(c.root, c.lockfile) for c in finding.candidates] == [
        ("packages/admin", "package-lock.json"),
        ("packages/shop", "package-lock.json"),
    ]


def test_an_example_project_is_not_taken_for_the_frontend(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**frontend_files(), **frontend_files("examples/demo")})
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.root == "web"
    assert row.notes[0] == (
        "TypeScript project examples/demo/ is under examples/, which init does not take for the frontend"
    )


def test_no_typescript_project_is_absent(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {"package.json": PACKAGE, "index.js": "1;\n"})
    assert isinstance(detect(repo)[shape_frontend.LABEL].finding, Absent)


def test_next_app_pages_and_public_files(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "package.json": '{"dependencies": {"next": "16", "react": "19"}}\n',
            "tsconfig.json": TSCONFIG,
            "app/page.tsx": "export default function Home() { return null; }\n",
            "app/about/page.tsx": "export default function About() { return null; }\n",
            "public/favicon.ico": "x",
        },
    )
    assert frontend(repo) == FrontendConfig(".", "tsconfig.json", None, (), PagesConfig("next-app", (), "public"))


def test_public_files_without_next_and_the_react_router_note(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            **frontend_files(),
            "web/package.json": '{"dependencies": {"react-router-dom": "7"}}\n',
            "web/public/robots.txt": "x",
        },
    )
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig("none", (), "web/public")
    assert any(note.startswith("React Router pages are not detected") for note in row.notes)


@pytest.mark.parametrize(
    "name", ["package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"]
)
def test_each_lockfile(isolated: Path, name: str) -> None:
    repo = scratch_repo(isolated / "repo", {**frontend_files(), f"web/{name}": "x\n"})
    assert frontend(repo).lockfile == f"web/{name}"


def test_the_nearest_lockfile_above_the_frontend(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo", {**frontend_files("apps/web"), "pnpm-lock.yaml": "x\n", "other/yarn.lock": "x\n"}
    )
    assert frontend(repo).lockfile == "pnpm-lock.yaml"


def test_two_lockfiles_with_package_manager_take_the_one_it_names(isolated: Path) -> None:
    files = {**frontend_files(), "web/yarn.lock": "x\n", "web/package-lock.json": "{}\n"}
    files["web/package.json"] = '{"packageManager": "yarn@4.5.0"}\n'
    repo = scratch_repo(isolated / "repo", files)
    assert frontend(repo).lockfile == "web/yarn.lock"


def test_two_lockfiles_without_package_manager_leave_the_lockfile_out(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo", {**frontend_files(), "web/yarn.lock": "x\n", "web/package-lock.json": "{}\n"}
    )
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.lockfile is None
    assert (
        "lockfile left out: web/package-lock.json, web/yarn.lock, and no packageManager says which is used" in row.notes
    )


def test_a_bun_project(isolated: Path) -> None:
    repo = write_bun_shape(isolated / "repo")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert frontend(repo) == FrontendConfig("web", "web/tsconfig.json", "web/bun.lock", (), PagesConfig())


# ── [[frontend.clients]] ─────────────────────────────────────────────────


def test_fetch_whose_calls_match_routes_is_kept(with_toolchain: Path) -> None:
    repo = scratch_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    row = clients(repo)
    assert row.finding == Proven((FETCH_CLIENT,))
    assert row.detail == "fetch: 1 call, 1 match a route"


def test_an_instance_with_matching_calls_is_kept_and_a_stray_fetch_dropped(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/v1/" });\n\n'
        'export const items = () => api.get("/items");\nexport const add = () => api.post("/items", {});\n'
    )
    backend = {**BACKEND_FILES, "app/main.py": BACKEND_FILES["app/main.py"].replace('"/items"', '"/v1/items"')}
    stray = 'export const config = () => fetch("/config.json");\n'
    repo = scratch_repo(
        with_toolchain / "repo", {**backend, **frontend_files(**{"src/api.ts": api, "src/config.ts": stray})}
    )
    row = clients(repo)
    assert row.finding == Proven((ClientSpec(kind="instance", module="web/src/api.ts", export="api", base_path="/v1"),))
    assert row.notes == (
        "fetch dropped: none of its 1 call matches a route; a dev proxy or gateway may rewrite the path",
    )


def test_an_instance_whose_base_a_proxy_strips_is_not_written(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/api" });\n\n'
        'export const items = () => api.get("/items");\n'
    )
    repo = scratch_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})})
    reason, notes = left_out_clients(repo)
    assert reason == (
        "api's calls match routes only without its base_path /api: a proxy that strips it is not something a "
        "client expresses"
    )
    assert (
        "api = axios.create(…) dropped: none of its 1 call matches a route under base_path /api; "
        "a dev proxy or gateway may rewrite the path"
    ) in notes


def test_a_static_fetch_beside_an_instance_with_an_environment_base_writes_none(isolated: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: import.meta.env.VITE_API });\n\n'
        'export const items = () => api.get("/items");\n'
    )
    config = 'export const config = () => fetch("/config.json");\n'
    repo = scratch_repo(
        isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api, "src/config.ts": config})}
    )
    reason, notes = left_out_clients(repo)
    assert reason.startswith("an HTTP client no config expresses is used")
    assert notes == (
        "candidate: api = axios.create(…) (web/src/api.ts:3, baseURL is not a path literal (an environment value "
        "or a full URL))",
        "candidate: fetch (web/src/config.ts:1)",
    )


def test_bare_axios_with_a_default_base_url_writes_none(isolated: Path) -> None:
    source = (
        'import axios from "axios";\n\naxios.defaults.baseURL = "/api";\n\n'
        'export const items = () => axios.get("/items");\n'
    )
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, notes = left_out_clients(repo)
    assert reason.startswith("an HTTP client no config expresses is used")
    assert "candidate: bare axios (web/src/api.ts:5)" in notes
    assert "candidate: baseURL set outside axios.create (web/src/api.ts:3, the base a call gets is not known)" in notes


def test_an_import_of_ky_writes_none(isolated: Path) -> None:
    source = 'import ky from "ky";\n\nexport const items = () => ky.get("items");\n' + FETCH
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, notes = left_out_clients(repo)
    assert reason.startswith("an HTTP client no config expresses is used")
    assert "candidate: ky (web/src/api.ts:1, a client init does not write)" in notes


def test_vue_components_write_none(isolated: Path) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH, "src/App.vue": "<template />\n"})}
    repo = scratch_repo(isolated / "repo", files)
    reason, notes = left_out_clients(repo)
    assert reason.startswith("an HTTP client no config expresses is used")
    assert (
        "candidate: .vue components (web/src/App.vue, the route analysis reads no such file, so calls in them are not seen)"
        in notes
    )


def test_a_fetch_whose_url_the_analysis_cannot_read_writes_none(with_toolchain: Path) -> None:
    source = FETCH + "export const one = (base: string) => fetch(`${base}/items`);\n"
    repo = scratch_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, _ = left_out_clients(repo)
    assert reason.startswith(
        "the route analysis cannot read all of the frontend (1 diagnostic, first: web/src/api.ts:3:"
    )
    assert reason.endswith("so the routes the calls it misses reach would show as unreached")


def test_without_a_backend_row_no_client_is_proposed(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", frontend_files(**{"src/api.ts": FETCH}))
    assert shape_frontend.CLIENTS_LABEL not in detect(repo)
    assert shape_frontend.CLIENTS_LABEL not in detect(repo, Row("backend", Absent(), lambda c, _v: c))


def test_beside_a_left_out_backend_no_client_is_written(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", frontend_files(**{"src/api.ts": FETCH}))
    row = detect(repo, Row("backend", LeftOut("2 apps", (BACKEND,)), lambda c, _v: c))[shape_frontend.CLIENTS_LABEL]
    assert row.finding == LeftOut("[backend] is left out, and a client is written only beside a proven one")
    assert row.notes == ("candidate: fetch (web/src/api.ts:2)",)


def test_without_a_javascript_runtime_no_client_is_written(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ts_bridge.NODE_ENV, str(isolated / "no-such-node"))
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    rows = detect(repo, proven_backend())
    assert isinstance(rows[shape_frontend.LABEL].finding, Proven)
    assert any(note.startswith("no JavaScript runtime and TypeScript yet") for note in rows[shape_frontend.LABEL].notes)
    finding = rows[shape_frontend.CLIENTS_LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason.startswith("no JavaScript runtime and TypeScript to confirm the calls")


def test_init_writes_the_frontend_and_its_client_beside_a_proven_backend(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = package_backend(
        with_toolchain / "repo",
        **frontend_files("frontend", **{"src/api.ts": 'export const items = () => fetch("/api/items");\n'}),
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    labels = [row.label for row in repo_shape.detect(repo, list_repo_files(repo))]
    assert labels == ["docs", "backend", "route prefixes", "frontend", "clients"]
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    written = load_config(repo)
    assert written.frontend == FrontendConfig(
        "frontend", "frontend/tsconfig.json", None, (FETCH_CLIENT,), PagesConfig()
    )
    capsys.readouterr()
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    assert '[[frontend.clients]]\nkind = "global"\nname = "fetch"\nsame_origin_only = true\n' in (
        repo / CONFIG_REL
    ).read_text(encoding="utf-8")
    capsys.readouterr()
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    assert routes["summary"]["matched_calls"] == 1
