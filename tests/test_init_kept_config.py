"""``init`` keeps an existing config, and prints no note about a table that config already sets."""

from __future__ import annotations

from pathlib import Path

import pytest
from fixture_repo import hermetic_git
from init_repos import FACTORY, FASTAPI_LOCK, OTHER_LOCK, committed_repo, flat, snapshot

from stack_intel import repo_init, ts_bridge
from stack_intel.config import CONFIG_REL

BACKEND = '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n'
FRONTEND = '\n[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n'
PAGES = '\n[frontend.pages]\nkind = "react-router"\nmodules = ["web/src/main.ts"]\n'
DOCS = '\n[docs]\nscope = ["README.md", "notes/**/*.md"]\n'

APP = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/items")\ndef items():\n    return []\n'
FILES = {
    "app/__init__.py": "",
    "app/main.py": APP,
    "other/__init__.py": "",
    "other/main.py": APP,
    "web/package.json": (
        '{"dependencies": {"react": "19", "react-router-dom": "7"}, "devDependencies": {"vite": "7"}}\n'
    ),
    "web/tsconfig.json": '{"compilerOptions": {"strict": true}, "include": ["src"]}\n',
    "web/src/main.ts": "export const x = 1;\n",
    "README.md": "# Shop\n",
    "notes/todo.md": "# Todo\n",
}
NOTES = {
    "backend": "FastAPI apps or import roots fit",
    "pages": "init does not detect React Router pages",
    "docs": "Markdown outside the docs scope: notes/",
}
TABLES = {"backend": BACKEND, "pages": FRONTEND + PAGES, "docs": DOCS}


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return tmp_path


