"""Scratch repositories for the ``init`` tests, each a git work tree with nothing committed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from fixture_repo import git_init, write

from stack_intel import template_snapshots, wiring_git, wiring_json
from stack_intel.launcher import Launcher

README = "# Shop\n\nSee [the guide](docs/guide.md).\n"
GUIDE = "# Guide\n\nBack to the [README](../README.md).\n"


def flat(text: str) -> str:
    """``text`` with each run of whitespace one space: what wrapped lines and columns say, read on one line."""
    return " ".join(text.split())


def scratch_repo(root: Path, files: Mapping[str, str]) -> Path:
    git_init(root)
    for rel, text in files.items():
        write(root / rel, text)
    return root


def committed_repo(root: Path, files: Mapping[str, str]) -> Path:
    """``scratch_repo`` with every file committed, so git tracks it."""
    scratch_repo(root, files)
    for argv in (["git", "add", "-A"], ["git", "commit", "-q", "--allow-empty", "-m", "first"]):
        subprocess.run(argv, cwd=root, check=True, capture_output=True)
    return root


def readme_only(root: Path) -> Path:
    return scratch_repo(root, {"README.md": "# Shop\n\nNothing else here.\n"})


def with_docs(root: Path) -> Path:
    return scratch_repo(root, {"README.md": README, "docs/guide.md": GUIDE, "notes/todo.md": "# Todo\n"})


def vitepress_outside_docs(root: Path) -> Path:
    """A VitePress site in ``website/``, and one whose source directory is computed."""
    return scratch_repo(
        root,
        {
            "Readme.md": "# Shop\n",
            "website/.vitepress/config.ts": 'export default { title: "Shop" }\n',
            "website/index.md": "# Home\n\n[Guide](./guide/start.md)\n",
            "website/guide/start.md": "# Start\n",
            "other/.vitepress/config.ts": "export default { srcDir: process.env.SRC }\n",
            "other/page.md": "# Page\n",
        },
    )


def no_markdown(root: Path) -> Path:
    return scratch_repo(root, {"main.py": "print('hi')\n"})


def snapshot(root: Path) -> dict[str, bytes | None]:
    """Every path under ``root`` outside ``.git``: a file's bytes, None for a directory."""
    found: dict[str, bytes | None] = {}
    for directory, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if not (directory == str(root) and name == ".git")]
        base = Path(directory)
        for name in dirs:
            found[(base / name).relative_to(root).as_posix()] = None
        for name in files:
            found[(base / name).relative_to(root).as_posix()] = (base / name).read_bytes()
    return found


def write_template_snapshot(directory: Path, version: str, entries: Mapping[str, object] | None = None) -> Path:
    """The snapshot of release ``version`` under ``directory``: ``entries``, written as given, over the current
    ones, the current workflow and the current lefthook files.
    """
    at = Launcher()
    current = {kind: template(at) for kind, template in wiring_json.TEMPLATES.items()}
    current[wiring_git.PRE_COMMIT_KIND] = wiring_git.pre_commit_entry(at)
    snapshot_dir = directory / version
    write(snapshot_dir / template_snapshots.ENTRIES, json.dumps({**current, **(entries or {})}, indent=2) + "\n")
    write(
        snapshot_dir / template_snapshots.WORKFLOW,
        wiring_git.workflow_text(at, template_snapshots.WORKFLOW_BRANCH),
    )
    write(snapshot_dir / template_snapshots.LEFTHOOK, wiring_git.hooks_text(at))
    write(snapshot_dir / template_snapshots.SCRIPT, wiring_git.script_text(at))
    write(snapshot_dir / template_snapshots.MCP_SCRIPT, wiring_json.mcp_script_text(at))
    return snapshot_dir


