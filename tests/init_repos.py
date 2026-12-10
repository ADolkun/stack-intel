"""Scratch repositories for the ``init`` tests, each a git work tree with nothing committed."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from fixture_repo import git_init, write

README = "# Shop\n\nSee [the guide](docs/guide.md).\n"
GUIDE = "# Guide\n\nBack to the [README](../README.md).\n"


def scratch_repo(root: Path, files: Mapping[str, str]) -> Path:
    git_init(root)
    for rel, text in files.items():
        write(root / rel, text)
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


# ── FastAPI backends ─────────────────────────────────────────────────────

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
OTHER_LOCK = 'version = 1\n\n[[package]]\nname = "httpx"\nversion = "0.28.1"\n'


def _main(importing: str, include: str = "router", prefix: str = "/api") -> str:
    return f'from fastapi import FastAPI\n{importing}\n\napp = FastAPI()\napp.include_router({include}, prefix="{prefix}")\n'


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
        },
    )


def namespace_package(root: Path) -> Path:
    """``svc/`` without ``__init__.py``, importing itself relatively: read as the package ``svc``."""
    return scratch_repo(root, {"svc/main.py": _main("from .routes import router"), "svc/routes.py": ITEMS})


def lone_main(root: Path) -> Path:
    return scratch_repo(root, {"main.py": APP + '\n\n@app.get("/")\ndef home():\n    return {}\n'})


def flat_backend(root: Path, *, init_file: bool = True) -> Path:
    """``main.py`` beside ``routers/``, which has an ``__init__.py`` when ``init_file``."""
    files = {"main.py": _main("from routers.items import router"), "routers/items.py": ITEMS}
    if init_file:
        files["routers/__init__.py"] = ""
    return scratch_repo(root, files)


def factory_backend(root: Path, *, bound: bool = True, **extra: str) -> Path:
    """``app/factory.py`` builds the app; with ``bound``, ``app/main.py`` binds it at module level."""
    files = {"app/__init__.py": "", "app/factory.py": FACTORY, **extra}
    if bound:
        files["app/main.py"] = "from app.factory import create_app\n\napp = create_app()\n"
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
