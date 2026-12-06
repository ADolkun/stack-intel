"""An ``asgi_mount`` limitation names the path the application is mounted at, so a
reader can tell a mount elsewhere from one over the routes it is about."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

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


def static_flags(tmp_path: Path, source: str) -> list[bool]:
    return [row.get("static_files", False) for row in mounts(tmp_path, source)]


@pytest.mark.parametrize(
    "imports",
    [
        "from fastapi.staticfiles import StaticFiles",
        "from starlette.staticfiles import StaticFiles",
        "from starlette.staticfiles import StaticFiles as SF\nStaticFiles = SF",
        "import starlette.staticfiles as s\nStaticFiles = s.StaticFiles",
        "from starlette import staticfiles\nStaticFiles = staticfiles.StaticFiles",
    ],
)
def test_a_mounted_static_files_app_is_marked_whatever_the_import(tmp_path: Path, imports: str) -> None:
    source = f"from fastapi import FastAPI\n{imports}\napp = FastAPI()\napp.mount('/', StaticFiles(directory='x'))\n"
    assert static_flags(tmp_path, source) == [True]


def test_a_static_files_app_held_in_a_variable_is_marked(tmp_path: Path) -> None:
    source = """
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    app = FastAPI()
    files = StaticFiles(directory="x")
    app.mount("/", files)
    """
    assert static_flags(tmp_path, source) == [True]


def test_a_tracked_subclass_of_static_files_without_a_call_method_is_marked(tmp_path: Path) -> None:
    source = """
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    class Spa(StaticFiles):
        async def get_response(self, path, scope):
            return await super().get_response("index.html", scope)
    class Deeper(Spa):
        pass
    app = FastAPI()
    app.mount("/", Spa(directory="x"))
    app.mount("/b", Deeper(directory="x"))
    """
    assert static_flags(tmp_path, source) == [True, True]


@pytest.mark.parametrize(
    "body",
    [
        "    async def __call__(self, scope, receive, send): ...\n",
        "    __call__ = other\n",
        "    def __init__(self): ...\n    def __call__(self, *a): ...\n",
    ],
)
def test_a_subclass_that_defines_call_is_left_as_a_gap(tmp_path: Path, body: str) -> None:
    source = f"""
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
class Spa(StaticFiles):
{body}
class Deeper(Spa):
    pass
app = FastAPI()
app.mount("/", Spa())
app.mount("/b", Deeper())
"""
    assert static_flags(tmp_path, source) == [False, False]


@pytest.mark.parametrize(
    "bases",
    ["(StaticFiles, Mixin)", "(Unknown)", "(StaticFiles, metaclass=Meta)", "()"],
    ids=["extra-base", "unknown-base", "metaclass", "no-base"],
)
def test_a_subclass_that_is_not_only_static_files_is_left_as_a_gap(tmp_path: Path, bases: str) -> None:
    source = f"""
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
class Mixin: ...
class Spa{bases}:
    pass
app = FastAPI()
app.mount("/", Spa())
"""
    assert static_flags(tmp_path, source) == [False]


def test_a_decorated_subclass_is_left_as_a_gap(tmp_path: Path) -> None:
    source = """
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    @wrap
    class Spa(StaticFiles):
        pass
    app = FastAPI()
    app.mount("/", Spa())
    """
    assert static_flags(tmp_path, source) == [False]


@pytest.mark.parametrize(
    "mounted",
    ["other_app()", "object()", "Wrapped(StaticFiles(directory='x'))", "mylib.StaticFiles()", "make()"],
)
def test_any_other_mount_is_not_marked(tmp_path: Path, mounted: str) -> None:
    source = f"""
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import mylib
app = FastAPI()
app.mount('/', {mounted})
"""
    assert static_flags(tmp_path, source) == [False]


def test_the_static_flag_is_in_the_row_only_when_it_is_true(tmp_path: Path) -> None:
    source = """
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    app = FastAPI()
    app.mount("/a", StaticFiles(directory="x"))
    app.mount("/b", other())
    """
    rows = {row["prefix"]: row for row in mounts(tmp_path, source)}
    assert rows["/a"]["static_files"] is True and "static_files" not in rows["/b"]