def earlier_release(
    monkeypatch: pytest.MonkeyPatch, directory: Path, version: str, entries: Mapping[str, object] | None = None
) -> Path:
    """Make ``init`` know one more earlier release, beside the shipped ones: its snapshot, as
    ``write_template_snapshot`` writes it.
    """
    shutil.copytree(template_snapshots.DIRECTORY, directory, dirs_exist_ok=True)
    monkeypatch.setattr(template_snapshots, "DIRECTORY", directory)
    return write_template_snapshot(directory, version, entries)


APP = "from fastapi import FastAPI\n\napp = FastAPI()\n"
ITEMS = (
    "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
    '@router.get("/items")\ndef items():\n    return []\n\n\n'
    '@router.get("/users")\ndef users():\n    return []\n'
)
FACTORY = (
    "from fastapi import FastAPI\n\n\ndef create_app():\n    application = FastAPI()\n\n"
    '    @application.get("/health")\n    def health():\n        return {}\n\n    return application\n'
)
FASTAPI_LOCK = (
    'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.139.0"\n\n'
    '[[package]]\nname = "starlette"\nversion = "0.50.0"\n'
)
SERVED_APP = APP + '\n\n@app.get("/ping")\ndef ping():\n    return {}\n'
RUN_HERE = '\n\nif __name__ == "__main__":\n    import uvicorn\n\n    uvicorn.run(app)\n'
OTHER_LOCK = 'version = 1\n\n[[package]]\nname = "httpx"\nversion = "0.28.1"\n'


def _main(importing: str, include: str = "router", prefix: str = "/api") -> str:
    return (
        f"from fastapi import FastAPI\n{importing}\n\napp = FastAPI()\n"
        f'app.include_router({include}, prefix="{prefix}")\n'
    )


def package_backend(root: Path, **extra: str) -> Path:
    """``backend/app`` with absolute self-imports, a lock and a version file, beside a frontend."""
    return scratch_repo(
        root,
        {
            "README.md": "# Shop\n",
            "backend/app/__init__.py": "",
            "backend/app/main.py": _main("from app.api.items import router"),
            "backend/app/api/__init__.py": "",
            "backend/app/api/items.py": ITEMS,
            "backend/uv.lock": FASTAPI_LOCK,
            "backend/.python-version": "3.14\n",
            "frontend/package.json": "{}\n",
            "backend/Dockerfile": (
                'FROM python:3.14\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run", "app/main.py", "--port", "80"]\n'
            ),
            **extra,
        },
    )


def relative_package(root: Path, **extra: str) -> Path:
    """``app/`` at the root, importing itself relatively."""
    return scratch_repo(
        root,
        {
            "app/__init__.py": "",
            "app/main.py": _main("from .routes import router"),
            "app/routes.py": ITEMS,
            "Procfile": "web: uvicorn app.main:app --port $PORT\n",
            **extra,
        },
    )


def src_package(root: Path) -> Path:
    return scratch_repo(
        root,
        {
            "src/shop/__init__.py": "",
            "src/shop/main.py": _main("from shop.routes import router"),
            "src/shop/routes.py": ITEMS,
            "uv.lock": FASTAPI_LOCK,
            "Makefile": "run:\n\tuv run uvicorn --app-dir src shop.main:app\n",
        },
    )


def namespace_package(root: Path) -> Path:
    """``svc/`` without ``__init__.py``, importing itself relatively: read as the package ``svc``."""
    return scratch_repo(
        root,
        {
            "svc/main.py": _main("from .routes import router"),
            "svc/routes.py": ITEMS,
            "Dockerfile": "FROM python:3.14\nWORKDIR /srv\nCOPY svc/ svc/\n",
            "compose.yaml": (
                "services:\n  api:\n    build: .\n    command: gunicorn -k uvicorn.workers.UvicornWorker svc.main:app\n"
            ),
        },
    )


def lone_main(root: Path) -> Path:
    return scratch_repo(
        root,
        {
            "main.py": APP + '\n\n@app.get("/")\ndef home():\n    return {}\n' + RUN_HERE,
            "Procfile": "web: uvicorn main:app\n",
        },
    )


