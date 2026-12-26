"""An ``asgi_mount`` limitation names the path the application is mounted at, so a
reader can tell a mount elsewhere from one over the routes it is about.
"""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest
from fixture_repo import hermetic_git

from stack_intel import include_model
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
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


def test_a_tracked_subclass_that_keeps_call_and_get_response_is_marked(tmp_path: Path) -> None:
    source = """
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    class Kept(StaticFiles):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
        def lookup_path(self, path):
            return super().lookup_path(path)
    class Deeper(Kept):
        pass
    app = FastAPI()
    app.mount("/", Kept(directory="x"))
    app.mount("/b", Deeper(directory="x"))
    """
    assert static_flags(tmp_path, source) == [True, True]


@pytest.mark.parametrize(
    "body",
    [
        "    async def __call__(self, scope, receive, send): ...\n",
        "    __call__ = other\n",
        "    def __init__(self): ...\n    def __call__(self, *a): ...\n",
        "    async def get_response(self, path, scope):\n        return await super().get_response(path, scope)\n",
        "    get_response = other\n",
        "    def __init__(self):\n        self.get_response = other\n",
    ],
)
def test_a_subclass_that_rebinds_call_or_get_response_is_left_as_a_gap(tmp_path: Path, body: str) -> None:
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
    assert rows["/a"].get("static_files") is True
    assert "static_files" not in rows["/b"]


STATIC_CLASSES = """\
from fastapi import FastAPI
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles


class Gateway(StaticFiles):
    async def get_response(self, path, scope):
        if scope["method"] == "POST":
            return PlainTextResponse("accepted")
        return await super().get_response(path, scope)


class Kept(StaticFiles):
    pass


app = FastAPI()
"""


FILES_MENTIONS = ("POST /files/upload", "DELETE /files/a.txt")


def route_verdicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    main: str,
    *,
    mentions: tuple[str, ...] = FILES_MENTIONS,
    package: dict[str, str] | None = None,
) -> dict[str, str]:
    """The verdicts on ``mentions`` with ``main`` as ``pkg/main.py`` and ``package`` as its other modules,
    in static mode.
    """
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    files = {
        ".stack-intel/config.toml": (
            '[docs]\nscope = ["README.md"]\n\n[backend]\nroot = "."\npackage = "pkg"\napp = "pkg.main:app"\n'
        ),
        "pkg/__init__.py": "",
        "pkg/main.py": main,
        **{f"pkg/{name}.py": text for name, text in (package or {}).items()},
        "README.md": "".join(f"- `{text}`\n" for text in mentions),
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    report = AnalysisRuntime(root, ConfigFile.locate(root), []).get_doc_report().report
    return {ref.text: ref.status for ref in report.docs["README.md"].references if ref.kind == "route"}


@pytest.mark.parametrize(
    ("mounted", "verdict"),
    [("Gateway", "not_checked"), ("StaticFiles", "missing"), ("Kept", "missing")],
)
def test_a_non_get_mention_fails_under_static_files_only_while_it_keeps_get_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mounted: str, verdict: str
) -> None:
    main = STATIC_CLASSES + f'app.mount("/files", {mounted}(directory="public"), name="files")\n'
    verdicts = route_verdicts(tmp_path, monkeypatch, main)
    assert verdicts == {"POST /files/upload": verdict, "DELETE /files/a.txt": verdict}


HANDLER = "async def handle(self, path, scope):\n    return None\n"


@pytest.mark.parametrize(
    ("mount", "impl"),
    [
        ("class G(StaticFiles):\n    pass\nG.get_response = handle\napp.mount('/files', G(directory='x'))\n", None),
        (
            (
                "class G(StaticFiles):\n    pass\nsetattr(G, 'get_response', handle)\n"
                "app.mount('/files', G(directory='x'))\n"
            ),
            None,
        ),
        ("files = StaticFiles(directory='x')\nfiles.get_response = handle\napp.mount('/files', files)\n", None),
        (
            (
                "class G(StaticFiles):\n    from pkg.impl import handle as get_response\n"
                "app.mount('/files', G(directory='x'))\n"
            ),
            HANDLER,
        ),
    ],
    ids=["class-attribute", "setattr", "instance-attribute", "import-in-class"],
)
def test_get_response_set_outside_a_def_in_the_class_leaves_the_mount_opaque(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mount: str, impl: str | None
) -> None:
    main = STATIC_CLASSES + HANDLER + mount
    verdicts = route_verdicts(tmp_path, monkeypatch, main, package={"impl": impl} if impl else None)
    assert verdicts == {"POST /files/upload": "not_checked", "DELETE /files/a.txt": "not_checked"}


