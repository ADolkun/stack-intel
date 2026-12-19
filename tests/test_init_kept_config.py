"""``init`` keeps an existing config, and prints no note about a table that config already sets."""

from __future__ import annotations

from pathlib import Path

import pytest
from fixture_repo import hermetic_git
from init_repos import committed_repo, snapshot

from stack_intel import repo_init, ts_bridge
from stack_intel.config import CONFIG_REL

BACKEND = '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n'
FRONTEND = '\n[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n'
PAGES = '\n[frontend.pages]\nkind = "react-router"\nmodules = ["web/src/main.ts"]\n'
DOCS = '\n[docs]\nscope = ["README.md"]\n'

APP = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/items")\ndef items():\n    return []\n'
FILES = {
    "app/__init__.py": "",
    "app/main.py": APP,
    "other/__init__.py": "",
    "other/main.py": APP,
    "web/package.json": '{"dependencies": {"react": "19", "react-router-dom": "7"}, "devDependencies": {"vite": "7"}}\n',
    "web/tsconfig.json": '{"compilerOptions": {"strict": true}, "include": ["src"]}\n',
    "web/src/main.ts": "export const x = 1;\n",
    "README.md": "# Shop\n",
    "notes/todo.md": "# Todo\n",
}
NOTES = {
    "backend": "apps or import roots fit; pick one",
    "pages": "React Router pages are not detected",
    "docs": "Markdown also under notes/",
}
TABLES = {"backend": BACKEND, "pages": FRONTEND + PAGES, "docs": DOCS}


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return tmp_path


def run(repo: Path, capsys: pytest.CaptureFixture[str]) -> str:
    assert repo_init.main(["--repo-root", str(repo), "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci"]) == 0
    return capsys.readouterr().out


def test_a_fresh_init_prints_every_note(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = run(committed_repo(isolated / "repo", FILES), capsys)
    assert "Left out (not proven)" in out and "candidate 1:" in out
    assert all(note in out for note in NOTES.values())


@pytest.mark.parametrize("kept", sorted(NOTES))
def test_a_kept_config_that_sets_a_table_gets_no_note_about_it(
    isolated: Path, capsys: pytest.CaptureFixture[str], kept: str
) -> None:
    repo = committed_repo(isolated / "repo", {**FILES, CONFIG_REL: TABLES[kept]})
    before = snapshot(repo)[CONFIG_REL]
    out = run(repo, capsys)
    assert snapshot(repo)[CONFIG_REL] == before
    assert "Kept .stack-intel/config.toml" in out
    assert NOTES[kept] not in out
    for other in NOTES.keys() - {kept}:
        assert NOTES[other] in out
    if kept == "backend":
        assert "candidate 1:" not in out and "Left out (not proven)" not in out


def test_a_kept_config_that_sets_all_three_gets_none_of_them(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = BACKEND + FRONTEND + PAGES + DOCS
    out = run(committed_repo(isolated / "repo", {**FILES, CONFIG_REL: config}), capsys)
    assert "Kept .stack-intel/config.toml" in out
    assert not any(note in out for note in NOTES.values())
    assert "Left out (not proven)" not in out