def flat_backend(root: Path, *, init_file: bool = True) -> Path:
    """``main.py`` beside ``routers/``, which has an ``__init__.py`` when ``init_file``."""
    files = {
        "main.py": _main("from routers.items import router"),
        "routers/items.py": ITEMS,
        "Procfile": "web: uvicorn main:app --host 0.0.0.0\n",
    }
    if init_file:
        files["routers/__init__.py"] = ""
    return scratch_repo(root, files)


def factory_backend(root: Path, *, bound: bool = True, **extra: str) -> Path:
    """``app/factory.py`` builds the app; with ``bound``, ``app/main.py`` binds it at module level."""
    files = {"app/__init__.py": "", "app/factory.py": FACTORY, **extra}
    if bound:
        files["app/main.py"] = "from app.factory import create_app\n\napp = create_app()\n"
        files["Procfile"] = "web: uvicorn app.main:app\n"
    return scratch_repo(root, files)


def mounted_subapp(root: Path) -> Path:
    return scratch_repo(
        root,
        {
            "app/__init__.py": "",
            "app/main.py": "from fastapi import FastAPI\n\nfrom app.v1 import v1\n\napp = FastAPI()\n"
            'app.mount("/v1", v1)\n',
            "app/v1.py": "from fastapi import FastAPI\n\nv1 = FastAPI()\n\n\n"
            '@v1.get("/items")\ndef items():\n    return []\n',
            "Procfile": "web: uvicorn app.main:app\n",
        },
    )


def two_services(root: Path) -> Path:
    return scratch_repo(
        root,
        {
            "services/shop/main.py": _main("from routes import router"),
            "services/shop/routes.py": ITEMS,
            "services/billing/main.py": APP + '\n\n@app.get("/invoices")\ndef invoices():\n    return []\n',
        },
    )


def router_named_app(root: Path) -> Path:
    return scratch_repo(root, {"routes.py": "from fastapi import APIRouter\n\napp = APIRouter()\n"})


def apps_in_tests(root: Path) -> Path:
    return scratch_repo(root, {"tests/test_api.py": APP, "tests/conftest.py": APP, "lib.py": "X = 1\n"})


def starlette_root(root: Path) -> Path:
    """A FastAPI app mounted into a Starlette app, which is what runs."""
    return scratch_repo(
        root,
        {
            "main.py": "from fastapi import FastAPI\nfrom starlette.applications import Starlette\n\n"
            'api = FastAPI()\n\n\n@api.get("/items")\ndef items():\n    return []\n\n\n'
            'app = Starlette()\napp.mount("/api", api)\n',
            "Procfile": "web: uvicorn main:app\n",
        },
    )


def package_with_worker(root: Path) -> Path:
    """``app/`` importing itself relatively, with a sibling module that imports ``config`` absolutely."""
    return relative_package(root, **{"app/config.py": "DEBUG = False\n", "app/worker.py": "import config\n"})


def subclass_app_with_mock(root: Path) -> Path:
    """The app is built by a subclass of FastAPI; ``scripts/mock_server.py`` builds a plain one."""
    return scratch_repo(
        root,
        {
            "app/__init__.py": "",
            "app/main.py": "from fastapi import FastAPI\n\n\nclass App(FastAPI):\n    pass\n\n\napp = App()\n",
            "scripts/mock_server.py": APP + '\n\n@app.get("/items")\ndef items():\n    return []\n',
            "Procfile": "web: uvicorn app.main:app\n",
        },
    )


