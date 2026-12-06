"""An ``asgi_mount`` limitation names the path the application is mounted at, so a
reader can tell a mount elsewhere from one over the routes it is about."""

from __future__ import annotations

import textwrap
from pathlib import Path

from stack_intel import include_model
from stack_intel.result_types import LimitationDict
from stack_intel.router_graph import build_backend_model

COPY = include_model.for_version("0.135.2", source=None)


def mounts(tmp_path: Path, source: str) -> list[LimitationDict]:
    files = {"pkg/__init__.py": "", "pkg/main.py": textwrap.dedent(source).lstrip("\n")}
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    model = build_backend_model(tmp_path, "pkg", "pkg.main:app", tmp_path, include_model=COPY)
    return [p.as_limitation() for p in model.limitations if p.kind == "asgi_mount"]


def test_a_static_mount_names_its_path(tmp_path: Path) -> None:
    (found,) = mounts(
        tmp_path,
        """
        from fastapi import FastAPI
        from fastapi.staticfiles import StaticFiles
        app = FastAPI()
        app.mount("/assets/", StaticFiles(directory="x"))
        """,
    )
    assert found["prefix"] == "/assets"


def test_a_mount_on_a_mounted_app_names_the_whole_path(tmp_path: Path) -> None:
    (found,) = mounts(
        tmp_path,
        """
        from fastapi import FastAPI
        from fastapi.staticfiles import StaticFiles
        app = FastAPI()
        sub = FastAPI()
        app.mount("/v1", sub)
        sub.mount("/static", StaticFiles(directory="x"))
        """,
    )
    assert found["prefix"] == "/v1/static"


def test_a_mount_path_the_analysis_cannot_evaluate_names_none(tmp_path: Path) -> None:
    (found,) = mounts(
        tmp_path,
        """
        import os
        from fastapi import FastAPI
        from fastapi.staticfiles import StaticFiles
        app = FastAPI()
        app.mount(os.environ["MOUNT"], StaticFiles(directory="x"))
        """,
    )
    assert found["prefix"] is None


def test_a_mount_reached_under_two_prefixes_names_none(tmp_path: Path) -> None:
    (found,) = mounts(
        tmp_path,
        """
        from fastapi import FastAPI
        from fastapi.staticfiles import StaticFiles
        app = FastAPI()
        sub = FastAPI()
        app.mount("/a", sub)
        app.mount("/b", sub)
        sub.mount("/static", StaticFiles(directory="x"))
        """,
    )
    assert found["prefix"] is None


def test_only_the_prefixed_kinds_carry_a_prefix_key(tmp_path: Path) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/main.py": "from fastapi import FastAPI\napp = FastAPI()\napp.mount('/x', object())\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    model = build_backend_model(tmp_path, "pkg", "pkg.main:app", tmp_path, include_model=COPY)
    rows = {p.kind: p.as_limitation() for p in model.limitations}
    assert rows["asgi_mount"]["prefix"] == "/x"
    assert all("prefix" not in row for kind, row in rows.items() if kind not in ("asgi_mount", "unresolved_include"))
