"""``[frontend]`` and ``[[frontend.clients]]`` detection: a table is written only when one TypeScript project and
its tsconfig are proven, and a client only when every HTTP client the frontend uses is one a config expresses and
its calls match the proven backend's routes.
"""

from __future__ import annotations

import io
import json
import posixpath
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import bun_shape
import pytest
from bun_shape import write_bun_shape
from fixture_repo import hermetic_git
from init_repos import ITEMS, committed_repo, flat, package_backend, scratch_repo, snapshot

from stack_intel import cli, repo_init, repo_shape, route_map, shape_frontend, ts_bridge
from stack_intel.config import (
    CONFIG_REL,
    BackendConfig,
    CaptureConfig,
    ClientSpec,
    Config,
    FrontendConfig,
    PagesConfig,
    UnreadClient,
    load_config,
)
from stack_intel.init_text import docs_url
from stack_intel.repo_files import RepoFilesError, list_repo_files, one_listing
from stack_intel.repo_shape import Absent, LeftOut, Proven, Row, Survey

PACKAGE = '{"name": "web", "dependencies": {"react": "19"}, "devDependencies": {"vite": "7"}}\n'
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


_NO_CLIENT = "export const one = 1;\n"


def frontend_files(root: str = "web", tsconfig: str = TSCONFIG, **sources: str) -> dict[str, str]:
    prefix = f"{root}/" if root else ""
    files = {f"{prefix}package.json": PACKAGE, f"{prefix}tsconfig.json": tsconfig}
    files.update({f"{prefix}{rel}": text for rel, text in (sources or {"src/main.ts": SOURCE}).items()})
    return files


def detect(
    repo: Path, backend: Row[BackendConfig] | None = None, existing: Config | None = None
) -> dict[str, Row[Any]]:
    """The frontend and clients detectors' rows, after ``backend`` when given, beside the ``existing`` config."""
    files = list_repo_files(repo)
    with one_listing():
        rows = (backend,) if backend is not None else ()
        found = tuple(shape_frontend.detect_frontend(Survey(repo, files, rows, existing)))
        found += tuple(shape_frontend.detect_clients(Survey(repo, files, (*rows, *found), existing)))
        return {row.label: row for row in found}


def frontend(repo: Path) -> FrontendConfig:
    finding = detect(repo)[shape_frontend.LABEL].finding
    assert isinstance(finding, Proven), finding
    return finding.value


def proven_backend(config: BackendConfig = BACKEND) -> Row[BackendConfig]:
    return Row("backend", Proven(config), lambda c, _v: c)


def clients(repo: Path, backend: Row[BackendConfig] | None = None) -> Row[tuple[ClientSpec, ...]]:
    return detect(repo, backend if backend is not None else proven_backend())[shape_frontend.CLIENTS_LABEL]


def note_texts(row: Row[Any]) -> tuple[str, ...]:
    return tuple(note.text for note in row.notes)


def left_out_clients(repo: Path) -> tuple[str, tuple[str, ...]]:
    row = clients(repo)
    assert isinstance(row.finding, LeftOut), row.finding
    assert not row.finding.candidates
    return row.finding.reason, row.lines


def named_outside(row: Row[tuple[ClientSpec, ...]]) -> str:
    """The files a written clients row names as not read."""
    assert isinstance(row.finding, Proven), row.finding
    said = row.lines[0]
    assert said.startswith("The route analysis does not read "), row.lines
    return said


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
    assert (
        finding.reason
        == "2 frontend projects fit (packages/admin/, packages/shop/), and nothing shows which is the frontend"
    )
    assert [(c.root, c.lockfile) for c in finding.candidates] == [
        ("packages/admin", "package-lock.json"),
        ("packages/shop", "package-lock.json"),
    ]


def test_an_example_project_is_not_taken_for_the_frontend(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**frontend_files(), **frontend_files("examples/demo")})
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.root == "web"
    assert row.lines[0] == (
        "TypeScript project examples/demo/ is under examples/, which init does not take for the frontend"
    )


def test_a_package_with_javascript_and_no_ui_framework_is_absent(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo", {"package.json": '{"dependencies": {"left-pad": "1"}}\n', "index.js": "1;\n"}
    )
    assert isinstance(detect(repo)[shape_frontend.LABEL].finding, Absent)


UNREAD = "web/ holds a frontend init does not read ({count}), which the route analysis cannot parse"
JSX = "export const App = () => null;\n"
JS_APP = {"web/package.json": PACKAGE, "web/src/main.jsx": JSX, "web/src/App.jsx": JSX, "web/src/util.js": "1;\n"}


def unread_lines(repo: Path) -> tuple[str, ...]:
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Absent)
    return row.lines


def test_a_jsx_package_without_a_tsconfig_is_a_frontend_with_no_tsconfig(isolated: Path) -> None:
    assert frontend(scratch_repo(isolated / "repo", JS_APP)) == FrontendConfig("web", None, None, (), PagesConfig())


def test_a_jsconfig_is_the_tsconfig_of_a_javascript_frontend(isolated: Path) -> None:
    files = {**JS_APP, "web/jsconfig.json": '{"compilerOptions": {"jsx": "react-jsx"}}\n'}
    assert frontend(scratch_repo(isolated / "repo", files)).tsconfig == "web/jsconfig.json"


VITE_ALIAS = (
    'import { defineConfig } from "vite";\nexport default defineConfig({ resolve: { alias: { "@": "/src" } } });\n'
)
ALIAS_REASON = (
    "web/vite.config.js may set resolve.alias, and the route analysis follows an aliased import only through a "
    "jsconfig.json that has compilerOptions.paths: add one, then set [frontend] tsconfig to it"
)


def test_a_vite_alias_with_no_jsconfig_paths_leaves_a_javascript_frontend_out(isolated: Path) -> None:
    files = {**JS_APP, "web/vite.config.js": VITE_ALIAS}
    finding = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL].finding
    assert finding == LeftOut(ALIAS_REASON, (FrontendConfig("web", None, None, (), PagesConfig()),))
    bare = {**files, "web/jsconfig.json": '{"compilerOptions": {"jsx": "react-jsx"}}\n'}
    finding = detect(scratch_repo(isolated / "bare", bare))[shape_frontend.LABEL].finding
    assert finding == LeftOut(ALIAS_REASON, (FrontendConfig("web", "web/jsconfig.json", None, (), PagesConfig()),))


def test_a_jsconfig_whose_paths_map_the_alias_keeps_the_frontend(isolated: Path) -> None:
    jsconfig = '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./src/*"]}}}\n'
    files = {**JS_APP, "web/vite.config.js": VITE_ALIAS, "web/jsconfig.json": jsconfig}
    assert frontend(scratch_repo(isolated / "repo", files)).tsconfig == "web/jsconfig.json"


def test_a_vite_config_without_an_alias_keeps_a_javascript_frontend(isolated: Path) -> None:
    files = {**JS_APP, "web/vite.config.js": "export default {};\n"}
    assert frontend(scratch_repo(isolated / "repo", files)).tsconfig is None


def test_a_typescript_and_a_javascript_frontend_together_are_left_out(isolated: Path) -> None:
    files = {**frontend_files(), "admin/package.json": PACKAGE, "admin/src/main.jsx": JSX}
    finding = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason == "2 frontend projects fit (admin/, web/), and nothing shows which is the frontend"
    assert [(c.root, c.tsconfig) for c in finding.candidates] == [("admin", None), ("web", "web/tsconfig.json")]


def test_the_frontend_detail_counts_the_components_the_route_analysis_cannot_parse(isolated: Path) -> None:
    sources = {"src/main.ts": SOURCE, "src/A.vue": "<template></template>\n", "src/B.vue": "<template></template>\n"}
    sources["src/C.svelte"] = "<div />\n"
    row = detect(scratch_repo(isolated / "repo", frontend_files(**sources)))[shape_frontend.LABEL]
    assert "3 .vue and .svelte files the route analysis cannot parse" in row.detail[0]
    plain = detect(scratch_repo(isolated / "plain", frontend_files()))[shape_frontend.LABEL]
    assert "cannot parse" not in plain.detail[0]


def test_a_vue_package_is_named_as_unread(isolated: Path) -> None:
    files = {"web/package.json": '{"dependencies": {"vue": "3"}}\n', "web/src/App.vue": "<template></template>\n"}
    assert unread_lines(scratch_repo(isolated / "repo", files)) == (UNREAD.format(count="1 .vue file"),)


def test_build_output_and_vendored_scripts_are_not_counted_as_javascript_sources(isolated: Path) -> None:
    files = {
        "web/package.json": PACKAGE,
        "web/dist/assets/app.js": "1;\n",
        "web/public/vendor/lib.js": "1;\n",
        "web/public/site.min.js": "1;\n",
    }
    assert isinstance(detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL].finding, Absent)
    files["web/src/main.jsx"] = JSX
    assert frontend(scratch_repo(isolated / "with-source", files)).root == "web"


def test_a_package_without_a_ui_framework_is_not_a_javascript_frontend(isolated: Path) -> None:
    files = {"web/package.json": '{"dependencies": {"left-pad": "1"}}\n', "web/src/main.js": "1;\n"}
    assert unread_lines(scratch_repo(isolated / "repo", files)) == ()


def test_a_jsx_package_under_examples_is_not_a_frontend(isolated: Path) -> None:
    files = {"examples/web/package.json": PACKAGE, "examples/web/src/main.jsx": JSX}
    assert unread_lines(scratch_repo(isolated / "repo", files)) == (
        "JavaScript project examples/web/ is under examples/, which init does not take for the frontend",
    )


def test_tool_config_and_test_files_do_not_make_a_javascript_frontend(isolated: Path) -> None:
    files = {"web/package.json": PACKAGE, "web/vite.config.js": "export default {};\n", "web/src/a.test.jsx": JSX}
    assert unread_lines(scratch_repo(isolated / "repo", files)) == ()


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


NEXT_PACKAGE = '{"dependencies": {"next": "16", "react": "19"}}\n'
PAGE = "export default function P() { return null; }\n"


def test_next_app_pages_under_src_app(isolated: Path) -> None:
    files = {"package.json": NEXT_PACKAGE, "tsconfig.json": TSCONFIG, "src/app/(app)/dashboard/page.tsx": PAGE}
    row = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig("next-app")
    assert not any("src/app" in note for note in note_texts(row))


def test_an_app_directory_without_pages_hides_src_app_as_it_does_in_next(isolated: Path) -> None:
    files = {
        "package.json": NEXT_PACKAGE,
        "tsconfig.json": TSCONFIG,
        "app/globals.css": "body {}\n",
        "src/app/page.tsx": PAGE,
    }
    row = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig()
    assert "Next.js pages under src/app/ are not read, because Next.js reads only app/ when both exist." in note_texts(
        row
    )


def test_an_untracked_file_under_app_hides_tracked_src_app_pages_with_a_note(isolated: Path) -> None:
    files = {"web/package.json": NEXT_PACKAGE, "web/tsconfig.json": TSCONFIG, "web/src/app/page.tsx": PAGE}
    repo = committed_repo(isolated / "repo", files)
    (repo / "web/app").mkdir()
    (repo / "web/app/notes.md").write_text("draft\n")
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig()
    assert (
        "Next.js pages under web/src/app/ are not read, because Next.js reads only web/app/ when both exist."
        in note_texts(row)
    )


@pytest.mark.parametrize("initialized", [True, False])
def test_an_app_submodule_leaves_next_pages_unread_with_a_note(isolated: Path, initialized: bool) -> None:
    pages = committed_repo(isolated / "pages", {"dashboard/page.tsx": PAGE})
    files = {"web/package.json": NEXT_PACKAGE, "web/tsconfig.json": TSCONFIG, "web/src/app/page.tsx": PAGE}
    repo = committed_repo(isolated / "repo", files)
    git = ["git", "-c", "protocol.file.allow=always"]
    subprocess.run([*git, "submodule", "add", "-q", str(pages), "web/app"], cwd=repo, check=True, capture_output=True)
    if not initialized:
        subprocess.run([*git, "submodule", "deinit", "-q", "-f", "web/app"], cwd=repo, check=True, capture_output=True)
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig()
    assert "Next.js pages under web/app/ are not read, because it is a symlink or a submodule." in note_texts(row)


def test_public_files_without_next_and_the_react_router_note(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            **frontend_files(),
            "web/package.json": (
                '{"dependencies": {"react": "19", "react-router-dom": "7"}, "devDependencies": {"vite": "7"}}\n'
            ),
            "web/public/robots.txt": "x",
        },
    )
    row = detect(repo)[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig("none", (), "web/public")
    assert any(note.startswith("init does not detect React Router pages.") for note in note_texts(row))


@pytest.mark.parametrize(
    "name", ["package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"]
)
def test_each_lockfile(isolated: Path, name: str) -> None:
    repo = scratch_repo(isolated / "repo", {**frontend_files(), f"web/{name}": "x\n"})
    assert frontend(repo).lockfile == f"web/{name}"


def test_the_lockfile_of_the_workspace_that_holds_the_frontend(isolated: Path) -> None:
    files = {**frontend_files("apps/web"), "pnpm-lock.yaml": "x\n", "pnpm-workspace.yaml": "packages:\n  - apps/*\n"}
    repo = scratch_repo(isolated / "repo", {**files, "other/yarn.lock": "x\n"})
    assert frontend(repo).lockfile == "pnpm-lock.yaml"


def test_a_lockfile_above_the_frontend_outside_a_workspace_is_left_out(isolated: Path) -> None:
    files = {**frontend_files("apps/web"), "package.json": '{"workspaces": ["packages/*"]}\n', "yarn.lock": "x\n"}
    row = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.lockfile is None
    assert (
        "yarn.lock is above apps/web/ and no workspace there holds it, so the config names no lockfile."
        in note_texts(row)
    )


def test_a_lone_lockfile_of_another_manager_than_package_manager_is_left_out(isolated: Path) -> None:
    files = {**frontend_files(), "web/package-lock.json": "{}\n"}
    files["web/package.json"] = PACKAGE.replace('{"name"', '{"packageManager": "pnpm@10.0.0", "name"')
    row = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.lockfile is None
    assert (
        "packageManager pnpm matches none of web/package-lock.json alone, so the config names no lockfile."
        in note_texts(row)
    )


def test_two_lockfiles_with_package_manager_take_the_one_it_names(isolated: Path) -> None:
    files = {**frontend_files(), "web/yarn.lock": "x\n", "web/package-lock.json": "{}\n"}
    files["web/package.json"] = PACKAGE.replace('{"name"', '{"packageManager": "yarn@4.5.0", "name"')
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
        "No packageManager says which of web/package-lock.json, web/yarn.lock is used, so the config names no lockfile."
        in note_texts(row)
    )


def test_a_bun_project_without_a_ui_framework_is_left_out_with_its_reading(isolated: Path) -> None:
    repo = write_bun_shape(isolated / "repo")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    finding = detect(repo)[shape_frontend.LABEL].finding
    assert finding == LeftOut(
        "web/package.json names no UI framework, so it is not shown to be a frontend",
        (FrontendConfig("web", "web/tsconfig.json", "web/bun.lock", (), PagesConfig()),),
        unasked=True,
    )


def test_no_next_step_asks_for_a_frontend_that_names_no_ui_framework(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_bun_shape(isolated / "repo")
    (repo / ".stack-intel/config.toml").unlink()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    out = capsys.readouterr().out
    assert "web/package.json names no UI framework" in out
    assert "Choose the frontend" not in out
    assert (repo / ".stack-intel/config.toml").is_file()


@pytest.mark.parametrize(("dependency", "asked"), [("left-pad", False), ("lit", True)])
def test_several_frontends_are_asked_about_only_when_one_has_a_ui(isolated: Path, dependency: str, asked: bool) -> None:
    package = json.dumps({"dependencies": {dependency: "1"}})
    files: dict[str, str] = {}
    for name in ("infra", "worker"):
        files |= frontend_files(name) | {f"{name}/package.json": package}
    finding = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL].finding
    assert isinstance(finding, LeftOut)
    assert len(finding.candidates) == 2
    assert finding.unasked is not asked


def test_a_bun_project_with_react(isolated: Path) -> None:
    package = json.dumps({**bun_shape.PACKAGE, "dependencies": {"react": "19"}})
    files = {**bun_shape.FILES, "web/package.json": package, "web/tsconfig.json": json.dumps(bun_shape.TSCONFIG)}
    repo = scratch_repo(isolated / "repo", {**files, "web/bun.lock": bun_shape.BUN_LOCK})
    assert frontend(repo) == FrontendConfig("web", "web/tsconfig.json", "web/bun.lock", (), PagesConfig())


def test_another_ui_package_with_javascript_outside_the_frontend_leaves_it_out(isolated: Path) -> None:
    files = {**frontend_files(), "admin/package.json": PACKAGE, "admin/src/main.jsx": "export default 1;\n"}
    finding = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason == "2 frontend projects fit (admin/, web/), and nothing shows which is the frontend"


def test_another_package_with_javascript_outside_the_frontend_leaves_it_out(isolated: Path) -> None:
    files = {**frontend_files(), "admin/package.json": '{"dependencies": {"left-pad": "1"}}\n'}
    files["admin/src/main.js"] = "export default 1;\n"
    finding = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason == (
        "admin/ is another package with JavaScript sources (admin/src/main.js), so which is the frontend is not shown"
    )


def test_next_only_as_a_dev_dependency_gives_no_next_pages(isolated: Path) -> None:
    files = {
        "package.json": '{"dependencies": {"react": "19"}, "devDependencies": {"next": "16"}}\n',
        "tsconfig.json": TSCONFIG,
        "app/page.tsx": "export default function Home() { return null; }\n",
    }
    assert frontend(scratch_repo(isolated / "repo", files)).pages == PagesConfig()


def test_public_without_a_framework_that_serves_it_is_left_out(isolated: Path) -> None:
    files = {**frontend_files(), "web/public/robots.txt": "x"}
    files["web/package.json"] = '{"dependencies": {"react": "19"}}\n'
    row = detect(scratch_repo(isolated / "repo", files))[shape_frontend.LABEL]
    assert isinstance(row.finding, Proven)
    assert row.finding.value.pages == PagesConfig()
    assert "web/public/ is not read as pages, because no dependency serves it at the site root." in note_texts(row)


def test_fetch_whose_calls_match_routes_is_kept(with_toolchain: Path) -> None:
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    row = clients(repo)
    assert row.finding == Proven((FETCH_CLIENT,))
    assert row.detail == ("fetch: 1 call, 1 match a route",)


@pytest.mark.parametrize(
    "call",
    [
        'window.fetch("/items")',
        'globalThis.fetch("/items")',
        'self.fetch("/items")',
        'window?.fetch("/items")',
        'fetch.call(null, "/items")',
        'send("/items")',
    ],
)
def test_fetch_reached_another_way_is_counted(with_toolchain: Path, call: str) -> None:
    held = "const send = window.fetch.bind(window);\n" if call.startswith("send(") else ""
    source = f"{held}export const items = () => {call};\n"
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    row = clients(repo)
    assert row.finding == Proven((FETCH_CLIENT,))
    assert row.detail == ("fetch: 1 call, 1 match a route",)


def test_an_instance_with_matching_calls_is_kept_and_a_stray_fetch_dropped(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/v1/" });\n\n'
        'export const items = () => api.get("/items");\nexport const add = () => api.post("/items", {});\n'
    )
    backend = {**BACKEND_FILES, "app/main.py": BACKEND_FILES["app/main.py"].replace('"/items"', '"/v1/items"')}
    stray = 'export const config = () => fetch("/config.json");\n'
    repo = committed_repo(
        with_toolchain / "repo", {**backend, **frontend_files(**{"src/api.ts": api, "src/config.ts": stray})}
    )
    row = clients(repo)
    assert row.finding == Proven((ClientSpec(kind="instance", module="web/src/api.ts", export="api", base_path="/v1"),))
    assert row.lines == (
        "fetch dropped: none of its 1 call matches a route; a dev proxy or gateway may rewrite the path",
        _NOT_CHECKED,
    )
    assert unread_clients(row) == (UnreadClient("fetch", "web/src/config.ts"),)


@pytest.mark.parametrize(
    ("where", "read"),
    [
        ("dist/stray.js", False),
        ("build/stray.js", False),
        (".yarn/stray.js", False),
        ("src/build/stray.js", True),
    ],
    ids=["dist", "top-level build", "yarn bundles", "a deeper build"],
)
def test_a_client_is_looked_for_only_where_the_route_scan_reads(with_toolchain: Path, where: str, read: bool) -> None:
    instance = 'import axios from "axios";\nexport const {name} = axios.create({{ baseURL: "" }});\n'
    call = 'export const use_{name} = () => {name}.get("/items");\n'
    sources = {
        "src/api.ts": (instance + call).format(name="api"),
        where: (instance + call).format(name="stray"),
    }
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**sources)}))
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert sorted(spec.label for spec in row.finding.value) == (["api", "stray"] if read else ["api"])
    assert not [line for line in row.lines if "stray" in line and not read], row.lines


def test_an_instance_whose_base_a_proxy_strips_is_not_written(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/api" });\n\n'
        'export const items = () => api.get("/items");\n'
    )
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})})
    reason, _ = left_out_clients(repo)
    assert reason == (
        "api = axios.create(…): without its base_path /api, 1 of its calls match a route, against 0 with it, "
        "which is right only where a proxy removes /api"
    )
    (offer,) = clients(repo).blocks
    assert offer.block == (
        "[[frontend.clients]]",
        'kind = "instance"',
        'module = "web/src/api.ts"',
        'export = "api"',
        'base_path = ""',
    )


@pytest.mark.parametrize(
    ("address", "variable"),
    [
        ('import.meta.env.VITE_API_URL ?? "/api"', "VITE_API_URL"),
        ('process.env.API_URL || "http://localhost:8000/api"', "API_URL"),
    ],
    ids=["path fallback", "fallback with a path"],
)
def test_the_entry_offered_for_an_environment_instance_drops_its_fallback_path(
    with_toolchain: Path, address: str, variable: str
) -> None:
    api = (
        f'import axios from "axios";\n\nexport const api = axios.create({{ baseURL: {address} }});\n\n'
        'export const items = () => api.get("/items");\n'
    )
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})}))
    (offer,) = row.blocks
    assert offer.block[-1] == 'base_path = ""', offer.block
    (note,) = row.notes
    assert f"comes from {variable}," in note.text, note.text
    assert note.text.endswith('so it has base_path = "".'), note.text


def test_an_instance_whose_calls_match_as_well_without_its_base_is_not_written(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/api" });\n\n'
        'export const items = () => api.get("/items");\n'
    )
    main = BACKEND_FILES["app/main.py"] + '\n\n@app.get("/api/items")\ndef api_items():\n    return []\n'
    repo = committed_repo(
        with_toolchain / "repo", {**BACKEND_FILES, "app/main.py": main, **frontend_files(**{"src/api.ts": api})}
    )
    reason, _ = left_out_clients(repo)
    assert reason.startswith(
        "api = axios.create(…): without its base_path /api, 1 of its calls match a route, against 1"
    )


# A router a library builds: an include the analysis cannot resolve, so a call with no route is unconfirmed.
GAP = "\nfrom users_lib import make_router\n\napp.include_router(make_router())\n"


def backend_files(main: str = BACKEND_FILES["app/main.py"], *, gap: bool = False) -> dict[str, str]:
    return {**BACKEND_FILES, "app/main.py": main + (GAP if gap else "")}


@pytest.mark.parametrize("gap", [False, True], ids=["no-gap", "gap"])
def test_one_chance_match_beside_an_unmatched_call_writes_none(with_toolchain: Path, gap: bool) -> None:
    source = FETCH + 'export const gone = () => fetch("/nothing");\n'
    files = {**backend_files(gap=gap), **frontend_files(**{"src/api.ts": source})}
    reason, _ = left_out_clients(committed_repo(with_toolchain / "repo", files))
    if gap:
        assert reason == "fetch: only 1 of its 2 API calls match a route exactly, under the 90% init requires"
    else:
        assert reason.startswith("fetch: 1 of its 2 calls would be reported as calls to nothing")


@pytest.mark.parametrize("gap", [False, True], ids=["no-gap", "gap"])
def test_thirty_calls_under_a_wrong_base_write_none(with_toolchain: Path, gap: bool) -> None:
    calls = "".join(f'export const thing{n} = () => api.get("/thing{n}");\n' for n in range(30))
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/v9" });\n\n'
        'export const items = () => api.get("/items");\n' + calls
    )
    main = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/v9/items")\ndef items():\n    return []\n'
    files = {**backend_files(main, gap=gap), **frontend_files(**{"src/api.ts": api})}
    reason, _ = left_out_clients(committed_repo(with_toolchain / "repo", files))
    if gap:
        assert (
            reason
            == "api = axios.create(…): only 1 of its 31 API calls match a route exactly, under the 90% init requires"
        )
    else:
        assert reason.startswith("api = axios.create(…): 30 of its 31 calls would be reported as calls to nothing")


@pytest.mark.parametrize("gap", [False, True], ids=["no-gap", "gap"])
@pytest.mark.parametrize("route", ["/{rest:path}", "/{slug}"])
def test_a_match_on_a_catch_all_or_a_parameter_alone_proves_nothing(
    with_toolchain: Path, route: str, gap: bool
) -> None:
    main = f'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("{route}")\ndef page():\n    return {{}}\n'
    files = {**backend_files(main, gap=gap), **frontend_files(**{"src/api.ts": FETCH})}
    reason, notes = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert reason == "no client's calls match a backend route"
    assert notes[-1].startswith("fetch dropped: none of its 1 call matches a route")


@pytest.mark.parametrize("gap", [False, True], ids=["no-gap", "gap"])
def test_a_match_in_an_untracked_file_alone_proves_nothing(with_toolchain: Path, gap: bool) -> None:
    tracked = 'export const gone = () => fetch("/nothing");\n'
    files = {**backend_files(gap=gap), **frontend_files(**{"src/api.ts": tracked})}
    repo = committed_repo(with_toolchain / "repo", files)
    scratch_repo(repo, {"web/src/scratch.ts": FETCH})
    reason, _ = left_out_clients(repo)
    assert reason == "no client's calls match a backend route"


@pytest.mark.parametrize(("exact", "kept"), [(19, True), (4, False)], ids=["95%", "80%"])
def test_unconfirmed_calls_beside_a_library_router_need_most_calls_exact(
    with_toolchain: Path, exact: int, kept: bool
) -> None:
    source = "".join(f'export const list{n} = () => fetch("/items");\n' for n in range(exact))
    source += 'export const me = () => fetch("/users/me");\n'
    files = {**backend_files(gap=True), **frontend_files(**{"src/api.ts": source})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    if kept:
        assert row.finding == Proven((FETCH_CLIENT,))
        assert row.detail == ("fetch: 20 calls, 19 match a route, 1 have no route the analysis can confirm",)
    else:
        assert row.finding == LeftOut(
            "fetch: only 4 of its 5 API calls match a route exactly, under the 90% init requires"
        )


def test_a_call_that_fetches_a_public_file_keeps_the_client(with_toolchain: Path) -> None:
    source = FETCH + 'export const config = () => fetch("/config.json");\n'
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source}), "web/public/config.json": "{}\n"}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert row.finding == Proven((FETCH_CLIENT,))
    assert row.detail == ("fetch: 2 calls, 1 match a route, 1 fetch a public file",)


def test_an_instance_whose_calls_all_fail_is_named_and_the_fetch_client_written(with_toolchain: Path) -> None:
    health = "".join(f'export const health{n} = () => fetch("/health{n}");\n' for n in range(3))
    calls = "".join(f'export const r{n} = () => api.get("/r{n}");\n' for n in range(10))
    api = 'import axios from "axios";\n\nexport const api = axios.create({ baseURL: "/api" });\n\n' + calls
    routes = "".join(f'\n\n@app.get("/api/v2/r{n}")\ndef r{n}():\n    return []\n' for n in range(10))
    routes += "".join(f'\n\n@app.get("/health{n}")\ndef health{n}():\n    return {{}}\n' for n in range(3))
    main = "from fastapi import FastAPI\n\napp = FastAPI()\n" + routes
    files = {**backend_files(main), **frontend_files(**{"src/health.ts": health, "src/api.ts": api})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines
    assert unread_clients(row) == (UnreadClient("api = axios.create(…)", "web/src/api.ts"),)
    assert any(line.startswith("api = axios.create(…): none of its 10 calls matches a route") for line in row.lines)


def unread_method(count: int) -> str:
    return "".join(f'export const list{n} = () => fetch("/items", {{ method: window.name }});\n' for n in range(count))


def possible_match(count: int) -> str:
    return "".join(f"export const get{n} = () => fetch(`/${{window.name}}`);\n" for n in range(count))


NO_ROUTE = 'export const gone = () => fetch("/nothing/here");\n'
PROXY = "a dev proxy or gateway may rewrite the path"


@pytest.mark.parametrize(
    ("source", "said"),
    [
        (
            unread_method(1),
            (
                "none of its 1 call matches a route for certain "
                "(init cannot read the method of 1 that reaches a route's path)"
            ),
        ),
        (
            unread_method(2),
            (
                "none of its 2 calls matches a route for certain "
                "(init cannot read the method of 2 that reach a route's path)"
            ),
        ),
        (
            'export const list = () => fetch("/items/", { method: window.name });\n',
            (
                "none of its 1 call matches a route for certain "
                "(init cannot read the method of 1 that reaches a route's path)"
            ),
        ),
    ],
    ids=["one", "two", "behind-a-trailing-slash-redirect"],
)
def test_a_client_dropped_for_an_unknown_method_says_so(with_toolchain: Path, source: str, said: str) -> None:
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, notes = left_out_clients(repo)
    assert reason == "no client's calls match a backend route for certain"
    assert notes[-1] == f"fetch dropped: {said}"


@pytest.mark.parametrize(
    ("source", "said"),
    [
        (possible_match(1), "none of its 1 call matches a route for certain (1 may match)"),
        (possible_match(2) + NO_ROUTE, "none of its 3 calls matches a route for certain (2 may match)"),
        (
            unread_method(1) + possible_match(1) + NO_ROUTE,
            (
                "none of its 3 calls matches a route for certain "
                "(init cannot read the method of 1 that reaches a route's path; 1 more may match)"
            ),
        ),
        (
            "export const list = () => fetch(`/${window.name}`, { method: window.name });\n",
            "none of its 1 call matches a route for certain (1 may match)",
        ),
        (
            (
                "export function Items({ path }: { path: string }) {\n  fetch(path, { method: window.name });\n"
                '  return null;\n}\nexport const Page = () => <Items path="/items" />;\n'
            ),
            "none of its 1 call matches a route for certain (1 may match)",
        ),
    ],
    ids=["one", "two-of-three", "beside-an-unknown-method", "unknown-method-and-a-hole", "unknown-method-and-a-prop"],
)
def test_a_client_dropped_for_a_possible_match_says_so(with_toolchain: Path, source: str, said: str) -> None:
    name = "src/api.tsx" if "<" in source else "src/api.ts"
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{name: source})})
    reason, notes = left_out_clients(repo)
    assert reason == "no client's calls match a backend route for certain"
    assert notes[-1] == f"fetch dropped: {said}"


def test_a_wrapper_left_out_for_an_unknown_method_says_so(with_toolchain: Path) -> None:
    api = "export const apiJson = (path: string, init?: RequestInit) => fetch(path, init);\n"
    calls = (
        'import { apiJson } from "./api";\n\nexport const list = () => apiJson("/items", { method: window.name });\n'
    )
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api, "src/items.ts": calls})}
    reason, _ = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert reason == (
        "apiJson: none of its 1 call matches a route for certain "
        "(init cannot read the method of 1 that reaches a route's path)"
    )


def test_a_known_method_on_a_route_that_takes_any_is_only_a_possible_match(with_toolchain: Path) -> None:
    main = (
        "import os\n\nfrom fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
        'def items():\n    return []\n\n\napp.add_api_route("/items", items, methods=os.environ["VERBS"].split())\n'
    )
    files = {**backend_files(main), **frontend_files(**{"src/api.ts": FETCH})}
    _, notes = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert notes[-1] == "fetch dropped: none of its 1 call matches a route for certain (1 may match)"


def test_a_catch_all_match_beside_a_possible_one_leaves_the_proxy_unnamed(with_toolchain: Path) -> None:
    main = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/{slug}")\ndef page():\n    return {}\n'
    source = 'export const a = () => fetch("/a");\nexport const b = () => fetch(`/b-${window.name}`);\n'
    files = {**backend_files(main), **frontend_files(**{"src/api.ts": source})}
    _, notes = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert notes[-1] == (
        "fetch dropped: none of its 2 calls matches a route for certain "
        "(1 may match; 1 matches only a catch-all or path parameters)"
    )


def test_calls_on_a_catch_all_alone_are_counted_apart(with_toolchain: Path) -> None:
    main = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/{rest:path}")\ndef page():\n    return {}\n'
    source = 'export const a = () => fetch("/a");\nexport const b = () => fetch("/b");\n'
    files = {**backend_files(main), **frontend_files(**{"src/api.ts": source})}
    _, notes = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert notes[-1] == (
        "fetch dropped: none of its 2 calls matches a route for certain "
        f"(2 match only a catch-all or path parameters); {PROXY}"
    )