def plugin_events_backend(root: Path, *, bound: bool = True) -> Path:
    """Dispatch's shape: a served router handed to a function that includes each plugin's ``events`` router,
    which the analysis cannot resolve; a plugin class binds its router to ``events`` when ``bound``.
    """
    plugin = "from shop.slack import router as slack_router\n\n\nclass Slack:\n    events = slack_router\n"
    return scratch_repo(
        root,
        {
            "shop/__init__.py": "",
            "shop/main.py": (
                "from fastapi import APIRouter, FastAPI\n\nfrom shop.install import install_events\n\n"
                'api = APIRouter()\n\n\n@api.get("/ping")\ndef ping():\n    return {}\n\n\n'
                "install_events(api)\napp = FastAPI()\napp.include_router(api)\n"
            ),
            "shop/install.py": (
                "from shop.plugins import all_plugins\n\n\ndef install_events(api):\n"
                "    for plugin in all_plugins():\n        api.include_router(plugin.events)\n"
            ),
            "shop/plugins.py": (plugin if bound else "") + "\n\ndef all_plugins():\n    return []\n",
            "shop/slack.py": ITEMS,
            "Procfile": "web: uvicorn shop.main:app\n",
        },
    )


def controller_backend(root: Path) -> Path:
    """Mealie's shape: routers handed to a class-based-view decorator that includes a router into the one it
    is given, and a function that mounts a static app on the app it is given.
    """
    return scratch_repo(
        root,
        {
            "shop/__init__.py": "",
            "shop/controller.py": (
                "from fastapi import APIRouter\n\n\ndef controller(router):\n    def wrap(cls):\n"
                "        _register(router, cls)\n        return cls\n\n    return wrap\n\n\n"
                "def _register(router, cls):\n    view = APIRouter()\n    router.include_router(view)\n"
                "    router.routes.append(view)\n"
            ),
            "shop/items.py": (
                "from fastapi import APIRouter\n\nfrom shop.controller import controller\n\n"
                'router = APIRouter()\n\n\n@router.get("/items")\ndef items():\n    return []\n\n\n'
                "@controller(router)\nclass Items:\n    pass\n"
            ),
            "shop/spa.py": (
                "from starlette.staticfiles import StaticFiles\n\n\ndef mount_spa(app):\n"
                '    app.mount("/", StaticFiles(directory="dist"), name="spa")\n'
            ),
            "shop/main.py": (
                "from fastapi import FastAPI\n\nfrom shop.items import router\nfrom shop.spa import mount_spa\n\n"
                "app = FastAPI()\napp.include_router(router)\nmount_spa(app)\n"
            ),
            "Procfile": "web: uvicorn shop.main:app\n",
        },
    )


NOTES_APP_ROUTES = (
    'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/api/notes")\ndef notes():\n    return []\n'
)
PRE_COMMIT_BLOCK_LIST = "repos:\n  - repo: local\n    hooks: []\n"


def notes_app(root: Path, **extra: str) -> Path:
    """Committed: a FastAPI app with one route under ``/api``, a Next.js ``web/`` that fetches it, a Procfile and a
    ``.pre-commit-config.yaml`` holding a block list ``init`` splices into (``repos: []`` is a flow list and
    takes the by-hand path).
    """
    return committed_repo(
        root,
        {
            "README.md": "# Notes\n\nSee [the guide](docs/guide.md).\n",
            "docs/guide.md": "# Guide\n\nBack to the [README](../README.md).\n",
            "api/__init__.py": "",
            "api/main.py": NOTES_APP_ROUTES,
            "uv.lock": FASTAPI_LOCK,
            "Procfile": "web: uvicorn api.main:app\n",
            ".pre-commit-config.yaml": PRE_COMMIT_BLOCK_LIST,
            "web/package.json": '{"name": "web", "dependencies": {"next": "16", "react": "19"}}\n',
            "web/tsconfig.json": '{"compilerOptions": {"strict": true, "jsx": "preserve"}, "include": ["src"]}\n',
            "web/src/app/page.tsx": "export default function Page() {\n  return null;\n}\n",
            "web/src/lib/api.ts": 'export const notes = () => fetch("/api/notes");\n',
            "web/public/logo.svg": "<svg></svg>\n",
            **extra,
        },
    )
