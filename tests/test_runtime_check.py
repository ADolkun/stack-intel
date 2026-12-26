"""``stack-intel runtime-check``: which differences between the running app and
the static analysis are explained, the report, and the command over a real
checkout that imports a real FastAPI app.
"""

from __future__ import annotations

import inspect
import io
import os
import signal
import stat
import sys
import time
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fastapi.routing
import pytest
from fixture_repo import FRONTEND_ONLY_CONFIG, hermetic_git
from test_verify import MAIN, checkout, git

from stack_intel import cli, runner, runtime_check
from stack_intel.config import CaptureConfig
from stack_intel.oracles import fastapi_oracle

pytestmark = pytest.mark.os_dependent

LIB = "backend/.venv/lib/python3.14/site-packages/extlib/router.py"
INSTALLED = {"dist": "extlib", "file": "extlib/router.py", "line": 3}


def dep(dep_id: str, param: str | None = None, sub: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": dep_id, "param": param, "sub": sub or [], **extra}


def runtime_route(path: str = "/items", **overrides: Any) -> dict[str, Any]:
    return {
        "method": "GET",
        "path": path,
        "kind": "http",
        "handler": "list_items",
        "handler_id": "pkg.api:list_items",
        "file": "backend/pkg/api.py",
        "line": 2,
        "route_deps": [],
        "param_deps": [],
        "closure": [],
        **overrides,
    }


def analyzer_route(path: str = "/items", **overrides: Any) -> dict[str, Any]:
    return {
        "method": "GET",
        "path": path,
        "kind": "http",
        "handler": "list_items",
        "handler_id": "pkg.api:list_items",
        "file": "backend/pkg/api.py",
        "line": 2,
        "order": 0,
        "deps": [],
        "all_deps": [],
        **overrides,
    }


def direct(dep_id: str, param: str) -> dict[str, Any]:
    return {"id": dep_id, "via": "direct", "param": param}


def function(dep_id: str, kind: str = "function", sub_deps: list[str] | None = None) -> dict[str, Any]:
    return {"id": dep_id, "kind": kind, "sub_deps": sub_deps or []}


def di_with(
    routes: list[dict[str, Any]], *functions: dict[str, Any], limitations: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "routes": routes,
        "dependency_functions": {f["id"]: f for f in functions},
        "analysis_limitations": limitations or [],
        "diagnostics": [],
        "app": {"redirect_slashes": True, "fastapi_version": "0.162.0", "include_model": "live"},
    }


def classified(runtime_rows: list[dict[str, Any]], di: dict[str, Any]) -> list[tuple[str, str | None]]:
    runtime = {"routes": runtime_rows, "redirect_slashes": True}
    return [(c.difference.cls, c.reason) for c in runtime_check.classify(runtime, di)]


def gap(kind: str = "unresolved_include", line: int = 150) -> dict[str, Any]:
    return {"kind": kind, "file": "backend/app/main.py", "line": line, "message": "m"}


def test_a_route_from_installed_code_is_explained_by_a_limitation_that_can_hide_routes() -> None:
    runtime_rows = [
        runtime_route(),
        runtime_route("/auth/login", file=LIB, library=INSTALLED, handler_id="extlib.router:login"),
    ]
    di = di_with([analyzer_route()], limitations=[gap(line=150), gap("opaque_router_call", 160)])
    [(cls, reason)] = classified(runtime_rows, di)
    assert cls == "route_missing"
    assert reason == (
        "the handler is defined in installed code and the analysis reported "
        "opaque_router_call at backend/app/main.py:160, unresolved_include at backend/app/main.py:150"
    )


def test_a_missing_route_is_unexplained_without_a_limitation_or_when_its_handler_is_the_repositorys() -> None:
    installed = runtime_route("/auth/login", file=LIB, library=INSTALLED)
    assert classified([installed], di_with([])) == [("route_missing", None)]
    own = runtime_route("/own")
    assert classified([own], di_with([], limitations=[gap()])) == [("route_missing", None)]
    harmless = di_with([], limitations=[{"kind": "conditional_import", "file": "a.py", "line": 1, "message": "m"}])
    assert classified([installed], harmless) == [("route_missing", None)]


def test_only_a_route_the_oracle_attributes_to_a_distribution_counts_as_installed() -> None:
    di = di_with([], limitations=[gap()])
    in_site_packages = runtime_route("/a", file="/usr/lib/python3/site-packages/x.py")
    assert classified([in_site_packages], di) == [("route_missing", None)]
    assert classified([runtime_route("/a", library=INSTALLED)], di)[0][1] is not None


def test_a_handler_the_analysis_reports_as_unresolved_is_not_a_handler_or_location_difference() -> None:
    unread = analyzer_route(handler_id="unresolved:pkg.api:Answer()", line=30)
    assert [(cls, reason is not None) for cls, reason in classified([runtime_route()], di_with([unread]))] == [
        ("handler_mismatch", True),
        ("location_mismatch", True),
    ]


def test_an_extra_route_a_changed_handler_and_a_moved_def_are_never_explained() -> None:
    di = di_with([analyzer_route("/x"), analyzer_route(handler_id="pkg.api:other", line=9)], limitations=[gap()])
    assert classified([runtime_route()], di) == [
        ("handler_mismatch", None),
        ("location_mismatch", None),
        ("route_extra", None),
    ]


LIB_USER = "extlib.auth:Authenticator.current_user"
USER = "app.core.auth:current_active_user"
SESSION = "app.core.database:get_session"
WORKSPACE = "app.core.workspace:current_workspace"


def lib_user_tree() -> dict[str, Any]:
    return dep(
        LIB_USER, "user", [dep("app.core.auth:get_manager", "m", [dep(SESSION, "s")]), dep("extlib:bearer", "jwt")]
    )


def test_an_external_dependency_standing_in_for_a_library_one_is_explained_with_everything_beneath_it() -> None:
    runtime_rows = [
        runtime_route(
            param_deps=[dep(SESSION, "session"), lib_user_tree()],
            closure=[SESSION, LIB_USER, "app.core.auth:get_manager", "extlib:bearer"],
        )
    ]
    di = di_with(
        [analyzer_route(deps=[direct(SESSION, "session"), direct(USER, "user")], all_deps=[SESSION, USER])],
        function(SESSION),
        function(USER, "external"),
    )
    assert classified(runtime_rows, di) == [
        ("param_deps_mismatch", _STANDS_IN),
        ("closure_mismatch", _STANDS_IN),
    ]


_STANDS_IN = "a dependency the analysis cannot see into (external or unresolved) stands in its place"


def test_an_external_dependency_beneath_a_transparent_one_explains_the_closure() -> None:
    runtime_rows = [
        runtime_route(
            param_deps=[dep(WORKSPACE, "ctx", [lib_user_tree(), dep(SESSION, "session")])],
            closure=[WORKSPACE, LIB_USER, "app.core.auth:get_manager", SESSION, "extlib:bearer"],
        )
    ]
    di = di_with(
        [analyzer_route(deps=[direct(WORKSPACE, "ctx")], all_deps=[WORKSPACE, USER, SESSION])],
        function(WORKSPACE, sub_deps=[USER, SESSION]),
        function(USER, "external"),
        function(SESSION),
    )
    assert classified(runtime_rows, di) == [("closure_mismatch", _STANDS_IN)]


def test_an_unresolved_dependency_explains_its_runtime_counterpart() -> None:
    runtime_rows = [
        runtime_route(param_deps=[dep("fastapi.security:Form", "credentials")], closure=["fastapi.security:Form"])
    ]
    unresolved = "unresolved:app.api:Form"
    di = di_with(
        [analyzer_route(deps=[direct(unresolved, "credentials")], all_deps=[unresolved])],
        function(unresolved, "unresolved"),
    )
    assert [reason for _, reason in classified(runtime_rows, di)] == [_STANDS_IN, _STANDS_IN]


def test_a_difference_in_a_dependency_the_analysis_can_see_is_not_explained_by_its_neighbour() -> None:
    runtime_rows = [
        runtime_route(
            param_deps=[dep("app.other:changed", "a"), lib_user_tree()],
            closure=["app.other:changed", LIB_USER, "app.core.auth:get_manager", SESSION, "extlib:bearer"],
        )
    ]
    di = di_with(
        [
            analyzer_route(
                deps=[direct("app.mine:changed", "a"), direct(USER, "user")], all_deps=["app.mine:changed", USER]
            )
        ],
        function("app.mine:changed"),
        function(USER, "external"),
    )
    assert classified(runtime_rows, di) == [("param_deps_mismatch", None), ("closure_mismatch", None)]


def filled_user_function() -> dict[str, Any]:
    """The external binding the library capture filled: its sub-dependencies are the captured ones."""
    return {**function(USER, "external", ["app.core.auth:get_manager", "extlib:bearer"]), "runtime_id": LIB_USER}


def filled_di(route: dict[str, Any]) -> dict[str, Any]:
    return di_with(
        [route],
        filled_user_function(),
        function("app.core.auth:get_manager", sub_deps=[SESSION]),
        function(SESSION),
        function("extlib:bearer", "library"),
    )


def test_a_dependency_the_capture_filled_is_compared_as_the_id_the_runtime_reports() -> None:
    runtime_rows = [
        runtime_route(
            param_deps=[lib_user_tree()], closure=[LIB_USER, "app.core.auth:get_manager", SESSION, "extlib:bearer"]
        )
    ]
    route = analyzer_route(
        deps=[direct(USER, "user")], all_deps=[USER, "app.core.auth:get_manager", SESSION, "extlib:bearer"]
    )
    assert classified(runtime_rows, filled_di(route)) == []
    assert fastapi_oracle.compare({"routes": runtime_rows}, filled_di(route)) == {
        name: [] for name in fastapi_oracle.CLASSES
    }


def test_a_filled_dependency_is_not_opaque_so_a_difference_beneath_it_is_not_explained() -> None:
    di = filled_di(analyzer_route())
    assert runtime_check.opaque_ids(di) == frozenset()
    runtime_rows = [
        runtime_route(
            param_deps=[dep(LIB_USER, "user", [dep("app.core.auth:other", "m"), dep("extlib:bearer", "jwt")])],
            closure=[LIB_USER, "app.core.auth:other", "extlib:bearer"],
        )
    ]
    route = analyzer_route(
        deps=[direct(USER, "user")], all_deps=[USER, "app.core.auth:get_manager", SESSION, "extlib:bearer"]
    )
    assert classified(runtime_rows, filled_di(route)) == [("closure_mismatch", None)]


def test_an_external_with_no_capture_entry_is_still_opaque() -> None:
    other = "app.core.auth:current_superuser"
    di = di_with([], function(other, "external"), function("unresolved:a:B", "unresolved"), filled_user_function())
    assert runtime_check.opaque_ids(di) == frozenset({other, "unresolved:a:B"})


def test_an_installed_handler_is_located_by_distribution_file_and_line() -> None:
    runtime_rows = [runtime_route("/me", file=LIB, library=INSTALLED, handler_id="extlib.router:me")]
    analyzer = analyzer_route(
        "/me",
        file="backend/app/main.py",
        line=170,
        library={**INSTALLED, "version": "1.2.3"},
        handler_id="extlib.router:me",
    )
    assert classified(runtime_rows, di_with([analyzer])) == []
    moved = {**analyzer, "library": {**INSTALLED, "line": 4, "version": "1.2.3"}}
    assert classified(runtime_rows, di_with([moved])) == [("location_mismatch", None)]
    elsewhere = {**analyzer, "library": {**INSTALLED, "file": "extlib/other.py", "version": "1.2.3"}}
    assert classified(runtime_rows, di_with([elsewhere])) == [("location_mismatch", None)]
    unattributed = {**analyzer, "library": None, "file": LIB, "line": 3}
    assert classified(runtime_rows, di_with([unattributed])) == [("location_mismatch", None)]


def test_a_runtime_dependency_the_analysis_has_no_stand_in_for_is_not_explained() -> None:
    runtime_rows = [
        runtime_route(param_deps=[dep(SESSION, "session"), dep("app:extra", "extra")], closure=[SESSION, "app:extra"])
    ]
    di = di_with([analyzer_route(deps=[direct(SESSION, "session")], all_deps=[SESSION])], function(SESSION))
    assert classified(runtime_rows, di) == [("param_deps_mismatch", None), ("closure_mismatch", None)]


def test_route_level_dependencies_pair_by_position() -> None:
    runtime_rows = [
        runtime_route(
            route_deps=[{**lib_user_tree(), "via": "router"}],
            closure=[LIB_USER, "app.core.auth:get_manager", SESSION, "extlib:bearer"],
        )
    ]
    di = di_with(
        [analyzer_route(deps=[{"id": USER, "via": "router", "param": None}], all_deps=[USER])],
        function(USER, "external"),
    )
    assert classified(runtime_rows, di) == [("route_deps_mismatch", _STANDS_IN), ("closure_mismatch", _STANDS_IN)]
    longer = di_with(
        [
            analyzer_route(
                deps=[{"id": USER, "via": "router", "param": None}, {"id": SESSION, "via": "router", "param": None}],
                all_deps=[USER, SESSION],
            )
        ],
        function(USER, "external"),
        function(SESSION),
    )
    assert classified(runtime_rows, longer)[0] == ("route_deps_mismatch", None)


def sample() -> list[runtime_check.Classified]:
    def item(cls: str, text: str, reason: str | None) -> runtime_check.Classified:
        return runtime_check.Classified(fastapi_oracle.Difference(cls, ("GET", "/x", 0), text), reason)

    return [
        item("route_missing", "GET /a", "because"),
        item("route_missing", "GET /b", "because"),
        item("route_extra", "GET /c", None),
        item("handler_mismatch", "x" * 300, "other"),
    ]


def test_render_counts_each_class_and_lists_unexplained_rows_first() -> None:
    lines = runtime_check.render(sample()).splitlines()
    assert lines[0] == "route_missing: 2 (2 explained)"
    assert lines[1] == "  explained (2): because"
    assert lines[2:4] == ["    ~ GET /a", "    ~ GET /b"]
    assert "route_extra: 1" in lines
    assert "  ! GET /c" in lines
    assert lines[-1] == "runtime-check: 4 differences, 3 explained, 1 unexplained"
    clipped = next(line for line in lines if line.startswith("    ~ xxx"))
    assert clipped.endswith("…")
    assert len(clipped) == 6 + runtime_check.CLIP


def test_render_caps_long_lists_and_says_how_many_it_left_out() -> None:
    many = [
        runtime_check.Classified(fastapi_oracle.Difference("route_extra", ("GET", f"/{i}", 0), f"GET /{i}"), None)
        for i in range(runtime_check.SHOWN + 4)
    ]
    assert "  ! ... 4 more" in runtime_check.render(many).splitlines()
    assert runtime_check.render([]).splitlines()[-1] == "runtime-check: 0 differences, 0 explained, 0 unexplained"


def test_a_version_note_appears_only_when_the_versions_differ() -> None:
    di = {"app": {"fastapi_version": "0.162.0", "include_model": "live"}}
    note = runtime_check.version_note({"fastapi_version": "0.141.1"}, di)
    assert note is not None
    assert "FastAPI 0.141.1" in note
    assert "locked 0.162.0" in note
    assert runtime_check.version_note({"fastapi_version": "0.162.0"}, di) is None
    assert runtime_check.version_note({"fastapi_version": "0.141.1"}, {"app": {"fastapi_version": None}}) is None


def test_python_is_taken_from_the_current_directory_then_the_repository_without_following_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    (repo / ".venv" / "bin").mkdir(parents=True)
    elsewhere.mkdir()
    real = tmp_path / "real-python"
    real.write_text("")
    link = repo / ".venv" / "bin" / "python"
    link.symlink_to(real)
    monkeypatch.chdir(elsewhere)
    assert runner.interpreter(Path(".venv/bin/python"), None, repo) == link
    assert runner.interpreter(link, None, repo) == link
    with pytest.raises(runner.OracleRunError, match="--python nope/python: no such file"):
        runner.interpreter(Path("nope/python"), None, repo)


def test_the_configured_python_is_taken_from_the_repository_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    (repo / "bin").mkdir(parents=True)
    (elsewhere / "bin").mkdir(parents=True)
    (repo / "bin" / "python").write_text("")
    (elsewhere / "bin" / "python").write_text("")
    monkeypatch.chdir(elsewhere)
    capture = CaptureConfig(python="bin/python")
    assert runner.interpreter(None, capture, repo) == repo / "bin" / "python"
    assert runner.interpreter(Path("bin/python"), capture, repo) == elsewhere / "bin" / "python"
    (repo / "bin" / "python").unlink()
    with pytest.raises(runner.OracleRunError, match=r"\[backend.capture\] python bin/python: no such file"):
        runner.interpreter(None, capture, repo)


def test_without_an_option_or_a_config_there_is_no_python(tmp_path: Path) -> None:
    with pytest.raises(runner.OracleRunError, match=r"give --python, or set python in \[backend.capture\]"):
        runner.interpreter(None, None, tmp_path)


def test_the_oracle_calls_an_app_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "factory_mod.py").write_text("def make():\n    return 'app'\n\nthing = 'plain'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert fastapi_oracle.load_app("factory_mod:make()") == "app"
    assert fastapi_oracle.load_app("factory_mod:thing") == "plain"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pytest.importorskip("fastapi")
    hermetic_git(monkeypatch, tmp_path / "home")
    return checkout(tmp_path / "repo")


def run_cli(repo: Path, *args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["runtime-check", "--repo-root", str(repo), "--python", sys.executable, *args])
    return code, out.getvalue(), err.getvalue()


def test_an_app_the_analysis_models_exactly_has_no_differences(repo: Path) -> None:
    code, out, err = run_cli(repo)
    assert code == 0, out + err
    assert out.splitlines()[-1] == "runtime-check: 0 differences, 0 explained, 0 unexplained"
    assert "2 runtime routes, 2 analyzed" in out


def test_a_route_the_analysis_cannot_see_is_an_unexplained_difference(repo: Path) -> None:
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(MAIN + "\nexec(\"@app.get('/hidden')\\ndef hidden():\\n    return 1\\n\")\n", encoding="utf-8")
    git(repo, "add", "-A")
    code, out, _ = run_cli(repo)
    assert code == 1
    assert "route_missing: 1" in out
    assert "  ! GET /hidden" in out
    assert out.splitlines()[-1] == "runtime-check: 1 differences, 0 explained, 1 unexplained"


def test_a_captured_app_is_not_compared_with_the_static_analysis_and_is_not_imported(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = repo / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8")
    text = text.replace('root = "backend"\n', 'root = "backend"\nsource = "capture"\nlock = "uv.lock"\n')
    config.write_text(text + '\n[backend.capture]\npython = "python"\n', encoding="utf-8")

    def imported(*_args: object) -> None:
        pytest.fail("the app was imported")

    monkeypatch.setattr(runner, "run_oracle", imported)
    code, out, err = run_cli(repo)
    assert (code, out) == (2, "")
    assert 'source = "capture"' in err
    assert "stack-intel capture --check" in err


def app_factory(repo: Path) -> None:
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(MAIN + "\n\ndef create_app() -> FastAPI:\n    return app\n", encoding="utf-8")
    config = repo / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace('main:app"', 'main:create_app()"'), encoding="utf-8")


def unparsable_file(repo: Path) -> None:
    (repo / "backend" / "service_backend" / "broken.py").write_text("def (\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("breaks", "kind", "fix"),
    [
        (app_factory, "unresolved_app", 'set app = "service_backend.main:app"'),
        (unparsable_file, "parse_failed", "broken.py"),
    ],
)
def test_an_incomplete_analysis_exits_2_and_the_app_is_not_imported(
    repo: Path, monkeypatch: pytest.MonkeyPatch, breaks: Callable[[Path], None], kind: str, fix: str
) -> None:
    breaks(repo)
    git(repo, "add", "-A")

    def imported(*_args: object) -> None:
        pytest.fail("the app was imported")

    monkeypatch.setattr(runner, "run_oracle", imported)
    code, out, err = run_cli(repo)
    assert (code, out) == (2, "")
    assert err.startswith("runtime-check: the check could not run")
    assert f"[{kind}]" in err
    assert fix in err


LOOPS_AND_BRANCHES = """

import os

from fastapi import APIRouter

optional = APIRouter()


def alive() -> str:
    return ""


@optional.get("/optional")
def extra() -> str:
    return ""


for path in ("/alive", "/alive-too"):
    app.add_api_route(path, alive)

for name in ("first", "second"):

    @app.get(f"/looped/{name}")
    def listing() -> str:
        return ""


for _ in (1, 2):
    app.add_api_route("/twice", alive)


if os.environ.get("USE_V2"):

    @app.get("/versioned")
    def versioned_v2() -> str:
        return ""

else:

    @app.get("/versioned")
    def versioned_v1() -> str:
        return ""


if os.environ.get("USE_V2"):
    app.add_api_route("/same", alive)
else:
    app.add_api_route(
        "/same",
        alive,
    )

if os.environ.get("USE_V2"):
    app.include_router(optional)

for never in ():
    app.add_api_route("/never", alive)
"""


def append_to_main(repo: Path, text: str) -> None:
    (repo / "backend" / "service_backend" / "main.py").write_text(MAIN + text, encoding="utf-8")
    git(repo, "add", "-A")


@pytest.mark.parametrize("setting", [[], ["--set", "USE_V2=1"]], ids=["else", "if"])
def test_routes_registered_in_a_loop_or_a_branch_are_explained(repo: Path, setting: list[str]) -> None:
    append_to_main(repo, LOOPS_AND_BRANCHES)
    code, out, err = run_cli(repo, *setting)
    assert code == 0, out + err
    assert out.splitlines()[-1].endswith(" 0 unexplained"), out
    assert "handler_mismatch: 0" in out


def test_a_real_difference_beside_a_loop_or_a_branch_is_still_reported(repo: Path) -> None:
    append_to_main(
        repo,
        LOOPS_AND_BRANCHES
        + """
exec("app.add_api_route('/hidden', alive)")
exec("app.add_api_route('/hidden-too', extra)")

if not os.environ.get("USE_V2"):

    @app.get("/removed-in-branch")
    def removed_in_branch() -> str:
        return ""

    app.router.routes.pop()

for path in ("/removed-in-loop",):
    app.add_api_route(path, extra)
    app.router.routes.pop()
""",
    )
    code, out, err = run_cli(repo)
    assert code == 1, out + err
    open_rows = [line.removeprefix("  ! ") for line in out.splitlines() if line.startswith("  ! ")]
    lost = [row for row in open_rows if row.endswith("then taken out of its router")]
    assert [row.partition(":")[0] for row in lost] == ["/removed-in-branch", "/removed-in-loop"], out
    assert [row for row in open_rows if row not in lost] == [
        "GET /hidden",
        "GET /hidden-too",
        "GET /removed-in-branch",
        "GET <unresolved: path> #2",
    ], out


LOOPED = """

from fastapi import APIRouter

sub = APIRouter()


def alive() -> str:
    return ""


"""
IN_A_LOOP = 'for path in ("/a", "/b"):\n    sub.add_api_route(path, alive)\n'
ON_THE_APP = 'for path in ("/a", "/b"):\n    app.add_api_route(path, alive)\n'
# Each app has one real difference beside a loop or a branch. The two router models count it differently
# (FastAPI up to 0.136 copies the routes of an include, so more of them move or go), so each names a row.
REAL_DIFFERENCES = {
    "one of two includes lost": (
        IN_A_LOOP + 'app.include_router(sub, prefix="/v1")\napp.include_router(sub, prefix="/v2")\n'
        "app.router.routes.pop()\n"
    ),
    "one route of the loop lost": ON_THE_APP + "app.router.routes.pop()\n",
    "an include the analysis missed": (
        IN_A_LOOP + "app.include_router(sub)\n\ndef plugins():\n    return [sub]\n\n"
        'for found in plugins():\n    app.include_router(found, prefix="/admin")\n'
    ),
    "a second include at the same path": (
        IN_A_LOOP + "app.include_router(sub)\nfor found in [sub] * 1:\n    app.include_router(found)\n"
    ),
    "a prefix that only extends the analyzed one": (
        IN_A_LOOP + 'PREFIXES = {"x": "/api-internal"}\napp.include_router(sub, prefix="/api")\n'
        "exec(\"app.include_router(sub, prefix=PREFIXES['x'])\")\n"
    ),
    "the order changed": (
        '@app.get("/{name}")\ndef anything(name: str) -> str:\n    return name\n\n'
        + ON_THE_APP
        + "app.router.routes.reverse()\n"
    ),
    "the tracer put aside while a branch registers": (
        "import sys\nold = sys.gettrace()\nsys.settrace(None)\nif not sys.flags.optimize:\n"
        '    app.add_api_route("/gone", alive)\n    app.router.routes.pop()\nsys.settrace(old)\n'
    ),
    "a mount before the loop on the router": (
        "from starlette.staticfiles import StaticFiles\n"
        'sub.mount("/files", StaticFiles(directory=".", check_dir=False))\n'
        + IN_A_LOOP
        + "app.include_router(sub)\nexec(\"app.add_api_route('/hidden', alive)\")\n"
    ),
}


EXPECTED = {
    "one of two includes lost": "then taken out of its router",
    "one route of the loop lost": "then taken out of its router",
    "an include the analysis missed": "! GET /admin/a",
    "a second include at the same path": "! GET /a #2",
    "a prefix that only extends the analyzed one": "! GET /api-internal/a",
    "the order changed": "! GET /b: not served in the order",
    "the tracer put aside while a branch registers": "! GET /gone",
    "a mount before the loop on the router": "! GET /hidden",
    "a call through a helper a branch also uses": "! GET /secret",
    "a catch-all moved behind another loop": "GET /b: not served in the order",
    "two uses of a helper swapped": "GET /c: not served in the order",
    "an unseen include of one of two routers of a helper": "! GET /health #2",
    "a method taken off one route of a loop": "registers POST",
    "a method taken off one include of a loop": "registers POST",
    "one loop's routes sorted": "in another order than its router added them",
    "two includes of one loop swapped": "in another order than its router added them",
    "a route of a call over several lines moved": "in another order than its router added them",
    "an include of a nested router moved": "in another order than its router added them",
    "a router sorted before its nested includes": "in another order than its router added them",
    "a route removed before the include": "then taken out of its router",
}
REAL_DIFFERENCES |= {
    "a call through a helper a branch also uses": (
        "def proxy(path):\n    app.add_api_route(path, alive)\n\n"
        'for path in ("/a", "/b"):\n    proxy(path)\n'
        'if os.environ.get("DEBUG"):\n    for path in ("/debug",):\n        proxy(path)\n'
        'HOOKS = {"p": proxy}\nHOOKS["p"]("/secret")\n'
    ),
    "a catch-all moved behind another loop": (
        "def anything(name: str) -> str:\n    return name\n\n"
        'for path in ("/{name}",):\n    app.add_api_route(path, anything)\n'
        + ON_THE_APP
        + "app.router.routes.reverse()\n"
    ),
    "two uses of a helper swapped": (
        "def add(path):\n    app.add_api_route(path, alive)\n\n"
        'for path in ("/a",):\n    add(path)\n'
        '@app.get("/{name}")\ndef anything(name: str) -> str:\n    return name\n\n'
        'for path in ("/c",):\n    add(path)\n'
        "routes = app.router.routes\nroutes[-3], routes[-1] = routes[-1], routes[-3]\n"
    ),
    "an unseen include of one of two routers of a helper": (
        "def register(target):\n"
        '    for path in ("/health",):\n        target.add_api_route(path, alive)\n\n'
        "public, internal = APIRouter(), APIRouter()\nregister(public)\nregister(internal)\n"
        "app.include_router(public)\nfor found in [public] * 1:\n    app.include_router(found)\n"
        'app.include_router(internal, prefix="/internal")\n'
    ),
    "a method taken off one route of a loop": (
        'for path in ("/a", "/b"):\n    app.add_api_route(path, alive, methods=["GET", "POST"])\n'
        'app.router.routes[-1].methods.discard("POST")\n'
    ),
    "a method taken off one include of a loop": (
        'for path in ("/a", "/b"):\n    sub.add_api_route(path, alive, methods=["GET", "POST"])\n'
        'app.include_router(sub, prefix="/v1")\napp.include_router(sub, prefix="/v2")\n'
        # The copy of the second include on the copying model, the one route both includes read on the other.
        "last = app.router.routes[-1]\n"
        '(last if hasattr(last, "methods") else sub.routes[-1]).methods.discard("POST")\n'
    ),
    "one loop's routes sorted": (
        "def other(kind: str) -> str:\n    return kind\n\n"
        'for name in ("users",):\n    sub.add_api_route("/{kind}/list", other)\n'
        '    sub.add_api_route(f"/{name}/list", alive)\n'
        'sub.routes.sort(key=lambda route: "{" in route.path)\napp.include_router(sub)\n'
    ),
    "two includes of one loop swapped": (
        IN_A_LOOP + 'app.include_router(sub, prefix="/v1")\napp.include_router(sub, prefix="/v2")\n'
        "app.router.routes[-2:] = app.router.routes[:-3:-1]\n"
    ),
    # The call starts on another line than the one its frame reports, as a decorator does before Python 3.11.
    "a route of a call over several lines moved": (
        "def other(kind: str) -> str:\n    return kind\n\n"
        'for name in ("users",):\n'
        '    (\n        app.router\n        .add_api_route("/{kind}/list", other)\n    )\n'
        '    app.add_api_route(f"/{name}/list", alive)\n'
        "routes = app.router.routes\nroutes[-2], routes[-1] = routes[-1], routes[-2]\n"
    ),
    "an include of a nested router moved": (
        "def other(kind: str) -> str:\n    return kind\n\n"
        "late, outer = APIRouter(), APIRouter()\n"
        'for name in ("users",):\n    sub.add_api_route("/{kind}/list", other)\n'
        '    late.add_api_route(f"/{name}/list", alive)\n'
        "outer.include_router(sub)\napp.include_router(outer)\napp.include_router(late)\n"
        "app.router.routes[-2:] = app.router.routes[:-3:-1]\n"
    ),
    "a router sorted before its nested includes": (
        "def other(kind: str) -> str:\n    return kind\n\n"
        "outer = APIRouter()\n"
        'for name in ("users",):\n    sub.add_api_route("/{kind}/list", other)\n'
        '    sub.add_api_route(f"/{name}/list", alive)\n'
        'sub.routes.sort(key=lambda route: "{" in route.path)\nouter.include_router(sub)\napp.include_router(outer)\n'
    ),
    "a route removed before the include": IN_A_LOOP + "del sub.routes[0]\napp.include_router(sub)\n",
}


# A sub-application the app serves, its routes sorted after a loop registered them.
SORTED_SECOND = (
    ON_THE_APP
    + "from fastapi import FastAPI\nsecond = FastAPI()\n"
    + "def other(kind: str) -> str:\n    return kind\n\n"
    + 'for name in ("users",):\n    second.add_api_route("/{kind}/list", other)\n'
    + '    second.add_api_route(f"/{name}/list", alive)\n'
    + 'second.router.routes.sort(key=lambda route: "{" in route.path)\n'
)
SERVED_BY = {
    "a mount": 'app.mount("/s", second)\n',
    "a mount behind middleware": (
        "from starlette.middleware.cors import CORSMiddleware\n"
        'app.mount("/s", CORSMiddleware(second, allow_origins=["*"]))\n'
    ),
    "a host": 'app.host("api.example.org", second)\n',
    "a host of its router": 'app.host("api.example.org", second.router)\n',
    "an asgi function": (
        "async def gate(scope, receive, send) -> None:\n    await second(scope, receive, send)\n\n"
        'app.mount("/s", gate)\n'
    ),
    "a route to an asgi object": (
        "from starlette.routing import Route\n"
        "class Gate:\n"
        "    async def __call__(self, scope, receive, send) -> None:\n        await second(scope, receive, send)\n\n"
        'app.router.routes.append(Route("/s", Gate()))\n'
    ),
    "middleware that is given it": (
        "class Dispatch:\n"
        "    def __init__(self, app, other) -> None:\n        self.app = app\n\n"
        "    async def __call__(self, scope, receive, send) -> None:\n        await self.app(scope, receive, send)\n\n"
        "app.add_middleware(Dispatch, other=second)\n"
    ),
    "its entries put among the app's": "app.router.routes.extend(second.router.routes[-2:])\n",
}
REAL_DIFFERENCES |= {f"sorted, served by {way}": SORTED_SECOND + served for way, served in SERVED_BY.items()}
EXPECTED |= dict.fromkeys(
    (f"sorted, served by {way}" for way in SERVED_BY), "in another order than its router added them"
)


@pytest.mark.parametrize("name", list(REAL_DIFFERENCES))
def test_a_loop_or_a_branch_does_not_hide_a_difference(repo: Path, name: str) -> None:
    append_to_main(repo, "import os\n" + LOOPED + REAL_DIFFERENCES[name])
    code, out, err = run_cli(repo)
    assert code == 1, out + err
    assert any(line.startswith("  ! ") and EXPECTED[name] in line for line in out.splitlines()), out


# A router the app does not serve, in a file with a loop of its own routes: what happens to it changes nothing served.
UNSERVED = {
    "reordered": 'for path in ("/x", "/y"):\n    sub.add_api_route(path, alive)\nsub.routes.reverse()\n',
    "a route of a shared helper removed": (
        "def register(target):\n"
        '    for path in ("/h",):\n        target.add_api_route(path, alive)\n\n'
        "register(app)\nregister(sub)\ndel sub.routes[0]\n"
    ),
    "included into another app, then reordered": (
        "from fastapi import FastAPI\nsecond = FastAPI()\n"
        'for path in ("/x", "/y"):\n    sub.add_api_route(path, alive)\n'
        "sub.routes.reverse()\nsecond.include_router(sub)\n"
    ),
}


@pytest.mark.parametrize("name", list(UNSERVED))
def test_a_router_the_app_does_not_serve_is_not_compared(repo: Path, name: str) -> None:
    append_to_main(repo, LOOPED + 'for path in ("/a",):\n    app.add_api_route(path, alive)\n' + UNSERVED[name])
    code, out, err = run_cli(repo)
    assert code == 0, out + err


def test_a_router_changed_after_its_include_matters_only_where_the_app_still_reads_it(repo: Path) -> None:
    append_to_main(repo, LOOPED + IN_A_LOOP + "app.include_router(sub)\nsub.routes.reverse()\n")
    code, out, err = run_cli(repo)
    # FastAPI up to 0.136 copied the routes at the include.
    assert code == (1 if hasattr(fastapi.routing, "_IncludedRouter") else 0), out + err


def frames(repo: Path, *calls: tuple[str, int]) -> Any:
    """A stack as Python 3.10 shows it, from (code name, current line), innermost first."""
    frame = None
    for name, line in reversed(calls):
        flags = 0 if name == "<module>" else inspect.CO_OPTIMIZED
        code = SimpleNamespace(co_filename=str(repo / "main.py"), co_name=name, co_flags=flags)
        frame = SimpleNamespace(f_code=code, f_lineno=line, f_lasti=0, f_back=frame)
    return frame


@pytest.mark.parametrize(
    ("calls", "stack"),
    [
        ([("<listcomp>", 5), ("<module>", 4)], [(5, True)]),
        ([("<listcomp>", 5), ("<listcomp>", 4), ("<module>", 3)], [(5, True)]),
        ([("<dictcomp>", 5), ("build", 4), ("<module>", 8)], [(5, False), (8, True)]),
        ([("register", 2), ("<setcomp>", 7), ("<module>", 6)], [(2, False), (7, True)]),
    ],
    ids=["registers", "nested", "in a function", "calls a helper"],
)
def test_a_comprehension_frame_is_no_call_of_its_own(
    tmp_path: Path, calls: list[tuple[str, int]], stack: list[tuple[int, bool]]
) -> None:
    root = tmp_path.resolve()
    made = fastapi_oracle._Watched(root, []).registration(frames(root, *calls), "/a")
    assert [(found.start, found.module) for found in made.stack] == stack


@pytest.mark.parametrize(
    "body",
    [
        IN_A_LOOP + 'app.include_router(sub, prefix="/v1")\napp.include_router(sub, prefix="/v2")\n',
        (
            "def register(target):\n"
            '    for path in ("/a", "/b"):\n        target.add_api_route(path, alive)\n\n'
            "register(app)\nregister(sub)\n"
            'app.include_router(sub, prefix="/sub")\n'
        ),
        '@app.get("/{name}")\ndef anything(name: str) -> str:\n    return name\n\n' + ON_THE_APP,
        (
            "def add(path):\n    app.add_api_route(path, alive)\n\n"
            'for path in ("/a", "/b"):\n    add(path)\n'
            '@app.get("/{name}")\ndef anything(name: str) -> str:\n    return name\n\n'
            'for path in ("/c", "/d"):\n    add(path)\n'
        ),
        (
            "def add(path):\n    app.add_api_route(path, alive)\n\n"
            'add("/one")\nfor path in ("/a", "/b"):\n    add(path)\n'
        ),
        (
            "def add(path):\n    app.add_api_route(path, alive)\n\n"
            'add("/one")\nif os.environ.get("DEBUG"):\n    add("/debug")\n'
        ),
        (
            'for path in ("/a", "/b"):\n'
            '    app.add_api_route(path, alive)\n    app.add_api_route(path, alive, methods=["POST"])\n'
        ),
        (
            "import threading\nworker = threading.Thread(target=alive)\nworker.start()\nworker.join()\n"
            'if os.environ.get("DEBUG"):\n    app.add_api_route("/debug", alive)\n'
        ),
        (
            "from starlette.staticfiles import StaticFiles\n"
            'sub.mount("/files", StaticFiles(directory=".", check_dir=False))\n'
            + IN_A_LOOP
            + "app.include_router(sub)\n"
        ),
    ],
    ids=[
        "a router included twice",
        "a helper called twice",
        "a catch-all before the loop",
        "a helper used in two loops around a catch-all",
        "a helper called plainly and in a loop",
        "a helper also called under an untaken branch",
        "two registrations in one loop",
        "a thread started before an untaken branch",
        "a mount before the loop on the router",
    ],
)
def test_loops_shared_by_routers_and_helpers_are_explained(repo: Path, body: str) -> None:
    append_to_main(repo, "import os\n" + LOOPED + body)
    code, out, err = run_cli(repo)
    assert code == 0, out + err


LOOPED_MODULE = """\
from fastapi import APIRouter

router = APIRouter()


def alive() -> str:
    return ""


for path in ("/a", "/b"):
    router.add_api_route(path, alive)


class Extra:
    for path in ("/c", "/d"):
        router.add_api_route(path, alive)
"""


def test_a_loop_in_a_module_a_factory_imports_is_explained(repo: Path) -> None:
    (repo / "backend" / "service_backend" / "looped.py").write_text(LOOPED_MODULE, encoding="utf-8")
    append_to_main(
        repo,
        """

def mount() -> None:
    from service_backend.looped import router as looped

    app.include_router(looped)


mount()
""",
    )
    code, out, err = run_cli(repo)
    assert code == 0, out + err
    assert "route_missing: 4 (4 explained)" in out


ENDPOINTS_WITH_NO_DEF = """\
import functools

from fastapi import Depends


def session() -> str:
    return ""


class Answer:
    def __call__(self, db: str = Depends(session)) -> None:
        return None


def search(q: str, db: str = Depends(session)) -> None:
    return None


class Report:
    def __init__(self, db: str = Depends(session)) -> None:
        self.db = db


def make():
    return search


endpoint = make()
app.add_api_route("/object", Answer())
app.add_api_route("/partial", functools.partial(search, q="x"))
app.add_api_route("/class", Report)
app.add_api_route("/variable", endpoint)
"""


def test_an_endpoint_the_analysis_reads_to_no_def_is_not_a_difference_by_itself(repo: Path) -> None:
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(f"{MAIN}\n\n{ENDPOINTS_WITH_NO_DEF}", encoding="utf-8")
    git(repo, "add", "-A")
    code, out, err = run_cli(repo)
    assert code == 0, out + err
    assert "handler_mismatch: 4 (4 explained)" in out
    assert "location_mismatch: 4 (4 explained)" in out
    assert out.splitlines()[-1] == "runtime-check: 8 differences, 8 explained, 0 unexplained"


def test_set_and_env_file_reach_the_app_before_it_is_imported(repo: Path, tmp_path: Path) -> None:
    main = repo / "backend" / "service_backend" / "main.py"
    gated = MAIN.replace(
        "app.include_router(router)",
        'if os.environ.get("EXTRA_ROUTES") == "1":\n'
        '    @app.get("/extra")\n    def extra() -> int:\n        return 1\n\n\n'
        "app.include_router(router)",
    )
    main.write_text("import os\n" + gated, encoding="utf-8")
    git(repo, "add", "-A")
    code, out, _ = run_cli(repo)
    assert code == 0
    assert "route_extra: 1 (1 explained)" in out
    env_file = tmp_path / "app.env"
    env_file.write_text("# comment\nEXTRA_ROUTES=1\n", encoding="utf-8")
    for arguments in (("--set", "EXTRA_ROUTES=1"), ("--env-file", str(env_file))):
        code, out, _ = run_cli(repo, *arguments)
        assert code == 0
        assert "3 runtime routes, 3 analyzed" in out


def test_an_app_that_does_not_import_exits_2_with_its_error(repo: Path) -> None:
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(MAIN + '\nraise RuntimeError("settings missing")\n', encoding="utf-8")
    git(repo, "add", "-A")
    code, out, err = run_cli(repo)
    assert (code, out) == (2, "")
    assert "did not import" in err
    assert "settings missing" in err


def test_a_python_that_does_not_exist_exits_2(repo: Path) -> None:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["runtime-check", "--repo-root", str(repo), "--python", str(repo / "no-python")])
    assert code == 2
    assert "no such file" in err.getvalue()