@pytest.mark.parametrize(
    "outside",
    [
        {".github/ci/test_gate.mjs": "const spec = require('node:fs');\n"},
        {"extras/report/index.html": "<html>\n<script>fetch('/totals')</script>\n"},
        {"app/static/admin.js": "fetch('/totals');\n"},
    ],
    ids=["ci-script", "another-page", "the-apps-own-script"],
)
def test_the_clients_are_written_beside_a_file_outside_the_frontend_and_it_is_named(
    with_toolchain: Path, outside: dict[str, str]
) -> None:
    tree = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH}), **outside}
    row = clients(committed_repo(with_toolchain / "repo", tree))
    assert row.finding == Proven((FETCH_CLIENT,))
    assert next(iter(outside)) in named_outside(row)


def test_route_answers_name_the_outside_files_as_possible_callers(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = {**BACKEND_FILES, "Procfile": "web: uvicorn app.main:app\n", **frontend_files(**{"src/api.ts": FETCH})}
    tree["app/main.py"] += '\n\n@app.delete("/stale")\ndef stale():\n    return {}\n'
    repo = committed_repo(with_toolchain / "repo", {**tree, "site/index.html": "<script>fetch('/x')</script>\n"})
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    assert (frontend := load_config(repo).frontend) is not None
    assert frontend.clients == (FETCH_CLIENT,)
    capsys.readouterr()
    for command in (["route-unmatched"], ["route-match", "--handler", "stale"], ["dump", "routes"]):
        assert cli.main([*command, "--repo-root", str(repo)]) == 0
        assert "may call the backend: site/index.html:1" in capsys.readouterr().out, command
    assert cli.main(["route-unmatched", "--repo-root", str(repo), "--json"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["backend_only_confirmed"] is False
    assert "unread_caller" in {gap["kind"] for gap in answer["backend_only_gaps"]}


@pytest.mark.parametrize(
    ("outside", "named"),
    [
        ("app/static/scripts/main.js", True),
        ("embed/Widget.svelte", True),
        ("embed/widget.ts", True),
        ("scripts/seed.ts", False),
        ("demo/index.html", False),
    ],
)
def test_the_outside_files_an_answer_names(isolated: Path, outside: str, named: bool) -> None:
    repo = committed_repo(isolated / "repo", {outside: "<script>fetch('/x')</script>\n"})
    survey = Survey(repo, list_repo_files(repo), (), None)
    sites = shape_frontend.unread_sites(survey, FrontendConfig("./web/", None, None, (), PagesConfig()))
    # A plain JavaScript file is named whole.
    assert sites == ([outside if outside.endswith(".js") else f"{outside}:1"] if named else [])


_PULLS = '"GET /repos/{owner}/{repo}/pulls", context.repo'
_GITHUB_SCRIPTS = {
    "esm": f"export default async ({{ github, context }}) => github.request({_PULLS});\n",
    "commonjs": f"module.exports = async ({{ github, context, core }}) => {{\n  await github.request({_PULLS});\n}};\n",
    "function": f"export default async function label({{ github, context }}) {{ await github.paginate({_PULLS}); }}\n",
    "typed": f"export default async ({{ github, context }}: Args) => github.request({_PULLS});\n",
    "rest": "// Labels each pull request.\nmodule.exports = async ({ github, context }) => {\n"
    "  const all = await github.paginate(github.rest.pulls.list, context.repo);\n"
    "  await github.rest.issues.addLabels({ issue_number: context.payload.pull_request.number });\n};\n",
}


def _outside_sites(isolated: Path, outside: str, text: str) -> list[str]:
    repo = committed_repo(isolated / "repo", {outside: text})
    survey = Survey(repo, list_repo_files(repo), (), None)
    return shape_frontend.unread_sites(survey, FrontendConfig("web", None, None, (), PagesConfig()))


@pytest.mark.os_dependent
@pytest.mark.parametrize("script", _GITHUB_SCRIPTS)
@pytest.mark.parametrize("suffix", [".js", ".ts"])
def test_a_github_script_module_is_no_caller(isolated: Path, script: str, suffix: str) -> None:
    assert _outside_sites(isolated, f".github/ci/labels{suffix}", _GITHUB_SCRIPTS[script]) == []


_ESM = _GITHUB_SCRIPTS["esm"]


def _script(body: str, given: str = "github") -> str:
    return f"export default async ({{ {given} }}) => {{\n  {body}\n}};\n"


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    "text",
    [
        _ESM + "await fetch(url);\n",
        _ESM + "await $`curl ${url}`;\n",
        _ESM + "await Bun.spawn(['curl', url]);\n",
        _ESM + "await exec.exec('curl', [url]);\n",
        _ESM + "const https = require('node:https');\n",
        _ESM + "new WebSocket(url);\n",
        _ESM + "new EventSource(url);\n",
        _ESM + "new XMLHttpRequest();\n",
        _ESM + "export * from '../../scripts/smoke.mjs';\n",
        _script("await github.request(`GET ${url}`);"),
        _script("await github.request({ method: 'GET', url: full });"),
        _script("await github.request('GET /x', { baseUrl: api });"),
        _script("await github.request('GET /x', { url });"),
        _script("const ask = github.request;\n  await ask(full);"),
        _script("const { request } = github;\n  await request(full);"),
        _script("await backend('unused');", "github, backend"),
        _script("await axios.get(url);", "axios"),
        "export default async (browser) => browser.goto(url);\n",
        "export default async ({ github }, send) => send(url);\n" + "send(url);\n",
        "await github.request('GET /x');\n",
        "export default async ({ context }) => {\n  await (await context.newPage()).goto(url);\n};\n",
        _ESM + "await getExecOutput('curl', [url]);\n",
        _ESM + "await __original_require__('node:https').get(url);\n",
        _ESM + "const http = process.getBuiltinModule('node:http');\n",
        _ESM + "await Function('return 1')();\n",
        _ESM + "eval(code);\n",
        _ESM + "await Deno.connect(to);\n",
        _ESM + "await import('node:https');\n",
        _script("options.url = full;\n  await github.request('GET /', options);"),
        _script("await github.request('GET /', { 'url': full });"),
    ],
)
def test_a_workflow_script_with_another_way_out_stays_named(isolated: Path, text: str) -> None:
    assert _outside_sites(isolated, ".github/ci/labels.mjs", text) == [".github/ci/labels.mjs"]


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    "given", ["{ github }: Args, backend: Backend", "{ github }: Args, { backend }: { backend: B }"]
)
def test_a_typed_github_script_with_a_second_parameter_stays_named(isolated: Path, given: str) -> None:
    text = f"export default async ({given}) => {{\n  await github.request({_PULLS});\n}};\n"
    assert _outside_sites(isolated, ".github/ci/labels.ts", text) == [".github/ci/labels.ts:2"]


@pytest.mark.os_dependent
@pytest.mark.parametrize("outside", ["embed/widget.ts", "app/.github.ts"])
def test_a_github_script_outside_the_workflows_stays_named(isolated: Path, outside: str) -> None:
    assert _outside_sites(isolated, outside, _ESM) == [f"{outside}:1"]


def test_only_ten_outside_files_are_named(with_toolchain: Path) -> None:
    pages = {f"site/page{n:02}.js": "fetch('/x');\n" for n in range(12)}
    tree = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH}), **pages}
    said = named_outside(clients(committed_repo(with_toolchain / "repo", tree)))
    assert "site/page00.js, site/page01.js, " in said
    assert "site/page09.js and 2 more, outside the frontend root" in said


@pytest.mark.parametrize(
    ("files", "what"),
    [
        (
            {"app/static/js/app.js": "fetch('/items');\n"},
            "JavaScript outside the frontend root in app/static/js/app.js",
        ),
        (
            {"app/templates/base.html": "<html>\n<script>fetch('/items')</script>\n"},
            "<script> in a template outside the frontend root in app/templates/base.html:2",
        ),
    ],
)
def test_script_outside_the_frontend_root_writes_none(isolated: Path, files: dict[str, str], what: str) -> None:
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": _NO_CLIENT}), **files})
    reason, notes = left_out_clients(repo)
    assert reason == "the frontend uses no client a config can express"
    assert any(note.startswith(f"Found {what}") for note in notes), notes


BUILT = {
    "app/static/chat/index.html": '<html>\n<script type="module" src="/assets/index.js"></script>\n',
    "app/static/chat/assets/index.js": "fetch('/items');\n",
}
IMPORTS = (
    'import path from "node:path";\nimport { resolve, join } from "node:path";\n'
    'import { fileURLToPath, URL } from "node:url";\nimport { defineConfig } from "vite";\n'
)
OUT = "../../app/static/chat"
CHAT_CANDIDATE = "app/static/chat/assets/"


def chat_files(config: str, **more: str) -> dict[str, str]:
    return {
        **BACKEND_FILES,
        **frontend_files(root="web/chat", **{"src/api.ts": FETCH}),
        "web/chat/vite.config.ts": IMPORTS + config,
        **BUILT,
        **more,
    }


def build(body: str) -> str:
    return f"export default defineConfig({{ plugins: [], build: {{ {body} }} }});\n"


def out_dir(form: str) -> str:
    return build(f"outDir: {form}, emptyOutDir: true")


def default_with(build_body: str, top: str = "") -> str:
    return f"export default defineConfig({{ {top}build: {{ {build_body} }} }});\n"


@pytest.mark.parametrize(
    "config",
    [
        out_dir(f'"{OUT}"'),
        out_dir(f"'{OUT}/'"),
        out_dir(f"`{OUT}`"),
        out_dir(f'fileURLToPath(new URL("{OUT}", import.meta.url))'),
        out_dir(f'new URL("{OUT}", import.meta.url).pathname'),
        out_dir(f'path.resolve(__dirname, "{OUT}")'),
        out_dir(f'resolve(__dirname, "{OUT}")'),
        out_dir('path.join(__dirname, "..", "..", "app", "static", "chat")'),
        out_dir('join(__dirname, "../..", "app/static/chat")'),
        out_dir(f'"{OUT}" as string'),
        build(f'emptyOutDir: true, outDir: "{OUT}", assetsDir: "assets"'),
        f'export default defineConfig(({{ mode }}) => ({{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }}));\n',
        f'export default {{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }};\n',
        f'export default defineConfig(() => {{ return {{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }}; }});\n',
        'import { dirname } from "node:path";\nconst __dirname = dirname(fileURLToPath(import.meta.url));\n'
        + out_dir(f'resolve(__dirname, "{OUT}")'),
        "const __dirname = path.dirname(fileURLToPath(import.meta.url));\n" + out_dir(f'join(__dirname, "{OUT}")'),
        "type Mode = string;\ninterface Extra { x: number }\n" + out_dir(f'"{OUT}"'),
        default_with(
            f'outDir: "{OUT}", emptyOutDir: true, write: true',
            'plugins: [{ name: "x", transform(code: string, path: string) { return code; } }], '
            'server: { proxy: { "/api": { target: "x", rewrite: (path: string) => path } } }, ',
        ),
    ],
)
def test_the_frontends_own_build_output_is_not_a_client(with_toolchain: Path, config: str) -> None:
    row = clients(committed_repo(with_toolchain / "repo", chat_files(config)))
    assert row.finding == Proven((FETCH_CLIENT,))


MOTIVATING = """\
import { fileURLToPath, URL } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  base: "/chat/",
  publicDir: false,
  plugins: [react()],
  build: {
    target: "es2022",
    outDir: fileURLToPath(new URL("../../server/interaction/static/chat", import.meta.url)),
    emptyOutDir: true,
    sourcemap: false,
    assetsDir: "assets",
  },
  test: {
    environment: "jsdom",
    setupFiles: "./src/test/setup.ts",
    include: ["src/**/*.test.{ts,tsx}"],
    css: true,
    restoreMocks: true,
    clearMocks: true,
  },
});
"""


def test_a_vitest_config_that_commits_its_build_beside_the_backend_gets_fetch_alone(with_toolchain: Path) -> None:
    built = {
        "server/interaction/static/chat/index.html": BUILT["app/static/chat/index.html"],
        "server/interaction/static/chat/assets/index-TgUMMElm.js": "fetch('/items');\n",
    }
    files = {**BACKEND_FILES, **frontend_files(root="web/chat", **{"src/api.ts": FETCH}), **built}
    files["web/chat/vite.config.ts"] = MOTIVATING
    assert clients(committed_repo(with_toolchain / "repo", files)).finding == Proven((FETCH_CLIENT,))


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(build(f'// outDir: "{OUT}"\n emptyOutDir: true'), id="commented out"),
        pytest.param(
            f'export default defineConfig({{ build: {{}}, test: {{ outDir: "{OUT}", emptyOutDir: true }} }});\n',
            id="under test",
        ),
        pytest.param(
            (
                f'export default defineConfig({{ build: {{}}, plugins: [dts({{ outDir: "{OUT}", emptyOutDir: true '
                f"}})] }});\n"
            ),
            id="plugin options",
        ),
        pytest.param(
            f'const unused = {{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }};\n'
            "export default defineConfig({ build: {} });\n",
            id="unexported object",
        ),
        pytest.param(
            f'const other = defineConfig({{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }});\n'
            "export default defineConfig({});\n",
            id="second defineConfig",
        ),
        pytest.param(
            'const root = "x";\n' + default_with(f'outDir: "{OUT}", emptyOutDir: true', "root, "), id="shorthand root"
        ),
        pytest.param(default_with(f'outDir: "{OUT}", emptyOutDir: true', '"root": "src", '), id="quoted root"),
        pytest.param(default_with(f'outDir: "{OUT}", emptyOutDir: true', 'root: "src", '), id="root"),
        pytest.param(
            f'export default mergeConfig(base, defineConfig({{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }}));\n',
            id="mergeConfig",
        ),
        pytest.param(default_with(f'outDir: "{OUT}", emptyOutDir: true', "...base, "), id="spread in the config"),
        pytest.param(default_with(f'...base, outDir: "{OUT}", emptyOutDir: true'), id="spread in build"),
        pytest.param(default_with(f'"outDir": "{OUT}", emptyOutDir: true'), id="quoted key"),
        pytest.param(default_with(f'outDir: "{OUT}", emptyOutDir: true', "environments: {}, "), id="environments"),
        pytest.param(out_dir(f'"{OUT}" + "/x"'), id="concatenation"),
        pytest.param(out_dir("process.env.OUT"), id="computed"),
        pytest.param(out_dir(f'mode === "a" ? "{OUT}" : "dist"'), id="conditional"),
        pytest.param(out_dir('path.resolve(root, "x")'), id="unknown anchor"),
        pytest.param(out_dir('"/app/static/chat"'), id="absolute"),
        pytest.param(out_dir('".."'), id="contains the frontend root"),
        pytest.param(out_dir('"../.."'), id="contains the root and the repository"),
        pytest.param(out_dir('"../../../outside"'), id="escapes the repository"),
        pytest.param(build(f'outDir: "{OUT}"'), id="no emptyOutDir"),
        pytest.param(build(f'outDir: "{OUT}", emptyOutDir: false'), id="emptyOutDir false"),
        pytest.param(build(f'outDir: "{OUT}", emptyOutDir: yes'), id="emptyOutDir computed"),
        pytest.param(build("emptyOutDir: true"), id="no outDir"),
        pytest.param(
            build(f'outDir: "{OUT}", emptyOutDir: true, rollupOptions: {{ output: {{ dir: "elsewhere" }} }}'),
            id="rollup output dir",
        ),
        pytest.param(
            build(f'outDir: "{OUT}", emptyOutDir: true, rollupOptions: {{ output: [{{ dir: "elsewhere" }}] }}'),
            id="rollup output not an object",
        ),
        pytest.param(out_dir(f'new URL("{OUT}?x", import.meta.url).pathname'), id="url with a query"),
        pytest.param(out_dir(f'new URL("{OUT}%2f", import.meta.url).pathname'), id="url with a percent"),
        pytest.param(out_dir(f'new URL("{OUT}#x", import.meta.url).pathname'), id="url with a fragment"),
        pytest.param(out_dir(f'resolve(import.meta.dirname, "{OUT}")'), id="import.meta.dirname"),
        pytest.param(
            'const __dirname = "x";\n' + out_dir(f'path.resolve(__dirname, "{OUT}")'), id="shadowed __dirname"
        ),
        pytest.param("function f(resolve: any) {}\n" + out_dir(f'resolve(__dirname, "{OUT}")'), id="shadowed resolve"),
        pytest.param(
            'import { fileURLToPath } from "./mine";\n' + out_dir(f'fileURLToPath(new URL("{OUT}", import.meta.url))'),
            id="fileURLToPath from elsewhere",
        ),
        pytest.param(
            'import path from "./mine";\n' + out_dir(f'path.resolve(__dirname, "{OUT}")'), id="path from elsewhere"
        ),
        pytest.param(
            'import { __dirname } from "./paths";\n' + out_dir(f'path.resolve(__dirname, "{OUT}")'),
            id="imported __dirname",
        ),
        pytest.param(
            'import { URL } from "./myurl";\n' + out_dir(f'new URL("{OUT}", import.meta.url).pathname'),
            id="imported URL",
        ),
        pytest.param(
            'import URL from "./myurl";\n' + out_dir(f'new URL("{OUT}", import.meta.url).pathname'), id="default URL"
        ),
        pytest.param(
            'import { resolve } from "./mine";\n' + out_dir(f'resolve(__dirname, "{OUT}")'), id="resolve from elsewhere"
        ),
        pytest.param(
            'import { join } from "./mine";\n' + out_dir(f'join(__dirname, "{OUT}")'), id="join from elsewhere"
        ),
        pytest.param(
            'import { defineConfig } from "./mine";\n' + out_dir(f'"{OUT}"'), id="defineConfig from elsewhere"
        ),
        pytest.param(
            'import { dirname } from "./mine";\nconst __dirname = dirname(fileURLToPath(import.meta.url));\n'
            + out_dir(f'resolve(__dirname, "{OUT}")'),
            id="dirname from elsewhere",
        ),
        pytest.param(
            'const __dirname = dirname("/elsewhere");\n' + out_dir(f'resolve(__dirname, "{OUT}")'), id="other __dirname"
        ),
        pytest.param('process.chdir("elsewhere");\n' + out_dir(f'"{OUT}"'), id="top-level call"),
        pytest.param(
            "globalThis.URL = Other;\n" + out_dir(f'new URL("{OUT}", import.meta.url).pathname'), id="URL assigned"
        ),
        pytest.param(
            "path.resolve = other;\n" + out_dir(f'path.resolve(__dirname, "{OUT}")'), id="path.resolve assigned"
        ),
        pytest.param("const base = { x: 1 };\n" + out_dir(f'"{OUT}"'), id="other top-level declaration"),
        pytest.param(
            default_with(f'outDir: "{OUT}", emptyOutDir: true', 'plugins: [{ name: "x", config() { return {}; } }], '),
            id="plugin config hook",
        ),
        pytest.param(
            default_with(f'outDir: "{OUT}", emptyOutDir: true', 'plugins: [{ name: "x", configResolved: (c) => c }], '),
            id="plugin configResolved hook",
        ),
        pytest.param(build(f'outDir: "{OUT}", emptyOutDir: true, write: false'), id="write false"),
        pytest.param(build(f'outDir: "{OUT}", emptyOutDir: true, write: dry'), id="write computed"),
        pytest.param(
            f'export default defineConfig(({{ path }}) => ({{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }}));\n',
            id="path is a parameter of the config function",
        ),
        pytest.param(
            default_with(
                f'outDir: "{OUT}", emptyOutDir: true', 'plugins: [{ name: "x", ["config"]() { return {}; } }], '
            ),
            id="plugin computed key",
        ),
        pytest.param(
            default_with(f'outDir: "{OUT}", emptyOutDir: true', 'plugins: [{ name: "x", [`config`]: () => ({}) }], '),
            id="plugin computed template key",
        ),
        pytest.param(
            "let __dirname = dirname(fileURLToPath(import.meta.url));\n" + out_dir(f'resolve(__dirname, "{OUT}")'),
            id="let __dirname",
        ),
        pytest.param(
            'import { dirname } from "node:path";\n'
            "let __dirname = dirname(fileURLToPath(import.meta.url));\n" + out_dir(f'resolve(__dirname, "{OUT}")'),
            id="let __dirname with dirname",
        ),
        pytest.param(
            (
                f"export default defineConfig(function resolve() {{ return {{ build: {{ outDir: "
                f'resolve(__dirname, "{OUT}"), emptyOutDir: true }} }}; }});\n'
            ),
            id="the config function is named resolve",
        ),
        pytest.param(
            (
                f"export default defineConfig(function path() {{ return {{ build: {{ outDir: "
                f'path.resolve(__dirname, "{OUT}"), emptyOutDir: true }} }}; }});\n'
            ),
            id="the config function is named path",
        ),
        pytest.param("export default defineConfig({ build: {\n", id="syntax error"),
        pytest.param(
            f'module.exports = {{ build: {{ outDir: "{OUT}", emptyOutDir: true }} }};\n', id="no export default"
        ),
    ],
)
def test_a_build_output_that_is_not_proven_leaves_the_outside_files_candidates(
    with_toolchain: Path, config: str
) -> None:
    # A vite config that does not parse also leaves the clients out; the files are named either way.
    said = "\n".join(clients(committed_repo(with_toolchain / "repo", chat_files(config))).lines)
    assert CHAT_CANDIDATE in said
    assert ".html" in said


@pytest.mark.parametrize(
    "script",
    [
        "vite build --outDir elsewhere",
        "vite build --outDir=elsewhere",
        "vite build --out-dir elsewhere",
        "tsc -b && vite build --config other.config.ts",
        "vite build --config=other.config.ts",
        "vite build -c other.config.ts",
        "npx vite build ../elsewhere",
        "(vite build ../elsewhere)",
        "node node_modules/vite/bin/vite.js build ../elsewhere",
        "npm run build -- --outDir elsewhere",
        "pnpm build --outDir elsewhere",
        "turbo run build -- --outDir elsewhere",
        "vite build --no-emptyOutDir",
        "vite build --emptyOutDir=false",
        "npm run build -- --emptyOutDir false",
    ],
)
@pytest.mark.parametrize("directory", ["web/chat", "web", ""])
def test_a_script_that_moves_the_build_leaves_the_outside_files_candidates(
    with_toolchain: Path, script: str, directory: str
) -> None:
    package = json.dumps({**json.loads(PACKAGE), "scripts": {"build": script}}) + "\n"
    files = chat_files(out_dir(f'"{OUT}"'), **{f"{directory + '/' if directory else ''}package.json": package})
    repo = committed_repo(with_toolchain / "repo", files)
    hand = FrontendConfig("web/chat", "web/chat/tsconfig.json", None, (), PagesConfig())
    row = detect(repo, proven_backend(), existing_config(frontend=hand))[shape_frontend.CLIENTS_LABEL]
    assert CHAT_CANDIDATE in named_outside(row)


@pytest.mark.parametrize(
    "script",
    [
        "tsc -b && vite build --mode production",
        "vite build --base /chat/ --mode staging",
        "vite --port 3000",
        "vite preview --host",
        "vite dev ../elsewhere",
    ],
)
def test_a_script_that_leaves_the_build_alone_keeps_the_build_output_out_of_the_candidates(
    with_toolchain: Path, script: str
) -> None:
    package = json.dumps({**json.loads(PACKAGE), "scripts": {"build": script}}) + "\n"
    files = chat_files(out_dir(f'"{OUT}"'), **{"web/chat/package.json": package})
    assert clients(committed_repo(with_toolchain / "repo", files)).finding == Proven((FETCH_CLIENT,))


def test_a_helper_answer_with_another_schema_leaves_the_outside_files_candidates(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = {"vite_schema": 2, "out_dir": "../../app/static/chat", "reason": ""}
    monkeypatch.setattr(shape_frontend.ts_bridge, "run_helper", lambda *_a, **_k: answer)
    row = clients(committed_repo(with_toolchain / "repo", chat_files(out_dir(f'"{OUT}"'))))
    assert CHAT_CANDIDATE in named_outside(row)


def test_two_vite_configs_leave_the_outside_files_candidates(with_toolchain: Path) -> None:
    files = chat_files(out_dir(f'"{OUT}"'), **{"web/chat/vite.config.js": out_dir(f'"{OUT}"')})
    assert CHAT_CANDIDATE in named_outside(clients(committed_repo(with_toolchain / "repo", files)))


def test_output_outside_the_build_directory_is_still_named(with_toolchain: Path) -> None:
    files = chat_files(out_dir(f'"{OUT}"'), **{"app/static/other/app.js": "fetch('/x');\n"})
    repo = committed_repo(with_toolchain / "repo", files)
    said = named_outside(clients(repo))
    assert "does not read app/static/other/app.js, outside" in said


def test_without_a_toolchain_the_build_output_stays_a_candidate(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STACK_INTEL_NODE", str(isolated / "no-such-runtime"))
    _, notes = left_out_clients(scratch_repo(isolated / "repo", chat_files(out_dir(f'"{OUT}"'))))
    assert any(note.startswith(f"Found JavaScript outside the frontend root in {CHAT_CANDIDATE}") for note in notes)


def test_a_client_whose_calls_only_fetch_public_files_is_not_written(with_toolchain: Path) -> None:
    source = 'export const config = () => fetch("/config.json");\n'
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source}), "web/public/config.json": "{}\n"}
    reason, notes = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert reason == "no client's calls match a backend route"
    assert notes[-1].startswith("fetch dropped: none of its 1 call matches a route")


def test_calls_in_untracked_files_are_not_counted(with_toolchain: Path) -> None:
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    scratch_repo(repo, {"web/src/scratch.ts": 'export const s = () => fetch("/nothing");\n'})
    assert clients(repo).finding == Proven((FETCH_CLIENT,))


@pytest.mark.parametrize(
    "expression", ["'/api' + '/v1'", "'/api' + (env ?? '')", "'/api'.concat(suffix)", "'/api' ?? fallback"]
)
def test_a_base_url_that_only_starts_with_a_literal_writes_none(isolated: Path, expression: str) -> None:
    api = f'import axios from "axios";\n\nexport const api = axios.create({{ baseURL: {expression} }});\n'
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})})
    reason, notes = left_out_clients(repo)
    assert reason == "the frontend uses no client a config can express"
    assert notes[0] == "Found api = axios.create(…) in web/src/api.ts:3, baseURL is not a literal"


@pytest.mark.parametrize(
    ("source", "what"),
    [
        ("const x = new XMLHttpRequest();\n", "XMLHttpRequest"),
        ('const socket = new WebSocket("/ws");\n', "WebSocket"),
        ('import { request } from "undici";\n', "undici"),
        ('const e = new EventSource("/items");\n', "EventSource"),
        ('navigator.sendBeacon("/items");\n', "navigator.sendBeacon"),
        ('$.ajax({ url: "/items" });\n', "$.ajax"),
        ('jQuery.get("/items");\n', "jQuery.get"),
        ('import { HttpClient } from "@angular/common/http";\n', "@angular/common/http"),
        ('import fetch from "cross-fetch";\n', "cross-fetch"),
        ('import fetch from "node-fetch";\n', "node-fetch"),
        ('import { request } from "graphql-request";\n', "graphql-request"),
        ('import { ofetch } from "ofetch";\n', "ofetch"),
        ('$fetch("/items");\n', "$fetch"),
        ('import superagent from "superagent";\n', "superagent"),
        ('import got from "got";\n', "got"),
        ('import useSWR from "swr";\n', "swr"),
        ("useQuery({ queryFn: ({ queryKey }) => get(queryKey[0]) });\n", "queryFn"),
    ],
)
def test_requests_no_config_expresses_write_none(isolated: Path, source: str, what: str) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": _NO_CLIENT, "src/other.ts": source})}
    reason, notes = left_out_clients(scratch_repo(isolated / "repo", files))
    assert reason == "the frontend uses no client a config can express"
    assert any(note.startswith(f"Found {what} in web/src/other.ts:1") for note in notes), notes


def test_a_static_fetch_beside_an_instance_with_an_unread_base_writes_none(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n\nexport const api = axios.create({ baseURL: getAddress() });\n\n'
        'export const items = () => api.get("/items");\n'
    )
    config = 'export const config = () => fetch("/config.json");\n'
    repo = committed_repo(
        with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api, "src/config.ts": config})}
    )
    reason, notes = left_out_clients(repo)
    assert reason == "no client's calls match a backend route"
    assert notes == (
        f"Found api = axios.create(…) in web/src/api.ts:3, {_UNREAD_BASE}",
        "Found fetch in web/src/config.ts:1",
        "fetch dropped: none of its 1 call matches a route; a dev proxy or gateway may rewrite the path",
    )


def test_bare_axios_with_a_default_base_url_writes_none(isolated: Path) -> None:
    source = (
        'import axios from "axios";\n\naxios.defaults.baseURL = "/api";\n\n'
        'export const items = () => axios.get("/items");\n'
    )
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, notes = left_out_clients(repo)
    assert reason == "the frontend uses no client a config can express"
    [found] = [note for note in notes if note.startswith("Found bare axios in web/src/api.ts:5, ")]
    assert found.endswith(
        "a baseURL is set outside axios.create at web/src/api.ts:3, so the base its calls get is not known"
    )


def test_an_import_of_ky_writes_none(isolated: Path) -> None:
    source = 'import ky from "ky";\n\nexport const items = () => ky.get("items");\n'
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, notes = left_out_clients(repo)
    assert reason == "the frontend uses no client a config can express"
    assert "Found ky in web/src/api.ts:1, a client init does not write" in notes


def test_vue_components_write_none(isolated: Path) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": _NO_CLIENT, "src/App.vue": "<template />\n"})}
    repo = scratch_repo(isolated / "repo", files)
    reason, notes = left_out_clients(repo)
    assert reason == "the frontend uses no client a config can express"
    assert (
        "Found .vue components in web/src/App.vue, the route analysis reads no such file, so calls in them are not seen"
        in notes
    )


def test_a_fetch_whose_url_the_analysis_cannot_read_is_written_and_says_so(with_toolchain: Path) -> None:
    source = FETCH + "export const one = () => fetch(`${location.origin}/items`);\n"
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    row = clients(repo)
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines
    [said] = row.lines
    assert said.startswith("the route analysis cannot read all of the frontend (1 diagnostic, first: web/src/api.ts:3:")
    assert said.endswith("which the route tools report")


APIFETCH = (
    "export async function apiFetch(url: string, init?: RequestInit): Promise<Response> {\n"
    "  return fetch(url, init);\n}\n"
)
APIFETCH_CLIENT = ClientSpec(kind="call", module="web/src/api.ts", export="apiFetch", url_arg=0, init_arg=1)
CHAIN = (
    "async function apiRequest(url: string, init?: RequestInit): Promise<Response> {\n"
    "  return fetch(url, init);\n}\n"
    "export async function apiJson(url: string, init: RequestInit = {}): Promise<unknown> {\n"
    '  const res = await apiRequest(url, { ...init, headers: { "content-type": "application/json" } });\n'
    "  return res.json();\n}\n"
    'export const items = () => apiJson("/items");\n'
    'export const add = () => apiJson("/items", { method: "POST" });\n'
)


def test_a_fetch_wrapper_is_written_as_a_call_client_and_fetch_dropped(with_toolchain: Path) -> None:
    source = APIFETCH + 'export const items = () => apiFetch("/items");\n'
    source += 'export const add = () => apiFetch("/items", { method: "POST" });\n'
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    row = clients(repo)
    assert row.finding == Proven((APIFETCH_CLIENT,))
    assert row.detail == ("apiFetch (web/src/api.ts, via fetch): 2 calls, 2 match a route",)
    assert row.lines == ("fetch: called through apiFetch",)


def test_a_chain_over_an_injected_fetch_writes_its_outermost_wrapper(with_toolchain: Path) -> None:
    deps = (
        "export type Deps = { fetch?: typeof fetch };\n"
        "export function resolveDeps(deps?: Deps) {\n  return { fetch: deps?.fetch ?? fetch };\n}\n"
    )
    api = (
        'import { resolveDeps, type Deps } from "./deps";\n'
        "async function apiRequest(url: string, init?: RequestInit, deps?: Deps): Promise<Response> {\n"
        "  const { fetch: fetchImpl } = resolveDeps(deps);\n  return fetchImpl(url, init);\n}\n"
        "export async function apiJson(url: string, init: RequestInit = {}, deps?: Deps): Promise<unknown> {\n"
        "  const res = await apiRequest(url, { ...init }, deps);\n  return res.json();\n}\n"
        'export const items = () => apiJson("/items");\n'
        'export const add = () => apiJson("/items", { method: "POST" });\n'
    )
    test = (
        'import { apiJson } from "../api";\nexport const t = () => apiJson("/t", {}, { fetch: async () => new '
        "Response() });\n"
    )
    files = {
        **BACKEND_FILES,
        **frontend_files(**{"src/deps.ts": deps, "src/api.ts": api, "src/__tests__/api.test.ts": test}),
    }
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert row.finding == Proven(
        (ClientSpec(kind="call", module="web/src/api.ts", export="apiJson", url_arg=0, init_arg=1),)
    )
    assert row.detail == ("apiJson (web/src/api.ts, via apiRequest → fetch): 2 calls, 2 match a route",)
    assert row.lines == ("fetch: called through apiRequest and apiJson",)


