"""Scratch repositories for the ``init`` tests, each a git work tree with nothing committed."""

from __future__ import annotations

import os
import subprocess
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
