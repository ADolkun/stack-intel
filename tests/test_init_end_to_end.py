"""``stack-intel init`` end to end through ``cli.main``, on each repository shape, in a repository with none of
the files it wires and in one that has each of them already: every piece is set up, what was there is kept, a
second run writes nothing, and ``doc-check`` on the result finds nothing in what ``init`` wrote.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from fixture_repo import hermetic_git, write
from init_repos import FASTAPI_LOCK, ITEMS, committed_repo, snapshot

from stack_intel import agent_card, cli, launcher, repo_init, ts_bridge, wiring_git, wiring_json
from stack_intel.config import load_config
from stack_intel.launcher import Launcher

L = Launcher()
BEGIN = "<!-- stack-intel:begin agents -->"
DOCS = {
    "README.md": "# Shop\n\nSee [the guide](docs/guide.md).\n",
    "docs/guide.md": "# Guide\n\nBack to the [README](../README.md).\n",
}
PACKAGE = {"name": "web", "private": True, "dependencies": {"react": "19"}, "devDependencies": {"vite": "7"}}
TSCONFIG = '{"compilerOptions": {"strict": true, "jsx": "react-jsx"}, "include": ["src"]}\n'
API_TS = 'export const items = () => fetch("/api/items");\nexport const users = () => fetch("/api/users");\n'
APP_MAIN = (
    "from fastapi import FastAPI\n\nfrom app.routes import router\n\napp = FastAPI()\n"
    'app.include_router(router, prefix="/api")\n'
)
BUN_LOCK = (
    '{\n  "lockfileVersion": 1,\n  "workspaces": {\n    "": {\n      "name": "web",\n    },\n  },\n'
    '  "packages": {},\n}\n'
)

# What each wired file holds before the run, in the repository that has them all.
AGENTS_BEFORE = "# Agents\n\nRun the tests before you commit.\n"
CLAUDE_BEFORE = "# Claude\n\nPrefer small commits.\n"
MCP_BEFORE = '{\n  "mcpServers": {\n    "db": {"command": "db-mcp", "args": ["--port", "5432"]}\n  }\n}\n'
OWN_HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo checked"}]}
SETTINGS_BEFORE = json.dumps({"hooks": {"PreToolUse": [OWN_HOOK]}}, indent=2) + "\n"
LEFTHOOK_BEFORE = "pre-commit:\n  commands:\n    lint:\n      run: echo lint\n"
EXISTING = {
    "AGENTS.md": AGENTS_BEFORE,
    "CLAUDE.md": CLAUDE_BEFORE,
    ".mcp.json": MCP_BEFORE,
    ".claude/settings.json": SETTINGS_BEFORE,
    "lefthook.yml": LEFTHOOK_BEFORE,
}


def frontend(root: str, lockfile: tuple[str, str], package: Mapping[str, object] = PACKAGE) -> dict[str, str]:
    return {
        f"{root}/package.json": json.dumps(package) + "\n",
        f"{root}/tsconfig.json": TSCONFIG,
        f"{root}/src/api.ts": API_TS,
        f"{root}/{lockfile[0]}": lockfile[1],
    }


def package_backend() -> dict[str, str]:
    return {
        "app/__init__.py": "",
        "app/main.py": APP_MAIN,
        "app/routes.py": ITEMS,
        "uv.lock": FASTAPI_LOCK,
        "Procfile": "web: uvicorn app.main:app --port $PORT\n",
    }


def flat_backend() -> dict[str, str]:
    return {
        "main.py": APP_MAIN.replace("app.routes", "routers.items"),
        "routers/__init__.py": "",
        "routers/items.py": ITEMS,
        "Procfile": "web: uvicorn main:app --host 0.0.0.0\n",
    }


NPM_LOCK = ("package-lock.json", '{"lockfileVersion": 3, "packages": {}}\n')
BUN = {**PACKAGE, "packageManager": "bun@1.4.5"}

# Each shape: its files, the tables init writes, and whether its check needs the TypeScript toolchain.
SHAPES: dict[str, tuple[dict[str, str], tuple[str, ...], bool]] = {
    "fastapi-and-typescript": (
        {**DOCS, **package_backend(), **frontend("web", NPM_LOCK)},
        ("backend", "frontend", "docs", "agents"),
        True,
    ),
    "fastapi-package": ({**DOCS, **package_backend()}, ("backend", "docs", "agents"), False),
    "fastapi-flat": ({**DOCS, **flat_backend()}, ("backend", "docs", "agents"), False),
    "typescript-only": ({**DOCS, **frontend("web", NPM_LOCK)}, ("frontend", "docs", "agents"), True),
    "docs-only": (DOCS, ("docs", "agents"), False),
    "bun": (
        {**DOCS, **package_backend(), **frontend("web", ("bun.lock", BUN_LOCK), BUN)},
        ("backend", "frontend", "docs", "agents"),
        True,
    ),
}


@pytest.fixture
def machine(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A released stack-intel whose launcher starts, and a ``PATH`` with a ``lefthook`` that logs its calls.
    The TypeScript install ``stack-intel setup`` made is kept for the shapes that need it.
    """
    needs_typescript = SHAPES[request.node.callspec.params["shape"]][2]
    if needs_typescript:
        request.getfixturevalue("typescript_toolchain")
    cache = ts_bridge.cache_dir() if needs_typescript else tmp_path / "cache"
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(cache))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(launcher, "running_version", lambda: "1.0.0")
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
    lefthook = tmp_path / "bin" / "lefthook"
    write(lefthook, f'#!/bin/sh\necho "$*" >> {tmp_path / "lefthook.log"}\n')
    lefthook.chmod(0o755)
    monkeypatch.setenv("PATH", f"{lefthook.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    return tmp_path


def read(repo: Path, rel: str) -> str:
    return (repo / rel).read_text(encoding="utf-8")


def init(repo: Path) -> int:
    return cli.main(["init", "--repo-root", str(repo), "--yes"])


def kept(before: str) -> Callable[[str], bool]:
    """The file still starts with what it held, and gained the block after it."""
    return lambda after: after.startswith(before) and BEGIN in after[len(before) :]


@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "existing"])
@pytest.mark.parametrize("shape", SHAPES)
def test_init_sets_each_shape_up_once_and_the_check_passes(
    machine: Path, capsys: pytest.CaptureFixture[str], shape: str, existing: bool
) -> None:
    files, tables, _ = SHAPES[shape]
    repo = committed_repo(machine / "repo", {**files, **(EXISTING if existing else {})})
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/shop.git"], cwd=repo, check=True)

    assert init(repo) == 0
    first = capsys.readouterr().out
    assert re.search(r"^Wrote \d+ files\n", first, re.MULTILINE)
    assert "\nThe git hooks are on in this clone (init ran lefthook install).\n" in first
    after = snapshot(repo)
    assert init(repo) == 0
    second = capsys.readouterr().out
    assert "Nothing to write." in second
    assert snapshot(repo) == after

    config = load_config(repo)
    assert config.tables == tables
    assert config.agents is not None
    assert config.agents.launcher == L.text
    assert config.agents.tools == "mcp"
    assert json.loads(read(repo, ".mcp.json"))["mcpServers"]["stack-intel"] == wiring_json.mcp_entry(L)
    settings = json.loads(read(repo, ".claude/settings.json"))
    assert {event: groups[-1] for event, groups in settings["hooks"].items() if event != "PreToolUse"} == {
        hook.event: hook.group(L) for hook in wiring_json.HOOKS
    }
    assert read(repo, wiring_git.LEFTHOOK_REL) == wiring_git.hooks_text(L)
    assert read(repo, wiring_git.WORKFLOW_REL) == wiring_git.workflow_text(L, None)
    for card in (agent_card.CARD_SESSION, agent_card.CARD_SUBAGENT):
        assert (repo / card).is_file()
    if existing:
        assert kept(AGENTS_BEFORE)(read(repo, "AGENTS.md"))
        assert kept(CLAUDE_BEFORE)(read(repo, "CLAUDE.md"))
        assert "@AGENTS.md" not in read(repo, "CLAUDE.md")
        assert json.loads(read(repo, ".mcp.json"))["mcpServers"]["db"] == json.loads(MCP_BEFORE)["mcpServers"]["db"]
        assert settings["hooks"]["PreToolUse"] == [OWN_HOOK]
        assert read(repo, "lefthook.yml") == LEFTHOOK_BEFORE + f"\nextends:\n  - {wiring_git.LEFTHOOK_REL}\n"
    else:
        assert BEGIN in read(repo, "AGENTS.md")
        assert not (repo / "CLAUDE.md").exists()

    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 0, capsys.readouterr().out