def test_a_fetch_held_in_a_let_leaves_every_client_out(with_toolchain: Path) -> None:
    source = (
        "export function apiFetch(url: string, init?: RequestInit) {\n  let impl = fetch;\n"
        "  return impl(url, init);\n}\n"
        'export const items = () => apiFetch("/items");\n'
    )
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    _reason, notes = left_out_clients(repo)
    assert (
        "Found apiFetch in web/src/api.ts:3, calls `impl`, which may be fetch, in a way init cannot prove, "
        "which a hand-written entry can name"
    ) in notes


def test_an_unrelated_object_with_a_fetch_property_changes_nothing(with_toolchain: Path) -> None:
    source = FETCH + "const myFetch = (u: string) => u;\nexport const options = { fetch: myFetch, prefetch: true };\n"
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    assert clients(repo).finding == Proven((FETCH_CLIENT,))


def test_a_chain_writes_its_outermost_wrapper(with_toolchain: Path) -> None:
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": CHAIN})})
    row = clients(repo)
    assert row.finding == Proven(
        (ClientSpec(kind="call", module="web/src/api.ts", export="apiJson", url_arg=0, init_arg=1),)
    )
    assert row.detail == ("apiJson (web/src/api.ts, via apiRequest → fetch): 2 calls, 2 match a route",)


def test_a_chain_beside_direct_fetch_calls_keeps_the_inner_wrapper_for_its_own_fetch(with_toolchain: Path) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": CHAIN, "src/list.ts": FETCH})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    inner = ClientSpec(kind="call", module="web/src/api.ts", export="apiRequest", url_arg=0, init_arg=1)
    outer = replace(inner, export="apiJson")
    assert row.finding == Proven((FETCH_CLIENT, inner, outer))
    assert row.detail == (
        "fetch: 1 call, 1 match a route",
        "apiRequest (web/src/api.ts, via fetch): no calls of its own; the clients that wrap it make them",
        "apiJson (web/src/api.ts, via apiRequest → fetch): 2 calls, 2 match a route",
    )


@pytest.mark.parametrize(("exact", "kept"), [(19, True), (17, False)], ids=["95%", "85%"])
def test_a_wrapper_needs_most_of_its_calls_exact(with_toolchain: Path, exact: int, kept: bool) -> None:
    source = APIFETCH + "".join(f'export const list{n} = () => apiFetch("/items");\n' for n in range(exact))
    source += "".join(f'export const me{n} = () => apiFetch("/users/me{n}");\n' for n in range(20 - exact))
    files = {**backend_files(gap=True), **frontend_files(**{"src/api.ts": source})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    if kept:
        assert row.finding == Proven((APIFETCH_CLIENT,))
    else:
        assert row.finding == LeftOut(
            "apiFetch: only 17 of its 20 API calls match a route exactly, under the 90% init requires"
        )


def test_a_refused_wrapper_is_named_with_its_reason(with_toolchain: Path) -> None:
    source = (
        FETCH + "export function apiPost(url: string, body: unknown) {\n"
        '  return fetch(url, { method: "POST", body: JSON.stringify(body) });\n}\n'
        'export const add = () => apiPost("/items", {});\n'
    )
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source})})
    reason, notes = left_out_clients(repo)
    assert reason.startswith("a function passes its parameter to a client in a way no client config expresses")
    assert notes == (
        "Found fetch in web/src/api.ts:2",
        # `fetch(url)` in `apiPost` counts too, now that `add`'s `/items` is followed to it.
        "fetch: only 1 of its 2 API calls match a route exactly, under the 90% init requires",
        (
            "Found apiPost in web/src/api.ts:4, sets the method (POST) and takes more than its URL, so a client "
            "config would read its next argument as the init object"
        ),
        "See " + docs_url("configuration.md#frontendclients"),
    )


# Replacements of the global `fetch` that send what their caller gave: the URL as it is, and the method with it.
_PUT = '{ ...init, method: "PUT" }'
_SEND = "const send = (to, options) => orig(to, options);\n"
_FORCE = 'const force = (o) => {\n  o.method = "PUT";\n};\n'
# Ones that send what their caller gave: `init` proposes `fetch` and says nothing.
KEEPING_REPLACEMENTS = {
    "plain": "window.fetch = (input, init) => orig(input, init);",
    "init-over-defaults": 'window.fetch = (input, init) => orig(input, { credentials: "include", ...init });',
    "get-under-the-init": 'window.fetch = (input, init) => orig(input, { method: "GET", ...init });',
    "headers-added": 'window.fetch = (input, init) => orig(input, { ...init, headers: { ...init?.headers, a: "1" } });',
    "header-written": (
        'window.fetch = (input, init = {}) => {\n  init.headers = { a: "1" };\n  return orig(input, init);\n};'
    ),
    "method-recased": (
        'window.fetch = (input, init = {}) => orig(input, { ...init, method: (init.method || "GET").toUpperCase() });'
    ),
    "method-destructured": (
        'window.fetch = (input, init = {}) => {\n  const { method = "GET" } = init;\n'
        "  return orig(input, { ...init, method: method.toUpperCase() });\n};"
    ),
    "method-written-recased": (
        "window.fetch = (input, init = {}) => {\n  init.method = init.method?.toUpperCase();\n"
        "  return orig(input, init);\n};"
    ),
    "method-written-default": (
        'window.fetch = (input, init = {}) => {\n  if (!init.method) init.method = "GET";\n'
        "  return orig(input, init);\n};"
    ),
    "a-default-of-its-own": 'window.fetch = (input, init) => orig(input, { ...init, method: init?.method || "POST" });',
    "init-defaulted": "window.fetch = (input, init) => {\n  init = init || {};\n  return orig(input, init);\n};",
    "init-filled": "window.fetch = (input, init) => {\n  init ??= {};\n  return orig(input, init);\n};",
    "init-or-empty": "window.fetch = (input, init) => orig(input, init ?? {});",
    "init-when-none": "window.fetch = (input, init) => {\n  if (!init) init = {};\n  return orig(input, init);\n};",
    "alias": "window.fetch = (input, init) => {\n  const options = init;\n  return orig(input, options);\n};",
    "init-copied": (
        "window.fetch = (input, init) => {\n  const options = { ...init, keepalive: true };\n"
        "  return orig(input, options);\n};"
    ),
    "exported": "export async function patched(input, init) {\n  return orig(input, init);\n}\nwindow.fetch = patched;",
    "named": "const patched = (input, init) => orig(input, init);\nwindow.fetch = patched;",
    "every-argument": "window.fetch = (...args) => orig(...args);",
    "rest-taken-apart": (
        "window.fetch = async (...args) => {\n  const [resource, config] = args;\n  console.log(resource);\n"
        "  return orig(resource, config);\n};"
    ),
    "element-merged": (
        "window.fetch = (...args) => {\n  args[1] = { ...args[1], keepalive: true };\n  return orig(...args);\n};"
    ),
    "arguments": "window.fetch = function () {\n  return orig.apply(this, arguments);\n};",
    "arguments-at": "window.fetch = function () {\n  return orig.call(this, arguments[0], arguments[1]);\n};",
    "applied-list": "window.fetch = function (input, init) {\n  return orig.apply(this, [input, init]);\n};",
    "applied-spread": "window.fetch = function (...args) {\n  return orig.apply(this, [...args]);\n};",
    "request": "window.fetch = (input, init) => orig(new Request(input, init));",
    "request-beside-an-init": (
        'window.fetch = (input, init) => orig(new Request(input, init), { credentials: "include" });'
    ),
    "request-of-every-argument": "window.fetch = (...args) => orig(new Request(...args));",
    "inner-function": (
        "window.fetch = (input, init) => {\n  const go = (to) => orig(to, init);\n  return go(input);\n};"
    ),
    "let-taken-apart-spread": (
        "window.fetch = async (...args) => {\n"
        "  let [resource, config] = args;\n"
        '  config = { ...config, credentials: "include" };\n'
        "  return orig(resource, config);\n"
        "};"
    ),
    "let-taken-apart-only-spread": (
        "window.fetch = async (...args) => {\n"
        "  let [resource, config] = args;\n"
        "  return orig(resource, { ...config });\n"
        "};"
    ),
    "var-taken-apart-spread": (
        "window.fetch = async (...args) => {\n"
        "  var [resource, config] = args;\n"
        '  config = { ...config, credentials: "include" };\n'
        "  return orig(resource, config);\n"
        "};"
    ),
    "let-taken-apart-with-a-default": (
        "window.fetch = async (...args) => {\n"
        "  let [resource, config = {}] = args;\n"
        "  config = { ...config, keepalive: true };\n"
        "  return orig(resource, config);\n"
        "};"
    ),
    "assigned-by-an-object-pattern": (
        "window.fetch = (input, init) => {\n"
        "  let method;\n"
        "  ({ method } = init || {});\n"
        "  return orig(input, { ...init, method });\n"
        "};"
    ),
    "assigned-by-a-renaming-pattern": (
        "window.fetch = (input, init) => {\n"
        "  let m;\n"
        '  ({ method: m = "GET" } = init);\n'
        "  return orig(input, { ...init, method: m });\n"
        "};"
    ),
    "parameter-assigned-again": (
        "window.fetch = (input, init) => {\n  init = { ...init, keepalive: true };\n  return orig(input, init);\n};"
    ),
    "request-of-a-request": (
        "window.fetch = (input, init) => {\n"
        "  const req = new Request(input, init);\n"
        '  return orig(new Request(req, { headers: { a: "1" } }));\n'
        "};"
    ),
    "init-beside-a-request": (
        "window.fetch = (input, init) => {\n"
        "  const req = new Request(input, init);\n"
        '  return orig(req, { headers: { a: "1" } });\n'
        "};"
    ),
    "query-appended": ('window.fetch = (input, init) => orig(input + "?t=1", init);'),
    "query-appended-in-a-template": ("window.fetch = (input, init) => orig(`${input}?_=${Date.now()}`, init);"),
    "query-appended-either-way": (
        'window.fetch = (input, init) => orig(input + (input.includes("?") ? "&" : "?") + "_=1", init);'
    ),
    "method-of-the-caller-as-a-string": (
        'window.fetch = (input, init) => orig(input, { ...init, method: String(init?.method || "GET").toUpperCase() });'
    ),
    "method-of-a-request-or-the-init": (
        'window.fetch = (input, init) => orig(input, { ...init, method: init?.method ?? input.method ?? "GET" });'
    ),
    "method-of-a-let": (
        "window.fetch = (input, init) => {\n"
        '  let method = init?.method || "GET";\n'
        "  method = method.toUpperCase();\n"
        "  return orig(input, { ...init, method });\n"
        "};"
    ),
    "method-of-the-rest-element": (
        "window.fetch = (...args) => {\n"
        "  const [input, init] = args;\n"
        "  return orig(input, { ...init, method: args[1]?.method });\n"
        "};"
    ),
    "method-of-the-caller-written-on-a-copy": (
        "window.fetch = (input, init) => {\n"
        "  const options = { ...init };\n"
        '  options.method = init?.method || "GET";\n'
        "  return orig(input, options);\n"
        "};"
    ),
    "host-put-before": ('window.fetch = (input, init) => orig("http://localhost:8000" + input, init);'),
    "host-put-before-in-a-template": ("window.fetch = (input, init) => orig(`https://api.example.com${input}`, init);"),
    "host-and-slash-put-before": ('window.fetch = (input, init) => orig("http://localhost:8000/" + input, init);'),
    "host-put-before-and-query-after": (
        'window.fetch = (input, init) => orig("http://localhost:8000" + input + "?t=1", init);'
    ),
    "method-of-the-caller-in-a-template": (
        'window.fetch = (input, init) => orig(input, { ...init, method: `${init?.method ?? "GET"}` });'
    ),
    "method-of-the-caller-in-a-template-recased": (
        'window.fetch = (input, init) => orig(input, { ...init, method: `${init?.method || "GET"}`.toUpperCase() });'
    ),
}
# Ones where what is sent is not proven either way: `init` proposes `fetch` and names the replacement.
UNPROVEN_REPLACEMENTS = {
    "assigned-to-a-new-object": (
        'window.fetch = (input, init) => orig(input, Object.assign({}, init, { credentials: "include" }));'
    ),
    "filled-after-it-is-made": (
        "window.fetch = (input, options) => {\n  const opts = {};\n  Object.assign(opts, options);\n"
        "  return orig(input, opts);\n};"
    ),
    "a-choice": (
        "window.fetch = (input, init) => orig(input, init ? { ...init, keepalive: true } : { keepalive: true });"
    ),
    "init-under-a-condition": "window.fetch = (input, init) => orig(input, window.on ? init : {});",
    "awaited-helper": (
        "const withAuth = async (o) => ({ ...o });\n"
        "window.fetch = async (input, init) => orig(input, await withAuth(init));"
    ),
    "init-from-a-helper": (
        'const tagged = (options) => ({ ...options, headers: { a: "1" } });\n'
        "window.fetch = (input, init) => orig(input, tagged(init));"
    ),
    "init-from-a-package": 'import { sign } from "signer";\nwindow.fetch = (input, init) => orig(input, sign(init));',
    "spread-of-another": (
        'const forced = () => ({ method: "PUT" });\n'
        "window.fetch = (input, init) => orig(input, { ...init, ...forced() });"
    ),
    "destructured-parameter": (
        "window.fetch = (input, { headers, ...rest } = {}) => orig(input, { ...rest, headers });"
    ),
    "init-held-by-a-let": (
        "window.fetch = (input, init) => {\n  let options = init || {};\n  return orig(input, options);\n};"
    ),
    "sent-by-a-helper": f"{_SEND}window.fetch = (input, init) => send(input, init);",
    "arguments-handed-on": "window.fetch = (...args) => {\n  console.log(args);\n  return orig(...args);\n};",
    "arguments-spliced": (
        'window.fetch = (...args) => {\n  args.splice(1, 1, { method: "PUT" });\n  return orig(...args);\n};'
    ),
    "a-helper-writes-the-arguments": (
        'const force = (a) => {\n  a[1].method = "PUT";\n};\n'
        "window.fetch = (...args) => {\n  force(args);\n  return orig(...args);\n};"
    ),
    "none-where-the-caller-gave-none": (
        "window.fetch = (input, init) => (init ? orig(input, { ...init, keepalive: true }) : orig(input));"
    ),
    "retried-without": (
        "window.fetch = async (input, init) => {\n  try {\n    return await orig(input, init);\n  } catch {\n"
        "    return orig(input);\n  }\n};"
    ),
    "init-when-undefined": (
        "window.fetch = (input, init) => {\n  if (init === undefined) init = {};\n  return orig(input, init);\n};"
    ),
    "request-kept-in-the-url-parameter": (
        "window.fetch = (input, init) => {\n  input = new Request(input, init);\n  return orig(input);\n};"
    ),
    "method-under-a-test": (
        "window.fetch = (input, init) => {\n"
        '  if (init?.method === "GET") return orig(input, { ...init, method: "POST" });\n'
        "  return orig(input, init);\n"
        "};"
    ),
    "url-rewritten": ('window.fetch = (input, init) => orig(input.replace("/a", "/b"), init);'),
    "url-chosen": ('window.fetch = (input, init) => orig(input.startsWith("/") ? `/base${input}` : input, init);'),
    "let-object-rest": (
        "window.fetch = (input, init) => {\n"
        "  let { headers, ...rest } = init;\n"
        "  return orig(input, { ...rest, headers });\n"
        "};"
    ),
    "assigned-by-an-array-pattern": (
        "window.fetch = async (...args) => {\n"
        "  let resource, config;\n"
        "  [resource, config] = args;\n"
        "  return orig(resource, { ...config });\n"
        "};"
    ),
    "assigned-by-a-rest-pattern": (
        "window.fetch = (input, init) => {\n"
        "  let rest, headers;\n"
        "  ({ headers, ...rest } = init);\n"
        "  return orig(input, { ...rest, headers });\n"
        "};"
    ),
    "nested-pattern": (
        "window.fetch = async (...args) => {\n"
        "  const [resource, { headers, ...rest } = {}] = args;\n"
        "  return orig(resource, { ...rest, headers });\n"
        "};"
    ),
    "nested-pattern-of-a-let": (
        "window.fetch = async (...args) => {\n"
        "  let [resource, { headers, ...rest } = {}] = args;\n"
        "  return orig(resource, { ...rest, headers });\n"
        "};"
    ),
    "let-assigned-later": (
        "window.fetch = (input, init) => {\n"
        "  let options;\n"
        "  options = { ...init };\n"
        "  return orig(input, options);\n"
        "};"
    ),
    "let-then-object-assign": (
        "window.fetch = (input, init) => {\n"
        "  let options = {};\n"
        "  Object.assign(options, init);\n"
        "  return orig(input, options);\n"
        "};"
    ),
    "let-then-for-in": (
        "window.fetch = (input, init) => {\n"
        "  let options = {};\n"
        "  for (const k in init) options[k] = init[k];\n"
        "  return orig(input, options);\n"
        "};"
    ),
    "spread-of-a-filled-let": (
        "window.fetch = (input, init) => {\n"
        "  let extra = {};\n"
        "  Object.assign(extra, init);\n"
        "  return orig(input, { ...extra });\n"
        "};"
    ),
    "arguments-copied": (
        "window.fetch = function () {\n"
        "  var copy = Array.prototype.slice.call(arguments);\n"
        "  return orig.apply(this, copy);\n"
        "};"
    ),
    "request-from-a-list": (
        "window.fetch = (input, init) => {\n"
        "  const all = [];\n"
        "  all.push(new Request(input, init));\n"
        "  return orig(all[0]);\n"
        "};"
    ),
    "request-from-a-function": (
        "window.fetch = (input, init) => {\n"
        "  const make = () => new Request(input, init);\n"
        "  const request = make();\n"
        "  return orig(request);\n"
        "};"
    ),
    "origin-added": ("window.fetch = (input, init) => orig(location.origin + input, init);"),
    "method-of-an-unknown": ("window.fetch = (input, init) => orig(input, { ...init, method: window.verb });"),
    "method-under-an-unknown-spread": (
        'window.fetch = (input, init) => orig(input, { ...init, method: "PUT", ...window.extra });'
    ),
    "method-getter": (
        "window.fetch = (input, init) => orig(input, { ...init, get method() { return init?.method; } });"
    ),
    "init-as-prototype": ("window.fetch = (input, init) => orig(input, { __proto__: init });"),
    "spread-of-an-unknown": ("window.fetch = (input, init) => orig(input, { ...window.extra });"),
    "init-rebuilt-and-written-back": (
        "window.fetch = (input, init) => {\n"
        "  const method = init?.method;\n"
        "  init = { headers: init?.headers };\n"
        "  init.method = method;\n"
        "  return orig(input, init);\n"
        "};"
    ),
    "method-written-when-undefined": (
        "window.fetch = (input, init = {}) => {\n"
        '  if (init.method === undefined) init.method = "GET";\n'
        "  return orig(input, init);\n"
        "};"
    ),
    "method-recased-under-a-test": (
        "window.fetch = (input, init = {}) => {\n"
        '  if (init.method === "post") init.method = "POST";\n'
        "  return orig(input, init);\n"
        "};"
    ),
    "get-deleted": (
        "window.fetch = (input, init) => {\n"
        '  if (init?.method === "GET") delete init.method;\n'
        "  return orig(input, init);\n"
        "};"
    ),
    "method-forced-to-the-same": (
        "window.fetch = (input, init) => {\n"
        '  if (init?.method === "post") return orig(input, { ...init, method: "POST" });\n'
        "  return orig(input, init);\n"
        "};"
    ),
    "retried-in-a-callback": ("window.fetch = (input, init) => orig(input, init).catch(() => orig(input));"),
    "literal-filled-later": (
        "window.fetch = (input, init) => {\n"
        '  const options = { method: "GET" };\n'
        "  Object.assign(options, init);\n"
        "  return orig(input, options);\n"
        "};"
    ),
    "literal-written-later": (
        "window.fetch = (input, init) => {\n"
        '  const options = { method: "GET" };\n'
        "  if (init?.method) options.method = init.method;\n"
        "  return orig(input, options);\n"
        "};"
    ),
    "written-on-one-of-two": (
        "window.fetch = (input, init) => {\n"
        "  const options = window.on ? init : {};\n"
        '  options.method = "PUT";\n'
        "  return orig(input, init);\n"
        "};"
    ),
    "written-by-a-helper-under-a-test": (
        "const force = (o) => {\n"
        '  if (o.dry) o.method = "PUT";\n'
        "};\n"
        "window.fetch = (input, init) => {\n"
        "  force(init);\n"
        "  return orig(input, init);\n"
        "};"
    ),
    "raw-url-logged-first": (
        'window.fetch = async (input, init) => {\n  orig("/log?u=" + input);\n  return orig(input, init);\n};'
    ),
    "raw-url-logged-after": (
        "window.fetch = async (input, init) => {\n"
        "  const res = await orig(input, init);\n"
        '  orig("/log?u=" + input);\n'
        "  return res;\n"
        "};"
    ),
    "method-logged": (
        'window.fetch = async (input, init) => {\n  orig("/log?m=" + init?.method);\n  return orig(input, init);\n};'
    ),
    "dropped-beside-an-unchanged-request": (
        "window.fetch = async (input, init) => {\n  orig(input);\n  return orig(input, init);\n};"
    ),
    "forced-beside-an-unchanged-request": (
        'window.fetch = async (input, init) => {\n  orig(input, { method: "HEAD" });\n  return orig(input, init);\n};'
    ),
    "prefixed-beside-an-unchanged-request": (
        'window.fetch = async (input, init) => {\n  orig("/mirror" + input, init);\n  return orig(input, init);\n};'
    ),
    "method-made-of-the-body": (
        'window.fetch = (input, init) => orig(input, { ...init, method: init.body ? "POST" : "GET" });'
    ),
    "method-made-in-a-const": (
        "window.fetch = (input, init) => {\n"
        '  const method = init.body ? "POST" : "GET";\n'
        "  return orig(input, { ...init, method });\n"
        "};"
    ),
    "method-looked-up": (
        'const VERBS = { a: "PUT" };\n'
        "window.fetch = (input, init) => orig(input, { ...init, method: VERBS[init.kind] });"
    ),
    "method-of-another-member": (
        'window.fetch = (input, init) => orig(input, { ...init, method: init.kind || "GET" });'
    ),
    "made-by-a-function": (
        'const wrap = (next) => (input, init) => next(input, { ...init, method: "PUT" });\n'
        "window.fetch = wrap(window.fetch);"
    ),
    "made-by-a-function-declaration": (
        "function patch(next) {\n"
        "  return function (input, init) {\n"
        '    return next.call(this, input, { ...init, method: "PUT" });\n'
        "  };\n"
        "}\n"
        "window.fetch = patch(window.fetch);"
    ),
    "made-by-a-function-logging": (
        "const wrap = (next) => (input, init) => {\n"
        "  log(input);\n"
        "  return next(input, init);\n"
        "};\n"
        "window.fetch = wrap(window.fetch);"
    ),
    "original-kept-on-window": (
        'window._fetch = window.fetch;\nwindow.fetch = (u, i) => window._fetch(u, { ...i, method: "PUT" });'
    ),
    "original-reflected": ("window.fetch = (...args) => Reflect.apply(orig, window, args);"),
    "never-calls-the-original": ('window.fetch = () => Promise.resolve(new Response("{}"));'),
    "path-after-a-host-for-some-calls": (
        'window.fetch = (input, init) => orig(input.startsWith("/s") ? "https://stats.example.com/c" + input '
        ": input, init);"
    ),
    "unread-part-after-a-host": (
        'window.fetch = (input, init) => orig("https://api.example.com/" + window.tenant + input, init);'
    ),
    "url-object-with-a-path-put-before": (
        'window.fetch = (input, init) => orig(new URL("/v1" + input, "http://localhost:8000"), init);'
    ),
    "method-made-in-a-template": (
        "window.fetch = (input, init) => orig(input, { ...init, method: `X-${init?.method}` });"
    ),
    "sent-as-an-argument-of-an-optional-call": ('window.fetch = (u, i) => window.logger?.wrap(orig("/proxy" + u, i));'),
    "sent-as-an-argument-further-down-an-optional-chain": (
        'window.fetch = (u, i) => window.logger?.sink.wrap(orig("/proxy" + u, i));'
    ),
    "sent-as-the-key-of-an-optional-access": 'window.fetch = (u, i) => window.seen?.[orig("/proxy" + u, i)];',
}
_METHOD = "with another method than its caller gave"
_DROPPED = "without the method its caller gave"
_URL = "to another URL than its caller gave"
# Ones that certainly send another method or URL: `init` leaves every client out and says why.
CHANGING_REPLACEMENTS = {
    "method-over": (_METHOD, f"window.fetch = (input, init) => orig(input, {_PUT});"),
    "method-under": (_METHOD, 'window.fetch = (input, init) => orig(input, { method: "PUT", ...init });'),
    "method-of-a-constant": (
        _METHOD,
        'const PUT = "PUT";\nwindow.fetch = (input, init) => orig(input, { ...init, method: PUT });',
    ),
    "on-a-copy": (
        _METHOD,
        f"window.fetch = (input, init) => {{\n  const options = {_PUT};\n  return orig(input, options);\n}};",
    ),
    "written": (_METHOD, 'window.fetch = (input, init) => {\n  init.method = "PUT";\n  return orig(input, init);\n};'),
    "written-on-a-copy": (
        _METHOD,
        (
            'window.fetch = (input, init) => {\n  const options = { ...init };\n  options.method = "PUT";\n'
            "  return orig(input, options);\n};"
        ),
    ),
    "rest-replaced": (
        _METHOD,
        (
            "window.fetch = (...args) => {\n  let [input, config] = args;\n"
            '  config = { method: "PUT" };\n  return orig(input, config);\n};'
        ),
    ),
    "written-by-a-helper": (
        _METHOD,
        f"{_FORCE}window.fetch = (input, init) => {{\n  force(init);\n  return orig(input, init);\n}};",
    ),
    "written-by-the-helper-that-returns-it": (
        _METHOD,
        (
            'const forced = (options) => {\n  options.method = "PUT";\n  return options;\n};\n'
            "window.fetch = (input, init) => orig(input, forced(init));"
        ),
    ),
    "written-through-an-alias": (
        _METHOD,
        (
            'window.fetch = (input, init) => {\n  const options = init;\n  options.method = "PUT";\n'
            "  return orig(input, options);\n};"
        ),
    ),
    "replaced": (
        _METHOD,
        'window.fetch = (input, init) => {\n  init = { method: "PUT" };\n  return orig(input, init);\n};',
    ),
    "exported": (
        _METHOD,
        f"export function patched(input, init) {{\n  return orig(input, {_PUT});\n}}\nwindow.fetch = patched;",
    ),
    "rest-method-over": (
        _METHOD,
        f"window.fetch = (...args) => {{\n  const [input, init] = args;\n  return orig(input, {_PUT});\n}};",
    ),
    "rest-written": (
        _METHOD,
        (
            "window.fetch = (...args) => {\n  const [input, config] = args;\n"
            '  config.method = "PUT";\n  return orig(...args);\n};'
        ),
    ),
    "element-replaced": (
        _METHOD,
        'window.fetch = (...args) => {\n  args[1] = { method: "PUT" };\n  return orig(...args);\n};',
    ),
    "arguments-written": (
        _METHOD,
        'window.fetch = function () {\n  arguments[1].method = "PUT";\n  return orig.apply(this, arguments);\n};',
    ),
    "arguments-written-through-a-name": (
        _METHOD,
        (
            'window.fetch = function () {\n  const a = arguments;\n  a[1].method = "PUT";\n'
            "  return orig.apply(this, arguments);\n};"
        ),
    ),
    "applied-list": (
        _METHOD,
        f"window.fetch = function (input, init) {{\n  return orig.apply(this, [input, {_PUT}]);\n}};",
    ),
    "init-dropped": (_DROPPED, "window.fetch = (input, init) => orig(input);"),
    "init-undefined": (_DROPPED, "window.fetch = (input, init) => orig(input, undefined);"),
    "init-null": (_DROPPED, "window.fetch = (input, init) => orig(input, null);"),
    "new-init": (_DROPPED, "window.fetch = (input, init) => orig(input, { headers: init?.headers });"),
    "empty-init": (_DROPPED, "window.fetch = (input, init) => orig(input, {});"),
    "method-deleted": (
        _DROPPED,
        "window.fetch = (input, init) => {\n  delete init.method;\n  return orig(input, init);\n};",
    ),
    "dropped-by-call": (_DROPPED, "window.fetch = function (input) {\n  return orig.call(this, input);\n};"),
    "dropped-by-apply": (_DROPPED, "window.fetch = function (input) {\n  return orig.apply(this, [input]);\n};"),
    "installed-under-a-test": (_DROPPED, "if (window.on) {\n  window.fetch = (input, init) => orig(input);\n}"),
    "url-prefixed": (_URL, 'window.fetch = (input, init) => orig("/proxy" + input, init);'),
    "url-suffixed": (_URL, 'window.fetch = (input, init) => orig(input + "/json", init);'),
    "url-prefixed-by-a-constant": (
        _URL,
        'const API = "/api";\nwindow.fetch = (input, init) => orig(API + input, init);',
    ),
    "url-prefixed-after-an-unknown": (
        _URL,
        "window.fetch = (input, init) => orig(`${window.base}/api${input}`, init);",
    ),
    "host-and-path-put-before": (
        _URL,
        'window.fetch = (input, init) => orig("http://localhost:8000/v1" + input, init);',
    ),
    "host-and-path-in-a-template": (
        _URL,
        "window.fetch = (input, init) => orig(`http://localhost:8000/v1${input}`, init);",
    ),
    "host-constant-and-path": (
        _URL,
        'const HOST = "https://api.example.com";\nwindow.fetch = (input, init) => orig(`${HOST}/v1${input}`, init);',
    ),
    "scheme-less-host-and-path": (_URL, 'window.fetch = (input, init) => orig("//api.example.com/v1" + input, init);'),
    "host-put-before-and-path-after": (
        _URL,
        'window.fetch = (input, init) => orig("http://localhost:8000" + input + "/json", init);',
    ),
    "sent-as-an-argument-of-a-call": (
        _URL,
        'window.fetch = (u, i) => window.logger.wrap(orig("/proxy" + u, i));',
    ),
    "sent-before-an-optional-chain": (
        _URL,
        'window.fetch = (u, i) => orig("/proxy" + u, i)?.then((r) => r);',
    ),
}
_MAY_CHANGE = " replaces `fetch` and may change what is sent; calls are read as their callers write them."
_AXIOS = 'import axios from "axios";\nexport const http = axios.create({ baseURL: "/" });\n'
_FETCH_APP = 'export const items = () => fetch("/items");\n'


def _patched_repo(repo: Path, patch: str, api: str = _FETCH_APP, file: str = "patch.js") -> Path:
    files = {
        "web/package.json": PACKAGE.replace('"react": "19"', '"react": "19", "axios": "1"'),
        f"web/src/{file}": f"const orig = window.fetch;\n{patch}\nexport {{}};\n",
        "web/src/api.js": api,
    }
    return committed_repo(repo, {**BACKEND_FILES, **files})


@pytest.mark.parametrize("patch", KEEPING_REPLACEMENTS.values(), ids=KEEPING_REPLACEMENTS)
def test_a_replaced_fetch_that_keeps_its_request_is_not_mentioned(with_toolchain: Path, patch: str) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    assert (row.finding, note_texts(row)) == (Proven((FETCH_CLIENT,)), ()), row.lines


@pytest.mark.parametrize("patch", UNPROVEN_REPLACEMENTS.values(), ids=UNPROVEN_REPLACEMENTS)
def test_a_replaced_fetch_that_may_change_its_request_is_named(with_toolchain: Path, patch: str) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines
    [note] = note_texts(row)
    assert note.startswith("web/src/patch.js:")
    assert note.endswith(_MAY_CHANGE)


@pytest.mark.parametrize(("why", "patch"), CHANGING_REPLACEMENTS.values(), ids=CHANGING_REPLACEMENTS)
def test_a_replaced_fetch_that_changes_its_request_stops_the_proposal(
    with_toolchain: Path, why: str, patch: str
) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    assert isinstance(row.finding, LeftOut), row.finding
    assert not why or any("in web/src/patch.js:" in line and line.endswith(why) for line in row.lines), row.lines


def test_a_replacement_the_app_also_calls_is_a_client_beside_fetch(with_toolchain: Path) -> None:
    patch = (
        "export function patched(input, init) {\n  return orig(input, init);\n}\n"
        'window.fetch = patched;\nexport const extra = () => patched("/items");'
    )
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    assert row.finding == Proven((FETCH_CLIENT, replace(APIFETCH_CLIENT, module="web/src/patch.js", export="patched")))
    [said] = row.lines
    assert "client_reference_not_called" in said


def _overloaded(head: str, body: str = "return orig(input, init);") -> str:
    signature = f"{head}(input: string): Promise<Response>;\n"
    other = f"{head}(input: Request, init?: RequestInit): Promise<Response>;\n"
    return f"{signature}{other}{head}(input: any, init?: any) {{ {body} }}\n"


