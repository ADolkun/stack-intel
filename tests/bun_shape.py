"""A scratch repository shaped like a Bun project: a ``web/`` TypeScript
frontend that Bun runs (no Node.js, no npm) and an ``api/`` FastAPI backend.
"""

from __future__ import annotations

import json
from pathlib import Path

from bun_env import write_bun_traps

CONFIG = """\
[backend]
root = "api"
package = "app"
app = "app.main:app"
python_version_file = "api/.python-version"

[frontend]
root = "web"
tsconfig = "web/tsconfig.json"
lockfile = "web/bun.lock"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1
same_origin_only = true

[[frontend.clients]]
kind = "instance"
module = "web/src/api.ts"
export = "api"
base_path = "/api"

[docs]
scope = ["README.md"]
"""

PACKAGE = {
    "name": "web",
    "private": True,
    "type": "module",
    "packageManager": "bun@1.4.5",
    "scripts": {"dev": "bun run --hot src/index.tsx", "build": "bun build src/index.tsx --outdir dist"},
    "devDependencies": {"@types/bun": "^1.4.5", "typescript": "^6.0.3"},
}

TSCONFIG = {
    "compilerOptions": {
        "target": "ESNext",
        "module": "Preserve",
        "moduleResolution": "bundler",
        "allowImportingTsExtensions": True,
        "noEmit": True,
        "jsx": "react-jsx",
        "strict": True,
        "types": ["bun"],
    },
    "include": ["src"],
}

BUN_LOCK = """\
{
  "lockfileVersion": 1,
  "workspaces": {
    "": {
      "name": "web",
      "devDependencies": {
        "@types/bun": "^1.4.5",
        "typescript": "^6.0.3",
      },
    },
  },
  "packages": {},
}
"""

FILES = {
    "README.md": (
        "# Shop\n\n"
        "Start the frontend with `bun run dev` in `web/`. The list comes from `GET /api/items`, drawn by\n"
        "`ItemList`; `POST /api/items` adds an item.\n"
    ),
    ".gitignore": "node_modules/\n__pycache__/\n",
    "api/.python-version": "3.14\n",
    "api/app/__init__.py": "",
    "api/app/deps.py": (
        "from typing import Annotated\n\n"
        "from fastapi import Depends, Header\n\n\n"
        "def current_user(x_user: Annotated[str | None, Header()] = None) -> str:\n"
        '    return x_user or "anonymous"\n\n\n'
        "CurrentUser = Annotated[str, Depends(current_user)]\n"
    ),
    "api/app/main.py": (
        "from fastapi import FastAPI\n\n"
        "from app.deps import CurrentUser\n\n"
        "app = FastAPI()\n\n\n"
        '@app.get("/api/items")\n'
        "def list_items(user: CurrentUser) -> list[str]:\n"
        "    return []\n\n\n"
        '@app.post("/api/items")\n'
        "def create_item(user: CurrentUser) -> dict:\n"
        "    return {}\n\n\n"
        '@app.delete("/api/items/{item_id}")\n'
        "def delete_item(item_id: int, user: CurrentUser) -> None:\n"
        "    return None\n"
    ),
    "web/src/index.tsx": (
        'import { ItemList } from "./components/ItemList.tsx";\n'
        'import { createItem } from "./api.ts";\n\n'
        "export function App() {\n"
        '  void createItem("x");\n'
        "  return <ItemList />;\n"
        "}\n"
    ),
    "web/src/api.ts": (
        "export const api = {\n"
        "  async get(path: string) {\n"
        "    return fetch(`/api${path}`);\n"
        "  },\n"
        "  async post(path: string, body: unknown) {\n"
        '    return fetch(`/api${path}`, { method: "POST", body: JSON.stringify(body) });\n'
        "  },\n"
        "};\n\n"
        "export function listItems() {\n"
        '  return api.get("/items");\n'
        "}\n\n"
        "export function createItem(name: string) {\n"
        '  return api.post("/items", { name });\n'
        "}\n\n"
        "export function gone() {\n"
        '  return fetch("/api/nothere");\n'
        "}\n"
    ),
    "web/src/components/ItemList.tsx": (
        'import { listItems } from "../api.ts";\n\n'
        "export function ItemList() {\n"
        "  void listItems();\n"
        "  return <ul />;\n"
        "}\n"
    ),
}


def write_bun_shape(root: Path) -> Path:
    """Write the repository. Bun's traps sit at the root, where the commands are
    run, and in ``web/``, where the project's own settings are and whose
    ``tsconfig.json`` is the frontend's.
    """
    files = {
        **FILES,
        ".stack-intel/config.toml": CONFIG,
        "web/package.json": json.dumps(PACKAGE, indent=2) + "\n",
        "web/tsconfig.json": json.dumps(TSCONFIG, indent=2) + "\n",
        "web/bun.lock": BUN_LOCK,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    write_bun_traps(root)
    write_bun_traps(root / "web", paths=None)
    return root