def test_get_response_set_on_self_in_a_static_files_subclass_leaves_the_mount_opaque(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = (
        "class G(StaticFiles):\n    def __init__(self, **kwargs):\n        super().__init__(**kwargs)\n"
        "        self.get_response = handle\napp.mount('/files', G(directory='x'))\n"
    )
    verdicts = route_verdicts(tmp_path, monkeypatch, STATIC_CLASSES + HANDLER + mount)
    assert verdicts == dict.fromkeys(FILES_MENTIONS, "not_checked")


def test_a_mixin_that_sets_get_response_on_self_leaves_the_mount_opaque(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = (
        "class Mixin:\n    def __init__(self, **kwargs):\n        super().__init__(**kwargs)\n"
        "        self.get_response = handle\nclass G(Mixin, StaticFiles):\n    pass\n"
        "app.mount('/files', G(directory='x'))\n"
    )
    verdicts = route_verdicts(tmp_path, monkeypatch, STATIC_CLASSES + HANDLER + mount)
    assert verdicts == dict.fromkeys(FILES_MENTIONS, "not_checked")


MIDDLEWARE = """\
class Timing:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)
"""
SPA = """\
from fastapi import FastAPI
from starlette.staticfiles import StaticFiles

app = FastAPI()


@app.get("/api/items")
def items():
    return []


app.mount("/", StaticFiles(directory="public", html=True))
"""


@pytest.mark.parametrize("middleware", [{}, {"timing": MIDDLEWARE}], ids=["alone", "with-middleware"])
def test_middleware_that_keeps_get_response_on_self_leaves_a_root_static_mount_failing_other_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, middleware: dict[str, str]
) -> None:
    mentions = ("DELETE /api/nope", "POST /api/items")
    verdicts = route_verdicts(tmp_path, monkeypatch, SPA, mentions=mentions, package=middleware)
    assert verdicts == {"DELETE /api/nope": "missing", "POST /api/items": "method_differs"}


SPA_OVERRIDE = """\
from fastapi import FastAPI
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles

app = FastAPI()


async def answer(path, scope):
    return PlainTextResponse("ok")


@app.get("/api/items")
def items():
    return []


"""
SPA_MENTIONS = ("DELETE /api/nope", "POST /api/items")


@pytest.mark.parametrize(
    "mount",
    [
        (
            "def install(self):\n    self.get_response = answer\n\n\nfiles = StaticFiles(directory='public')\n"
            "install(files)\napp.mount('/', files)\n"
        ),
        (
            "def _init(self, **kw):\n    StaticFiles.__init__(self, **kw)\n    self.get_response = answer\n\n\n"
            "class G(StaticFiles):\n    __init__ = _init\n\n\napp.mount('/', G(directory='public'))\n"
        ),
    ],
    ids=["function-called-on-an-instance", "function-bound-as-a-method"],
)
def test_get_response_set_on_self_in_a_function_outside_a_class_leaves_the_mount_opaque(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mount: str
) -> None:
    verdicts = route_verdicts(tmp_path, monkeypatch, SPA_OVERRIDE + mount, mentions=SPA_MENTIONS)
    assert verdicts == dict.fromkeys(SPA_MENTIONS, "not_checked")


def test_a_classmethod_of_another_class_that_sets_get_response_on_cls_keeps_the_mount_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = (
        "class Handler:\n    @classmethod\n    def configure(cls):\n        cls.get_response = answer\n\n\n"
        "app.mount('/', StaticFiles(directory='public', html=True))\n"
    )
    verdicts = route_verdicts(tmp_path, monkeypatch, SPA_OVERRIDE + mount, mentions=SPA_MENTIONS)
    assert verdicts == {"DELETE /api/nope": "missing", "POST /api/items": "method_differs"}


THINGS = """\
from functools import partial
from importlib import import_module
import os

from fastapi import FastAPI

from pkg.legacy import legacy

app = FastAPI()


@app.get("/things/{id}")
def thing(id: int):
    return []


"""


@pytest.mark.parametrize(
    "use",
    [
        'def install(a):\n    a.host("{h}", legacy)\n\n\ninstall(app)\n',
        'def late(a):\n    a.mount("/", legacy)\n\n\ngo = lambda: late(app)\ngo()\n',
        'm = app.mount\nm("/", legacy)\n',
        'partial(app.mount, "/")(legacy)\n',
    ],
    ids=["host-in-a-helper", "mount-behind-a-lambda", "mount-bound", "mount-partial"],
)
def test_a_router_call_that_may_mount_leaves_a_known_path_with_another_method_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use: str
) -> None:
    mentions = ("DELETE /things/{id}",)
    package = {"legacy": "async def legacy(scope, receive, send):\n    pass\n"}
    verdicts = route_verdicts(tmp_path, monkeypatch, THINGS + use, mentions=mentions, package=package)
    assert verdicts == {"DELETE /things/{id}": "not_checked"}


def test_a_plugin_named_by_the_environment_leaves_a_known_path_with_another_method_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mentions = ("DELETE /things/{id}",)
    package = {"legacy": "async def legacy(scope, receive, send):\n    pass\n"}
    main = THINGS + 'import_module(os.environ["PLUG"]).register(app)\n'
    verdicts = route_verdicts(tmp_path, monkeypatch, main, mentions=mentions, package=package)
    assert verdicts == {"DELETE /things/{id}": "method_differs"}