_PREFIXED = 'return orig("/proxy" + input, init);'
_PASSING = _overloaded("function patched")
_PASSING_METHOD = f"class P {{\n{_overloaded('go')}}}\n"
# TypeScript, where what a name declares first may have no body: `init` reads what runs, and says nothing of a
# function that is only declared.
DECLARED_REPLACEMENTS = {
    "overloads": f"{_PASSING}window.fetch = patched;",
    "overloads-through-object-assign": f"{_PASSING}Object.assign(window, {{ fetch: patched }});",
    "overloads-of-a-method": f"{_PASSING_METHOD}window.fetch = new P().go;",
    "overloads-of-a-bound-method": f"{_PASSING_METHOD}const p = new P();\nwindow.fetch = p.go.bind(p);",
    "declared-function": "declare function patched(input: string): Promise<Response>;\nwindow.fetch = patched;",
    "abstract-method": (
        "abstract class P {\n  abstract go(input: string): Promise<Response>;\n  wire() { window.fetch = this.go; }\n}"
    ),
    "method-of-a-declared-class": (
        "declare class P { go(input: string): Promise<Response>; }\ndeclare const p: P;\nwindow.fetch = p.go;"
    ),
    "expression-body": "const patched = (input: any, init?: any) => orig(input, init);\nwindow.fetch = patched;",
}
DECLARED_REPLACEMENTS_THAT_CHANGE = {
    "overloads": f"{_overloaded('function patched', _PREFIXED)}window.fetch = patched;",
    "overloads-of-a-method": f"class P {{\n{_overloaded('go', _PREFIXED)}}}\nwindow.fetch = new P().go;",
    "expression-body": (
        'const patched = (input: any, init?: any) => orig("/proxy" + input, init);\nwindow.fetch = patched;'
    ),
}


@pytest.mark.parametrize("patch", DECLARED_REPLACEMENTS.values(), ids=DECLARED_REPLACEMENTS)
def test_a_replacement_declared_without_a_body_does_not_stop_the_scan(with_toolchain: Path, patch: str) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch, file="patch.ts"))
    assert (row.finding, note_texts(row)) == (Proven((FETCH_CLIENT,)), ()), row.lines


@pytest.mark.parametrize("patch", DECLARED_REPLACEMENTS_THAT_CHANGE.values(), ids=DECLARED_REPLACEMENTS_THAT_CHANGE)
def test_the_body_of_an_overloaded_replacement_is_judged(with_toolchain: Path, patch: str) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch, file="patch.ts"))
    assert isinstance(row.finding, LeftOut), row.finding
    assert any("in web/src/patch.ts:" in line and line.endswith(_URL) for line in row.lines), row.lines


def test_a_helper_with_overloads_is_followed_from_a_replacement(with_toolchain: Path) -> None:
    patch = f"{_overloaded('function send')}window.fetch = (input, init) => send(input, init);"
    row = clients(_patched_repo(with_toolchain / "repo", patch, file="patch.ts"))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines
    [note] = note_texts(row)
    assert note.startswith("web/src/patch.ts:")


_OVERLOADS = (
    "(url: string): Promise<Response>;\n{head}(url: string, init: RequestInit): Promise<Response>;\n"
    "{head}(url: string, init?: RequestInit) {{ return fetch(url, init); }}\n"
)


@pytest.mark.parametrize(
    ("head", "tail"),
    [
        pytest.param("export function apiFetch", "", id="exported"),
        pytest.param("export default function apiFetch", "", id="default export"),
        pytest.param("function apiFetch", "export { apiFetch };\n", id="exported by name"),
    ],
)
def test_an_overloaded_wrapper_is_a_call_client_with_the_implementations_init(
    with_toolchain: Path, head: str, tail: str
) -> None:
    load = "apiFetch" if "default" in head else "{ apiFetch }"
    use = f'import {load} from "./api";\nexport const a = () => apiFetch("/items");\n'
    use += 'export const b = () => apiFetch("/items", { method: "POST" });\n'
    api = head + _OVERLOADS.format(head=head) + tail
    repo = committed_repo(
        with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api, "src/use.ts": use})}
    )
    row = clients(repo)
    assert row.finding == Proven((APIFETCH_CLIENT,)), row.lines
    assert row.detail[0].endswith("2 calls, 2 match a route"), row.detail


_BESIDE = {
    "unproven": "window.fetch = (input, init) => orig(input, window.on ? init : {});",
    "another-method": f"window.fetch = (input, init) => orig(input, {_PUT});",
    "no-init": "window.fetch = (input, init) => orig(input);",
    "another-url": 'window.fetch = (input, init) => orig("/proxy" + input, init);',
    "url-not-read": (
        "window.fetch = (input, init) => {\n  const all = [new Request(input, init)];\n  return orig(all[0]);\n};"
    ),
    "url-maybe-changed": 'window.fetch = (input, init) => orig(input.replace("/a", "/b"), init);',
}
_NOT_THROUGH_FETCH = {
    "an-instance": f'{_AXIOS}export const items = () => http.get("/items");\n',
    "a-wrapper-of-an-instance": (
        f'{_AXIOS}export const read = (path) => http.get(path);\nexport const items = () => read("/items");\n'
    ),
    "beside-another-service": (
        f'{_AXIOS}export const items = () => http.get("/items");\n'
        'export const stars = () => fetch("https://api.example.com/stars");\n'
    ),
}


@pytest.mark.parametrize("api", _NOT_THROUGH_FETCH.values(), ids=_NOT_THROUGH_FETCH)
@pytest.mark.parametrize("patch", _BESIDE.values(), ids=_BESIDE)
def test_a_replaced_fetch_says_nothing_of_a_client_that_does_not_go_through_it(
    with_toolchain: Path, patch: str, api: str
) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch, api))
    assert isinstance(row.finding, Proven), row.lines
    assert "fetch" not in [spec.name for spec in row.finding.value]
    assert note_texts(row) == ()


def test_one_client_through_fetch_is_enough_for_the_replacement_to_count(with_toolchain: Path) -> None:
    api = f'{_AXIOS}export const items = () => http.get("/items");\nexport const more = () => fetch("/items");\n'
    row = clients(_patched_repo(with_toolchain / "repo", _BESIDE["another-method"], api))
    assert isinstance(row.finding, Proven), row.finding
    assert [spec.kind for spec in row.finding.value] == ["instance"]
    assert unread_clients(row) == (UnreadClient("fetch", "web/src/api.js"),)


def test_a_wrapper_of_fetch_goes_through_the_replacement(with_toolchain: Path) -> None:
    api = 'export const read = (path) => fetch(path);\nexport const items = () => read("/items");\n'
    row = clients(_patched_repo(with_toolchain / "forced", _BESIDE["another-method"], api))
    assert isinstance(row.finding, LeftOut), row.finding
    row = clients(_patched_repo(with_toolchain / "unproven", _BESIDE["unproven"], api))
    assert isinstance(row.finding, Proven), row.lines
    assert note_texts(row) == (f"web/src/patch.js:2{_MAY_CHANGE}",)


def test_what_a_replaced_fetch_requests_does_not_hide_a_call_that_is_not_read(with_toolchain: Path) -> None:
    api = 'export const items = () => fetch("/items");\nexport const more = () => fetch(window.next);\n'
    row = clients(_patched_repo(with_toolchain / "repo", _BESIDE["url-not-read"], api))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines
    [said] = row.lines
    assert "web/src/api.js:2" in said


_EXPORTING = "(url, init) => fetch(url, init);\n"
_UMD = "(function (root, factory) {\n  factory(exports);\n})(this, function (exports) {\n"


def _exporting_clients(repo: Path, api: str) -> Row[tuple[ClientSpec, ...]]:
    use = 'const { api } = require("./api");\nexport const items = () => api("/items");\n'
    files = {"web/package.json": PACKAGE, "web/src/api.js": api, "web/src/use.js": use}
    return clients(committed_repo(repo, {**BACKEND_FILES, **files}))


@pytest.mark.parametrize("target", ["exports.api", "module.exports.api", 'exports["api"]', 'module.exports["api"]'])
def test_a_wrapper_exported_from_a_commonjs_file_is_a_call_client(with_toolchain: Path, target: str) -> None:
    row = _exporting_clients(with_toolchain / "repo", f"{target} = {_EXPORTING}")
    assert row.finding == Proven((replace(APIFETCH_CLIENT, module="web/src/api.js", export="api"),)), row.lines


_UNNAMED = "which a client config cannot name"
_HAND = "which a hand-written entry can name"
_INSIDE = f"is a CommonJS export written inside a function or a block, {_HAND}"


@pytest.mark.parametrize(
    ("api", "why"),
    [
        pytest.param(
            f"exports.api = {_EXPORTING}exports.api = {_EXPORTING}",
            f"is a CommonJS export written more than once, {_UNNAMED}",
            id="exported twice",
        ),
        pytest.param(
            f"module.exports = {{ api: null }};\nmodule.exports.api = {_EXPORTING}",
            f"is a CommonJS export written more than once, {_UNNAMED}",
            id="over a member of the whole export",
        ),
        pytest.param(
            f"if (window.on) exports.api = {_EXPORTING}",
            f"is a CommonJS export that loading its file may not write, {_UNNAMED}",
            id="exported under a test",
        ),
        pytest.param(
            f"const key = 'api';\nexports[key] = {_EXPORTING}",
            f"is a CommonJS export under a computed key, {_UNNAMED}",
            id="exported under a computed key",
        ),
        pytest.param(
            f"exports.default = {_EXPORTING}",
            f"is the `default` export of a CommonJS file, {_UNNAMED}",
            id="the default export",
        ),
        pytest.param(
            f"module.exports = {_EXPORTING}", f"is the whole `module.exports`, {_UNNAMED}", id="the whole export"
        ),
        pytest.param(
            f"module.exports = {{ other: 1 }};\nmodule.exports.api = {_EXPORTING}",
            f"is an export of a CommonJS file that also assigns `module.exports` whole, {_UNNAMED}",
            id="added to the whole export",
        ),
        pytest.param(
            f"exports.api = {_EXPORTING}module.exports = {{ other: 1 }};\n",
            f"is an export of a CommonJS file that also assigns `module.exports` whole, {_UNNAMED}",
            id="left out by a later whole export",
        ),
        pytest.param(
            f"export {{}};\nexports.api = {_EXPORTING}",
            f"is an `exports` member written in a file that has `import` or `export`, {_UNNAMED}",
            id="in a module with import syntax",
        ),
        pytest.param(f"(() => {{\n  exports.api = {_EXPORTING}}})();\n", _INSIDE, id="in a function called at once"),
        pytest.param(f"try {{\n  exports.api = {_EXPORTING}}} catch {{}}\n", _INSIDE, id="in a block"),
        pytest.param(
            _UMD + f"  var x;\n  x = 1;\n  exports.api = void 0;\n  exports.api = {_EXPORTING}}});\n",
            f"is an export that a UMD factory writes, {_HAND}",
            id="in a UMD factory",
        ),
        pytest.param(
            f"register(function (exports) {{\n  exports.api = {_EXPORTING}}});\n",
            f"is a nested function or a returned closure, {_UNNAMED}",
            id="on a parameter of a callback",
        ),
        pytest.param(
            _UMD + f"  exports.default = {_EXPORTING}" + "});\n",
            f"is a nested function or a returned closure, {_UNNAMED}",
            id="the default export in a UMD factory",
        ),
        pytest.param(
            _UMD + f"  exports.api = {_EXPORTING}" + "});\nmodule.exports = { other: 1 };\n",
            f"is a nested function or a returned closure, {_UNNAMED}",
            id="in a UMD factory beside a whole module.exports",
        ),
        pytest.param(
            _UMD + f"  exports.api = {_EXPORTING}" + "  exports.api = () => null;\n});\n",
            f"is a nested function or a returned closure, {_UNNAMED}",
            id="written twice in a UMD factory",
        ),
        pytest.param(
            _UMD + f"  var send = exports.api || ({_EXPORTING[:-2]});\n" + "});\n",
            f"is a nested function or a returned closure, {_UNNAMED}",
            id="beside an operator in a UMD factory",
        ),
    ],
)
def test_a_commonjs_export_no_wrapper_is_made_of_says_what_it_is(with_toolchain: Path, api: str, why: str) -> None:
    row = _exporting_clients(with_toolchain / "repo", api)
    assert isinstance(row.finding, LeftOut), row.finding
    assert any(why in line for line in row.lines), row.lines


@pytest.mark.parametrize(
    "member", ["api: (url, init) => fetch(url, init)", "api(url, init) { return fetch(url, init); }"]
)
def test_a_wrapper_in_module_exports_is_named_as_one_a_hand_written_entry_reads(
    with_toolchain: Path, member: str
) -> None:
    row = _exporting_clients(with_toolchain / "repo", f"module.exports = {{ {member} }};\n")
    assert isinstance(row.finding, LeftOut), row.finding
    told = "a member of `module.exports`, which a hand-written entry can name"
    assert any(told in line for line in row.lines), row.lines


# `init` refuses only a change made on every call: under a test or a loop, in a `try` that catches, in a callback or
# after a statement that can leave, it is only named.
@pytest.mark.parametrize(
    ("patch", "every_call"),
    [
        pytest.param(
            'window.fetch = async (u, i) => {\n  return orig(u, { ...i, method: "PUT" });\n};',
            True,
            id="plain-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  return orig("/proxy" + u, i);\n};',
            True,
            id="plain-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  return orig(u);\n};",
            True,
            id="plain-dropped",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  log(u);\n  return orig("/proxy" + u, i);\n};',
            True,
            id="after-a-statement-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  for (const p of skip) log(p);\n  return orig(u);\n};",
            True,
            id="after-a-loop-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  for (const p of skip) if (p) break;\n"
            '  return orig(u, { ...i, method: "PUT" });\n'
            "};",
            True,
            id="after-a-loop-that-breaks-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  switch (u) {\n"
            "    case 1:\n"
            "      break;\n"
            "  }\n"
            '  return orig("/proxy" + u, i);\n'
            "};",
            True,
            id="after-a-switch-that-breaks-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  done: {\n"
            "    if (u) break done;\n"
            "    log(u);\n"
            "  }\n"
            "  return orig(u);\n"
            "};",
            True,
            id="after-a-labelled-break-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  skip.forEach((p) => {\n"
            "    return p;\n"
            "  });\n"
            '  return orig(u, { ...i, method: "PUT" });\n'
            "};",
            True,
            id="after-a-nested-return-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  try {\n    log(u);\n  } catch {}\n  return orig("/proxy" + u, i);\n};',
            True,
            id="after-a-try-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  {\n    return orig(u);\n  }\n};",
            True,
            id="in-a-block-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  try {\n"
            '    return orig(u, { ...i, method: "PUT" });\n'
            "  } finally {\n"
            "    log(u);\n"
            "  }\n"
            "};",
            True,
            id="in-a-try-finally-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  await ready;\n  return orig("/proxy" + u, i);\n};',
            True,
            id="after-an-await-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            '  if (u) return orig(u, { ...i, method: "PUT" });\n'
            "  return other(u, i);\n"
            "};",
            False,
            id="if-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  if (u) return orig("/proxy" + u, i);\n  return other(u, i);\n};',
            False,
            id="if-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  if (u) return orig(u);\n  return other(u, i);\n};",
            False,
            id="if-dropped",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  if (u) return other(u, i);\n  else return orig("/proxy" + u, i);\n};',
            False,
            id="else-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  for (let n = 0; n < 3; n++) return orig(u);\n"
            "  return other(u, i);\n"
            "};",
            False,
            id="for-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            '  for (const p of skip) return orig(u, { ...i, method: "PUT" });\n'
            "  return other(u, i);\n"
            "};",
            False,
            id="for-of-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            '  for (const p in skip) return orig("/proxy" + u, i);\n'
            "  return other(u, i);\n"
            "};",
            False,
            id="for-in-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  while (u) return orig(u);\n  return other(u, i);\n};",
            False,
            id="while-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  do {\n"
            '    if (u) return orig(u, { ...i, method: "PUT" });\n'
            "  } while (u);\n"
            "  return other(u, i);\n"
            "};",
            False,
            id="do-while-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  switch (u) {\n"
            "    case 1:\n"
            '      return orig("/proxy" + u, i);\n'
            "  }\n"
            "  return other(u, i);\n"
            "};",
            False,
            id="switch-case-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  switch (u) {\n"
            "    case 1:\n"
            "      return other(u, i);\n"
            "    default:\n"
            "      return orig(u);\n"
            "  }\n"
            "};",
            False,
            id="switch-default-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  try {\n"
            "    log(u);\n"
            '    return orig(u, { ...i, method: "PUT" });\n'
            "  } catch {\n"
            "    return other(u, i);\n"
            "  }\n"
            "};",
            False,
            id="try-body-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  try {\n"
            "    return other(u, i);\n"
            "  } catch {\n"
            '    return orig("/proxy" + u, i);\n'
            "  }\n"
            "};",
            False,
            id="catch-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  if (u) return other(u, i);\n  return orig(u);\n};",
            False,
            id="after-an-early-return-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  if (u) {\n"
            "    return other(u, i);\n"
            "  } else {\n"
            "    log(u);\n"
            "  }\n"
            '  return orig(u, { ...i, method: "PUT" });\n'
            "};",
            False,
            id="after-an-if-else-return-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  if (u) {\n"
            "    if (i) return other(u, i);\n"
            "  }\n"
            '  return orig("/proxy" + u, i);\n'
            "};",
            False,
            id="after-a-nested-if-return-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  for (const p of skip) if (u.startsWith(p)) return other(u, i);\n"
            "  return orig(u);\n"
            "};",
            False,
            id="after-a-loop-return-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  while (u) return other(u, i);\n"
            '  return orig(u, { ...i, method: "PUT" });\n'
            "};",
            False,
            id="after-a-while-return-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  switch (u) {\n"
            "    case 1:\n"
            "      return other(u, i);\n"
            "  }\n"
            '  return orig("/proxy" + u, i);\n'
            "};",
            False,
            id="after-a-switch-return-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  try {\n"
            "    return await other(u, i);\n"
            "  } catch {}\n"
            "  return orig(u);\n"
            "};",
            False,
            id="after-a-try-return-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  try {\n"
            "    log(u);\n"
            "  } catch {\n"
            "    return other(u, i);\n"
            "  }\n"
            '  return orig(u, { ...i, method: "PUT" });\n'
            "};",
            False,
            id="after-a-catch-return-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  try {\n"
            "    log(u);\n"
            "  } finally {\n"
            "    if (u) return other(u, i);\n"
            "  }\n"
            '  return orig("/proxy" + u, i);\n'
            "};",
            False,
            id="after-a-finally-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  done: {\n    if (u) return other(u, i);\n  }\n  return orig(u);\n};",
            False,
            id="after-a-labelled-return-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  done: {\n"
            "    if (u) break done;\n"
            '    return orig(u, { ...i, method: "PUT" });\n'
            "  }\n"
            "  return other(u, i);\n"
            "};",
            False,
            id="after-a-labelled-break-past-it-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            "  for (const p of skip) {\n"
            "    if (p) continue;\n"
            '    return orig("/proxy" + u, i);\n'
            "  }\n"
            "  return other(u, i);\n"
            "};",
            False,
            id="after-a-continue-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  if (!u) throw new Error(u);\n  return orig(u);\n};",
            False,
            id="after-a-throw-dropped",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  return u ? orig(u, { ...i, method: "PUT" }) : other(u, i);\n};',
            False,
            id="ternary-forced",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            '  return u ? (i ? other(u, i) : orig("/proxy" + u, i)) : other(u, i);\n'
            "};",
            False,
            id="nested-ternary-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  return u && orig(u);\n};",
            False,
            id="and-dropped",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  return other(u, i) || orig(u, { ...i, method: "PUT" });\n};',
            False,
            id="or-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  return other(u, i) ?? orig("/proxy" + u, i);\n};',
            False,
            id="nullish-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  let sent = other(u, i);\n  sent ||= orig(u);\n  return sent;\n};",
            False,
            id="or-assigned-dropped",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  return skip.on?.(orig(u, { ...i, method: "PUT" }));\n};',
            False,
            id="optional-call-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  return ready.then(() => orig("/proxy" + u, i));\n};',
            False,
            id="then-callback-prefixed",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n  return Promise.all(skip.map(async () => orig(u)));\n};",
            False,
            id="async-callback-dropped",
        ),
        pytest.param(
            "window.fetch = async (u, i) => {\n"
            '  setTimeout(() => orig(u, { ...i, method: "PUT" }), 0);\n'
            "  return other(u, i);\n"
            "};",
            False,
            id="timeout-callback-forced",
        ),
        pytest.param(
            'window.fetch = async (u, i) => {\n  const later = () => orig("/proxy" + u, i);\n  return other(u, i);\n};',
            False,
            id="a-function-not-called-prefixed",
        ),
        pytest.param(
            "const force = (o) => {\n"
            '  o.method = "PUT";\n'
            "};\n"
            "window.fetch = (u, i) => {\n"
            "  force(i);\n"
            "  return orig(u, i);\n"
            "};",
            True,
            id="helper",
        ),
        pytest.param(
            'const opts = {};\nopts.method = "PUT";\nwindow.fetch = (u, i) => orig(u, opts);',
            True,
            id="module-write",
        ),
        pytest.param(
            "const force = (o) => {\n"
            "  if (!o) return;\n"
            '  o.method = "PUT";\n'
            "};\n"
            "window.fetch = (u, i) => {\n"
            "  force(i);\n"
            "  return orig(u, i);\n"
            "};",
            False,
            id="helper-after-a-return",
        ),
        pytest.param(
            "const force = (o) => {\n"
            '  for (const k of skip) o.method = "PUT";\n'
            "};\n"
            "window.fetch = (u, i) => {\n"
            "  force(i);\n"
            "  return orig(u, i);\n"
            "};",
            False,
            id="helper-in-a-loop",
        ),
        pytest.param(
            "const force = (o) => {\n"
            '  o.method = "PUT";\n'
            "};\n"
            "window.fetch = (u, i) => {\n"
            "  if (!u) return other(u, i);\n"
            "  force(i);\n"
            "  return orig(u, i);\n"
            "};",
            False,
            id="helper-called-after-a-return",
        ),
        pytest.param(
            "const force = async (o) => {\n"
            "  await ready;\n"
            '  o.method = "PUT";\n'
            "};\n"
            "window.fetch = (u, i) => {\n"
            "  force(i);\n"
            "  return orig(u, i);\n"
            "};",
            False,
            id="async-helper",
        ),
        pytest.param(
            "const force = function* (o) {\n"
            '  o.method = "PUT";\n'
            "};\n"
            "window.fetch = (u, i) => {\n"
            "  force(i);\n"
            "  return orig(u, i);\n"
            "};",
            False,
            id="generator-helper",
        ),
        pytest.param(
            'window.fetch = (u, i) => {\n  for (const k of skip) i.method = "PUT";\n  return orig(u, i);\n};',
            False,
            id="write-in-a-loop",
        ),
        pytest.param(
            "window.fetch = (u, i) => {\n"
            "  for (const k of skip) if (k) return other(u, i);\n"
            '  i.method = "PUT";\n'
            "  return orig(u, i);\n"
            "};",
            False,
            id="write-after-a-loop-return",
        ),
        pytest.param(
            'window.fetch = (u, i) => {\n  u && (i.method = "PUT");\n  return orig(u, i);\n};',
            False,
            id="write-under-and",
        ),
        pytest.param(
            'window.fetch = (u, i) => {\n  for (const k of skip) i = { method: "PUT" };\n  return orig(u, i);\n};',
            False,
            id="init-assigned-in-a-loop",
        ),
        pytest.param(
            "window.fetch = (u, i) => {\n"
            "  try {\n"
            "    check(u);\n"
            '    i = { method: "PUT" };\n'
            "  } catch {}\n"
            "  return orig(u, i);\n"
            "};",
            False,
            id="init-assigned-in-a-try",
        ),
        pytest.param(
            'window.fetch = (u, i) => {\n  let to = u;\n  if (u) to = "/proxy" + to;\n  return orig(to, i);\n};',
            False,
            id="url-assigned-under-a-test",
        ),
        pytest.param(
            "window.fetch = (u, i) => {\n"
            "  let to = u;\n"
            "  for (const p of skip) to = p + to;\n"
            "  return orig(to, i);\n"
            "};",
            False,
            id="url-assigned-in-a-loop",
        ),
        pytest.param(
            "window.fetch = (u, i) => {\n"
            "  let to = u;\n"
            "  switch (u) {\n"
            "    case 1:\n"
            '      to = "/proxy" + u;\n'
            "  }\n"
            "  return orig(to, i);\n"
            "};",
            False,
            id="url-assigned-in-a-switch",
        ),
        pytest.param(
            "window.fetch = (u, i) => {\n"
            "  let to = u;\n"
            "  try {\n"
            '    to = "/proxy" + u;\n'
            "  } catch {}\n"
            "  return orig(to, i);\n"
            "};",
            False,
            id="url-assigned-in-a-try",
        ),
        pytest.param(
            "window.fetch = (u, i) => {\n  let to = u;\n  if (!u) return other(u, i);\n  return orig(to, i);\n};",
            False,
            id="url-after-a-return",
        ),
        pytest.param(
            'window.fetch = (u, i) => orig(window.to || "/proxy" + u, i);',
            False,
            id="url-or",
        ),
    ],
)
def test_a_change_to_a_replaced_fetchs_request_is_certain_only_on_every_call(
    with_toolchain: Path, patch: str, every_call: bool
) -> None:
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    if every_call:
        assert isinstance(row.finding, LeftOut), row.finding
    else:
        assert row.finding == Proven((FETCH_CLIENT,)), row.lines


def test_a_change_beside_a_request_a_helper_passes_on_unchanged_is_only_named(with_toolchain: Path) -> None:
    patch = f'{_SEND}window.fetch = (input, init) => {{\n  orig("/log?u=" + input);\n  return send(input, init);\n}};'
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines


def test_a_call_on_the_line_of_a_replaced_fetchs_request_is_still_counted(with_toolchain: Path) -> None:
    patch = "window.fetch = (u, i) => orig(cfg.base + u, i); export const more = () => fetch(cfg.other());"
    row = clients(_patched_repo(with_toolchain / "repo", patch))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines
    [said] = row.lines
    assert "1 diagnostic" in said


def test_a_replacement_exported_by_a_key_is_read(with_toolchain: Path) -> None:
    patch = 'const orig = window.fetch;\nexports["patched"] = (u, i) => orig(u, i);\nwindow.fetch = exports.patched;\n'
    files = {"web/package.json": PACKAGE, "web/src/patch.js": patch, "web/src/api.js": _FETCH_APP}
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **files}))
    assert row.finding == Proven((FETCH_CLIENT,)), row.lines


def request_json(init: str, *, params: str = "url, options", before: str = "") -> str:
    return (
        f"export async function requestJson({params}) {{\n{before}"
        f"  const response = await fetch(url, {init});\n  return response.json();\n}}\n"
        'export const items = () => requestJson("/items");\n'
        'export const add = () => requestJson("/items", { method: "POST" });\n'
    )


def javascript_clients(repo: Path, source: str) -> Row[tuple[ClientSpec, ...]]:
    files = {"web/package.json": PACKAGE, "web/src/api.js": source}
    return clients(committed_repo(repo, {**BACKEND_FILES, **files}))


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(request_json('{ cache: "no-store", ...options }'), id="as is"),
        pytest.param(request_json('{ cache: "no-store", ...(options || {}) }'), id="or empty"),
        pytest.param(request_json('{ cache: "no-store", ...(options ?? {}) }'), id="nullish empty"),
        pytest.param(request_json('{ ...((options) || ({})), cache: "no-store" }'), id="parenthesized, first"),
        pytest.param(request_json("{ ...(options || {}) }", params="url, options = {}"), id="with a default"),
        pytest.param(
            request_json('{ ...(options || {}), headers: { "X-A": "1", ...options?.headers } }'), id="beside headers"
        ),
        pytest.param(request_json("init", before="  const init = { ...(options || {}) };\n"), id="into a const"),
    ],
)
def test_a_wrapper_that_spreads_its_init_on_is_a_call_client(with_toolchain: Path, source: str) -> None:
    row = javascript_clients(with_toolchain / "repo", source)
    assert row.finding == Proven((replace(APIFETCH_CLIENT, module="web/src/api.js", export="requestJson"),))
    assert row.detail == ("requestJson (web/src/api.js, via fetch): 2 calls, 2 match a route",)


@pytest.mark.parametrize("spread", ["...(init || {})", "...(init ?? {})"], ids=["or empty", "nullish empty"])
def test_an_outer_wrapper_and_a_method_that_spread_their_init_or_an_empty_object_are_proven(
    with_toolchain: Path, spread: str
) -> None:
    chain = CHAIN.replace("{ ...init,", f"{{ {spread},")
    assert spread in chain
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": chain})}
    row = clients(committed_repo(with_toolchain / "chain", files))
    assert row.finding == Proven(
        (ClientSpec(kind="call", module="web/src/api.ts", export="apiJson", url_arg=0, init_arg=1),)
    )
    method = ITEMS_CLIENT.replace("...init,", f"{spread},")
    assert spread in method
    files = {**PROJECT_BACKEND, **frontend_files(**{"src/items.ts": method})}
    assert clients(committed_repo(with_toolchain / "method", files)).finding == Proven((ITEMS_CLIENT_SPEC,))


BESIDE = "the init it passes on to fetch sets the method beside its own init, so the method of its calls is not known"
MAY_SET = "a spread in the init of fetch may set the method, so the method of its calls is not known"


@pytest.mark.parametrize(
    ("source", "why"),
    [
        pytest.param(request_json('{ ...(options || {}), method: "GET" }'), BESIDE, id="method after"),
        pytest.param(request_json('{ method: "GET", ...(options ?? {}) }'), BESIDE, id="method before"),
        pytest.param(request_json('{ ...(options || { method: "PUT" }) }'), MAY_SET, id="a method when there is none"),
        pytest.param(
            request_json("{ ...(options || fallback) }", before='  const fallback = { method: "PUT" };\n'),
            MAY_SET,
            id="another object when there is none",
        ),
        pytest.param(
            request_json("{ ...(options || {}), ...base }", before='  const base = { method: "PUT" };\n'),
            "another spread in the init of fetch may set the method, so the method of its calls is not known",
            id="a second spread with a method",
        ),
        pytest.param(
            request_json("{ ...(options || {}) }", before='  options.method = "PUT";\n'),
            "assigns to its parameter `options` before passing it on",
            id="mutated",
        ),
        pytest.param(
            request_json("{ ...(options || {}) }", before="  tweak(options);\n"),
            "passes `options` to `tweak`, so the method of its calls is not known",
            id="escapes",
        ),
        pytest.param(
            request_json("init", before='  const init = { ...(options || {}) };\n  init.method = "PUT";\n'),
            "assigns to a member of `init`, so the method of its calls is not known",
            id="the copy mutated",
        ),
        pytest.param(
            request_json("{ ...(options || {}) }", before="  tweak({ ...(options || {}) });\n"),
            "spreads `options` into an object it does not pass on as is, so the method of its calls is not known",
            id="spread elsewhere",
        ),
        pytest.param(
            request_json("{ ...(options || {}) }", before="  const other = options || {};\n  tweak(other);\n"),
            "uses `options` in `options || {}`, so the method of its calls is not known",
            id="bound outside a spread",
        ),
    ],
)
def test_a_wrapper_whose_init_may_change_the_method_is_refused(with_toolchain: Path, source: str, why: str) -> None:
    row = javascript_clients(with_toolchain / "repo", source)
    assert isinstance(row.finding, LeftOut), row.finding
    assert [line.partition(", ")[2] for line in row.lines if line.startswith("Found requestJson")] == [why]


EXTRA = "  const extra = {};\n"
WITH_EXTRA = "{ ...options, ...extra }"
SPREAD_MAY_SET = "another spread in the init of fetch may set the method, so the method of its calls is not known"


def written_to(name: str) -> str:
    return f"a write to `{name}` may set the method in the init of fetch, so the method of its calls is not known"


@pytest.mark.parametrize(
    ("source", "why"),
    [
        pytest.param(
            request_json(WITH_EXTRA, before=EXTRA + '  extra.method = "PUT";\n'), SPREAD_MAY_SET, id="second spread"
        ),
        pytest.param(
            'const extra = {};\nextra.method = "PUT";\n' + request_json(WITH_EXTRA),
            SPREAD_MAY_SET,
            id="second spread of a module const",
        ),
        pytest.param(
            request_json(WITH_EXTRA, before=EXTRA + '  Object.assign(extra, { method: "PUT" });\n'),
            SPREAD_MAY_SET,
            id="second spread assigned over",
        ),
        pytest.param(
            request_json("init", before='  const init = { ...options };\n  [init.method] = ["PUT"];\n'),
            "assigns to a member of `init`, so the method of its calls is not known",
            id="the copy destructured into",
        ),
        pytest.param(
            request_json("options", before='  for (options.method of ["PUT"]);\n'),
            "assigns to a member of `options`, so the method of its calls is not known",
            id="the parameter looped into",
        ),
        pytest.param(
            request_json("init", params="url", before='  const init = {};\n  init.method = "PUT";\n'),
            written_to("init"),
            id="no init parameter",
        ),
        pytest.param(
            request_json("init", params="url", before='  const init = { method: "GET" };\n  init.method = "PUT";\n'),
            written_to("init"),
            id="no init parameter, over a method",
        ),
    ],
)
def test_a_wrapper_whose_init_object_is_written_is_refused(with_toolchain: Path, source: str, why: str) -> None:
    row = javascript_clients(with_toolchain / "repo", source)
    assert isinstance(row.finding, LeftOut), row.finding
    assert [line.partition(", ")[2] for line in row.lines if line.startswith("Found requestJson")] == [why]