def test_the_command_exits_2_without_a_python_from_the_option_or_the_config(repo: Path) -> None:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["runtime-check", "--repo-root", str(repo)])
    assert (code, out.getvalue()) == (2, "")
    assert "give --python, or set python in [backend.capture]" in err.getvalue()


@pytest.mark.skipif(os.name == "nt", reason="the configured interpreter is a shell script")
def test_the_configured_python_and_env_are_used_without_the_option(repo: Path) -> None:
    config = repo / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8")
    launcher = repo / "py"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    configured = text.replace(
        "\n[frontend]", '\n[backend.capture]\npython = "py"\nenv = { EXTRA_ROUTES = "1" }\n\n[frontend]', 1
    )
    config.write_text(configured, encoding="utf-8")
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(
        "import os\n"
        + MAIN.replace(
            "app.include_router(router)",
            'if os.environ.get("EXTRA_ROUTES") == "1":\n'
            '    @app.get("/extra")\n    def extra() -> int:\n        return 1\n\n\n'
            "app.include_router(router)",
        ),
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["runtime-check", "--repo-root", str(repo)])
    assert code == 0, out.getvalue() + err.getvalue()
    assert "3 runtime routes, 3 analyzed" in out.getvalue()


def test_the_app_is_imported_with_a_clean_environment(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AMBIENT_FLAG", "1")
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(
        "import os\n"
        + MAIN.replace(
            "app.include_router(router)",
            'if os.environ.get("AMBIENT_FLAG") == "1":\n'
            '    @app.get("/ambient")\n    def ambient() -> int:\n        return 1\n\n\n'
            "app.include_router(router)",
        ),
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    code, out, _ = run_cli(repo)
    assert code == 0
    assert "2 runtime routes, 3 analyzed" in out
    assert "    ~ GET /ambient" in out


LEFTOVERS = """\
import subprocess
import tempfile
import threading
import time

threading.Thread(target=time.sleep, args=(3600,)).start()
CHILD = subprocess.Popen(["sleep", "3600"])
SCRATCH = tempfile.TemporaryDirectory()
with open({record!r}, "a") as record:
    record.write(f"{{CHILD.pid}} {{SCRATCH.name}}\\n")
"""


def assert_left_nothing(record: Path) -> None:
    """Every child the app started (one per run, as ``LEFTOVERS`` records) is gone, and so is the
    temporary directory it never removed.
    """
    runs = [line.split(" ", 1) for line in record.read_text(encoding="utf-8").splitlines()]
    assert runs
    for pid, scratch in runs:
        assert not Path(scratch).exists(), f"{scratch} the app created outlived the run"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(int(pid), signal.SIGKILL)
            pytest.fail(f"process {pid} the app started outlived the run")


@pytest.mark.skipif(os.name == "nt", reason="the app starts a POSIX sleep")
def test_a_thread_and_a_child_the_app_leaves_running_neither_delay_the_result_nor_outlive_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "leftovers.txt"
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(LEFTOVERS.format(record=str(record)) + MAIN, encoding="utf-8")
    git(repo, "add", "-A")
    monkeypatch.setattr(runner, "TIMEOUT_S", 120)
    began = time.monotonic()
    code, out, err = run_cli(repo)
    assert time.monotonic() - began < 60
    assert code == 0, out + err
    assert "2 runtime routes, 2 analyzed" in out
    assert_left_nothing(record)


@pytest.mark.skipif(os.name == "nt", reason="the app starts a POSIX sleep")
def test_an_app_that_fails_after_starting_a_thread_and_a_child_reports_its_error_at_once(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "leftovers.txt"
    main = repo / "backend" / "service_backend" / "main.py"
    main.write_text(
        LEFTOVERS.format(record=str(record)) + MAIN + '\nraise RuntimeError("settings missing")\n',
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    monkeypatch.setattr(runner, "TIMEOUT_S", 120)
    began = time.monotonic()
    code, out, err = run_cli(repo)
    assert time.monotonic() - began < 60
    assert (code, out) == (2, "")
    assert "did not import" in err
    assert "settings missing" in err
    assert_left_nothing(record)


def test_without_a_backend_table_there_is_no_app_to_compare(tmp_path: Path) -> None:
    (tmp_path / ".stack-intel").mkdir()
    (tmp_path / ".stack-intel" / "config.toml").write_text(FRONTEND_ONLY_CONFIG, encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["runtime-check", "--repo-root", str(tmp_path), "--python", sys.executable])
    assert (code, out.getvalue()) == (2, "")
    assert err.getvalue() == (
        "runtime-check: .stack-intel/config.toml has no [backend] table; there is no app to compare\n"
    )