def run(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci", *args]) == 0
    return capsys.readouterr().out


def test_a_fresh_init_prints_every_note(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = run(committed_repo(isolated / "repo", FILES), capsys)
    assert "  backend   left out: " in out
    assert "\n              1. app.main:app\n" in out
    assert all(note in flat(out) for note in NOTES.values())
    assert "Notes on the kept config" not in out


@pytest.mark.parametrize("kept", sorted(NOTES))
def test_a_kept_config_that_sets_a_table_gets_no_note_about_it(
    isolated: Path, capsys: pytest.CaptureFixture[str], kept: str
) -> None:
    repo = committed_repo(isolated / "repo", {**FILES, CONFIG_REL: TABLES[kept]})
    before = snapshot(repo)[CONFIG_REL]
    out = run(repo, capsys)
    assert snapshot(repo)[CONFIG_REL] == before
    assert "\nUsing .stack-intel/config.toml\n" in out
    assert NOTES[kept] not in out
    for other in NOTES.keys() - {kept}:
        assert NOTES[other] in flat(out)
    if kept == "backend":
        assert "1. app.main:app" not in out
        assert "  backend   app.main:app\n" in out


def test_a_kept_config_that_sets_all_three_gets_none_of_them(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = BACKEND + FRONTEND + PAGES + DOCS
    out = run(committed_repo(isolated / "repo", {**FILES, CONFIG_REL: config}), capsys)
    assert "\nUsing .stack-intel/config.toml\n" in out
    assert not any(note in out for note in NOTES.values())
    assert "  backend   app.main:app\n" in out
    assert "not set\n" not in out


PACKAGE = '{"dependencies": {"react": "19"}, "devDependencies": {"vite": "7"}}\n'
TSCONFIG = '{"compilerOptions": {"strict": true}, "include": ["src"]}\n'
ONE_APP = {
    "app/__init__.py": "",
    "app/main.py": APP,
    "Dockerfile": 'FROM python:3.14\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run", "app/main.py", "--port", "80"]\n',
}
TWO_PROJECTS = {
    "web/package.json": PACKAGE,
    "web/tsconfig.json": TSCONFIG,
    "web/src/main.ts": "export const x = 1;\n",
    "admin/package.json": PACKAGE,
    "admin/tsconfig.json": TSCONFIG,
    "admin/src/main.ts": "export const x = 1;\n",
}
TWO_LOCKS = {"web/package-lock.json": "{}\n", "web/yarn.lock": "\n"}
GUIDE = {"README.md": "# Shop\n", "guide/intro.md": "# Intro\n"}
VITEPRESS_COMPUTED = {
    "other/.vitepress/config.ts": "export default { srcDir: process.env.SRC }\n",
    "other/page.md": "# Page\n",
}


def kept_run(isolated: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], config: str) -> str:
    return run(committed_repo(isolated / "repo", {**files, CONFIG_REL: config}), capsys)


def test_a_kept_frontend_without_pages_still_gets_the_pages_note(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = kept_run(isolated, capsys, FILES, FRONTEND.lstrip())
    assert NOTES["pages"] in out


def test_a_kept_backend_with_a_capture_source_has_no_left_out_backend(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"app/__init__.py": "", "app/factory.py": FACTORY, ".stack-intel/capture.py": ""}
    config = '[backend]\nroot = "."\npackage = "app"\napp = "app.factory:create_app()"\nsource = "capture"\n'
    config += '\n[backend.capture]\npython = ".stack-intel/capture.py"\n'
    assert "  backend   left out: " in run(committed_repo(isolated / "fresh", files), capsys)
    out = kept_run(isolated, capsys, files, config)
    assert "  backend   app.factory:create_app() · routes from the captured route table\n" in out
    assert "  backend   left out" not in out


@pytest.mark.parametrize("scope", ['["README.md"]', '["README.md", "guide/**/*.md"]'], ids=["missing", "covering"])
def test_markdown_outside_a_kept_scope_is_not_noted(
    isolated: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    out = kept_run(isolated, capsys, GUIDE, f"[docs]\nscope = {scope}\n")
    assert "Markdown outside the docs scope" not in out


def test_verbose_still_lists_the_markdown_a_kept_scope_leaves_out(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = committed_repo(isolated / "repo", {**GUIDE, CONFIG_REL: '[docs]\nscope = ["README.md"]\n'})
    out = flat(run(repo, capsys, "--verbose"))
    assert "Markdown outside the docs scope: guide/" in out
    assert "Add any that is documentation" not in out


def test_verbose_lists_only_what_the_kept_scope_leaves_out(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    covering = committed_repo(
        isolated / "covering", {**GUIDE, CONFIG_REL: '[docs]\nscope = ["README.md", "guide/**/*.md"]\n'}
    )
    assert "Markdown outside the docs scope" not in flat(run(covering, capsys, "--verbose"))
    narrow = committed_repo(isolated / "narrow", {**GUIDE, CONFIG_REL: '[docs]\nscope = ["guide/**/*.md"]\n'})
    out = flat(run(narrow, capsys, "--verbose"))
    assert "Markdown outside the docs scope: README.md " in f"{out} "


@pytest.mark.parametrize(
    ("scope", "noted"),
    [('["README.md"]', True), ('["README.md", "other/**/*.md"]', False)],
    ids=["missing", "covering"],
)
def test_a_docs_site_note_stays_until_the_kept_scope_matches_its_files(
    isolated: Path, capsys: pytest.CaptureFixture[str], scope: str, noted: bool
) -> None:
    files = {"README.md": "# Shop\n", **VITEPRESS_COMPUTED}
    out = kept_run(isolated, capsys, files, f"[docs]\nscope = {scope}\n")
    assert ("site's source directory is not a literal path" in out) is noted


def test_a_kept_scope_gets_no_not_found_docs_note(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = {"guide/intro.md": "# Intro\n"}
    assert "no README.md, docs/ or docs site" in run(committed_repo(isolated / "fresh", files), capsys)
    out = kept_run(isolated, capsys, files, '[docs]\nscope = ["guide/**/*.md"]\n')
    assert "\nUsing .stack-intel/config.toml\n  docs  " in out
    assert "no README.md, docs/ or docs site" not in out


def test_a_kept_frontend_root_gets_no_pick_one(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert "frontend projects" in run(committed_repo(isolated / "fresh", TWO_PROJECTS), capsys)
    out = kept_run(isolated, capsys, TWO_PROJECTS, FRONTEND.lstrip())
    assert "\nUsing .stack-intel/config.toml\n" in out
    assert "  frontend  web/\n" in out
    assert "frontend projects" not in out


def test_a_kept_lockfile_gets_no_lockfile_note(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = {**FILES, **TWO_LOCKS}
    note = "so the config names no lockfile"
    assert note in flat(kept_run(isolated, capsys, files, FRONTEND.lstrip()))
    assert note not in flat(kept_run(isolated / "again", capsys, files, FRONTEND + 'lockfile = "web/yarn.lock"\n'))


def test_the_backend_lock_note_stays_until_the_kept_lock_locks_fastapi(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    note = "No uv.lock at or above"
    assert note in kept_run(isolated, capsys, ONE_APP, BACKEND)
    other = {**ONE_APP, "uv.lock": OTHER_LOCK}
    lock = BACKEND + 'lock = "uv.lock"\n'
    out = kept_run(isolated / "b", capsys, other, lock)
    assert "uv.lock does not lock one fastapi version." in out
    assert "the config sets no lock" not in out
    out = kept_run(isolated / "c", capsys, {**ONE_APP, "uv.lock": FASTAPI_LOCK}, lock)
    assert "lock one fastapi" not in out
    assert note not in out


ROOT_SITE = {
    ".vitepress/config.ts": "export default { title: 'x' }\n",
    "README.md": "# Shop\n",
    "index.md": "# Home\n",
    "api.md": "# Api\n",
}


@pytest.mark.parametrize(
    ("scope", "noted"),
    [('["README.md"]', True), ('["*.md"]', False)],
    ids=["partial", "full"],
)
def test_a_root_site_note_stays_until_the_kept_scope_covers_every_page(
    isolated: Path, capsys: pytest.CaptureFixture[str], scope: str, noted: bool
) -> None:
    out = kept_run(isolated, capsys, ROOT_SITE, f"[docs]\nscope = {scope}\n")
    assert ("VitePress site is at the repository root" in out) is noted


def test_the_kept_tsconfig_that_is_not_json_is_noted(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = {**FILES, "web/tsconfig.json": "{ broken\n"}
    out = kept_run(isolated, capsys, files, FRONTEND.lstrip())
    assert "\nWorth a look\n" in out
    assert "web/tsconfig.json" in out
    assert "frontend projects" not in out