TAKES = "  const { skipAuth, ...rest } = options || {};\n"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(request_json("{ ...rest }", before=TAKES), id="or empty"),
        pytest.param(
            request_json('{ cache: "no-store", ...rest }', before=TAKES.replace("||", "??")), id="nullish empty"
        ),
        pytest.param(
            request_json("rest", params="url, options = {}", before=TAKES.replace(" || {}", "")), id="bare rest"
        ),
        pytest.param(request_json("{ ...rest }", params="url, { skipAuth, ...rest } = {}"), id="in the parameters"),
        pytest.param(request_json("rest", params="url, { skipAuth, ...rest } = {}"), id="parameter rest as is"),
        pytest.param(
            request_json(
                '{ headers: { a: "1", ...headers }, ...rest }',
                params="url, options = {}",
                before="  const { headers, ...rest } = options;\n",
            ),
            id="headers taken out",
        ),
        pytest.param(
            request_json(
                "{ ...rest, headers, body: JSON.stringify(body) }",
                params="url, options = {}",
                before="  const { body, headers, ...rest } = options;\n",
            ),
            id="body and headers taken out",
        ),
        pytest.param(
            request_json("{ ...more }", before=TAKES + "  const { retry, ...more } = rest;\n"), id="a rest of a rest"
        ),
        pytest.param(
            request_json("options", before="  const { timeout } = options || {};\n  setTimeout(stop, timeout);\n"),
            id="only read apart",
        ),
    ],
)
def test_a_wrapper_that_passes_on_the_rest_of_its_init_is_proposed(
    with_toolchain: Path, typescript_toolchain: ts_bridge.Toolchain, source: str
) -> None:
    repo = with_toolchain / "repo"
    row = javascript_clients(repo, source)
    client = replace(APIFETCH_CLIENT, module="web/src/api.js", export="requestJson")
    assert row.finding == Proven((client,)), row.lines
    scan = route_map.scan_frontend(repo, replace(frontend(repo), clients=(FETCH_CLIENT, client)), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    assert sorted(call["method"] for call in scan.calls) == ["GET", "POST"]
    assert scan.problems == []


SPREAD = "a spread in the init of fetch may set the method, so the method of its calls is not known"


def passed_as(name: str) -> str:
    return f"passes `{name}` as the init of fetch, so the method of its calls is not known"


@pytest.mark.parametrize(
    ("source", "why"),
    [
        pytest.param(
            request_json("{ ...rest }", params="url, options = {}", before="  const { method, ...rest } = options;\n"),
            SPREAD,
            id="method taken out",
        ),
        pytest.param(
            request_json("rest", params="url, { method, ...rest } = {}"), passed_as("rest"), id="out of a parameter"
        ),
        pytest.param(
            request_json(
                "{ method, ...rest }",
                params="url, options = {}",
                before='  const { method = "GET", ...rest } = options;\n',
            ),
            SPREAD,
            id="method put back",
        ),
        pytest.param(
            request_json(
                "rest",
                params="url, options = {}, key",
                before="  const { [key]: taken, ...rest } = options;\n",
            ),
            passed_as("rest"),
            id="a key that cannot be read",
        ),
        pytest.param(
            request_json("rest", params="url, options = {}", before="  let { a, ...rest } = options;\n"),
            passed_as("rest"),
            id="a rest that may be replaced",
        ),
        pytest.param(
            request_json("{ ...rest }", before=TAKES + '  rest.method = "PUT";\n'),
            "assigns to a member of `rest`, so the method of its calls is not known",
            id="the rest written",
        ),
        pytest.param(
            request_json("{ ...rest }", before=TAKES + '  Object.assign(rest, { method: "PUT" });\n'),
            "passes `rest` to `Object.assign`, so the method of its calls is not known",
            id="the rest assigned over",
        ),
        pytest.param(
            request_json("rest", params='url, { a, ...rest } = { method: "PUT" }'),
            'its init parameter\'s default `{ method: "PUT" }` may set the method',
            id="a default that sets it",
        ),
    ],
)
def test_a_wrapper_whose_rest_may_change_the_method_is_refused(with_toolchain: Path, source: str, why: str) -> None:
    row = javascript_clients(with_toolchain / "repo", source)
    assert isinstance(row.finding, LeftOut), row.finding
    assert [line.partition(", ")[2] for line in row.lines if line.startswith("Found requestJson")] == [why]


USES_ARGUMENTS = "uses `arguments`, through which it may change what it passes on"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            request_json("init", params="url, init = {}", before='  arguments[1].method = "PUT";\n'), id="set"
        ),
        pytest.param(
            'function force(a) {\n  a[1].method = "PUT";\n}\n'
            + request_json("init", params="url, init = {}", before="  force(arguments);\n"),
            id="handed on",
        ),
        pytest.param(request_json("init", params="url, init", before='  arguments[0] = "/other";\n'), id="the URL"),
        pytest.param(
            request_json("init", params="url, init", before="  const set = () => (arguments[1] = {});\n  set();\n"),
            id="in an arrow function",
        ),
    ],
)
def test_a_wrapper_that_uses_arguments_is_refused(with_toolchain: Path, source: str) -> None:
    row = javascript_clients(with_toolchain / "repo", source)
    assert isinstance(row.finding, LeftOut), row.finding
    assert [line.partition(", ")[2] for line in row.lines if line.startswith("Found requestJson")] == [USES_ARGUMENTS]


@pytest.mark.parametrize(
    "before",
    [
        pytest.param("  if (arguments.length > 2) return null;\n", id="counted"),
        pytest.param("  const n = function () {\n    return arguments[0];\n  };\n  n(1);\n", id="of another function"),
        pytest.param("  const o = { arguments: 1 };\n  o.arguments = 2;\n", id="a property of that name"),
    ],
)
def test_a_wrapper_that_cannot_change_its_init_through_arguments_is_a_call_client(
    with_toolchain: Path, before: str
) -> None:
    row = javascript_clients(with_toolchain / "repo", request_json("init", params="url, init", before=before))
    assert row.finding == Proven((replace(APIFETCH_CLIENT, module="web/src/api.js", export="requestJson"),))


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            request_json(WITH_EXTRA, before=EXTRA + "  extra.headers = {};\n  extra.body = 1;\n"),
            id="second spread",
        ),
        pytest.param(
            'const extra = { headers: {} };\nextra.headers["X-A"] = "1";\n' + request_json(WITH_EXTRA),
            id="second spread of a module const",
        ),
        pytest.param(
            request_json("{ ...options, ...(url ? { body: url } : undefined), ...(url ? null : { cache: 1 }) }"),
            id="second spread that may be undefined or null",
        ),
    ],
)
def test_a_wrapper_whose_init_object_has_other_members_written_is_a_call_client(
    with_toolchain: Path, source: str
) -> None:
    row = javascript_clients(with_toolchain / "repo", source)
    assert row.finding == Proven((replace(APIFETCH_CLIENT, module="web/src/api.js", export="requestJson"),))


def test_init_writes_a_wrapper_that_spreads_its_init_or_an_empty_object_and_routes_reads_each_method(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = (
        "export async function requestJson(url, options) {\n"
        '  const response = await fetch(url, { cache: "no-store", ...(options || {}) });\n'
        "  return response.json();\n}\n"
    )
    app = (
        'import { requestJson } from "./api";\n'
        "export default function App() {\n"
        '  requestJson("/api/items");\n'
        '  requestJson("/api/items", { method: "POST" });\n'
        "  fetch('/api/users');\n"
        "  return <main />;\n}\n"
    )
    repo = package_backend(
        with_toolchain / "repo",
        **{
            "backend/app/api/items.py": ITEMS + '\n\n@router.post("/items")\ndef add():\n    return {}\n',
            "frontend/package.json": REACT_PACKAGE,
            "frontend/src/api.js": api,
            "frontend/src/App.jsx": app,
        },
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert 'kind = "call"\nmodule = "frontend/src/api.js"\nexport = "requestJson"\n' in text
    capsys.readouterr()
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["dump", "routes", "--json", "--repo-root", str(repo)]) == 0
    routes = json.loads(capsys.readouterr().out)
    assert sorted((m["frontend"]["method"], m["frontend"]["path"], m["confidence"]) for m in routes["matches"]) == [
        ("GET", "/api/items", "exact"),
        ("GET", "/api/users", "exact"),
        ("POST", "/api/items", "exact"),
    ]
    assert routes["diagnostics"] == []


def test_init_writes_a_wrapper_with_its_path_prefix_as_base_path(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = (
        "export function api(path: string, init?: RequestInit) {\n  return fetch(`/api${path}`, init);\n}\n"
        'export const items = () => api("/items");\n'
    )
    repo = package_backend(with_toolchain / "repo", **frontend_files("frontend", **{"src/api.ts": source}))
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert (
        '[[frontend.clients]]\nkind = "call"\nmodule = "frontend/src/api.ts"\nexport = "api"\nbase_path = "/api"\n'
        in text
    )
    capsys.readouterr()
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    assert routes["summary"]["matched_calls"] == 1
    assert not [d for d in routes["diagnostics"] if d.get("stage") == "frontend routes"]


@pytest.mark.parametrize(("line", "status"), [("", 2), ('base_path = ""\n', 0), ('base_path = "/"\n', 0)])
def test_a_client_whose_path_is_stripped_before_the_backend_matches_with_an_empty_base_path(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str], line: str, status: int
) -> None:
    source = (
        "export const api = (path: string, init?: RequestInit) => fetch(`/api${path}`, init);\n"
        'export const list = () => api("/items");\n'
        'export const add = () => api("/items", { method: "POST" });\n'
    )
    config = (
        '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n'
        '[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n'
        '[[frontend.clients]]\nkind = "global"\nname = "fetch"\nsame_origin_only = true\n'
        f'[[frontend.clients]]\nkind = "call"\nmodule = "web/src/api.ts"\nexport = "api"\n{line}'
    )
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": source}), CONFIG_REL: config}
    repo = committed_repo(with_toolchain / "repo", files)
    assert cli.main(["dump", "routes", "--json", "--repo-root", str(repo)]) == status
    routes = json.loads(capsys.readouterr().out)
    matched = sorted((m["frontend"]["method"], m["frontend"]["path"], m["confidence"]) for m in routes["matches"])
    assert matched == [("GET", "/items", "exact"), ("POST", "/items", "exact")]
    said = [d["message"] for d in routes["diagnostics"]]
    assert ["(base_path_missing)" in m for m in said] == ([True] if status else [])


def test_init_writes_an_unnamed_default_export_as_the_default_client(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = "export default (path: string, init?: RequestInit) => fetch(`/api${path}`, init);\n"
    main = 'import api from "./api";\nexport const items = () => api("/items");\n'
    files = frontend_files("frontend", **{"src/api.ts": api, "src/main.ts": main})
    repo = package_backend(with_toolchain / "repo", **files)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    client = 'kind = "call"\nmodule = "frontend/src/api.ts"\nexport = "default"\nbase_path = "/api"\n'
    assert f"[[frontend.clients]]\n{client}" in text
    capsys.readouterr()
    assert cli.main(["dump", "routes", "--json", "--repo-root", str(repo)]) == 0
    routes = json.loads(capsys.readouterr().out)
    assert [(m["frontend"]["path"], m["confidence"]) for m in routes["matches"]] == [("/api/items", "exact")]
    assert routes["diagnostics"] == []


# Two modules' clients that go by one name, and how each is imported and configured.
SAME_NAMED = {
    "unnamed-defaults": ("export default ", "default", "import {} from"),
    "one-export-name": ("export const api = ", "api", "import {{ api as {} }} from"),
}


@pytest.mark.parametrize("files", [("a", "b"), ("b", "a")], ids=["listed", "reversed"])
@pytest.mark.parametrize("name", SAME_NAMED)
def test_init_writes_clients_of_two_modules_that_go_by_one_name(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str], name: str, files: tuple[str, str]
) -> None:
    export, exported, imports = SAME_NAMED[name]
    first, second = (f"src/{each}.ts" for each in files)
    sources = {
        first: f"{export}(path: string, init?: RequestInit) => fetch(`/api${{path}}`, init);\n",
        second: f"{export}(path: string) => fetch(`/api${{path}}`);\n",
        "src/main.ts": (
            f'{imports.format("items")} "./{files[0]}";\n{imports.format("users")} "./{files[1]}";\n'
            'export const a = () => items("/items");\nexport const b = () => users("/users");\n'
        ),
    }
    repo = package_backend(with_toolchain / "repo", **frontend_files("frontend", **sources))
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    for module in (first, second):
        assert f'module = "frontend/{module}"\nexport = "{exported}"\nbase_path = "/api"\n' in text
    out = capsys.readouterr().out
    assert cli.main(["dump", "routes", "--json", "--repo-root", str(repo)]) == 0
    routes = json.loads(capsys.readouterr().out)
    matched = sorted((m["frontend"]["path"], m["frontend"]["client"], m["confidence"]) for m in routes["matches"])
    assert matched == [
        ("/api/items", f"{exported} (frontend/{first})", "exact"),
        ("/api/users", f"{exported} (frontend/{second})", "exact"),
    ]
    assert routes["diagnostics"] == []
    assert f"{exported} (frontend/src/a.ts), {exported} (frontend/src/b.ts)" in flat(out)


ITEMS_CLIENT = """\
export class ItemsClient {
  private readonly fetchImpl: typeof fetch;
  private readonly itemsUrl: string;
  constructor(private readonly options: { projectId: string; fetchImpl?: typeof fetch }) {
    this.fetchImpl = options.fetchImpl ?? fetch;
    this.itemsUrl = `/projects/${encodeURIComponent(options.projectId)}/items`;
  }
  async addItem() {
    return this.request(this.itemsUrl, { method: "POST" });
  }
  async getItem(id: string) {
    return this.request(`${this.itemsUrl}/${encodeURIComponent(id)}`);
  }
  private async request(url: string, init?: RequestInit) {
    return this.fetchImpl.call(globalThis, url, { ...init, credentials: "same-origin" });
  }
}
"""
ITEMS_CLIENT_SPEC = ClientSpec(
    kind="method", module="web/src/items.ts", export="ItemsClient", member="request", url_arg=0, init_arg=1
)
PROJECT_BACKEND = {
    "app/__init__.py": "",
    "app/main.py": (
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
        '@app.get("/projects/{project_id}/items/{item_id}")\ndef item(project_id: str, item_id: str):\n'
        "    return {}\n\n\n"
        '@app.post("/projects/{project_id}/items")\ndef add(project_id: str):\n    return {}\n'
    ),
}


def test_a_method_wrapper_is_proposed_as_a_method_client_and_fetch_dropped(with_toolchain: Path) -> None:
    files = {**PROJECT_BACKEND, **frontend_files(**{"src/items.ts": ITEMS_CLIENT})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert row.finding == Proven((ITEMS_CLIENT_SPEC,))
    assert row.lines == ("fetch: called through ItemsClient.request",)


def test_a_method_wrapper_given_a_fetch_in_non_test_code_is_refused_with_its_reason(with_toolchain: Path) -> None:
    make = (
        'import { ItemsClient } from "./items";\ndeclare const custom: typeof fetch;\n'
        'export const make = () => new ItemsClient({ projectId: "p", fetchImpl: custom });\n'
    )
    files = {**PROJECT_BACKEND, **frontend_files(**{"src/items.ts": ITEMS_CLIENT, "src/make.ts": make})}
    reason, notes = left_out_clients(committed_repo(with_toolchain / "repo", files))
    assert reason == "init cannot prove a client; write the list by hand"
    assert any("Found ItemsClient.request in web/src/make.ts:3" in note and "fetchImpl" in note for note in notes), (
        notes
    )


BASE_CLIENT = """\
export class BaseClient {
  private readonly fetchImpl: typeof fetch;
  constructor(private readonly base: string, options: { fetchImpl?: typeof fetch } = {}) {
    this.fetchImpl = options.fetchImpl ?? fetch;
  }
  async response(path: string) {
    return this.fetchImpl.call(globalThis, `${this.base}${path}`);
  }
}
export const fetchList = (client: BaseClient) => client.response("/projects/p/items");
"""
SPREAD_USE = (
    'import { ItemsClient } from "./items";\n'
    "export function useItems(options: { auth: string }) {\n"
    '  return new ItemsClient({ projectId: "p", ...options });\n}\n'
)


POST_ONLY = (
    "export function apiPost(url: string, body: unknown) {\n"
    '  return fetch(url, { method: "POST", body: JSON.stringify(body) });\n}\n'
    'export const add = () => apiPost("/items", {});\n'
)
SEE = "See " + docs_url("configuration.md#frontendclients")


def refused_clients(repo: Path) -> Row[tuple[ClientSpec, ...]]:
    row = clients(repo)
    assert isinstance(row.finding, LeftOut), row.finding
    return row


def test_a_refused_method_is_shown_as_toml_beside_a_proven_one(with_toolchain: Path) -> None:
    sources = {"src/items.ts": ITEMS_CLIENT}
    control = clients(committed_repo(with_toolchain / "control", {**PROJECT_BACKEND, **frontend_files(**sources)}))
    assert control.finding == Proven((ITEMS_CLIENT_SPEC,))
    assert control.blocks == ()

    changed = {**PROJECT_BACKEND, **frontend_files(**sources, **{"src/base.ts": BASE_CLIENT})}
    row = clients(committed_repo(with_toolchain / "changed", changed))
    assert row.finding == Proven((ITEMS_CLIENT_SPEC,)), row.lines
    # The method's own request is a `fetch` the scan cannot read, and no written client covers it.
    assert unread_clients(row) == (
        UnreadClient("fetch", "web/src/base.ts"),
        UnreadClient("BaseClient.response", "web/src/base.ts"),
    )
    [named] = [line for line in row.lines if line.startswith("Found BaseClient.response in web/src/base.ts:7, ")]
    assert "builds its URL from `this.base`" in named
    assert not named.endswith("hand-written entry can name it")
    [entry] = row.blocks
    assert entry.text == "Add BaseClient.response once its base_path is filled in:"
    assert entry.block == (
        "[[frontend.clients]]",
        'kind = "method"',
        'module = "web/src/base.ts"',
        'export = "BaseClient"',
        'member = "response"',
        "base_path = <the prefix this.base holds>",
    )
    assert entry.after == SEE


def test_a_refused_method_alone_gets_an_entry_to_complete(with_toolchain: Path) -> None:
    row = refused_clients(
        committed_repo(with_toolchain / "repo", {**PROJECT_BACKEND, **frontend_files(**{"src/base.ts": BASE_CLIENT})})
    )
    [entry] = row.blocks
    assert entry.text == "Add BaseClient.response once its base_path is filled in:"
    assert entry.block[0] == "[[frontend.clients]]"
    member = entry.block.index('member = "response"')
    assert entry.block[member + 1] == "base_path = <the prefix this.base holds>"
    assert entry.block[member + 2 :] == ("", "[[frontend.unread]]", 'client = "fetch"', 'file = "web/src/base.ts"')


_REPLACED = (
    "a replacement of the global `fetch` does not send what its callers give it, so their calls would be read wrong"
)
_TWO_WRAPPERS = (
    "export const get = (path) => fetch(path);\nexport const read = (path, init) => fetch(path, init);\n"
    'export const a = () => get("/items");\nexport const b = () => read("/items");\n'
    'export const c = () => fetch("/items");\n'
)
# What a frontend with a replaced `fetch` may hold beside its wrappers.
REPLACED_BESIDE = {
    "the replacement alone": _TWO_WRAPPERS,
    "a wrapper no config expresses too": _TWO_WRAPPERS + POST_ONLY,
    "a wrapper only a hand-written entry names too": (
        _TWO_WRAPPERS
        + "export function held(path, init) {\n  let impl = fetch;\n  return impl(path, init);\n}\n"
        + 'export const d = () => held("/items");\n'
    ),
}


@pytest.mark.parametrize("api", REPLACED_BESIDE.values(), ids=REPLACED_BESIDE)
def test_a_replaced_fetch_gives_its_own_reason_and_offers_no_client(with_toolchain: Path, api: str) -> None:
    row = refused_clients(_patched_repo(with_toolchain / "repo", _BESIDE["another-method"], api))
    assert row.finding == LeftOut(_REPLACED), row.lines
    assert row.blocks == ()
    assert any("in web/src/patch.js:" in line and line.endswith(_METHOD) for line in row.lines), row.lines


def test_a_refusal_no_config_expresses_has_no_entry_beside_a_proven_client(with_toolchain: Path) -> None:
    sources = {"src/items.ts": ITEMS_CLIENT, "src/post.ts": POST_ONLY}
    row = clients(committed_repo(with_toolchain / "repo", {**PROJECT_BACKEND, **frontend_files(**sources)}))
    assert row.finding == Proven((ITEMS_CLIENT_SPEC,)), row.lines
    [found] = [line for line in row.lines if line.startswith("Found apiPost")]
    assert "hand-written" not in found
    assert row.blocks == ()


def test_a_spread_into_the_options_of_a_method_wrapper_is_named_as_what_may_pass_the_fetch(
    with_toolchain: Path,
) -> None:
    files = {**PROJECT_BACKEND, **frontend_files(**{"src/items.ts": ITEMS_CLIENT, "src/use.ts": SPREAD_USE})}
    row = clients(committed_repo(with_toolchain / "changed", files))
    assert isinstance(row.finding, LeftOut)
    assert any(
        "Found ItemsClient.request in web/src/use.ts:3" in line
        and "whose spread `...options` (line 3) may pass `fetchImpl`" in line
        for line in row.lines
    )


def test_init_writes_a_method_client_and_the_route_analysis_reads_its_calls(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = package_backend(
        with_toolchain / "repo",
        **{
            "backend/app/main.py": "from fastapi import FastAPI\nfrom app.api.items import router\n\n"
            "app = FastAPI()\napp.include_router(router)\n",
            "backend/app/api/items.py": PROJECT_BACKEND["app/main.py"]
            .replace(
                "from fastapi import FastAPI\n\napp = FastAPI()",
                "from fastapi import APIRouter\n\nrouter = APIRouter()",
            )
            .replace("@app.", "@router."),
        },
        **frontend_files("frontend", **{"src/items.ts": ITEMS_CLIENT}),
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert (
        '[[frontend.clients]]\nkind = "method"\nmodule = "frontend/src/items.ts"\n'
        'export = "ItemsClient"\nmember = "request"\n'
    ) in text
    assert 'name = "fetch"' not in text
    capsys.readouterr()
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    assert routes["summary"]["matched_calls"] == 2
    assert sorted((m["frontend"]["method"], m["frontend"]["path"], m["confidence"]) for m in routes["matches"]) == [
        ("GET", "/projects/{encodeURIComponent_options_projectId}/items/{encodeURIComponent_id}", "exact"),
        ("POST", "/projects/{encodeURIComponent_options_projectId}/items", "exact"),
    ]
    assert not [d for d in routes["diagnostics"] if d.get("stage") == "frontend routes"]


REACT_PACKAGE = json.dumps(
    {"name": "web", "dependencies": {"react": "19", "react-dom": "19"}, "devDependencies": {"vite": "7"}}
)
REACT_MAIN = (
    'import { createRoot } from "react-dom/client";\nimport App from "./App";\n'
    'createRoot(document.getElementById("root")).render(<App />);\n'
)
REACT_APP = (
    'import { useEffect, useState } from "react";\nimport Users from "./Users";\n'
    "export default function App() {\n  const [items, setItems] = useState([]);\n"
    "  useEffect(() => {\n"
    "    fetch('/api/items').then((res) => res.json()).then(setItems);\n"
    "  }, []);\n"
    "  return <main>{items.length}<Users /></main>;\n}\n"
)
REACT_USERS = (
    'import { useEffect } from "react";\n'
    "export default function Users() {\n"
    "  useEffect(() => {\n    fetch('/api/users');\n  }, []);\n"
    "  return <ul />;\n}\n"
)


def test_init_writes_a_javascript_frontend_and_the_route_analysis_matches_its_fetch_calls(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = package_backend(
        with_toolchain / "repo",
        **{
            "frontend/package.json": REACT_PACKAGE,
            "frontend/index.html": '<div id="root"></div>\n<script type="module" src="/src/main.jsx"></script>\n',
            "frontend/src/main.jsx": REACT_MAIN,
            "frontend/src/App.jsx": REACT_APP,
            "frontend/src/Users.js": REACT_USERS,
        },
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert '[frontend]\nroot = "frontend"\n' in text
    assert "tsconfig =" not in text
    assert 'kind = "global"\nname = "fetch"' in text
    capsys.readouterr()
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    assert routes["summary"]["matched_calls"] == 2
    assert sorted((m["frontend"]["method"], m["frontend"]["path"], m["confidence"]) for m in routes["matches"]) == [
        ("GET", "/api/items", "exact"),
        ("GET", "/api/users", "exact"),
    ]


def test_init_keeps_a_wrapper_a_javascript_file_exports_with_module_exports(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = package_backend(
        with_toolchain / "repo",
        **{
            "frontend/package.json": REACT_PACKAGE,
            "frontend/src/api.js": (
                "async function apiJson(url, init) {\n  return fetch(url, init);\n}\nmodule.exports = { apiJson };\n"
            ),
            "frontend/src/App.jsx": (
                'const { apiJson } = require("./api");\n'
                "export default function App() {\n  apiJson('/api/items');\n  apiJson('/api/users');\n"
                "  return <main />;\n}\n"
            ),
        },
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert 'kind = "call"' in text
    assert 'export = "apiJson"' in text
    capsys.readouterr()
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    assert routes["summary"]["matched_calls"] == 2


def test_without_a_backend_row_no_client_is_proposed(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", frontend_files(**{"src/api.ts": FETCH}))
    assert shape_frontend.CLIENTS_LABEL not in detect(repo)
    assert shape_frontend.CLIENTS_LABEL not in detect(repo, Row("backend", Absent(), lambda c, _v: c))


def test_beside_a_left_out_backend_no_client_is_written(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", frontend_files(**{"src/api.ts": FETCH}))
    row = detect(repo, Row("backend", LeftOut("2 apps", (BACKEND,)), lambda c, _v: c))[shape_frontend.CLIENTS_LABEL]
    assert row.finding == LeftOut("init proposes clients only beside a proven [backend]")
    assert row.lines == ("Found fetch in web/src/api.ts:2, not proposed: its calls were not matched to routes",)


def test_the_config_keeps_no_comment_that_a_chosen_backend_makes_false(with_toolchain: Path) -> None:
    files = {
        "first/__init__.py": "",
        "first/main.py": BACKEND_FILES["app/main.py"],
        "second/__init__.py": "",
        "second/main.py": BACKEND_FILES["app/main.py"],
        **frontend_files(**{"src/api.ts": FETCH}),
    }
    repo = committed_repo(with_toolchain / "repo", files)
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert "# backend: " in text
    assert "clients" not in text


def test_without_a_javascript_runtime_no_client_is_written(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ts_bridge.NODE_ENV, str(isolated / "no-such-node"))
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    rows = detect(repo, proven_backend())
    assert isinstance(rows[shape_frontend.LABEL].finding, Proven)
    assert any(
        note.startswith("No JavaScript runtime and TypeScript yet") for note in note_texts(rows[shape_frontend.LABEL])
    )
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
    assert labels == ["docs", "backend", "route prefixes", "frontend", "clients", "registries"]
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


def stale_route_repo(root: Path) -> Path:
    """A proven backend and frontend whose README names a route the app does not serve, which leaves the
    backend out, and the client proven against it with it.
    """
    repo = package_backend(
        root,
        **frontend_files("frontend", **{"src/api.ts": 'export const items = () => fetch("/api/items");\n'}),
        **{"README.md": "# Shop\n\nOrders: `GET /api/orders`.\n"},
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    return repo


SKIP_PIECES = ("--skip", "agents,mcp,hooks,git-hooks,ci")


def test_with_yes_next_names_the_left_out_backend_its_mention_and_how_it_comes_back(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = stale_route_repo(with_toolchain / "repo")
    assert repo_init.main(["--repo-root", str(repo), "--yes", *SKIP_PIECES]) == 0
    out = capsys.readouterr().out
    assert "the docs name routes it does not serve: GET /api/orders (README.md:3)" in flat(out)
    assert (
        "1. Choose the backend: uncomment its candidate in .stack-intel/config.toml, then run: "
        "uvx stack-intel@latest init --skip agents,mcp,hooks,git-hooks,ci "
        "Until then, the docs check does not check route mentions "
        "and no frontend client is proven."
    ) in flat(out.split("\nNext\n", 1)[1])
    written = load_config(repo)
    assert written.backend is None
    assert written.frontend is not None
    assert written.frontend.clients == ()
    assert '# [backend]\n# root = "backend"\n' in (repo / CONFIG_REL).read_text(encoding="utf-8")


def test_a_backend_picked_at_the_question_gets_the_client_proven_against_it_in_the_same_run(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = stale_route_repo(with_toolchain / "repo")
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("1\n\n"))
    assert repo_init.main(["--repo-root", str(repo), *SKIP_PIECES]) == 0
    out = capsys.readouterr().out
    assert "\nWith your choice\n" in out
    written = load_config(repo)
    assert written.backend is not None
    assert written.backend.app == "app.main:app"
    assert written.frontend is not None
    assert written.frontend.clients == (FETCH_CLIENT,)
    assert "[backend] is left out" not in out.split("\nNext\n", 1)[1]


def test_a_frontend_picked_at_the_question_gets_the_client_proven_against_it_in_the_same_run(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH}), **frontend_files("admin")}
    repo = committed_repo(with_toolchain / "repo", files)
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("1\n2\n\n"))
    assert repo_init.main(["--repo-root", str(repo), *SKIP_PIECES]) == 0
    out = capsys.readouterr().out
    assert "\nWith your choice\n" in out
    written = load_config(repo)
    assert written.frontend is not None
    assert written.frontend.root == "web"
    assert written.frontend.clients == (FETCH_CLIENT,)


HAND_BACKEND = '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n'
HAND_FRONTEND = '\n[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n'
# A second app leaves the [backend] detection out, so only the hand-written table names the app.
SECOND_APP = {"other/__init__.py": "", "other/main.py": "from fastapi import FastAPI\n\napp = FastAPI()\n"}
PASTE = (
    "  clients   none configured, so the frontend's calls are not matched to routes\n"
    "            init found fetch, whose calls match the backend's routes. To use it, add:\n"
    '              [[frontend.clients]]\n              kind = "global"\n              name = "fetch"\n'
    "              same_origin_only = true\n"
)


def existing_config(backend: BackendConfig | None = BACKEND, frontend: FrontendConfig | None = None) -> Config:
    return Config(Path(CONFIG_REL), backend, frontend, repo_shape.empty_config(Path(CONFIG_REL)).symbols, None, None)


def test_a_hand_written_backend_and_frontend_get_the_client_to_paste(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**BACKEND_FILES, **SECOND_APP, **frontend_files(**{"src/api.ts": FETCH})}
    repo = committed_repo(with_toolchain / "repo", {**files, CONFIG_REL: HAND_BACKEND + HAND_FRONTEND})
    labels = {row.label: row for row in repo_shape.detect(repo, list_repo_files(repo))}
    assert isinstance(labels["backend"].finding, LeftOut)
    before = snapshot(repo)[CONFIG_REL]
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    assert snapshot(repo)[CONFIG_REL] == before
    out = capsys.readouterr().out
    assert "\nUsing .stack-intel/config.toml\n" in out
    assert PASTE in out
    assert "  frontend  web/\n" in out
    assert "init found web/" not in out


def test_a_hand_written_backend_alone_gets_the_frontend_and_the_client_to_paste(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**BACKEND_FILES, **SECOND_APP, **frontend_files(**{"src/api.ts": FETCH})}
    repo = committed_repo(with_toolchain / "repo", {**files, CONFIG_REL: HAND_BACKEND})
    before = snapshot(repo)[CONFIG_REL]
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    assert snapshot(repo)[CONFIG_REL] == before
    out = capsys.readouterr().out
    frontend = (
        "  frontend  not set\n            init found web/. To use it, add:\n"
        '              [frontend]\n              root = "web"\n              tsconfig = "web/tsconfig.json"\n'
    )
    assert frontend in out
    assert PASTE in out


def test_a_kept_frontend_with_committed_build_output_gets_the_client_to_paste(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**SECOND_APP, **chat_files(out_dir(f'"{OUT}"'))}
    hand = '\n[frontend]\nroot = "web/chat"\ntsconfig = "web/chat/tsconfig.json"\n'
    repo = committed_repo(with_toolchain / "repo", {**files, CONFIG_REL: HAND_BACKEND + hand})
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    out = capsys.readouterr().out
    assert PASTE in out
    assert "outside the frontend root" not in out


def test_an_existing_backend_proves_the_client_where_detection_leaves_it_out(with_toolchain: Path) -> None:
    files = {**BACKEND_FILES, **SECOND_APP, **frontend_files(**{"src/api.ts": FETCH})}
    repo = committed_repo(with_toolchain / "repo", files)
    left_out = Row("backend", LeftOut("2 apps", (BACKEND,)), lambda c, _v: c)
    row = detect(repo, left_out, existing_config())[shape_frontend.CLIENTS_LABEL]
    assert row.finding == Proven((FETCH_CLIENT,))


def test_an_existing_frontend_proves_the_client_where_detection_leaves_it_out(with_toolchain: Path) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH}), **frontend_files("admin")}
    repo = committed_repo(with_toolchain / "repo", files)
    hand = FrontendConfig("web", "web/tsconfig.json", None, (), PagesConfig())
    assert isinstance(detect(repo)[shape_frontend.LABEL].finding, LeftOut)
    rows = detect(repo, existing=existing_config(frontend=hand))
    assert isinstance(rows[shape_frontend.LABEL].finding, Absent)
    assert rows[shape_frontend.CLIENTS_LABEL].finding == Proven((FETCH_CLIENT,))


def test_an_existing_frontend_with_clients_gets_none(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    hand = FrontendConfig("web", "web/tsconfig.json", None, (FETCH_CLIENT,), PagesConfig())
    assert shape_frontend.CLIENTS_LABEL not in detect(repo, existing=existing_config(frontend=hand))


def test_a_dry_run_over_a_hand_written_backend_prints_the_client_and_writes_nothing(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**BACKEND_FILES, **SECOND_APP, **frontend_files(**{"src/api.ts": FETCH})}
    repo = committed_repo(with_toolchain / "repo", {**files, CONFIG_REL: HAND_BACKEND + HAND_FRONTEND})
    before = snapshot(repo)
    assert repo_init.main(["--repo-root", str(repo), "--dry-run"]) == 0
    assert snapshot(repo) == before
    assert PASTE in capsys.readouterr().out


def _unbuildable(_root: Path, _backend: BackendConfig) -> object:
    raise OSError("disk gone")


def test_an_existing_backend_that_does_not_build_leaves_the_clients_out(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**BACKEND_FILES, **SECOND_APP, **frontend_files(**{"src/api.ts": FETCH})}
    repo = committed_repo(with_toolchain / "repo", {**files, CONFIG_REL: HAND_BACKEND + HAND_FRONTEND})
    monkeypatch.setattr(shape_frontend.route_map, "build_backend_model", _unbuildable)
    reason = '[backend] app = "app.main:app" in .stack-intel/config.toml did not build (OSError: disk gone)'
    row = detect(repo, existing=load_config(repo))[shape_frontend.CLIENTS_LABEL]
    assert row.finding == LeftOut(reason)
    assert row.lines[-1] == "stack-intel dump routes prints the full error."
    before = snapshot(repo)[CONFIG_REL]
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    assert snapshot(repo)[CONFIG_REL] == before
    assert reason in flat(capsys.readouterr().out)


def test_an_existing_backend_whose_app_is_not_found_leaves_the_clients_out(with_toolchain: Path) -> None:
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})
    typo = BackendConfig(".", "app", "app.main:ap", None, None)
    finding = detect(repo, existing=existing_config(typo))[shape_frontend.CLIENTS_LABEL].finding
    assert isinstance(finding, LeftOut)
    assert finding.reason.startswith('[backend] app = "app.main:ap" in .stack-intel/config.toml: ')
    assert "no client's calls match" not in finding.reason, finding.reason


CAPTURE_FILE = ".stack-intel/library-capture.json"
CAPTURE = BackendConfig(".", "app", "app.main:app", None, None, CaptureConfig("python3"), "capture")


def capture_repo(root: Path) -> Path:
    return committed_repo(root, {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH})})


def test_a_capture_backend_with_no_table_leaves_the_clients_out_with_the_reason(with_toolchain: Path) -> None:
    row = detect(capture_repo(with_toolchain / "repo"), existing=existing_config(CAPTURE))[shape_frontend.CLIENTS_LABEL]
    assert row.finding == LeftOut(
        "the captured route table cannot prove the clients: there is no route capture "
        f"({CAPTURE_FILE} does not exist): run stack-intel capture and commit {CAPTURE_FILE}"
    )
    assert row.lines == ("Found fetch in web/src/api.ts:2, not proposed: its calls were not matched to routes",)


def test_a_capture_backend_whose_files_cannot_be_listed_gives_the_reason(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unlistable(_root: Path, _backend: BackendConfig) -> object:
        raise RepoFilesError(("git", "ls-files"), "boom", 128)

    monkeypatch.setattr(shape_frontend.route_map, "build_backend_model", unlistable)
    row = detect(capture_repo(with_toolchain / "repo"), existing=existing_config(CAPTURE))[shape_frontend.CLIENTS_LABEL]
    assert isinstance(row.finding, LeftOut)
    assert row.finding.reason.startswith("the captured route table could not be loaded (RepoFilesError: ")
    assert "did not build" not in row.finding.reason


def test_an_existing_backend_that_matches_no_call_drops_the_client(with_toolchain: Path) -> None:
    main = BACKEND_FILES["app/main.py"].replace('"/items"', '"/other"')
    files = {**BACKEND_FILES, "app/main.py": main, **frontend_files(**{"src/api.ts": FETCH})}
    row = detect(committed_repo(with_toolchain / "repo", files), existing=existing_config())[
        shape_frontend.CLIENTS_LABEL
    ]
    assert row.finding == LeftOut("no client's calls match a backend route")
    assert row.lines == (
        "Found fetch in web/src/api.ts:2",
        "fetch dropped: none of its 1 call matches a route; a dev proxy or gateway may rewrite the path",
    )


NOT_A_REQUEST = {
    "comment": "// We fetch (lazily) on mount.\nexport const x = 1;\n",
    "string": 'export const x = "Failed to fetch (offline)";\n',
    "local": (
        "declare const table: () => { fetch: () => void };\n"
        "export function load() {\n  const { fetch } = table();\n  fetch();\n}\n"
    ),
    "method": "export class Store {\n  fetch() {\n    return 1;\n  }\n}\n",
    "socket": 'export const live = () => new WebSocket("ws://localhost/ws/graph");\n',
}


@pytest.mark.parametrize("mention", NOT_A_REQUEST.values(), ids=list(NOT_A_REQUEST))
def test_fetch_is_named_where_most_of_its_requests_are_not_at_the_first_word_like_it(
    with_toolchain: Path, mention: str
) -> None:
    two = 'export const two = () => fetch("/items");\nexport const add = () => fetch("/items", { method: "POST" });\n'
    one = 'export const one = () => fetch("/items");\n'
    sources = {"src/a.ts": mention, "src/b.ts": one, "src/c.ts": two}
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**sources)})
    backend: Row[BackendConfig] = Row("backend", LeftOut("two apps"), lambda c, _v: c)
    named = "Found fetch in web/src/c.ts:1, not proposed: its calls were not matched to routes"
    assert [line for line in clients(repo, backend).lines if "fetch" in line] == [named]
    alone = committed_repo(with_toolchain / "alone", {**BACKEND_FILES, **frontend_files(**{"src/a.ts": mention})})
    row = detect(alone, backend).get(shape_frontend.CLIENTS_LABEL)
    assert not [line for line in (row.lines if row else ()) if "fetch" in line]


MAYBE = (
    "let send = fetch;\nsend = () => Promise.resolve(new Response());\n"
    'export const go = () => send("/items");\nexport const too = () => send("/items");\n'
)


@pytest.mark.parametrize(
    ("others", "line"),
    [({}, "web/src/a.ts:3"), ({"src/b.ts": 'export const one = () => fetch("/items");\n'}, "web/src/b.ts:1")],
)
def test_a_call_that_may_not_be_fetch_places_it_only_without_one_that_is(
    with_toolchain: Path, others: dict[str, str], line: str
) -> None:
    sources = {"src/a.ts": MAYBE, **others}
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**sources)})
    backend: Row[BackendConfig] = Row("backend", LeftOut("two apps"), lambda c, _v: c)
    assert clients(repo, backend).lines == (
        f"Found fetch in {line}, not proposed: its calls were not matched to routes",
    )


CALLS = {
    "private method": 'export class Api {\n  list() {\n    return this.send("/items");\n  }\n  private send(url: string) {\n    return fetch(url);\n  }\n}\n',
    "absolute url": 'export const list = () =>\n\n\n\n\n  fetch("http://localhost:8000/items");\n',
    "member of a global": 'export const list = () =>\n\n\n\n\n  window.fetch.call(window, "/items");\n',
}


@pytest.mark.parametrize("source", CALLS.values(), ids=list(CALLS))
def test_fetch_is_placed_at_its_own_call(with_toolchain: Path, source: str) -> None:
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/a.ts": source})})
    backend: Row[BackendConfig] = Row("backend", LeftOut("two apps"), lambda c, _v: c)
    assert clients(repo, backend).lines == (
        "Found fetch in web/src/a.ts:6, not proposed: its calls were not matched to routes",
    )


def wrapper(name: str, over: str = "fetch") -> str:
    return f"export async function {name}(url: string, init?: RequestInit) {{\n  return {over}(url, init);\n}}\n"


def caller(name: str, client: str, path: str = "/items") -> str:
    return f'export const {name} = () => {client}("{path}");\n'


AXIOS = 'import axios from "axios";\n'
UNUSED = "init counted no call of it in tracked non-test files, so does not propose it"
UNCALLED_CLIENTS = {
    "one-wrapper": (
        {"src/api.ts": wrapper("requestJson") + caller("items", "requestJson")},
        ["fetch: called through requestJson"],
    ),
    "two-wrappers": (
        {"src/api.ts": wrapper("req") + wrapper("send") + caller("a", "req") + caller("b", "send")},
        ["fetch: called through req and send"],
    ),
    "a-wrapper-nothing-calls": (
        {
            "src/api.ts": wrapper("req"),
            "src/b.ts": AXIOS + "export const api = axios.create({});\n" + caller("items", "api.get"),
        },
        ["fetch: called through req"],
    ),
    "a-direct-call-elsewhere-beside-a-wrapper": (
        {
            "src/api.ts": wrapper("req") + caller("items", "req"),
            "src/c.ts": 'export const repo = () => fetch("https://api.github.com/repos/x/y");\n',
        },
        ["fetch: called through req"],
    ),
    "two-clients-of-one-name": (
        {
            "src/a.ts": AXIOS
            + "export const api = axios.create({});\n"
            + "export const getA = (url: string) => api.get(url);\n"
            + caller("one", "getA"),
            "src/b.ts": AXIOS + "export const api = axios.create({});\n" + caller("two", "api.get"),
        },
        ["api (web/src/a.ts): called through getA"],
    ),
    "an-unused-client-named-like-a-wrapper": (
        {
            "src/legacy.ts": AXIOS + "export const api = axios.create({});\n",
            "src/api.ts": wrapper("api") + wrapper("getJson", "api") + caller("items", "getJson"),
        },
        [f"api (web/src/legacy.ts): {UNUSED}"],
    ),
}


@pytest.mark.parametrize(("sources", "said"), UNCALLED_CLIENTS.values(), ids=UNCALLED_CLIENTS.keys())
def test_why_a_client_with_no_call_of_its_own_is_not_proposed(
    with_toolchain: Path, sources: dict[str, str], said: list[str]
) -> None:
    tree = {**BACKEND_FILES, **frontend_files(**sources)}
    lines = clients(committed_repo(with_toolchain / "repo", tree)).lines
    for line in said:
        assert line in lines, lines
    assert f"fetch: {UNUSED}" not in lines


def test_a_row_left_out_still_names_a_client_nothing_calls(with_toolchain: Path) -> None:
    source = AXIOS + "export const legacy = axios.create({});\nexport const zapi = axios.create({});\n"
    source += caller("items", "zapi.get") + caller("gone", "zapi.get", "/nowhere")
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/a.ts": source})}))
    assert isinstance(row.finding, LeftOut)
    assert any(line.startswith("legacy = axios.create(") and line.endswith(UNUSED) for line in row.lines), row.lines


def app_serving(*paths: str) -> str:
    routes = "".join(
        f'\n\n@app.get("/{path}")\ndef route_{path.replace("/", "_")}():\n    return []\n' for path in paths
    )
    return f"from fastapi import FastAPI\n\napp = FastAPI()\n{routes}"


SIX = ("items", "users", "orders", "teams", "files", "jobs")
CALLS_SIX = "".join(f'export const {path} = () => fetch("/{path}");\n' for path in SIX)


def instance_calls(base: str) -> str:
    calls = "".join(f'export const {path} = () => api.get("/{path}");\n' for path in SIX)
    return f'import axios from "axios";\nconst api = axios.create({{ baseURL: {base} }});\n{calls}'


API_SIX = tuple(f"api/{path}" for path in SIX)
# case: (routes of the first app, routes of the second, frontend calls, the app written and its numbers)
ANSWERING: dict[str, tuple[tuple[str, ...], tuple[str, ...], str, tuple[str, str] | None]] = {
    "one-answers-all": (SIX, ("health",), CALLS_SIX, ("first", "answers 6 of 6 frontend calls, the others none")),
    "the-second-answers": (("health",), SIX, CALLS_SIX, ("second", "answers 6 of 6 frontend calls, the others none")),
    "both-answer": (SIX, SIX, CALLS_SIX, None),
    "the-other-answers-some": (SIX, SIX[:1], CALLS_SIX, None),
    "half": (SIX[:3], (), CALLS_SIX, None),
    "too-few-calls": (SIX[:4], ("health",), "".join(CALLS_SIX.splitlines(keepends=True)[:4]), None),
    "no-frontend": (SIX, ("health",), "", None),
    # Where the address is not read, the calls are not matched at the instance's own paths.
    "an-environment-instance": (API_SIX, SIX, instance_calls("`${import.meta.env.VITE_URL}/api`"), None),
    "another-hosts-instance": (SIX, ("health",), instance_calls('"https://api.stripe.example"'), None),
    "through-a-server-address": (
        SIX,
        ("health",),
        (
            'const BASE = process.env.API_URL ?? "";\n'
            "export function request(path: string) {\n  return fetch(`${BASE}${path}`);\n}\n"
            + CALLS_SIX.replace("fetch(", "request(")
        ),
        ("first", "answers 6 of 6 frontend calls, the others none"),
    ),
}


@pytest.mark.parametrize(("first", "second", "calls", "written"), ANSWERING.values(), ids=ANSWERING.keys())
def test_the_backend_that_answers_the_frontends_calls_is_written(
    with_toolchain: Path,
    first: tuple[str, ...],
    second: tuple[str, ...],
    calls: str,
    written: tuple[str, str] | None,
) -> None:
    files = {
        "first/__init__.py": "",
        "first/main.py": app_serving(*first),
        "second/__init__.py": "",
        "second/main.py": app_serving(*second),
        **(frontend_files(**{"src/api.ts": calls}) if calls else {}),
        "Procfile": "first: uvicorn first.main:app\nsecond: uvicorn second.main:app\n",
    }
    repo = committed_repo(with_toolchain / "repo", files)
    row = next(row for row in repo_shape.detect(repo, list_repo_files(repo)) if row.label == "backend")
    if written is None:
        assert isinstance(row.finding, LeftOut), row.finding
    else:
        assert isinstance(row.finding, Proven), row.finding
        assert row.finding.value.app == f"{written[0]}.main:app"
        assert row.source == written[1]


def service(name: str) -> dict[str, str]:
    return {
        f"{name}/__init__.py": "",
        f"{name}/main.py": (
            "from fastapi import APIRouter, FastAPI\n\nfrom . import routes\n\napp = FastAPI()\n"
            f'api = APIRouter()\napi.include_router(routes.router, prefix="/{name}")\napp.include_router(api)\n'
        ),
        f"{name}/routes.py": (
            'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("")\ndef read():\n    return []\n'
        ),
    }


def test_services_behind_a_gateway_are_not_copies_of_it(with_toolchain: Path) -> None:
    gateway = app_serving(*SIX).replace('@app.get("/', '@app.get("/api/')
    files = {
        "gateway/__init__.py": "",
        "gateway/main.py": gateway,
        **service("items"),
        **service("users"),
        "Procfile": "web: uvicorn gateway.main:app\nitems: uvicorn items.main:app\nusers: uvicorn users.main:app\n",
        **frontend_files(**{"src/api.ts": CALLS_SIX.replace('fetch("/', 'fetch("/api/')}),
    }
    repo = committed_repo(with_toolchain / "repo", files)
    row = next(row for row in repo_shape.detect(repo, list_repo_files(repo)) if row.label == "backend")
    assert isinstance(row.finding, Proven), row.finding
    assert row.finding.value.app == "gateway.main:app"


def test_a_stale_doc_route_that_no_app_serves_does_not_stop_the_calls_deciding(with_toolchain: Path) -> None:
    files = {
        "first/__init__.py": "",
        "first/main.py": app_serving(*SIX),
        "second/__init__.py": "",
        "second/main.py": app_serving("health"),
        "Procfile": "first: uvicorn first.main:app\nsecond: uvicorn second.main:app\n",
        "README.md": "# Shop\n\nOrders were read from `GET /gone`.\n",
        **frontend_files(**{"src/api.ts": CALLS_SIX}),
    }
    repo = committed_repo(with_toolchain / "repo", files)
    row = next(row for row in repo_shape.detect(repo, list_repo_files(repo)) if row.label == "backend")
    assert isinstance(row.finding, Proven), row.finding
    assert row.finding.value.app == "first.main:app"


def test_a_backend_chosen_by_calls_names_what_else_runs(with_toolchain: Path) -> None:
    files = {
        "first/__init__.py": "",
        "first/main.py": app_serving(*SIX),
        "second/__init__.py": "",
        "second/main.py": app_serving("health"),
        "Procfile": "first: uvicorn first.main:app\nsecond: uvicorn second.main:app\n",
        **frontend_files(**{"src/api.ts": CALLS_SIX}),
    }
    repo = committed_repo(with_toolchain / "repo", files)
    row = next(row for row in repo_shape.detect(repo, list_repo_files(repo)) if row.label == "backend")
    assert row.lines == (
        "Other FastAPI apps here: second.main:app in ./",
        "The repository also runs second.main:app (Procfile:2)",
    )
    assert row.comment == ("Chosen by the frontend's calls.", *row.lines)


def test_a_command_with_a_name_two_folders_hold_is_named_beside_the_pick(with_toolchain: Path) -> None:
    files = {
        "backend/main.py": app_serving("health"),
        "backend_old/main.py": app_serving(*SIX),
        "docker-compose.yml": "services:\n  api:\n    build: ./backend\n    command: uvicorn main:app\n",
        **frontend_files(**{"src/api.ts": CALLS_SIX}),
    }
    repo = committed_repo(with_toolchain / "repo", files)
    row = next(row for row in repo_shape.detect(repo, list_repo_files(repo)) if row.label == "backend")
    assert isinstance(row.finding, Proven), row.finding
    assert row.finding.value.root == "backend_old"
    assert row.lines == (
        "Other FastAPI apps here: main:app in backend/",
        "The repository also runs main:app (docker-compose.yml (services.api.command))",
    )
    assert row.comment == ("Chosen by the frontend's calls.", *row.lines)


FACTORY = "from fastapi import FastAPI\n\n\ndef create_app():\n    return FastAPI()\n"
OLD_ROUTES = "".join(f'    @app.get("/{path}")\n    def get_{path}():\n        return []\n\n' for path in SIX)
REAL_FACTORY = FACTORY.replace("    return", OLD_ROUTES + "    return")


def prefixed(path: str, router: str) -> str:
    return (
        f'from fastapi import APIRouter\n\n{router} = APIRouter(prefix="/{path}")\n\n\n'
        f'@{router}.get("")\ndef list_{path}():\n    return []\n\n\n'
    )


def included(imports: str, child: str) -> dict[str, str]:
    """A second app, built by a factory nothing calls, whose router gets its prefix where it is included."""
    factory = f'    {imports}\n\n    app = FastAPI()\n    app.include_router({child}, prefix="/runs")\n    return app'
    return {
        "api/__init__.py": "",
        "api/main.py": app_serving(*SIX),
        "worker/__init__.py": "",
        "worker/main.py": FACTORY.replace("    return FastAPI()", factory),
        "worker/runs.py": (
            'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.post("")\ndef start():\n    return []\n'
        ),
        "Procfile": "api: uvicorn api.main:app\n",
        "README.md": "# Shop\n\n`POST /runs` starts a run.\n",
    }


NOT_DECIDING: dict[str, dict[str, str]] = {
    "the-real-app-is-a-factory": {
        "backend/__init__.py": "",
        "backend/main.py": FACTORY,
        "Procfile": "web: uvicorn --factory backend.main:create_app\n",
        "mock/__init__.py": "",
        "mock/main.py": app_serving(*SIX),
    },
    "nothing-runs-the-answering-one": {
        "backend/__init__.py": "",
        "backend/main.py": app_serving("health"),
        "Procfile": "web: uvicorn backend.main:app\n",
        "old/__init__.py": "",
        "old/main.py": app_serving(*SIX),
    },
    "a-mock-under-scripts": {"scripts/mock.py": app_serving(*SIX)},
    "the-docs-name-another-apps-route": {
        "api/__init__.py": "",
        "api/main.py": app_serving(*SIX),
        "worker/__init__.py": "",
        "worker/main.py": app_serving("ingest"),
        "Procfile": "api: uvicorn api.main:app\nworker: uvicorn worker.main:app\n",
        "README.md": "# Shop\n\nThe worker serves `GET /ingest`.\n",
    },
    "the-docs-name-a-factorys-route": {
        "api/__init__.py": "",
        "api/main.py": app_serving(*SIX),
        "worker/__init__.py": "",
        "worker/main.py": FACTORY.replace(
            "    return", '    @app.get("/ingest")\n    def take():\n        return []\n\n    return'
        ),
        "Procfile": "api: uvicorn api.main:app\n",
        "README.md": "# Shop\n\nThe worker serves `GET /ingest`.\n",
    },
    "the-docs-name-a-route-prefixed-at-the-include-of-a-module": included("from . import runs", "runs.router"),
    "the-docs-name-a-route-prefixed-at-the-include-of-a-name": included(
        "from .runs import router as runs_router", "runs_router"
    ),
    "the-docs-name-a-route-prefixed-at-the-include-of-a-dotted": included("import worker.runs", "worker.runs.router"),
    "the-docs-name-a-route-included-by-an-import-two-folders-hold": {
        **included("from worker import runs", "runs.router"),
        "spare/worker/runs.py": "",
    },
    "the-docs-name-a-route-included-from-a-reexport": {
        **included("from worker.routers import runs_router", "runs_router"),
        "worker/routers/__init__.py": "from worker.runs import router as runs_router\n",
    },
    "the-same-spec-runs-from-another-folder": {
        "backend/main.py": REAL_FACTORY,
        "backend/Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "main:app"]\n',
        "backend_v1/main.py": app_serving(*SIX),
    },
    "the-image-runs-no-fastapi-app": {
        "Dockerfile": 'FROM python\nCOPY . .\nCMD ["gunicorn", "proj.wsgi:application"]\n',
        "mock/__init__.py": "",
        "mock/main.py": app_serving(*SIX),
    },
    "only-the-makefile-runs-the-mock": {
        "backend/__init__.py": "",
        "backend/main.py": REAL_FACTORY,
        "Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "--factory", "backend.main:create_app"]\n',
        "mock/__init__.py": "",
        "mock/main.py": app_serving(*SIX),
        "Makefile": "mock:\n\tuvicorn mock.main:app\n",
    },
    "an-old-copy-with-its-own-image": {
        "backend/main.py": REAL_FACTORY,
        "backend/Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "--factory", "main:create_app"]\n',
        "backend_old/main.py": app_serving(*SIX),
        "backend_old/Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "main:app"]\n',
    },
    "the-docs-name-a-prefixed-route": {
        "api/__init__.py": "",
        "api/main.py": app_serving(*SIX),
        "worker/__init__.py": "",
        "worker/runs.py": 'from fastapi import APIRouter\n\nrouter = APIRouter(prefix="/runs")\n\n\n@router.get("/latest")\ndef latest():\n    return []\n',
        "Procfile": "api: uvicorn api.main:app\n",
        "README.md": "# Shop\n\nThe worker serves `GET /runs/latest`.\n",
    },
    "an-old-copy-of-prefixed-routers": {
        "backend/main.py": REAL_FACTORY.replace("    return", "    app.include_router(router)\n    return"),
        "backend/routers.py": "".join(prefixed(path, f"{path}_router") for path in SIX),
        "backend/Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "--factory", "main:create_app"]\n',
        "backend_old/main.py": app_serving(*SIX),
        "backend_old/Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "main:app"]\n',
    },
    "the-app-moved-and-the-old-folder-stayed": {
        "app/__init__.py": "",
        "app/main.py": app_serving(*SIX),
        "Procfile": "web: uvicorn app.main:app\n",
        "backend/app/__init__.py": "",
        "backend/app/main.py": REAL_FACTORY,
        "backend/Dockerfile": 'FROM python\nCOPY . .\nCMD ["uvicorn", "--factory", "app.main:create_app"]\n',
    },
}


@pytest.mark.parametrize("files", NOT_DECIDING.values(), ids=NOT_DECIDING.keys())
def test_the_calls_do_not_pick_an_app_that_may_not_be_the_backend(with_toolchain: Path, files: dict[str, str]) -> None:
    repo = committed_repo(with_toolchain / "repo", {**files, **frontend_files(**{"src/api.ts": CALLS_SIX})})
    row = next(row for row in repo_shape.detect(repo, list_repo_files(repo)) if row.label == "backend")
    assert isinstance(row.finding, LeftOut), row.finding


_INSTANCE = 'import axios from "axios";\nexport const api = axios.create({ baseURL: "/api" });\n'
_COMMENTS = {
    "line": "// {}\n",
    "trailing": "export const x = 1; // {}\n",
    "block": "export const y = /* {} */ 2;\n",
    "jsdoc": "/**\n * {}\n */\nexport const z = 3;\n",
    "jsx": "export const P = () => <div>{{/* {} */}}</div>;\n",
}
_IN_COMMENT = {
    "baseURL": "baseURL flips /api -> /api/v1",
    "written baseURL": 'api.defaults.baseURL = "/v2"',
    "create": 'export const old = () => axios.create({ baseURL: "/old" });',
    "browser API": "const x = new XMLHttpRequest();",
}


@pytest.mark.parametrize("fixture", ["isolated", "with_toolchain"])
@pytest.mark.parametrize("comment", _COMMENTS)
@pytest.mark.parametrize("mentioned", _IN_COMMENT)
def test_a_comment_is_not_code(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, fixture: str, comment: str, mentioned: str
) -> None:
    home: Path = request.getfixturevalue(fixture)
    if fixture == "isolated":
        monkeypatch.delenv(ts_bridge.TS_DIR_ENV, raising=False)
    source = _INSTANCE + _COMMENTS[comment].format(_IN_COMMENT[mentioned])
    repo = scratch_repo(home / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.tsx": source})})
    _, lines = left_out_clients(repo)
    # Why the instance is not written depends on the toolchain; that it is all that was found does not.
    found = [line for line in lines if line.startswith("Found ")]
    assert len(found) == 1, lines
    assert found[0].startswith("Found api = axios.create(…) in web/src/api.tsx:2"), lines


@pytest.mark.parametrize(
    "before",
    [
        'export const home = "http://example.test"; ',
        "export const home = `${scheme}//${host}`; ",
        'export const trim = (p: string) => p.replace(/\\/*$/, ""); ',
        "export const half = total / 2; /* note */ ",
        "export const P = () => <p>it's at https://example.test</p>; ",
    ],
    ids=["a-string", "a-template", "a-regular-expression", "a-division", "a-jsx-text"],
)
def test_a_base_url_set_after_what_looks_like_a_comment_is_still_seen(isolated: Path, before: str) -> None:
    source = _INSTANCE + before + 'api.defaults.baseURL = "/v2";\n'
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.tsx": source})})
    _, lines = left_out_clients(repo)
    assert any("a baseURL is set outside axios.create at web/src/api.tsx:3," in line for line in lines), lines


# Each gives a request another base than its instance was made with.
_WRITES_BASE = {
    "returned-shorthand": (
        "export const f = (c: object) => {\n  const baseURL = window.name;\n  return { ...c, baseURL };\n};\n"
    ),
    "a-call-option": 'export const f = (baseURL: string) => api.get("/x", { params: { a: 1 }, baseURL });\n',
    "held-options": "export const f = (baseURL: string) => {\n  const o = { params: { a: 1 }, baseURL };\n};\n",
    "a-key": 'export const f = () => api.get("/x", { "baseURL": "/v2" });\n',
    "set": 'api.defaults.baseURL = "/v2";\n',
    "added-to": 'api.defaults.baseURL += "/v2";\n',
    "added-to-asserted": 'api.defaults.baseURL! += "/v2";\n',
    "defaulted": 'api.defaults.baseURL ||= "/v2";\n',
    "set-by-name": 'api.defaults["baseURL"] = "/v2";\n',
    "deleted": "delete api.defaults.baseURL;\n",
    "destructured-into": '[api.defaults.baseURL] = ["/v2"];\n',
    "reassigned": 'let base = "";\nexport const f = (baseURL: string) => {\n  baseURL = "/v2";\n};\n',
}


@pytest.mark.parametrize("beside", [True, False], ids=["its-module", "another-file"])
@pytest.mark.parametrize("write", _WRITES_BASE)
def test_a_base_url_set_outside_the_instance_is_seen(isolated: Path, write: str, beside: bool) -> None:
    code = _WRITES_BASE[write]
    other = 'import { api } from "./api";\n' + code
    sources = {"src/api.ts": _INSTANCE + code} if beside else {"src/api.ts": _INSTANCE, "src/other.ts": other}
    repo = scratch_repo(isolated / "repo", {**BACKEND_FILES, **frontend_files(**sources)})
    _, lines = left_out_clients(repo)
    assert any("a baseURL is set outside axios.create at web/src/" in line for line in lines), lines


def test_a_base_url_that_is_only_read_leaves_the_instance_written(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\n'
        "const baseURL: string = import.meta.env.VITE_URL;\n"
        "export const api = axios.create({ baseURL });\n"
        "export const home = `${baseURL}/docs`;\n"
        "export const other = `${ api.defaults.baseURL }/docs`;\n"
        'export const link = api.defaults.baseURL ?? "";\n'
        'export const unset = api.defaults.baseURL === "" || api.defaults.baseURL !== undefined;\n'
        'export const items = () => api.get("/items");\n'
    )
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})}))
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert [(spec.export, spec.base_path) for spec in row.finding.value] == [("api", "")]


# Each ``baseURL`` value an instance may take its server from, with the path its calls then get and the environment
# variables init names for it.
_SERVERS = [
    ('import.meta.env.VITE_URL || "http://localhost:8000"', "", ("VITE_URL",)),
    ('process.env.VITE_URL ?? ""', "", ("VITE_URL",)),
    ('import.meta.env.VITE_URL ?? "http://localhost:8000/api"', "/api", ("VITE_URL",)),
    ("import.meta.env.VITE_URL", "", ("VITE_URL",)),
    ('process.env["VITE_URL"] || "http://127.0.0.1:8000/"', "", ("VITE_URL",)),
    ("`${import.meta.env.VITE_URL}/api`", "/api", ("VITE_URL",)),
    ('(process.env.VITE_URL || "") + "/api"', "/api", ("VITE_URL",)),
    ("import.meta.env.VITE_URL || `${window.location.origin}/api`", "/api", ("VITE_URL",)),
    ('process.env.VITE_URL !== undefined ? process.env.VITE_URL : "http://localhost:8000"', "", ("VITE_URL",)),
    ('import.meta.env.VITE_URL?.replace(/\\/$/, "") ?? ""', "", ("VITE_URL",)),
    ('process.env.VITE_URL || process.env.B || "http://localhost:8000"', "", ("VITE_URL", "B")),
    ('import.meta.env.VITE_URL || "/api"', "/api", ("VITE_URL",)),
]
# Where the value may stand, as the module of one instance.
_PLACES = {
    "in-create": "export const api{n} = axios.create({{ baseURL: {value} }});\n",
    "a-const": "const ADDRESS = {value};\nexport const api{n} = axios.create({{ baseURL: ADDRESS }});\n",
    "an-imported-const": (
        'import {{ ADDRESS }} from "./address{n}";\nexport const api{n} = axios.create({{ baseURL: ADDRESS }});\n'
    ),
    "a-const-named-baseURL": "const baseURL = {value};\nexport const api{n} = axios.create({{ baseURL }});\n",
    "a-property": (
        "const config = {{ url: {value}, timeout: 1 }};\nexport const api{n} = axios.create({{ baseURL: config.url }});\n"
    ),
}
_TWO_ROUTES = BACKEND_FILES["app/main.py"] + '\n\n@app.get("/api/things")\ndef things():\n    return []\n'


@pytest.mark.parametrize("place", _PLACES)
def test_an_instance_whose_base_url_is_an_environment_value_is_written_where_its_calls_match(
    with_toolchain: Path, place: str
) -> None:
    sources = {}
    for n, (value, base, _) in enumerate(_SERVERS):
        module = 'import axios from "axios";\n' + _PLACES[place].format(n=n, value=value)
        called = "/things" if base else "/items"
        sources[f"src/api{n}.ts"] = module + f'export const call{n} = () => api{n}.get("{called}");\n'
        sources[f"src/address{n}.ts"] = f"export const ADDRESS = {value};\n"
    files = {**BACKEND_FILES, "app/main.py": _TWO_ROUTES, **frontend_files(**sources)}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert {spec.module: spec.base_path for spec in row.finding.value} == {
        f"web/src/api{n}.ts": base for n, (_, base, _) in enumerate(_SERVERS)
    }
    assert sorted(note_texts(row)) == sorted(
        f"api{n} (web/src/api{n}.ts): its address comes from {' and '.join(names)}, which init took to hold an "
        f'origin, so it has base_path = "{base}".'
        for n, (_, base, names) in enumerate(_SERVERS)
    )


# Apart from the table above, whose page-relative instances would leave it out.
@pytest.mark.parametrize("place", _PLACES)
def test_an_instance_with_a_written_address_of_this_machine_is_written(with_toolchain: Path, place: str) -> None:
    value = '"http://localhost:8000"'
    module = 'import axios from "axios";\n' + _PLACES[place].format(n=0, value=value)
    sources = {
        "src/api.ts": module + 'export const call = () => api0.get("/items");\n',
        "src/address0.ts": f"export const ADDRESS = {value};\n",
    }
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**sources)}))
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert [spec.base_path for spec in row.finding.value] == [""]
    assert not row.notes


_UNREAD_BASE = "baseURL is not a path literal, an environment value or an address of this machine"


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ('import.meta.env.VITE_URL || "https://api.example.test"', "baseURL names another host, api.example.test"),
        ('"https://api.example.test/api"', "baseURL names another host, api.example.test"),
        ("getAddress()", _UNREAD_BASE),
        ("import.meta.env.VITE_URL || window.name", _UNREAD_BASE),
        ("`http://${window.location.hostname}:8000`", _UNREAD_BASE),
        ('import.meta.env.PROD ? "/v2" : "http://localhost:8000"', _UNREAD_BASE),
        ('window.name + "/api"', _UNREAD_BASE),
        ("`${import.meta.env.VITE_URL}:8000`", _UNREAD_BASE),
    ],
)
def test_a_base_url_init_cannot_take_for_the_backends_writes_none(with_toolchain: Path, value: str, why: str) -> None:
    api = f'import axios from "axios";\nexport const api = axios.create({{ baseURL: {value} }});\n'
    api += 'export const items = () => api.get("/items");\n'
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})})
    _, lines = left_out_clients(repo)
    assert lines[0] == f"Found api = axios.create(…) in web/src/api.ts:2, {why}"


def test_an_environment_base_whose_calls_match_no_route_is_not_written(with_toolchain: Path) -> None:
    api = 'import axios from "axios";\nexport const api = axios.create({ baseURL: import.meta.env.VITE_URL });\n'
    api += 'export const users = () => api.get("/users");\n'
    repo = committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**{"src/api.ts": api})})
    reason, _ = left_out_clients(repo)
    assert reason.startswith("api = axios.create(…): none of its 1 call matches a route")


def test_a_wrapper_of_an_environment_instance_takes_the_path_of_its_address(with_toolchain: Path) -> None:
    api = 'import axios from "axios";\nconst http = axios.create({ baseURL: `${import.meta.env.VITE_URL}/api` });\n'
    api += "export const get = (url: string) => http.get(url);\n"
    calls = 'import { get } from "./api";\nexport const things = () => get("/things");\n'
    files = {**BACKEND_FILES, "app/main.py": _TWO_ROUTES, **frontend_files(**{"src/api.ts": api, "src/a.ts": calls})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert [(spec.label, spec.base_path) for spec in row.finding.value] == [("get", "/api")]


def unread_clients(row: Row[tuple[ClientSpec, ...]]) -> tuple[UnreadClient, ...]:
    """The ``[[frontend.unread]]`` entries a proven clients row writes."""
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    frontend = FrontendConfig("web", None, None, (), PagesConfig())
    placed = row.place(existing_config(frontend=frontend), row.finding.value).frontend
    assert placed is not None
    assert placed.clients == row.finding.value
    return placed.unread


_AXIOS_IMPORT = 'import axios from "axios";\nexport const api = axios.create({ baseURL: '
_NOT_CHECKED = (
    "The route tools read no call of what is not written, so they say which routes it may call, and route-check "
    "does not check its calls; [[frontend.unread]] in the config lists it."
)
# Beside a proven `fetch`: the other sources, the entry and the start of the line that names why.
_UNWRITTEN = {
    "another-library": (
        {"src/other.ts": 'import ky from "ky";\nexport const a = () => ky.get("items");\n'},
        ("ky", "web/src/other.ts"),
        "Found ky in web/src/other.ts:1, a client init does not write",
    ),
    "a-browser-api": (
        {"src/other.ts": "export const x = () => new XMLHttpRequest();\n"},
        ("XMLHttpRequest", "web/src/other.ts"),
        "Found XMLHttpRequest in web/src/other.ts:1, requests no client config expresses",
    ),
    "components": (
        {"src/App.vue": "<template />\n"},
        (".vue components", "web/src/App.vue"),
        "Found .vue components in web/src/App.vue, the route analysis reads no such file",
    ),
    "an-unread-base": (
        {"src/other.ts": _AXIOS_IMPORT + "getAddress() });\n"},
        ("api = axios.create(…)", "web/src/other.ts"),
        "Found api = axios.create(…) in web/src/other.ts:2, baseURL is not a path literal",
    ),
    "a-base-set-elsewhere": (
        {"src/other.ts": _AXIOS_IMPORT + '"/v2" });\napi.defaults.baseURL = window.name;\n'},
        ("api = axios.create(…)", "web/src/other.ts"),
        "Found api = axios.create(…) in web/src/other.ts:2, a baseURL is set outside axios.create at web/src/other.ts:3",
    ),
    "no-call-matches": (
        {"src/other.ts": _AXIOS_IMPORT + '"/v2" });\nexport const a = () => api.get("/users");\n'},
        ("api = axios.create(…)", "web/src/other.ts"),
        "api = axios.create(…): none of its 1 call matches a route",
    ),
    "a-stripped-base": (
        {"src/other.ts": _AXIOS_IMPORT + '"/v2" });\nexport const a = () => api.get("/items");\n'},
        ("api = axios.create(…)", "web/src/other.ts"),
        "api = axios.create(…): without its base_path /v2, 1 of its calls match a route",
    ),
    "a-refused-wrapper": (
        {
            "src/other.ts": (
                "export function apiPost(url: string, body: unknown) {\n"
                '  return fetch(url, { method: "POST", body: JSON.stringify(body) });\n}\n'
                "export const add = (to: string) => apiPost(to, {});\n"
            )
        },
        ("apiPost", "web/src/other.ts"),
        "Found apiPost in web/src/other.ts:2, sets the method (POST)",
    ),
}


@pytest.mark.parametrize(("sources", "entry", "line"), _UNWRITTEN.values(), ids=list(_UNWRITTEN))
def test_a_client_init_cannot_write_is_named_and_the_others_are_written(
    with_toolchain: Path, sources: dict[str, str], entry: tuple[str, str], line: str
) -> None:
    files = {**BACKEND_FILES, **frontend_files(**{"src/api.ts": FETCH, **sources})}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert row.finding == Proven((FETCH_CLIENT,)), (row.finding, row.lines)
    assert unread_clients(row) == (UnreadClient(*entry),)
    [named] = [said for said in row.lines if said.startswith(line)]
    assert named
    assert row.lines[-1] == _NOT_CHECKED


_NEXT_PROXY = """\
const BACKEND = process.env.BACKEND_URL;

async function proxy(request: Request, path: string[]) {
  const target = `${BACKEND}/${path.join("/")}`;
  return fetch(target, { method: request.method });
}

export async function GET(request: Request, { params }: { params: { path: string[] } }) {
  return proxy(request, params.path);
}
"""


def test_a_next_route_handler_that_forwards_to_the_backend_leaves_the_fetch_client_written(
    with_toolchain: Path,
) -> None:
    sources = {"src/api.ts": FETCH, "app/api/[...path]/route.ts": _NEXT_PROXY}
    files = {**BACKEND_FILES, **frontend_files(**sources)}
    row = clients(committed_repo(with_toolchain / "repo", files))
    assert row.finding == Proven((FETCH_CLIENT,)), (row.finding, row.lines)
    assert unread_clients(row) == (UnreadClient("proxy", "web/app/api/[...path]/route.ts"),)
    assert any(line.startswith("Found proxy in web/app/api/[...path]/route.ts:") for line in row.lines), row.lines
    unread = "the route analysis cannot read all of the frontend (1 diagnostic, first: web/app/api/[...path]/route.ts:"
    assert any(line.startswith(unread) for line in row.lines), row.lines


def test_beside_a_replaced_fetch_a_client_that_does_not_go_through_it_is_written(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\nexport const api = axios.create({});\n'
        'export const items = () => api.get("/items");\nexport const add = () => fetch("/items");\n'
    )
    row = clients(_patched_repo(with_toolchain / "repo", _BESIDE["another-method"], api))
    assert row.finding == Proven((ClientSpec(kind="instance", module="web/src/api.js", export="api"),)), row.lines
    assert [entry.client for entry in unread_clients(row)] == ["fetch"]


_UNREADABLE = 'import { endpoint } from "./urls";\n'
_DELETE = '{ method: "DELETE" }'
# What another file holds beside a proven instance, and the clients then listed as unread.
_UNCOUNTED: dict[str, tuple[dict[str, str], list[str]]] = {
    "an-unreadable-fetch": (
        {"other.ts": _UNREADABLE + f'export const stale = () => fetch(endpoint("s"), {_DELETE});\n'},
        ["fetch"],
    ),
    "an-unreadable-bare-axios": (
        {
            "other.ts": _UNREADABLE
            + 'import axios from "axios";\nexport const stale = () => axios.delete(endpoint("s"));\n'
        },
        ["bare axios"],
    ),
    "an-instance-handed-on": (
        {
            "other.ts": (
                'import axios from "axios";\nimport { register } from "./sdk";\n'
                "export const other = axios.create({});\nregister(other);\n"
            ),
            "sdk.ts": "export const register = (c: any) => c.delete(window.name);\n",
        },
        ["other = axios.create(…)"],
    ),
    "a-wrapper-whose-call-is-unreadable": (
        {
            "other.ts": (
                _UNREADABLE + "export const call = (url: string, init?: RequestInit) => fetch(url, init);\n"
                f'export const stale = () => call(endpoint("s"), {_DELETE});\n'
            )
        },
        ["call", "fetch"],
    ),
    "fetch-handed-on": (
        {
            "other.ts": 'import { createClient } from "./sdk";\nexport const client = createClient({ fetch });\n',
            "sdk.ts": "export const createClient = (o: any) => ({ del: (p: string) => o.fetch(p) });\n",
        },
        ["fetch"],
    ),
    "a-call-beside-a-kept-wrapper": (
        {
            "other.ts": (
                'export const call = (url: string) => fetch(url);\nexport const list = () => call("/items");\n'
                f"export const stale = () => fetch(window.name, {_DELETE});\n"
            )
        },
        ["fetch"],
    ),
    "through-a-kept-wrapper-alone": (
        {"other.ts": 'export const call = (url: string) => fetch(url);\nexport const list = () => call("/items");\n'},
        [],
    ),
    "a-local-function-of-the-name": (
        {"other.ts": "export const grid = (load: () => void) => {\n  const fetch = () => load();\n  fetch();\n};\n"},
        [],
    ),
    "a-public-file-alone": (
        {"other.ts": 'export const logo = () => fetch("/logo.svg");\n', "../public/logo.svg": "<svg/>\n"},
        [],
    ),
}


@pytest.mark.parametrize(("others", "unread"), _UNCOUNTED.values(), ids=_UNCOUNTED.keys())
def test_a_client_with_no_counted_call_is_listed_as_unread(
    with_toolchain: Path, others: dict[str, str], unread: list[str]
) -> None:
    sources = {
        "src/main.ts": (
            'import axios from "axios";\nexport const api = axios.create({});\n'
            'export const items = () => api.get("/items");\n'
        ),
        "src/urls.ts": "export const endpoint = (name: string) => window.location.hash + name;\n",
        **{posixpath.normpath(f"src/{name}"): text for name, text in others.items()},
    }
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**sources)}))
    listed = [entry for entry in unread_clients(row) if entry.client != "endpoint"]
    assert sorted(entry.client for entry in listed) == unread, row.lines
    assert all(entry.file == "web/src/other.ts" for entry in listed), listed
    # What the route tools report is what they read with the clients written, not with those left out.
    assert not any(line.startswith("the route analysis cannot read all") for line in row.lines), row.lines


def test_route_answers_and_route_check_say_what_an_unwritten_client_may_call(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = {**BACKEND_FILES, "Procfile": "web: uvicorn app.main:app\n", **frontend_files(**{"src/api.ts": FETCH})}
    tree["web/src/other.ts"] = 'import ky from "ky";\nexport const stale = () => ky.delete("stale");\n'
    tree["app/main.py"] += '\n\n@app.delete("/stale")\ndef stale():\n    return {}\n'
    repo = committed_repo(with_toolchain / "repo", tree)
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    assert (frontend := load_config(repo).frontend) is not None
    assert frontend.clients == (FETCH_CLIENT,)
    assert frontend.unread == (UnreadClient("ky", "web/src/other.ts"),)
    capsys.readouterr()
    matched = ["route-match", "--path", "/items"]
    for command in (["route-unmatched"], ["route-match", "--handler", "stale"], ["dump", "routes"]):
        assert cli.main([*command, "--repo-root", str(repo)]) == 0
        assert "may call the backend: ky in web/src/other.ts" in capsys.readouterr().out, command
    assert cli.main([*matched, "--repo-root", str(repo)]) == 0
    assert "may affect this answer: unread_client" in capsys.readouterr().out

    def answered(*command: str) -> dict[str, Any]:
        assert cli.main([*command, "--repo-root", str(repo), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    answer = answered("route-unmatched")
    assert answer["backend_only_confirmed"] is False
    assert "unread_client" in {gap["kind"] for gap in answer["backend_only_gaps"]}
    assert answer["frontend_only_count_bound"] == "at_least"
    assert answered(*matched)["match_count_bound"] == "at_least"
    bounds = answered("route-match")["summary_bounds"]
    assert (bounds["frontend_calls"], bounds["matched_calls"]) == ("at_least", "at_least")
    (repo / "web/src/api.ts").write_text(FETCH + 'export const more = () => fetch("/items");\n')
    assert cli.main(["route-check", "--repo-root", str(repo)]) == 0
    assert "not checked: the calls of ky in web/src/other.ts" in capsys.readouterr().out


_STRIPPED_API = (
    'import axios from "axios";\nexport const api = axios.create({ baseURL: "/api" });\n'
    'export const items = () => api.get("/items");\n'
)
# Each beside a client that is written only where a proxy strips its path, and no config entry reads it.
UNREAD_BESIDE_AN_OFFER = {
    "another library": (
        'import ky from "ky";\nexport const stale = () => ky.delete("stale");\n',
        ("ky",),
    ),
    "a fetch the scan cannot read": ("export const all = () => fetch(window.name);\n", ("fetch",)),
    "a wrapper no config expresses": (POST_ONLY, ("fetch", "apiPost")),
}


def _paste(repo: Path, block: Sequence[str]) -> None:
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    config = repo / CONFIG_REL
    config.write_text(config.read_text(encoding="utf-8") + "\n" + "\n".join(block) + "\n", encoding="utf-8")


def _assert_answers_say_unread(repo: Path, names: Sequence[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert (frontend := load_config(repo).frontend) is not None
    assert {entry.client for entry in frontend.unread} == set(names)
    capsys.readouterr()
    assert cli.main(["route-unmatched", "--repo-root", str(repo), "--json"]) == 0
    assert "unread_client" in {gap["kind"] for gap in json.loads(capsys.readouterr().out)["backend_only_gaps"]}


@pytest.mark.parametrize(("other", "unread"), UNREAD_BESIDE_AN_OFFER.values(), ids=UNREAD_BESIDE_AN_OFFER)
def test_a_pasted_offer_still_says_what_is_unread(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str], other: str, unread: tuple[str, ...]
) -> None:
    files = {"src/api.ts": _STRIPPED_API, "src/other.ts": other}
    tree = {**BACKEND_FILES, "Procfile": "web: uvicorn app.main:app\n", **frontend_files(**files)}
    repo = committed_repo(with_toolchain / "repo", tree)
    (offer,) = [block for block in refused_clients(repo).blocks if 'base_path = ""' in block.block]
    _paste(repo, offer.block)
    _assert_answers_say_unread(repo, unread, capsys)


def test_a_pasted_method_entry_still_says_what_is_unread(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"src/base.ts": BASE_CLIENT, "src/other.ts": UNREAD_BESIDE_AN_OFFER["another library"][0]}
    tree = {**PROJECT_BACKEND, "Procfile": "web: uvicorn app.main:app\n", **frontend_files(**files)}
    repo = committed_repo(with_toolchain / "repo", tree)
    [entry] = refused_clients(repo).blocks
    _paste(repo, [line.replace("<the prefix this.base holds>", '""') for line in entry.block])
    _assert_answers_say_unread(repo, ("ky", "fetch"), capsys)


def test_an_instance_behind_a_wrapper_init_refuses_is_said_to_be_called_through_it(with_toolchain: Path) -> None:
    api = (
        'import axios from "axios";\nexport const api = axios.create({ baseURL: "" });\n'
        "export function get(path: string) {\n  return api.get(`/v9${path}`);\n}\n"
        'export const items = () => get("/items");\n'
    )
    files = {"src/api.ts": api, "src/list.ts": 'export const list = () => fetch("/items");\n'}
    row = clients(committed_repo(with_toolchain / "repo", {**BACKEND_FILES, **frontend_files(**files)}))
    assert "api = axios.create(…): called through get" in row.lines, row.lines
    assert not [line for line in row.lines if line.startswith("api = axios.create(…): none of")], row.lines
    assert {entry.client for entry in unread_clients(row)} == {"api = axios.create(…)", "get"}


def test_a_kept_frontend_gets_the_client_and_what_is_unread_to_paste(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = 'import ky from "ky";\n'
    files = {**BACKEND_FILES, **SECOND_APP, **frontend_files(**{"src/api.ts": FETCH, "src/other.ts": other})}
    repo = committed_repo(with_toolchain / "repo", {**files, CONFIG_REL: HAND_BACKEND + HAND_FRONTEND})
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    out = flat(capsys.readouterr().out)
    assert flat('[[frontend.unread]]\nclient = "ky"\nfile = "web/src/other.ts"\n') in out


_API_BACKEND = (
    "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
    '@app.get("/api/orders")\ndef orders():\n    return []\n\n\n'
    '@app.post("/api/orders")\ndef place():\n    return {}\n'
)
_ORDER_CALLS = (
    'export const list = () => request("/orders");\n'
    'export const place = () => request("/orders", { method: "POST" });\n'
)
_FULL_CALLS = _ORDER_CALLS.replace('"/orders"', '"/api/orders"')


def _wrapper(url: str, head: str = "") -> str:
    return f"{head}export function request(path: string, init?: RequestInit) {{\n  return fetch({url}, init);\n}}\n"


def _request_repo(where: Path, api: str, calls: str, main: str = _API_BACKEND) -> Path:
    files = {**backend_files(main), **frontend_files(**{"src/api.ts": api + calls})}
    return committed_repo(where, files)


_BASED = "`${BASE}${path}`"
# The server's address as a frontend writes it, before a URL it takes as it is given, and the variable it is read from.
SERVERS = {
    "empty fallback": ('const BASE = process.env.API_URL ?? "";\n', _BASED, "API_URL"),
    "empty fallback by or": ('const BASE = process.env.API_URL || "";\n', _BASED, "API_URL"),
    "no fallback": ("const BASE = process.env.API_URL;\n", _BASED, "API_URL"),
    "loopback fallback": ('const BASE = process.env.API_URL ?? "http://localhost:8000";\n', _BASED, "API_URL"),
    "vite fallback": ('const BASE = import.meta.env.VITE_URL || "http://127.0.0.1:8000";\n', _BASED, "VITE_URL"),
    "fallback of two": ('const BASE = process.env.A || process.env.B || "http://0.0.0.0:80";\n', _BASED, "A"),
    "slash replaced": ('const BASE = (process.env.API_URL || "").replace(/\\/$/, "");\n', _BASED, "API_URL"),
    "slashes replaced": ('const BASE = (process.env.API_URL ?? "").replace(/\\/+$/, "");\n', _BASED, "API_URL"),
    "fallback slash replaced": (
        'const BASE = (process.env.API_URL || "http://localhost:8000/").replace(/\\/$/, "");\n',
        _BASED,
        "API_URL",
    ),
    "concatenated": ('const BASE = process.env.API_URL ?? "";\n', "BASE + path", "API_URL"),
    "written in place": ("", "`${process.env.API_URL}${path}`", "API_URL"),
}


@pytest.mark.parametrize(("head", "url", "env"), SERVERS.values(), ids=SERVERS)
def test_a_wrapper_behind_the_servers_address_is_a_call_client(
    with_toolchain: Path, head: str, url: str, env: str
) -> None:
    repo = _request_repo(with_toolchain / "repo", _wrapper(url, head), _FULL_CALLS)
    row = clients(repo)
    assert row.finding == Proven((replace(APIFETCH_CLIENT, export="request"),)), (row.finding, row.lines)
    assert row.detail == ("request (web/src/api.ts, via fetch): 2 calls, 2 match a route",)
    line = 1 + head.count("\n") + 1
    [said] = [note for note in note_texts(row) if "behind a server address" in note]
    # `fetch` is not written, so no route answer names the line.
    assert (
        said
        == f"web/src/api.ts:{line} requests behind a server address read from {env}, which may name another service."
    )


@pytest.mark.parametrize(
    ("head", "url"),
    [
        ('const BASE = process.env.API_URL ?? "http://localhost:8000/api";\n', _BASED),
        ('const BASE = process.env.API_URL ?? "";\n', "`${BASE}/api${path}`"),
        ('const ROOT = process.env.API_URL ?? "";\nconst BASE = `${ROOT}/api`;\n', _BASED),
    ],
    ids=["loopback fallback", "after the address", "in the const"],
)
def test_a_path_in_the_servers_address_or_after_it_is_the_base_path(with_toolchain: Path, head: str, url: str) -> None:
    row = clients(_request_repo(with_toolchain / "repo", _wrapper(url, head), _ORDER_CALLS))
    assert row.finding == Proven((replace(APIFETCH_CLIENT, export="request", base_path="/api"),)), row.lines
    assert row.detail == ("request (web/src/api.ts, /api, via fetch): 2 calls, 2 match a route",)


@pytest.mark.parametrize(
    "head",
    [
        'const BASE = process.env.API_URL || "/api";\n',
        'const BASE = process.env.API_URL ?? "https://api.example.com";\n',
        "const BASE = settings.url;\n",
        "const BASE = window.base;\n",
        # A path that starts with "/" is sent behind two of them.
        'const BASE = process.env.API_URL || "http://127.0.0.1:8000/";\n',
        'const BASE = process.env.API_URL ?? "http://localhost:8000/api/";\n',
    ],
    ids=["a path as fallback", "another host as fallback", "a member", "a global", "root slash", "path slash"],
)
def test_a_wrapper_behind_what_is_no_server_address_is_refused(with_toolchain: Path, head: str) -> None:
    row = clients(_request_repo(with_toolchain / "repo", _wrapper(_BASED, head), _FULL_CALLS))
    assert isinstance(row.finding, LeftOut), row.finding
    assert any("a URL that starts with a value init cannot read" in line for line in row.lines), row.lines


_ENV = 'const BASE = process.env.API_URL ?? "";\n'
_TERNARY = 'const apiPath = (p: string) => (p.startsWith("/api") ? p : `/api${p}`);\n'
_PATHED = "`${BASE}${apiPath(path)}`"
# A wrapper that adds `/api` only to a URL that lacks it, as it may be written.
ADDS_WHERE_MISSING = {
    "helper": (_ENV + _TERNARY, _PATHED),
    "negated": (
        _ENV + 'const apiPath = (p: string) => (!p.startsWith("/api") ? `/api${p}` : p);\n',
        _PATHED,
    ),
    "two returns": (
        _ENV + 'function apiPath(p: string) {\n  if (p.startsWith("/api")) return p;\n  return `/api${p}`;\n}\n',
        _PATHED,
    ),
    "in place": (_ENV, '`${BASE}${path.startsWith("/api") ? path : `/api${path}`}`'),
    "with no address": (_TERNARY, "apiPath(path)"),
    "a slash after it": (_ENV + _TERNARY.replace('("/api")', '("/api/")'), _PATHED),
    "negated with a slash": (
        _ENV + 'const apiPath = (p: string) => (!p.startsWith("/api/") ? `/api${p}` : p);\n',
        _PATHED,
    ),
    "a test held in a const": (
        _ENV + 'const UNDER = "/api/";\nconst apiPath = (p: string) => (p.startsWith(UNDER) ? p : `/api${p}`);\n',
        _PATHED,
    ),
}


@pytest.mark.parametrize(("head", "url"), ADDS_WHERE_MISSING.values(), ids=ADDS_WHERE_MISSING)
@pytest.mark.parametrize("calls", [_ORDER_CALLS, _FULL_CALLS], ids=["calls without it", "calls with it"])
def test_a_path_added_only_where_missing_is_the_base_path(
    with_toolchain: Path, head: str, url: str, calls: str
) -> None:
    row = clients(_request_repo(with_toolchain / "repo", _wrapper(url, head), calls))
    assert row.finding == Proven((replace(APIFETCH_CLIENT, export="request", base_path="/api"),)), row.lines
    assert row.detail == ("request (web/src/api.ts, /api, via fetch): 2 calls, 2 match a route",)


@pytest.mark.parametrize(
    "head",
    [
        _ENV + 'const apiPath = (p: string) => (p.startsWith("/api//") ? p : `/api${p}`);\n',
        _ENV + 'const apiPath = (p: string) => (p.startsWith("/api") ? p : `/v2${p}`);\n',
        _ENV + 'const apiPath = (p: string) => (p.startsWith("http") ? p : `/api${p}`);\n',
        _ENV + "const apiPath = (p: string) => (p.length > 3 ? p : `/api${p}`);\n",
        # Behind a fallback that is written out, the route analysis reads `base_path` as added to every URL.
        'const BASE = "http://localhost:8000";\n' + _TERNARY,
        'const BASE = process.env.API_URL ?? "http://localhost:8000";\n' + _TERNARY,
    ],
    ids=[
        "another test",
        "another prefix",
        "an absolute URL passed on",
        "no test of the prefix",
        "a written address",
        "a written fallback",
    ],
)
def test_another_choice_of_prefix_is_refused(with_toolchain: Path, head: str) -> None:
    row = clients(_request_repo(with_toolchain / "repo", _wrapper(_PATHED, head), _FULL_CALLS))
    assert isinstance(row.finding, LeftOut), row.finding


@pytest.mark.parametrize(("test", "route"), [("/api", "/apiary"), ("/api/", "/api/apiary")], ids=["as-is", "slashed"])
def test_a_call_the_two_forms_of_the_test_read_differently_follows_the_wrappers(
    with_toolchain: Path, test: str, route: str
) -> None:
    head = _ENV + _TERNARY.replace('("/api")', f'("{test}")')
    calls = 'export const list = () => request("/orders");\nexport const hives = () => request("/apiary");\n'
    main = _API_BACKEND + f'\n\n@app.get("{route}")\ndef apiary():\n    return []\n'
    row = clients(_request_repo(with_toolchain / "repo", _wrapper(_PATHED, head), calls, main))
    assert row.finding == Proven((replace(APIFETCH_CLIENT, export="request", base_path="/api"),)), row.lines
    assert row.detail == ("request (web/src/api.ts, /api, via fetch): 2 calls, 2 match a route",)


_BOTH_MAIN = BACKEND_FILES["app/main.py"].replace('"/items"', '"/orders"')


@pytest.mark.parametrize(
    "main",
    [_BOTH_MAIN, _BOTH_MAIN + '\n\n@app.get("/api/health")\ndef health():\n    return {}\n'],
    ids=["no route under it", "one call carries it"],
)
def test_a_path_added_where_missing_that_a_proxy_strips_is_not_written(with_toolchain: Path, main: str) -> None:
    calls = _ORDER_CALLS + ('export const up = () => request("/api/health");\n' if "health" in main else "")
    row = clients(_request_repo(with_toolchain / "repo", _wrapper(_PATHED, _ENV + _TERNARY), calls, main))
    assert isinstance(row.finding, LeftOut), row.finding
    assert row.finding.reason.startswith("request: without its base_path /api, ")


_CHAIN_HEAD = _wrapper(_PATHED, _ENV + _TERNARY).replace("function request", "function send")


@pytest.mark.parametrize("inner", [_CHAIN_HEAD, _CHAIN_HEAD.replace('("/api")', '("/api/")')], ids=["as-is", "slashed"])
@pytest.mark.parametrize(
    ("passed", "calls", "base_path"),
    [
        ("path", _ORDER_CALLS, "/api"),
        ("path", _FULL_CALLS, "/api"),
        ("`/v1${path}`", _ORDER_CALLS, "/api/v1"),
    ],
    ids=["passed on", "passed on, calls with it", "another path"],
)
def test_a_wrapper_over_one_that_adds_a_path_where_missing(
    with_toolchain: Path, inner: str, passed: str, calls: str, base_path: str
) -> None:
    outer = f"export function request(path: string, init?: RequestInit) {{\n  return send({passed}, init);\n}}\n"
    main = _API_BACKEND.replace("/api/", f"{base_path}/")
    row = clients(_request_repo(with_toolchain / "repo", inner + outer, calls, main))
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert replace(APIFETCH_CLIENT, export="request", base_path=base_path) in row.finding.value


_INNER_ADDS_ALWAYS = _wrapper("`/v1${path}`", _TERNARY).replace("function request", "function send")


@pytest.mark.parametrize(
    ("inner", "passed", "why"),
    [
        (_INNER_ADDS_ALWAYS, "apiPath(path)", "builds the URL it passes to send from its parameter `path`"),
        (_CHAIN_HEAD, "`/api${path}`", "only where that is missing"),
        (_CHAIN_HEAD, "`/a${path}`", "only where that is missing"),
    ],
    ids=["where missing over an added path", "the prefix over where missing", "what may start the prefix"],
)
def test_paths_one_base_path_cannot_say_are_refused(with_toolchain: Path, inner: str, passed: str, why: str) -> None:
    outer = f"export function request(path: string, init?: RequestInit) {{\n  return send({passed}, init);\n}}\n"
    row = clients(_request_repo(with_toolchain / "repo", inner + outer, _ORDER_CALLS))
    assert isinstance(row.finding, LeftOut), row.finding
    [found] = [line for line in row.lines if line.startswith("Found request in ")]
    assert why in found


def test_init_writes_a_wrapper_chain_whose_routes_read_cleanly(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = (
        'const BASE = process.env.API_URL ?? "";\n'
        'function apiPath(path: string) {\n  return path.startsWith("/api") ? path : `/api${path}`;\n}\n'
        "export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {\n"
        "  const url = `${BASE}${apiPath(path)}`;\n  const response = await fetch(url, init);\n  return response;\n}\n"
        "async function apiJson<T>(path: string, init?: RequestInit): Promise<T> {\n"
        "  const response = await apiFetch(path, init);\n  return response.json() as Promise<T>;\n}\n"
        'export const list = () => apiJson("/api/items");\n'
        'export const add = () => apiJson("/items", { method: "POST" });\n'
        'export const raw = () => apiFetch("/api/items");\n'
    )
    routes_file = (
        "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
        '@router.get("/items")\ndef items():\n    return []\n\n\n'
        '@router.post("/items")\ndef add():\n    return {}\n'
    )
    repo = package_backend(
        with_toolchain / "repo",
        **{"backend/app/api/items.py": routes_file},
        **frontend_files("frontend", **{"src/api.ts": api}),
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    said = capsys.readouterr().out
    assert "add it too" not in said
    text = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert 'export = "apiFetch"\nbase_path = "/api"\n' in text
    assert 'export = "apiJson"\nbase_path = "/api"\n' in text
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    assert routes["summary"]["matched_calls"] == 3
    assert not [d for d in routes["diagnostics"] if d.get("stage") == "frontend routes"]


_UNEXPRESSED = (
    "export function save(options: { target: { url: string } }) {\n  return request(options.target.url);\n}\n"
    'export const s = () => save({ target: { url: "/orders" } });\n'
    "export function json(path: string) {\n  return request(path);\n}\n"
    'export const j = () => json("/orders");\n'
)


@pytest.mark.parametrize(
    ("main", "written"), [(_API_BACKEND, True), (_BOTH_MAIN, False)], ids=["routes under it", "a proxy strips it"]
)
def test_beside_a_refusal_the_inner_fetch_is_not_asked_for_and_a_stripped_path_is_not_written(
    with_toolchain: Path, main: str, written: bool
) -> None:
    api = _wrapper(_PATHED, _ENV + _TERNARY) + _ORDER_CALLS + _UNEXPRESSED
    row = clients(
        committed_repo(with_toolchain / "repo", {**backend_files(main), **frontend_files(**{"src/api.ts": api})})
    )
    assert not [line for line in row.lines if "add it too" in line], row.lines
    # `save` hands `request` a URL the scan cannot read, which counts against `request` alone.
    assert _proposed(row) == (["json"] if written else []), (row.finding, row.lines)
    stripped = any(line.startswith("request: without its base_path /api, ") for line in row.lines)
    assert stripped is not written, row.lines


_SERVED = _API_BACKEND + '\n\n@app.get("/health")\ndef health():\n    return {}\n'
_RELATIVE = 'export const list = () => fetch("/api/orders");\n'


def _service(name: str, address: str, called: str) -> str:
    const = f"{name.upper()}_BASE"
    return (
        f"const {const} = {address};\n"
        f"export function {name}(path: string, init?: RequestInit) {{\n  return fetch(`${{{const}}}${{path}}`, init);\n}}\n"
        f'export const use_{name} = () => {name}("{called}");\n'
    )


def _served(where: Path, api: str) -> Row[tuple[ClientSpec, ...]]:
    return clients(_request_repo(where, api, "", _SERVED))


def _proposed(row: Row[tuple[ClientSpec, ...]]) -> list[str]:
    return [spec.label for spec in row.finding.value] if isinstance(row.finding, Proven) else []


_ML = ("ml", "/health")
_APP = ("request", "/api/orders")
_ENV_APP = 'process.env.API_URL ?? "http://localhost:8000"'
_ENV_ML = 'process.env.ML_URL ?? "http://localhost:8001"'
# The wrappers, whether a relative `fetch` stands beside them, the clients proposed, and those named as left out.
SERVICES: dict[str, tuple[list[tuple[tuple[str, str], str]], bool, list[str], list[str]]] = {
    "a written address beside relative calls": ([(_ML, '"http://localhost:11434"')], True, ["fetch"], []),
    "a written payments address": ([(("pay", "/health"), '"http://localhost:9000"')], True, ["fetch"], []),
    "two written ports": ([(_APP, '"http://localhost:8000"'), (_ML, '"http://localhost:8001"')], False, [], []),
    "a fallback beside relative calls": ([(_ML, _ENV_ML)], True, ["fetch"], ["ml"]),
    "a fallback beside a wrapper of the page's own": (
        [(_APP, 'process.env.API_URL ?? ""'), (_ML, _ENV_ML)],
        False,
        ["request"],
        ["ml"],
    ),
    "two fallback ports": ([(_APP, _ENV_APP), (_ML, _ENV_ML)], False, [], ["request", "ml"]),
    "one port by two variables": (
        [(_APP, _ENV_APP), (_ML, 'process.env.ML_URL || "http://127.0.0.1:8000"')],
        False,
        ["request", "ml"],
        [],
    ),
    "a variable without a fallback": ([(_ML, "process.env.PAYMENTS_URL")], True, ["fetch", "ml"], []),
    "no fallback beside a fallback port": (
        [(_APP, "process.env.API_URL"), (_ML, _ENV_ML)],
        False,
        [],
        ["request", "ml"],
    ),
    "two without a fallback": (
        [(_APP, "process.env.API_URL"), (_ML, "process.env.ML_URL")],
        False,
        [],
        ["request", "ml"],
    ),
    "a fallback port beside no fallback": (
        [(_APP, _ENV_APP), (_ML, "process.env.ML_URL")],
        False,
        [],
        ["request", "ml"],
    ),
    "no fallback beside the page's own": (
        [(_APP, 'process.env.API_URL ?? ""'), (_ML, "process.env.ML_URL")],
        False,
        ["request"],
        ["ml"],
    ),
    "two variables falling back to the page": (
        [(_APP, 'process.env.API_URL ?? ""'), (_ML, 'process.env.ML_URL || ""')],
        False,
        ["request", "ml"],
        [],
    ),
    "one variable with and without a fallback": (
        [(_APP, _ENV_APP), (_ML, "process.env.API_URL")],
        False,
        ["request", "ml"],
        [],
    ),
}


@pytest.mark.parametrize(("wrappers", "relative", "proposed", "left"), SERVICES.values(), ids=SERVICES)
def test_a_wrapper_that_may_reach_another_service_is_left_out(
    with_toolchain: Path,
    wrappers: list[tuple[tuple[str, str], str]],
    relative: bool,
    proposed: list[str],
    left: list[str],
) -> None:
    api = "".join(_service(name, address, called) for (name, called), address in wrappers)
    row = _served(with_toolchain / "repo", api + (_RELATIVE if relative else ""))
    assert _proposed(row) == proposed, (row.finding, row.lines)
    named = [line.partition(" left out: ")[0] for line in row.lines if " left out: it sends to " in line]
    assert named == left, row.lines


def test_a_service_left_out_is_named_with_its_address_and_variable(with_toolchain: Path) -> None:
    row = _served(with_toolchain / "repo", _service("ml", _ENV_ML, "/health") + _RELATIVE)
    line = (
        "ml left out: it sends to http://localhost:8001 where ML_URL is not set, and other calls that match routes "
        "name no server, so it may be another service"
    )
    assert line in row.lines, row.lines
    [note] = [note for note in note_texts(row) if "read from ML_URL" in note]
    assert "which may name another service" in note
    assert "route answers name the line" in note


def _instance(name: str, address: str, called: str) -> str:
    return (
        f"export const {name} = axios.create({{ baseURL: {address} }});\n"
        f'export const use_{name} = () => {name}.get("{called}");\n'
    )


_OVER_API = (
    'export function load(url: string) {\n  return api.get(url);\n}\nexport const use_load = () => load("/health");\n'
)
# Most matching calls, so that leaving the others out still leaves the backend's client.
_MORE_RELATIVE = (
    _RELATIVE + 'export const more = () => fetch("/api/orders");\nexport const last = () => fetch("/health");\n'
)
_PAGE = 'process.env.API_URL ?? ""'
_PAGE_ML = 'process.env.ML_URL || ""'
_BARE = "process.env.API_URL"
# Instances, alone and beside wrappers and relative calls, the clients proposed, and those named as left out.
ADDRESSES: dict[str, tuple[str, list[str], list[str]]] = {
    "two written ports": (
        _instance("api", '"http://localhost:8000"', "/api/orders")
        + _instance("other", '"http://localhost:11434"', "/health"),
        [],
        ["api", "other"],
    ),
    "two variables": (
        _instance("api", _BARE, "/api/orders") + _instance("other", "process.env.ML_URL", "/health"),
        [],
        ["api", "other"],
    ),
    "a fallback beside no fallback": (
        _instance("api", _ENV_APP, "/api/orders") + _instance("other", "process.env.ML_URL", "/health"),
        [],
        ["api", "other"],
    ),
    "one port by two variables": (
        _instance("api", _ENV_APP, "/api/orders")
        + _instance("other", 'process.env.ML_URL ?? "http://localhost:8000"', "/health"),
        ["api", "other"],
        [],
    ),
    "a shared variable": (
        _instance("api", _BARE, "/api/orders") + _instance("other", "process.env.API_URL || process.env.B", "/health"),
        ["api", "other"],
        [],
    ),
    "a variable beside a written address": (
        _instance("api", _BARE, "/api/orders") + _instance("other", '"http://localhost:8000"', "/health"),
        [],
        ["api", "other"],
    ),
    "two variables falling back to the page": (
        _instance("api", _PAGE, "/api/orders") + _instance("other", _PAGE_ML, "/health"),
        ["api", "other"],
        [],
    ),
    "a fallback beside the page's own": (
        _instance("api", _PAGE, "/api/orders") + _instance("other", _ENV_ML, "/health"),
        ["api"],
        ["other"],
    ),
    "one variable, the page beside a fallback": (
        _instance("api", _PAGE, "/api/orders") + _instance("other", _ENV_APP, "/health"),
        ["api", "other"],
        [],
    ),
    # An instance's own direct `fetch` of its address is a call that names no server too.
    "a fallback beside relative calls": (
        _instance("api", _ENV_APP, "/api/orders") + _RELATIVE,
        ["fetch", "api"],
        [],
    ),
    "no fallback beside relative calls": (_instance("api", _BARE, "/api/orders") + _RELATIVE, ["fetch", "api"], []),
    "a written address": (_instance("api", '"http://localhost:8000"', "/api/orders"), ["api"], []),
    "a written address beside relative calls": (
        _instance("api", '"http://localhost:8001"', "/health") + _RELATIVE,
        ["fetch"],
        ["api"],
    ),
    "a written address with a path beside relative calls": (
        _instance("api", '"http://localhost:8000/api"', "/orders") + _RELATIVE,
        ["fetch"],
        ["api"],
    ),
    "a written address beside a fetch of it": (
        _instance("api", '"http://localhost:8000"', "/api/orders")
        + 'export const direct = () => fetch("http://localhost:8000/health");\n',
        ["api"],
        [],
    ),
    "a written address in a variable's place beside relative calls": (
        _instance("api", _ENV_APP, "/api/orders")
        + _instance("other", '"http://localhost:8000"', "/health")
        + _RELATIVE,
        ["fetch", "api"],
        ["other"],
    ),
    "an instance beside a wrapper of another variable": (
        _instance("api", _BARE, "/api/orders") + _service("ml", _ENV_ML, "/health"),
        [],
        ["api", "ml"],
    ),
    "an instance beside a wrapper of its variable": (
        _instance("api", _ENV_APP, "/api/orders") + _service("ml", _BARE, "/health"),
        ["api", "ml"],
        [],
    ),
    "a wrapper through an instance left out": (
        _instance("api", _ENV_ML, "/api/orders") + _OVER_API + _instance("other", _PAGE, "/health") + _MORE_RELATIVE,
        ["fetch", "other"],
        ["api", "load"],
    ),
}


@pytest.mark.parametrize(("api", "proposed", "left"), ADDRESSES.values(), ids=ADDRESSES)
def test_instances_and_wrappers_are_judged_by_one_server_rule(
    with_toolchain: Path, api: str, proposed: list[str], left: list[str]
) -> None:
    row = _served(with_toolchain / "repo", 'import axios from "axios";\n' + api)
    assert _proposed(row) == proposed, (row.finding, row.lines)
    named = [
        line.partition(" left out: ")[0].partition(" = ")[0] for line in row.lines if " left out: it sends to " in line
    ]
    assert named == left, row.lines


def test_an_instance_left_out_is_named_with_its_address_and_variable(with_toolchain: Path) -> None:
    api = 'import axios from "axios";\n' + _instance("api", _ENV_ML, "/api/orders")
    api += _instance("other", _PAGE, "/health") + _MORE_RELATIVE
    row = _served(with_toolchain / "repo", api)
    line = (
        "api = axios.create(…) left out: it sends to http://localhost:8001 where ML_URL is not set, and the frontend "
        "names more than one server, so it may be another service"
    )
    assert line in row.lines, row.lines


def test_a_written_address_left_out_beside_relative_calls_is_named(with_toolchain: Path) -> None:
    api = 'import axios from "axios";\n' + _instance("ml", '"http://localhost:8001"', "/health") + _RELATIVE
    row = _served(with_toolchain / "repo", api)
    line = (
        "ml = axios.create(…) left out: it sends to http://localhost:8001, and other calls that match routes name no "
        "server, so it may be another service"
    )
    assert line in row.lines, row.lines


_ML_RAW = (
    _service("mlRaw", _ENV_ML, "/health").partition("export const use_")[0]
    + "export async function ml(path: string, init?: RequestInit) {\n"
    "  const r = await mlRaw(path, init);\n  return r.json();\n}\n"
    'export const g = () => ml("/health");\n'
)


def test_a_wrapper_under_one_left_out_is_not_written(with_toolchain: Path) -> None:
    row = _served(with_toolchain / "repo", _ML_RAW + _RELATIVE)
    assert _proposed(row) == ["fetch"], (row.finding, row.lines)
    assert [line for line in row.lines if line.startswith("ml left out: ")], row.lines


def test_beside_a_refusal_a_wrapper_under_one_left_out_is_not_written(with_toolchain: Path) -> None:
    api = _wrapper(_PATHED, _ENV + _TERNARY) + _ORDER_CALLS + _UNEXPRESSED + _ML_RAW
    row = clients(
        committed_repo(with_toolchain / "repo", {**backend_files(_SERVED), **frontend_files(**{"src/api.ts": api})})
    )
    assert _proposed(row) == ["json"], (row.finding, row.lines)
    assert [line for line in row.lines if line.startswith("ml left out: ")], row.lines


def _pair(address: str, outer: str, path: str) -> str:
    return (
        f"const BASE = {address};\n"
        "export function apiFetch(path: string, init?: RequestInit) {\n  return fetch(`${BASE}${path}`, init);\n}\n"
        f"export async function {outer}(path: string, init?: RequestInit) {{\n"
        "  const r = await apiFetch(path, init);\n  return r.json();\n}\n"
        f'export const {outer}Use = () => {outer}("{path}");\n'
    )


@pytest.mark.parametrize("outer", ["mlJson", "apiJson"], ids=["its own outer name", "both names shared"])
def test_an_inner_wrapper_named_as_a_kept_one_stays_left_out(with_toolchain: Path, outer: str) -> None:
    files = {
        "src/api.ts": _pair('process.env.API_URL ?? ""', "apiJson", "/api/orders") + _RELATIVE,
        "src/ml.ts": _pair(_ENV_ML, outer, "/health"),
    }
    repo = committed_repo(with_toolchain / "repo", {**backend_files(_SERVED), **frontend_files(**files)})
    row = clients(repo)
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert [(spec.module, spec.label) for spec in row.finding.value] == [
        (None, "fetch"),
        ("web/src/api.ts", "apiFetch"),
        ("web/src/api.ts", "apiJson"),
    ], row.lines


_ML_UNDER = (
    "const ML = process.env.ML_URL;\n"
    "export function ml(path: string) {\n  return fetch(`${ML}/api${path}`);\n}\n"
    'export const up = () => ml("/orders");\n'
)
# The frontend, and the line and variable of the one note about a server address it gets.
NOTED = {
    "a path after the address": (_ML_UNDER, 3, "ML_URL"),
    "a path after the address, beside relative calls": (_ML_UNDER + _RELATIVE, 3, "ML_URL"),
    "a path after a variable that is empty by default": (
        _ML_UNDER.replace("ML_URL;", 'ML_URL ?? "";'),
        3,
        "ML_URL",
    ),
    "under the wrapper written": (_pair("process.env.API_URL", "apiJson", "/api/orders"), 3, "API_URL"),
}


@pytest.mark.parametrize(("api", "line", "env"), NOTED.values(), ids=NOTED)
def test_every_wrapper_written_behind_a_variable_is_noted(with_toolchain: Path, api: str, line: int, env: str) -> None:
    row = _served(with_toolchain / "repo", api)
    assert isinstance(row.finding, Proven), (row.finding, row.lines)
    assert [note for note in note_texts(row) if "server address" in note] == [
        f"web/src/api.ts:{line} requests behind a server address read from {env}, which may name another service."
    ]


_THREE = (
    f"const BASE = {_ENV_APP};\n"
    "export function request(path: string) {\n  return fetch(`${BASE}${path}`);\n}\n"
    + "".join(f'export const list{n} = () => request("/api/orders");\n' for n in range(2))
)
_MOST = {
    "a stray relative fetch": _THREE + 'export const h = () => fetch("/health");\n',
    "two fallback ports": _service("request", _ENV_APP, "/api/orders") + _service("ml", _ENV_ML, "/health"),
    "two variables": (
        _service("request", "process.env.API_URL", "/api/orders") + _service("ml", "process.env.ML_URL", "/health")
    ),
}


@pytest.mark.parametrize("api", _MOST.values(), ids=_MOST)
def test_no_client_is_written_without_the_wrapper_most_calls_go_through(with_toolchain: Path, api: str) -> None:
    row = _served(with_toolchain / "repo", api)
    assert isinstance(row.finding, LeftOut), (row.finding, row.lines)
    assert row.finding.reason.startswith("most of the calls that match routes go through a client that may reach ")
    assert [line for line in row.lines if line.startswith("request left out: it sends to ")], row.lines


_CHAIN_USES = {
    "an error that holds it": "const r = await send(path, init);\n  if (!r.ok) throw new ApiError(path);\n  return r;",
    "kept in a list": "seen.push(path);\n  return send(path, init);",
}
_CHAIN_KEPT = {
    "logged": "console.log(path);\n  return send(path, init);",
    "awaited": "const r = await send(path, init);\n  return r.json();",
}


def _chained(body: str) -> str:
    return (
        _CHAIN_HEAD
        + "class ApiError extends Error {\n  constructor(readonly url: string) {\n    super(url);\n  }\n}\n"
        + "const seen: string[] = [];\n"
        + f"export async function request(path: string, init?: RequestInit) {{\n  {body}\n}}\n"
    )


@pytest.mark.parametrize("body", _CHAIN_USES.values(), ids=_CHAIN_USES)
def test_an_outer_wrapper_that_uses_the_url_beside_sending_it_is_refused(with_toolchain: Path, body: str) -> None:
    row = clients(_request_repo(with_toolchain / "repo", _chained(body), _FULL_CALLS))
    assert isinstance(row.finding, LeftOut), (row.finding, row.lines)
    [found] = [line for line in row.lines if line.startswith("Found request in ")]
    assert "which adds /api only where that is missing, and uses it in other ways" in found


@pytest.mark.parametrize("body", _CHAIN_KEPT.values(), ids=_CHAIN_KEPT)
def test_an_outer_wrapper_that_only_reads_the_url_beside_sending_it_keeps_the_path(
    with_toolchain: Path, body: str
) -> None:
    row = clients(_request_repo(with_toolchain / "repo", _chained(body), _FULL_CALLS))
    assert replace(APIFETCH_CLIENT, export="request", base_path="/api") in getattr(row.finding, "value", ()), row.lines


_IMPORT_AXIOS = 'import axios from "axios";\n'
_OWN_SEND = "function send(url: string) {\n  return fetch(url);\n}\n"
_OVER = "export function request(path: string) {\n  return SEND(`${BASE}${path}`);\n}\n"
# What an absolute URL is given to, and whether `request` is proposed over it.
UNDER = {
    "an instance with a base": (_IMPORT_AXIOS + 'const api = axios.create({ baseURL: "/api" });\n', "api.get", False),
    "an instance without one": (_IMPORT_AXIOS + "const api = axios.create();\n", "api.get", True),
    "a wrapper that adds nothing": (_OWN_SEND, "send", True),
    "a wrapper that adds a path": (_OWN_SEND.replace("fetch(url)", "fetch(`/v1${url}`)"), "send", False),
    "a wrapper with its own address": (_OWN_SEND.replace("fetch(url)", "fetch(`${BASE}${url}`)"), "send", False),
}


@pytest.mark.parametrize(("head", "send", "proposed"), UNDER.values(), ids=UNDER)
def test_a_server_address_is_put_only_before_what_adds_nothing(
    with_toolchain: Path, head: str, send: str, proposed: bool
) -> None:
    api = _ENV + head + _OVER.replace("SEND", send)
    calls = 'export const list = () => request("/api/orders");\n'
    row = clients(_request_repo(with_toolchain / "repo", api, calls))
    assert ("request" in _proposed(row)) is proposed, (row.finding, row.lines)
    if not proposed:
        assert any("puts a server address before the URL it gives " in line for line in row.lines), row.lines


_JARS = (
    "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
    '@app.get("/orders")\ndef orders():\n    return []\n\n\n'
    '@app.get("/jars")\ndef jars():\n    return []\n\n\n'
    '@app.get("/v1/bees")\ndef bees():\n    return []\n'
)
_PROXIED = (
    "export function request(path: string) {\n  return fetch(`/proxy${path}`);\n}\n"
    'export const list = () => request("/orders");\n'
    'export const jars = () => request("/jars");\n'
)
BESIDE_A_STRIPPED_PATH: dict[str, tuple[str, list[str], dict[str, str | None]]] = {
    "another base": (
        'export function v1(path: string) {\n  return fetch(`/v1${path}`);\n}\nexport const b = () => v1("/bees");\n',
        ["v1"],
        {"request": ""},
    ),
    "a plain fetch": ('export const b = () => fetch("/v1/bees");\n', [], {"request": "", "fetch": None}),
}


@pytest.mark.parametrize(("other", "written", "offered"), BESIDE_A_STRIPPED_PATH.values(), ids=BESIDE_A_STRIPPED_PATH)
def test_the_entries_offered_beside_a_stripped_path_are_those_not_written(
    with_toolchain: Path, other: str, written: list[str], offered: dict[str, str | None]
) -> None:
    repo = _request_repo(with_toolchain / "repo", _PROXIED, other, _JARS)
    row = clients(repo)
    assert _proposed(row) == written, (row.finding, row.lines)
    (block,) = row.blocks
    entries = tomllib.loads("\n".join(block.block))["frontend"]["clients"]
    assert {entry.get("export", entry.get("name")): entry.get("base_path") for entry in entries} == offered
    assert ("[[frontend.unread]]" in block.text) is bool(written), block.text


def test_no_entry_is_offered_where_a_call_would_lose_its_route(with_toolchain: Path) -> None:
    api = _PROXIED.replace("`/proxy${path}`", 'path.startsWith("/proxy") ? path : `/proxy${path}`')
    row = clients(
        _request_repo(with_toolchain / "repo", api, 'export const p = () => request("/proxy/jars");\n', _JARS)
    )
    assert isinstance(row.finding, LeftOut), row.finding
    assert not row.blocks
    said = "With /proxy removed, init would still leave out request: "
    assert [line for line in row.lines if line.startswith(said)], row.lines


def _get(path: str) -> str:
    name = path.strip("/").replace("/", "_")
    return f'\n\n@app.get("{path}")\ndef {name}():\n    return {{}}\n'


def test_the_offered_list_says_which_client_it_leaves_out(with_toolchain: Path) -> None:
    api = _service("request", 'process.env.API_URL ?? ""', "/orders").replace("${path}", "/proxy${path}") + _service(
        "v2", "process.env.V2_URL", "/v1/bees"
    ).replace("${path}", "/v2${path}")
    row = clients(_request_repo(with_toolchain / "repo", api, "", _JARS.replace('"/v1/bees"', '"/v2/v1/bees"')))
    assert isinstance(row.finding, LeftOut), row.finding
    assert row.blocks
    assert [line for line in row.lines if line.startswith("v2 left out")], row.lines


def test_no_entry_is_offered_where_removing_the_path_would_lose_a_written_client(with_toolchain: Path) -> None:
    api = (
        _service("ra", "process.env.API_URL", "/orders").replace("${path}", "/proxy${path}")
        + _service("rb", 'process.env.API_URL ?? "http://localhost:8000"', "/jars").replace("${path}", "/gate${path}")
        + _service("rc", '""', "/health").replace("${path}", "/proxy${path}")
    )
    row = clients(_request_repo(with_toolchain / "repo", api, "", _JARS + _get("/proxy/health")))
    assert _proposed(row) == ["rc"], (row.finding, row.lines)
    assert not row.blocks, row.blocks


def test_beside_a_refusal_an_entry_with_a_call_to_nothing_is_not_offered(with_toolchain: Path) -> None:
    calls = 'export const n = () => request("/nowhere");\n' + _UNEXPRESSED.replace("request(", "fetch(")
    row = clients(_request_repo(with_toolchain / "repo", _PROXIED, calls, _JARS))
    assert _proposed(row) == ["json"], (row.finding, row.lines)
    assert not [block for block in row.blocks if 'base_path = ""' in block.block], row.blocks
    said = "With /proxy removed, init would still leave out request: "
    assert [line for line in row.lines if line.startswith(said)], row.lines


_BACKEND_SERVED = {**BACKEND_FILES, "Procfile": "web: uvicorn app.main:app\n"}


def _routes(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Each call the route tools read, as ``(method, path, how it matches)``, and the frontend's diagnostics."""
    capsys.readouterr()
    cli.main(["dump", "routes", "--json", "--repo-root", str(repo)])
    routes = json.loads(capsys.readouterr().out)
    matched = {(m["frontend"]["file"], m["frontend"]["line"]): m["confidence"] for m in routes["matches"]}
    calls = [
        (call["method"], call["path"], matched.get((call["file"], call["line"]), "none"))
        for call in routes["frontend_calls"]
    ]
    return sorted(calls), [d["message"] for d in routes["diagnostics"] if d.get("stage") == "frontend routes"]


def _options_spec(export: str, url_property: str, method_property: str | None = None) -> ClientSpec:
    return ClientSpec(
        kind="options",
        module="web/src/api.ts",
        export=export,
        options_arg=0,
        url_property=url_property,
        method_property=method_property,
    )


# A helper that takes its URL inside an object, written so that each form `init` reads is one repository.
_HELPERS = {
    "exported": (
        (
            "export function download(o: { url: string; method?: string }) {\n"
            "  return fetch(o.url, { method: o.method });\n}\n"
        ),
        _options_spec("download", "url", "method"),
    ),
    "not-exported-and-destructured": (
        "const download = ({ url, ...init }: { url: string; method?: string }) => fetch(url, init);\n",
        _options_spec("download", "url", "method"),
    ),
    "renamed-property": (
        (
            "export function download({ endpoint, method }: { endpoint: string; method?: string }) {\n"
            "  return fetch(endpoint, { method });\n}\n"
        ),
        _options_spec("download", "endpoint", "method"),
    ),
}


@pytest.mark.parametrize(("helper", "spec"), _HELPERS.values(), ids=_HELPERS)
def test_a_helper_that_takes_its_url_inside_an_object_is_written_as_an_options_client(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str], helper: str, spec: ClientSpec
) -> None:
    name = spec.url_property
    api = (
        helper + f'export const items = () => download({{ {name}: "/items" }});\n'
        f'export const add = () => download({{ {name}: "/items", method: "POST" }});\n'
    )
    repo = committed_repo(with_toolchain / "repo", {**_BACKEND_SERVED, **frontend_files(**{"src/api.ts": api})})
    row = clients(repo)
    assert row.finding == Proven((spec,)), (row.finding, row.lines)
    assert not row.blocks
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert _routes(repo, capsys) == ([("GET", "/items", "exact"), ("POST", "/items", "exact")], [])


def test_a_helper_beside_direct_fetch_calls_reads_no_request_of_its_own(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = (
        _HELPERS["not-exported-and-destructured"][0] + 'export const items = () => download({ url: "/items" });\n'
        'export const add = () => fetch("/items", { method: "POST" });\n'
    )
    repo = committed_repo(with_toolchain / "repo", {**_BACKEND_SERVED, **frontend_files(**{"src/api.ts": api})})
    row = clients(repo)
    assert row.finding == Proven((FETCH_CLIENT, _options_spec("download", "url", "method"))), row.lines
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert _routes(repo, capsys) == ([("GET", "/items", "exact"), ("POST", "/items", "exact")], [])


# The helper's URL goes through a wrapper that adds a path where it is missing, which only a proxy can remove.
_BEHIND_A_PATH = (
    'const mounted = (route: string) => (route.startsWith("/rest/") ? route : `/rest${route}`);\n'
    "export function send(route: string, options?: RequestInit) {\n  return fetch(mounted(route), options);\n}\n"
    "export function save(sheet: { endpoint: string; send?: RequestInit }) {\n"
    "  return send(sheet.endpoint, sheet.send);\n}\n"
    'export const list = () => send("/items");\n'
    'export const sheet = () => save({ endpoint: "/items" });\n'
    'export const print = () => save({ endpoint: "/items", send: { method: "POST" } });\n'
)
_SAVE_ENTRY = (
    "[[frontend.clients]]",
    'kind = "options"',
    'module = "web/src/api.ts"',
    'export = "save"',
    'url_property = "endpoint"',
    'method_property = "send"',
)


def _block_with(row: Row[Any], line: str) -> Sequence[str]:
    [block] = [item for item in row.blocks if line in item.block]
    return block.block


def test_a_helper_init_cannot_prove_is_printed_ready_to_paste(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        **_BACKEND_SERVED,
        **frontend_files(**{"src/api.ts": _BEHIND_A_PATH, "src/other.ts": 'import ky from "ky";\n'}),
    }
    repo = committed_repo(with_toolchain / "repo", files)
    row = refused_clients(repo)
    [block] = row.blocks
    assert "\n".join(_SAVE_ENTRY) in "\n".join(block.block)
    assert 'export = "send"' in "\n".join(block.block)
    assert "only a proxy that removes /rest" in block.text
    assert "save takes its URL inside an object, in `endpoint`" in block.text
    assert "gives `send` reads its method as UNKNOWN" in block.text
    _paste(repo, block.block)
    assert _routes(repo, capsys) == (
        [("GET", "/items", "exact"), ("GET", "/items", "exact"), ("UNKNOWN", "/items", "possible")],
        [],
    )
    _assert_answers_say_unread(repo, ("ky",), capsys)


def test_a_helper_no_call_proves_is_printed_beside_the_written_clients(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = (
        'import axios from "axios";\nexport const http = axios.create();\n'
        "export function save(o: { url: string; send?: RequestInit }) {\n  return fetch(o.url, o.send);\n}\n"
        'export const sheet = () => save({ url: "/items" });\n'
        'export const print = () => save({ url: "/items", send: { method: "POST" } });\n'
        'export const list = () => http.get("/items");\n'
    )
    files = {**_BACKEND_SERVED, **frontend_files(**{"src/api.ts": api})}
    repo = committed_repo(with_toolchain / "repo", files)
    row = clients(repo)
    assert row.finding == Proven((ClientSpec(kind="instance", module="web/src/api.ts", export="http"),)), row.lines
    assert UnreadClient("save", "web/src/api.ts") in unread_clients(row)
    assert "save: only 1 of its 2 API calls match a route exactly, under the 90% init requires" in row.lines
    [block] = row.blocks
    assert block.block == (
        "[[frontend.clients]]",
        'kind = "options"',
        'module = "web/src/api.ts"',
        'export = "save"',
        'method_property = "send"',
    )
    assert "proxy" not in block.text
    assert "take the same clients out of [[frontend.unread]]" in block.text
    _paste(repo, block.block)
    config = repo / CONFIG_REL
    unread = '[[frontend.unread]]\nclient = "save"\nfile = "web/src/api.ts"\n'
    text = config.read_text(encoding="utf-8")
    assert unread in text
    config.write_text(text.replace(unread, ""), encoding="utf-8")
    calls, diagnostics = _routes(repo, capsys)
    assert calls == [("GET", "/items", "exact"), ("GET", "/items", "exact"), ("UNKNOWN", "/items", "possible")]
    assert [d for d in diagnostics if "save call" not in d] == []


# Helpers that get no entry: what the calls say of each, what it adds, or what it does with the method.
_NO_ENTRY = {
    "no-call-reaches-a-route": (
        (
            "export function save(o: { url: string }) {\n  return fetch(o.url);\n}\n"
            'export const a = () => save({ url: "/nowhere" });\n'
        ),
        "save: none of its 1 call matches a route",
    ),
    "a-call-to-nothing": (
        (
            "export function save(o: { url: string }) {\n  return fetch(o.url);\n}\n"
            'export const a = () => save({ url: "/items" });\n'
            'export const b = () => save({ url: "/nowhere" });\n'
        ),
        (
            "save: 1 of its 2 calls would be reported as calls to nothing or matched only through a catch-all or path "
            "parameters"
        ),
    ),
    "a-path-the-routes-hold": (
        (
            "export function send(path: string) {\n  return fetch(`/api${path}`);\n}\n"
            "export function save(o: { url: string }) {\n  return send(o.url);\n}\n"
            'export const a = () => save({ url: "/orders" });\n'
        ),
        "save: puts /api before the URL, which an options client does not express",
    ),
    "a-method-of-its-own-test": (
        (
            "export function save(o: { url: string; fresh?: boolean }) {\n"
            '  return fetch(o.url, { method: o.fresh ? "POST" : "PUT" });\n}\n'
            'export const a = () => save({ url: "/items" });\n'
        ),
        "Found save in web/src/api.ts:2, takes its URL inside an object (`o.url`), and the method it sends is not known",
    ),
}


@pytest.mark.parametrize(("api", "said"), _NO_ENTRY.values(), ids=_NO_ENTRY)
def test_a_helper_init_cannot_read_right_gets_no_entry(with_toolchain: Path, api: str, said: str) -> None:
    main, path = (_API_BACKEND, "/api/orders") if "/api" in api else (BACKEND_FILES["app/main.py"], "/items")
    api += f'export const list = () => fetch("{path}");\n'
    repo = committed_repo(with_toolchain / "repo", {**backend_files(main), **frontend_files(**{"src/api.ts": api})})
    row = clients(repo)
    reason = row.finding.reason if isinstance(row.finding, LeftOut) else ""
    assert said in (reason, *row.lines), (row.finding, row.lines)
    assert not [block for block in row.blocks if 'export = "save"' in block.block], row.blocks
    written = row.finding.value if isinstance(row.finding, Proven) else ()
    assert "save" not in [spec.export for spec in written]
