"""``stack-intel capture`` over a checkout whose app uses an installed library
(``library_fixture``), the clean environment the app is imported in, and the
guarantee that nothing but the three commands runs repository code.
"""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
import test_verify
from fixture_repo import BACKEND_ONLY_CONFIG, FRONTEND_ONLY_CONFIG, hermetic_git
from library_fixture import checkout, lock_text
from mcp_fixtures import write
from oracle_group import outlived
from test_runtime_check import LEFTOVERS, assert_left_nothing

from stack_intel import capture, cli, di_map, library_capture, runner, tool_answers, ts_bridge, verify
from stack_intel import server as mcp_server
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile, load_config

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

CAPTURE_FILE = ".stack-intel/library-capture.json"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pytest.importorskip("fastapi")
    hermetic_git(monkeypatch, tmp_path / "home")
    return checkout(tmp_path / "repo", tmp_path / "site")


def run_capture(repo: Path, *args: str, python: str | None = sys.executable) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    option = ["--python", python] if python is not None else []
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["capture", "--repo-root", str(repo), *option, *args])
    return code, out.getvalue(), err.getvalue()


def captured(repo: Path) -> library_capture.LibraryCapture:
    return library_capture.read(repo / CAPTURE_FILE)


def edit_main(repo: Path, old: str, new: str) -> None:
    path = repo / "backend" / "pkg" / "main.py"
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    test_verify.git(repo, "add", "-A")


def test_the_includes_and_dependencies_the_analysis_cannot_see_are_captured(repo: Path) -> None:
    code, out, err = run_capture(repo)
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 3 includes (5 routes), 3 dependencies\n"
    capture = captured(repo)
    assert capture["app"] == "pkg.main:app"
    assert capture["distributions"] == {"extlib": "1.2.3", "fastapi": capture["distributions"]["fastapi"]}
    assert [(i["router"], [(r["method"], r["path"]) for r in i["routes"]]) for i in capture["includes"]] == [
        ("users.get_router(dict)", [("GET", "/me"), ("POST", "/rename")]),
        ("extlib.make_status_router()", [("GET", "/ping"), ("WS", "/live")]),
        ("extlib.make_nested_router()", [("GET", "/v1/inner/item")]),
    ]
    assert [(d.get("binding") or d.get("external"), d.get("bound_to"), d["id"]) for d in capture["dependencies"]] == [
        ("pkg.main:current", "users.current(active=True)", "extlib:Users.current"),
        ("extlib.Settings", None, "extlib:Settings"),
        ("extlib.signed", None, "extlib:signed"),
    ]


def test_a_router_that_is_not_wholly_from_installed_code_stays_a_gap_with_its_reason(repo: Path) -> None:
    code, _, err = run_capture(repo)
    assert code == 0
    assert "include_router at backend/pkg/main.py:28 (extlib.make_mixed_router(own_handler))" in err
    assert "pkg.main:own_handler is defined in the backend package" in err
    assert all("make_mixed_router" not in i["router"] for i in captured(repo)["includes"])


def test_a_route_records_its_handler_location_its_layers_and_its_dependency_trees(repo: Path) -> None:
    run_capture(repo)
    capture = captured(repo)
    by_key = {(i["router"], r["path"]): r for i in capture["includes"] for r in i["routes"]}
    me = by_key["users.get_router(dict)", "/me"]
    assert me["handler_id"] == "extlib:Users.get_router.<locals>.me"
    assert me["location"] == {"dist": "extlib", "file": "extlib/__init__.py", "line": 45}
    assert me["route_deps"] == [{"id": "extlib:audit", "via": "router", "sub": []}]
    assert me["param_deps"] == [{"id": "pkg.deps:get_manager", "param": "user"}]
    rename = by_key["users.get_router(dict)", "/rename"]
    assert [(d["id"], d["via"]) for d in rename["route_deps"]] == [
        ("extlib:audit", "router"),
        ("extlib:count_hits", "route decorator"),
    ]
    live = by_key["extlib.make_status_router()", "/live"]
    assert (live["method"], live["kind"]) == ("WS", "websocket")


def test_a_nested_library_router_keeps_its_prefixes_and_the_layers_of_every_include(repo: Path) -> None:
    run_capture(repo)
    (item,) = (r for i in captured(repo)["includes"] for r in i["routes"] if r["path"].endswith("/item"))
    assert item["path"] == "/v1/inner/item"
    assert [d["id"] for d in item["route_deps"]] == ["extlib:count_hits", "extlib:signed", "extlib:audit"]
    assert {d["via"] for d in item["route_deps"]} == {"router"}


def test_a_library_dependency_has_its_subtree_and_a_package_callable_is_a_leaf(repo: Path) -> None:
    run_capture(repo)
    by_key = {d.get("binding") or d["external"]: d for d in captured(repo)["dependencies"]}
    assert by_key["pkg.main:current"]["sub"] == [
        {"id": "extlib:audit", "param": "token", "sub": []},
        {"id": "pkg.deps:get_manager", "param": "manager"},
    ]
    assert by_key["extlib.signed"]["sub"] == [{"id": "extlib:audit", "param": "audit_value", "sub": []}]
    assert by_key["extlib.Settings"]["sub"] == [{"id": "extlib:audit", "param": "audit_value", "sub": []}]


def test_every_installed_callable_has_a_location_and_a_closure_is_located_at_its_factory(repo: Path) -> None:
    run_capture(repo)
    callables = captured(repo)["callables"]
    assert set(callables) == {
        "extlib:Settings",
        "extlib:Users.current",
        "extlib:audit",
        "extlib:count_hits",
        "extlib:signed",
    }
    assert callables["extlib:Users.current"] == {"dist": "extlib", "file": "extlib/__init__.py", "line": 35}
    assert callables["extlib:Settings"]["line"] == 17


def test_two_includes_of_one_router_text_are_told_apart_by_occurrence(repo: Path) -> None:
    edit_main(
        repo,
        'app.include_router(extlib.make_status_router(), prefix="/status")',
        'app.include_router(extlib.make_status_router(), prefix="/status")\n'
        'app.include_router(extlib.make_status_router(), prefix="/again")',
    )
    code, _, err = run_capture(repo)
    assert code == 0, err
    keys = [(i["router"], i["occurrence"]) for i in captured(repo)["includes"]]
    assert ("extlib.make_status_router()", 1) in keys
    assert ("extlib.make_status_router()", 2) in keys


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            'app.include_router(extlib.make_status_router(), prefix="/status")',
            "if os.environ.get('NEVER'):\n    app.include_router(extlib.make_status_router(), prefix=\"/status\")",
            "the call did not run while the app was imported",
        ),
        (
            'app.include_router(extlib.make_status_router(), prefix="/status")',
            "for part in ('/a', '/b'):\n    app.include_router(extlib.make_status_router(), prefix=part)",
            "the call ran 2 times",
        ),
    ],
)
def test_an_include_that_ran_not_once_stays_a_gap(repo: Path, old: str, new: str, reason: str) -> None:
    edit_main(repo, "import extlib\n", "import os\n\nimport extlib\n")
    edit_main(repo, old, new)
    code, _, err = run_capture(repo)
    assert code == 0, err
    assert reason in err
    assert all(i["router"] != "extlib.make_status_router()" for i in captured(repo)["includes"])


def test_a_second_capture_writes_the_same_bytes_and_check_passes(repo: Path) -> None:
    assert run_capture(repo)[0] == 0
    first = (repo / CAPTURE_FILE).read_bytes()
    assert run_capture(repo)[0] == 0
    assert (repo / CAPTURE_FILE).read_bytes() == first
    code, out, _ = run_capture(repo, "--check")
    assert code == 0
    assert out == f"capture: {CAPTURE_FILE} is up to date (3 includes (5 routes), 3 dependencies)\n"
    assert (repo / CAPTURE_FILE).read_bytes() == first


def bind_security_scheme(repo: Path) -> None:
    """``bearer`` holds an instance of a FastAPI security class, a leaf the analysis knows without a capture."""
    edit_main(
        repo,
        "import extlib\n",
        "import extlib\nfrom fastapi import Security\nfrom fastapi.security import HTTPBearer\n",
    )
    edit_main(
        repo,
        'app.include_router(extlib.make_status_router(), prefix="/status")',
        'bearer = HTTPBearer(auto_error=False)\n\n\n@app.get("/token")\ndef token(credentials=Security(bearer)):\n'
        '    return credentials\n\n\napp.include_router(extlib.make_status_router(), prefix="/status")',
    )


def test_a_security_scheme_binding_is_captured_as_before_and_agrees_with_the_known_leaf(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    """The entry is the one releases that did not know the leaf wrote, so a file they made stays
    current for ``--check`` and ``--if-stale``; applied, it gives the id the analysis knows.
    """
    bind_security_scheme(repo)
    assert run_capture(repo)[0] == 0
    before = (repo / CAPTURE_FILE).read_bytes()
    assert {
        "binding": "pkg.main:bearer",
        "bound_to": "HTTPBearer(auto_error=False)",
        "id": "fastapi.security.http:HTTPBearer()",
        "sub": [],
    } in captured(repo)["dependencies"]
    assert run_capture(repo, "--check")[0] == 0
    oracle_calls.clear()
    code, out, err = run_capture(repo, "--if-stale", python=None)
    assert (code, out, err) == (0, f"capture: {CAPTURE_FILE} is up to date (static check)\n", "")
    assert oracle_calls == []
    assert (repo / CAPTURE_FILE).read_bytes() == before

    di = di_map.compute(repo, load_config(repo).require_backend())
    entry = di["dependency_functions"]["pkg.main:bearer"]
    assert (entry["runtime_id"], entry["sub_deps"], entry["library"]["dist"]) == (
        "fastapi.security.http:HTTPBearer()",
        [],
        "fastapi",
    )
    assert [lim for lim in di["analysis_limitations"] if "bearer" in lim["message"]] == []


def test_check_writes_nothing_and_exits_1_when_there_is_no_file(repo: Path) -> None:
    code, out, err = run_capture(repo, "--check")
    assert code == 1
    assert "library-capture.json does not exist" in out
    assert "run stack-intel capture" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_check_exits_1_and_names_the_entry_that_changed(repo: Path, tmp_path: Path) -> None:
    run_capture(repo)
    library = tmp_path / "site" / "extlib" / "__init__.py"
    library.write_text(library.read_text(encoding="utf-8").replace('"/ping"', '"/pong"'), encoding="utf-8")
    before = (repo / CAPTURE_FILE).read_bytes()
    code, out, _ = run_capture(repo, "--check")
    assert code == 1
    assert "include backend/pkg/main.py extlib.make_status_router() #1: changed" in out
    assert (repo / CAPTURE_FILE).read_bytes() == before


def test_check_exits_1_for_a_committed_file_that_is_not_a_capture(repo: Path) -> None:
    write(repo / CAPTURE_FILE, "{}\n")
    code, out, _ = run_capture(repo, "--check")
    assert code == 1
    assert "the committed file is not valid" in out


def test_check_exits_2_when_the_app_cannot_be_run(repo: Path) -> None:
    run_capture(repo)
    code, out, err = run_capture(repo, "--check", python=str(repo / "no-python"))
    assert (code, out) == (2, "")
    assert "no such file" in err


@pytest.mark.parametrize(
    ("app", "extra", "named"),
    [
        ("pkg.main:create_app()", None, ["pkg/main.py: ", "create_app()", "Fix: "]),
        ("pkg.main:app", "def (\n", ["pkg/broken.py"]),
    ],
    ids=["factory", "unparsable"],
)
def test_an_incomplete_analysis_names_each_cause(repo: Path, app: str, extra: str | None, named: list[str]) -> None:
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("pkg.main:app", app), encoding="utf-8")
    # Never run: the analysis refuses first.
    write(repo / "backend" / ".venv" / "bin" / "python", "")
    if extra is not None:
        write(repo / "backend" / "pkg" / "broken.py", extra)
    test_verify.git(repo, "add", "-A")
    code, _, err = run_capture(repo)
    outcome = verify.run_check(
        verify.Check("library-capture", verify.check_library_capture, ("backend.capture",)),
        verify.Subject(AnalysisRuntime(repo, ConfigFile.locate(repo), [])),
    )
    assert (code, outcome.status) == (2, "error")
    for text in named:
        assert text in err
        assert text in outcome.detail
    assert err.count("pkg/broken.py") <= 1


def test_each_line_of_a_capture_error_is_escaped(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object, **__: object) -> None:
        raise capture.CaptureError("the app printed:\n::error::planted")

    monkeypatch.setattr(capture, "_analyze", fail)
    code, _, err = run_capture(repo)
    assert code == 2
    assert "planted" in err
    assert not any(line.startswith("::") for line in err.splitlines())


PASS_THROUGH = """

def passthrough(dep=None):
    return dep
"""

MINE = """mine = extlib.passthrough({argument})


@app.get("/mine")
def mine_route(value=Depends(mine)):
    return value


"""


@pytest.fixture
def oracle_calls(monkeypatch: pytest.MonkeyPatch) -> list[Sequence[str]]:
    """The arguments of each start of the app."""
    calls: list[Sequence[str]] = []
    original = runner.run_oracle

    def spy(
        python: Path, arguments: Sequence[str], env: Mapping[str, str], *, request: object | None = None
    ) -> dict[str, object]:
        calls.append(arguments)
        return original(python, arguments, env, request=request)

    monkeypatch.setattr(runner, "run_oracle", spy)
    return calls


def bind_unfilled_dependency(repo: Path, argument: str) -> None:
    """``mine`` is bound to a call of installed code that returns a callable of the backend package, which stays a
    gap.
    """
    library = repo.parent / "site" / "extlib" / "__init__.py"
    if "passthrough" not in library.read_text(encoding="utf-8"):
        library.write_text(library.read_text(encoding="utf-8") + PASS_THROUGH, encoding="utf-8")
    path = repo / "backend" / "pkg" / "main.py"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            "app.include_router(users.get_router",
            MINE.format(argument=argument) + "app.include_router(users.get_router",
            1,
        )
        if "mine = " not in text
        else text.replace("extlib.passthrough(get_manager)", f"extlib.passthrough({argument})"),
        encoding="utf-8",
    )
    test_verify.git(repo, "add", "-A")


def test_a_fresh_capture_is_not_refreshed_and_the_app_is_not_started(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    assert run_capture(repo)[0] == 0
    before = (repo / CAPTURE_FILE).read_bytes()
    oracle_calls.clear()
    code, out, err = run_capture(repo, "--if-stale", python=None)
    assert (code, out, err) == (0, f"capture: {CAPTURE_FILE} is up to date (static check)\n", "")
    assert oracle_calls == []
    assert (repo / CAPTURE_FILE).read_bytes() == before


def test_the_gaps_a_capture_could_not_fill_are_recorded_by_identity_and_their_reasons_are_printed(repo: Path) -> None:
    bind_unfilled_dependency(repo, "get_manager")
    code, _, err = run_capture(repo)
    assert code == 0
    assert "pkg.main:own_handler is defined in the backend package" in err
    assert "it is pkg.deps:get_manager, a callable of the package" in err
    assert captured(repo)["unfilled"] == {
        "includes": [
            {"file": "backend/pkg/main.py", "router": "extlib.make_mixed_router(own_handler)", "occurrence": 1}
        ],
        "dependencies": [{"binding": "pkg.main:mine", "bound_to": "extlib.passthrough(get_manager)"}],
    }
    first = (repo / CAPTURE_FILE).read_bytes()
    assert b"defined in the backend package" not in first
    assert b"reason" not in first
    assert run_capture(repo)[0] == 0
    assert (repo / CAPTURE_FILE).read_bytes() == first
    assert run_capture(repo, "--check")[0] == 0


def test_a_gap_that_was_attempted_and_not_filled_does_not_start_the_app_again(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    bind_unfilled_dependency(repo, "get_manager")
    assert run_capture(repo)[0] == 0
    oracle_calls.clear()
    code, out, _ = run_capture(repo, "--if-stale", python=None)
    assert (code, out) == (0, f"capture: {CAPTURE_FILE} is up to date (static check)\n")
    assert oracle_calls == []


def test_the_capture_file_does_not_depend_on_the_machine_that_made_it(repo: Path, tmp_path: Path) -> None:
    """The reason the app gives for a gap can hold a path, so only the gap's identity is kept."""
    bind_unfilled_dependency(repo, "get_manager")
    assert run_capture(repo)[0] == 0
    assert str(tmp_path) not in (repo / CAPTURE_FILE).read_text(encoding="utf-8")


def test_a_capture_file_without_the_unfilled_key_is_refreshed_once(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    assert run_capture(repo)[0] == 0
    current = (repo / CAPTURE_FILE).read_bytes()
    older = {key: value for key, value in json.loads(current).items() if key != "unfilled"}
    (repo / CAPTURE_FILE).write_text(json.dumps(older), encoding="utf-8")
    oracle_calls.clear()
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 3 includes (5 routes), 3 dependencies\n"
    assert "include_router extlib.make_mixed_router(own_handler) #1 at backend/pkg/main.py has no entry" in err
    assert len(oracle_calls) == 1
    assert (repo / CAPTURE_FILE).read_bytes() == current
    oracle_calls.clear()
    assert run_capture(repo, "--if-stale")[1] == f"capture: {CAPTURE_FILE} is up to date (static check)\n"
    assert oracle_calls == []


def test_a_missing_capture_file_is_written_even_when_there_is_nothing_to_capture(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    write(repo / "backend" / "pkg" / "main.py", "from fastapi import FastAPI\n\napp = FastAPI()\n")
    test_verify.git(repo, "add", "-A")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 0 includes (0 routes), 0 dependencies\n"
    assert f"{CAPTURE_FILE} does not exist" in err
    assert len(oracle_calls) == 1
    oracle_calls.clear()
    assert run_capture(repo, "--if-stale")[1] == f"capture: {CAPTURE_FILE} is up to date (static check)\n"
    assert oracle_calls == []
    assert run_capture(repo, "--check")[0] == 0


def test_an_entry_the_analysis_does_not_apply_is_recorded_as_unfilled_and_not_captured_again(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    """A package function that returns a closure it defines is not read from source, so what the
    app shows beneath it cannot be applied.
    """
    deps = repo / "backend" / "pkg" / "deps.py"
    deps.write_text(
        deps.read_text(encoding="utf-8")
        + "\n\ndef make_manager():\n    def manager():\n        return 1\n\n    return manager\n",
        encoding="utf-8",
    )
    edit_main(repo, "from pkg.deps import get_manager", "from pkg.deps import get_manager, make_manager")
    edit_main(
        repo,
        "app.include_router(users.get_router",
        "closed = extlib.Users(make_manager()).current()\n\n\n"
        '@app.get("/closed")\ndef closed_route(value=Depends(closed)):\n    return value\n\n\n'
        "app.include_router(users.get_router",
    )
    code, _, err = run_capture(repo)
    assert code == 0, err
    assert "dependency pkg.main:closed (= extlib.Users(make_manager()).current()): the analysis cannot apply" in err
    capture = captured(repo)
    assert {"binding": "pkg.main:closed", "bound_to": "extlib.Users(make_manager()).current()"} in capture["unfilled"][
        "dependencies"
    ]
    assert all(d.get("binding") != "pkg.main:closed" for d in capture["dependencies"])
    oracle_calls.clear()
    code, out, _ = run_capture(repo, "--if-stale", python=None)
    assert (code, out) == (0, f"capture: {CAPTURE_FILE} is up to date (static check)\n")
    assert oracle_calls == []
    assert run_capture(repo, "--check")[0] == 0


def test_a_recorded_include_that_is_still_a_gap_with_the_record_applied_moves_to_the_unfilled_ones() -> None:
    """The analysis applies a captured router only to an include whose router it cannot resolve at all;
    an include it reports as ambiguous (some routers resolved) stays a gap whatever the app showed.
    """
    site = library_capture.IncludeSite(line=7, end_line=7, router="chosen", occurrence=1)
    recorded = capture._Recorded()
    recorded.includes.append({"file": "backend/pkg/main.py", "router": "chosen", "occurrence": 1, "routes": []})
    recorded.includes.append({"file": "backend/pkg/main.py", "router": "other", "occurrence": 1, "routes": []})
    left = capture.Gaps((capture.IncludeGap("backend/pkg/main.py", site),), (), ())
    assert recorded.move_unapplied(left)
    assert [i["router"] for i in recorded.includes] == ["other"]
    assert recorded.unfilled_includes == [{"file": "backend/pkg/main.py", "router": "chosen", "occurrence": 1}]
    assert not recorded.move_unapplied(left)


def test_a_chain_of_bindings_each_visible_only_through_the_one_before_is_captured_whatever_its_depth(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    depth = 6
    lines = ["def g6():\n    return 6\n", "b6 = extlib.Users(g6).current()\n"]
    for k in range(depth - 1, 0, -1):
        lines.append(f"def g{k}(value=Depends(b{k + 1})):\n    return value\n")
        lines.append(f"b{k} = extlib.Users(g{k}).current()\n")
    lines.append('@app.get("/chain")\ndef chain(value=Depends(b1)):\n    return value\n')
    edit_main(
        repo, "app.include_router(users.get_router", "\n\n".join(lines) + "\n\napp.include_router(users.get_router"
    )
    code, _, err = run_capture(repo)
    assert code == 0, err
    bindings = {d["binding"] for d in captured(repo)["dependencies"] if "binding" in d}
    assert {f"pkg.main:b{k}" for k in range(1, depth + 1)} <= bindings
    assert len(oracle_calls) >= depth
    oracle_calls.clear()
    assert run_capture(repo, "--if-stale")[1] == f"capture: {CAPTURE_FILE} is up to date (static check)\n"
    assert oracle_calls == []


def test_a_distribution_version_that_differs_from_the_lock_is_refreshed(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    assert run_capture(repo)[0] == 0
    current = (repo / CAPTURE_FILE).read_bytes()
    drifted = json.loads(current)
    drifted["distributions"]["extlib"] = "1.2.2"
    (repo / CAPTURE_FILE).write_text(library_capture.dumps(library_capture.from_json(drifted)), encoding="utf-8")
    oracle_calls.clear()
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith(f"capture: wrote {CAPTURE_FILE}")
    assert "extlib was captured at 1.2.2 but backend/uv.lock locks 1.2.3" in err
    assert len(oracle_calls) == 1
    assert (repo / CAPTURE_FILE).read_bytes() == current


def test_a_new_include_of_installed_code_is_refreshed(repo: Path, oracle_calls: list[Sequence[str]]) -> None:
    assert run_capture(repo)[0] == 0
    edit_main(
        repo,
        'app.include_router(extlib.make_status_router(), prefix="/status")',
        'app.include_router(extlib.make_status_router(), prefix="/status")\n'
        'app.include_router(extlib.make_status_router(), prefix="/again")',
    )
    oracle_calls.clear()
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert "include_router extlib.make_status_router() #2 at backend/pkg/main.py has no entry" in err
    assert len(oracle_calls) == 1
    assert ("extlib.make_status_router()", 2) in [(i["router"], i["occurrence"]) for i in captured(repo)["includes"]]
    oracle_calls.clear()
    assert run_capture(repo, "--if-stale")[0] == 0
    assert oracle_calls == []


def test_a_new_dependency_binding_of_installed_code_is_refreshed(repo: Path, oracle_calls: list[Sequence[str]]) -> None:
    assert run_capture(repo)[0] == 0
    bind_unfilled_dependency(repo, "get_manager")
    oracle_calls.clear()
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert "dependency pkg.main:mine (= extlib.passthrough(get_manager)) has no entry" in err
    assert len(oracle_calls) == 1
    assert [d["binding"] for d in captured(repo)["unfilled"]["dependencies"]] == ["pkg.main:mine"]


def test_an_unfilled_binding_whose_expression_changed_counts_as_not_attempted(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    bind_unfilled_dependency(repo, "get_manager")
    assert run_capture(repo)[0] == 0
    bind_unfilled_dependency(repo, "dep=get_manager")
    oracle_calls.clear()
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert "dependency pkg.main:mine (= extlib.passthrough(dep=get_manager)) has no entry" in err
    assert "dependency pkg.main:mine (= extlib.passthrough(get_manager)) is recorded as not captured" in err
    assert len(oracle_calls) == 1
    (unfilled,) = captured(repo)["unfilled"]["dependencies"]
    assert unfilled["bound_to"] == "extlib.passthrough(dep=get_manager)"


def test_an_unfilled_record_that_matches_no_gap_any_more_is_refreshed_away(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    assert run_capture(repo)[0] == 0
    edit_main(repo, 'app.include_router(extlib.make_mixed_router(own_handler), prefix="/mixed")\n', "")
    oracle_calls.clear()
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert "is recorded as not captured but is no longer a gap" in err
    assert len(oracle_calls) == 1
    assert "unfilled" not in captured(repo)


@pytest.mark.parametrize("text", [None, "{}\n", "not json"], ids=["missing", "not a capture", "not json"])
def test_a_missing_or_malformed_capture_file_is_written(
    repo: Path, oracle_calls: list[Sequence[str]], text: str | None
) -> None:
    assert run_capture(repo)[0] == 0
    current = (repo / CAPTURE_FILE).read_bytes()
    if text is None:
        (repo / CAPTURE_FILE).unlink()
    else:
        (repo / CAPTURE_FILE).write_text(text, encoding="utf-8")
    oracle_calls.clear()
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert out.startswith(f"capture: wrote {CAPTURE_FILE}")
    assert len(oracle_calls) == 1
    assert (repo / CAPTURE_FILE).read_bytes() == current


def test_a_capture_for_another_app_is_refreshed(repo: Path, oracle_calls: list[Sequence[str]]) -> None:
    assert run_capture(repo)[0] == 0
    current = (repo / CAPTURE_FILE).read_bytes()
    other = {**json.loads(current), "app": "pkg.other:app"}
    (repo / CAPTURE_FILE).write_text(json.dumps(other), encoding="utf-8")
    oracle_calls.clear()
    code, _, err = run_capture(repo, "--if-stale")
    assert code == 0, err
    assert "it was made for app pkg.other:app, not pkg.main:app" in err
    assert len(oracle_calls) == 1
    assert (repo / CAPTURE_FILE).read_bytes() == current


def test_a_stale_capture_is_refused_like_a_plain_capture_when_the_environment_differs_from_the_lock(
    repo: Path, oracle_calls: list[Sequence[str]]
) -> None:
    assert run_capture(repo)[0] == 0
    before = (repo / CAPTURE_FILE).read_bytes()
    (repo / "backend" / "uv.lock").write_text(lock_text(extlib="1.2.0"), encoding="utf-8")
    oracle_calls.clear()
    code, out, err = run_capture(repo, "--if-stale")
    assert (code, out) == (2, "")
    assert "extlib 1.2.3 is installed but backend/uv.lock locks 1.2.0" in err
    assert len(oracle_calls) == 1
    assert (repo / CAPTURE_FILE).read_bytes() == before


def test_if_stale_without_the_config_table_says_so_and_exits_0(repo: Path, oracle_calls: list[Sequence[str]]) -> None:
    config = repo / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text[: text.index("[backend.capture]")] + text[text.index("[frontend]") :], encoding="utf-8")
    code, out, err = run_capture(repo, "--if-stale")
    assert (code, out) == (0, "")
    assert "has no [backend.capture] table; nothing to refresh" in err
    assert oracle_calls == []
    assert not (repo / CAPTURE_FILE).exists()


def test_if_stale_and_check_exclude_each_other(repo: Path) -> None:
    err = io.StringIO()
    with redirect_stderr(err), pytest.raises(SystemExit) as raised:
        cli.main(["capture", "--repo-root", str(repo), "--if-stale", "--check"])
    assert raised.value.code == 2
    assert "argument --check: not allowed with argument --if-stale" in err.getvalue()


def test_an_environment_that_differs_from_the_lock_is_refused_and_nothing_is_written(
    repo: Path,
) -> None:
    (repo / "backend" / "uv.lock").write_text(lock_text(fastapi="0.141.1", extlib="1.2.0"), encoding="utf-8")
    code, out, err = run_capture(repo)
    assert (code, out) == (2, "")
    assert "fastapi " in err
    assert "is installed but backend/uv.lock locks 0.141.1" in err
    assert "extlib 1.2.3 is installed but backend/uv.lock locks 1.2.0" in err
    assert "`uv sync --locked` in backend" in err
    assert not (repo / CAPTURE_FILE).exists()
    assert run_capture(repo, "--check")[0] == 2


def test_a_distribution_the_lock_does_not_name_is_refused(repo: Path) -> None:
    (repo / "backend" / "uv.lock").write_text(
        lock_text().replace('name = "extlib"', 'name = "other"'), encoding="utf-8"
    )
    code, _, err = run_capture(repo)
    assert code == 2
    assert "package 'extlib' not found" in err


def test_an_app_that_does_not_import_exits_2_with_its_error(repo: Path) -> None:
    edit_main(repo, "app = FastAPI()", 'app = FastAPI()\nraise RuntimeError("settings missing")')
    code, out, err = run_capture(repo)
    assert (code, out) == (2, "")
    assert "did not import" in err
    assert "settings missing" in err


def test_capture_needs_the_config_table(repo: Path) -> None:
    config = repo / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text[: text.index("[backend.capture]")] + text[text.index("[frontend]") :], encoding="utf-8")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "needs a [backend.capture] table" in err


def test_the_configured_python_is_used_without_the_option_and_must_exist(repo: Path) -> None:
    code, _, err = run_capture(repo, python=None)
    assert code == 2
    assert "[backend.capture] python backend/.venv/bin/python: no such file" in err


def test_the_lock_is_required_to_check_versions(repo: Path) -> None:
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace('lock = "backend/uv.lock"\n', ""), encoding="utf-8")
    code, _, err = run_capture(repo)
    assert code == 2
    assert "[backend] lock is not set" in err
    assert "Fix: set lock in [backend] to the uv.lock the capture interpreter is synced from" in err


def test_the_app_is_imported_with_the_configured_variables_and_none_of_the_parents(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMBIENT_SECRET", "leaks")
    edit_main(
        repo,
        "app = FastAPI()",
        "import os\n\nassert 'AMBIENT_SECRET' not in os.environ, 'the parent environment leaked'\n"
        "assert os.environ['SYNTHETIC'] == '1'\napp = FastAPI()",
    )
    code, _, err = run_capture(repo)
    assert code == 0, err


def test_the_clean_environment_keeps_only_the_inherited_names_the_run_temp_dir_and_the_configured_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (*runner.INHERITED_ENV, *runner.TEMP_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("TMPDIR", "/ambient-tmp")
    monkeypatch.setenv("TOKEN", "secret")
    temp = {"TMPDIR": "/run/tmp", "TMP": "/run/tmp", "TEMP": "/run/tmp"}
    assert runner.clean_environment({"KEY": "v", "LANG": "en"}, Path("/run/tmp")) == {
        "PATH": "/bin",
        "LANG": "en",
        **temp,
        "KEY": "v",
    }


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="the fake interpreter is a shell script")
def test_a_timeout_kills_the_whole_process_group_so_a_child_holding_the_pipe_cannot_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "oracle.pids"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\nsleep 30 &\necho $$ $! > {pid_file}\nsleep 30\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(runner, "TIMEOUT_S", 1)
    began = time.monotonic()
    with pytest.raises(runner.OracleRunError, match="TimeoutExpired"):
        runner.run_oracle(fake, [], {})
    took = time.monotonic() - began
    group, child = map(int, pid_file.read_text(encoding="utf-8").split())
    assert not outlived(group, child), "the child that held the pipe outlived the timeout"
    assert took < 10


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="the fake interpreter is a shell script")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_signal_that_ends_the_caller_kills_the_oracle_group_first(tmp_path: Path, signum: int) -> None:
    pid_file = tmp_path / "oracle.pids"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $$ $! > {pid_file}\nsleep 60\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    temp = tmp_path / "temp"
    temp.mkdir()
    caller = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path\nfrom stack_intel import runner\n"
                f"runner.run_oracle(Path({str(fake)!r}), [], {{}})\n"
            ),
        ],
        env={**os.environ, "TMPDIR": str(temp)},
    )
    deadline = time.monotonic() + 20
    while not (pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()):
        assert time.monotonic() < deadline, "the oracle did not start"
        time.sleep(0.05)
    group, child = map(int, pid_file.read_text(encoding="utf-8").split())
    caller.send_signal(signum)
    returncode = caller.wait(timeout=20)
    survived = outlived(group, child)
    assert returncode == -signum
    assert not survived, "the oracle's process group outlived the caller"
    assert list(temp.iterdir()) == [], "the oracle's temporary directory was left behind"


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="the fake interpreter is a shell script")
def test_a_signal_the_caller_ignores_leaves_the_oracle_running(tmp_path: Path) -> None:
    pid_file, go = tmp_path / "oracle.pid", tmp_path / "go"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nwhile [ ! -f {go} ]; do sleep 0.05; done\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    under_nohup = (
        "import signal\nfrom pathlib import Path\nfrom stack_intel import runner\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        f"runner.run_oracle(Path({str(fake)!r}), [], {{}})\n"
    )
    caller = subprocess.Popen([sys.executable, "-c", under_nohup], stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while not (pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()):
        assert time.monotonic() < deadline, "the oracle did not start"
        time.sleep(0.05)
    caller.send_signal(signal.SIGHUP)
    time.sleep(0.5)
    try:
        assert caller.poll() is None
        os.kill(int(pid_file.read_text(encoding="utf-8")), 0)
    finally:
        go.touch()
    assert caller.wait(timeout=20) != -signal.SIGHUP


@pytest.mark.skipif(os.name == "nt", reason="the app starts a POSIX sleep")
def test_a_thread_and_a_child_the_app_leaves_running_neither_delay_the_capture_nor_outlive_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "leftovers.txt"
    main = repo / "backend" / "pkg" / "main.py"
    main.write_text(LEFTOVERS.format(record=str(record)) + main.read_text(encoding="utf-8"), encoding="utf-8")
    test_verify.git(repo, "add", "-A")
    monkeypatch.setattr(runner, "TIMEOUT_S", 120)
    began = time.monotonic()
    code, out, err = run_capture(repo)
    assert time.monotonic() - began < 60
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 3 includes (5 routes), 3 dependencies\n"
    assert_left_nothing(record)


NEVER_IMPORTED_BY_THE_SERVER = (
    "stack_intel.runner",
    "stack_intel.capture",
    "stack_intel.verify",
    "stack_intel.runtime_check",
)


def test_importing_the_mcp_server_never_imports_a_module_that_starts_the_app() -> None:
    probe = (
        "import sys, stack_intel.server\n"
        f"print([name for name in {NEVER_IMPORTED_BY_THE_SERVER!r} if name in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


MARKER_CONFIG_TABLE = '\n[backend.capture]\npython = "bin/python"\n'


@pytest.fixture
def marker_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    """A checkout whose configured interpreter is a script that leaves a marker file when it starts."""
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    root = test_verify.checkout(tmp_path / "repo")
    config = root / ".stack-intel" / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("\n[frontend]", MARKER_CONFIG_TABLE + "\n[frontend]", 1), encoding="utf-8")
    script = root / "bin" / "python"
    script.parent.mkdir()
    script.write_text('#!/bin/sh\ntouch "$(dirname "$0")/started"\nexit 1\n', encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    test_verify.git(root, "add", "-A")
    return root


def started(root: Path) -> bool:
    return (root / "bin" / "started").exists()


def run_quietly(*argv: str) -> int:
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return cli.main(list(argv))


@pytest.mark.skipif(os.name == "nt", reason="the marker interpreter is a shell script")
def test_the_marker_interpreter_shows_when_the_app_is_started(marker_repo: Path) -> None:
    assert not started(marker_repo)
    assert run_capture(marker_repo, python=None)[0] == 2
    assert started(marker_repo)


@pytest.mark.skipif(os.name == "nt", reason="the marker interpreter is a shell script")
@pytest.mark.parametrize(
    "argv",
    [
        ["config-check"],
        ["dump", "di"],
        ["dump", "routes"],
        ["dump", "symbols", "Items"],
        ["doc-check"],
        ["summary"],
        ["verify", *(c.name for c in verify.CHECKS if c.name != "library-capture")],
    ],
    ids=lambda argv: " ".join(argv[:3]),
)
def test_no_other_command_starts_the_interpreter(marker_repo: Path, argv: list[str]) -> None:
    assert run_quietly(*argv, "--repo-root", str(marker_repo)) == 0
    assert not started(marker_repo)


@pytest.mark.skipif(os.name == "nt", reason="the marker interpreter is a shell script")
def test_only_the_library_capture_check_of_verify_starts_the_interpreter(marker_repo: Path) -> None:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        code = cli.main(["verify", "library-capture", "--repo-root", str(marker_repo)])
    assert code == 2
    assert started(marker_repo)
    assert "ERROR   library-capture" in out.getvalue()
    assert "the app did not import" in out.getvalue()


@pytest.mark.skipif(os.name == "nt", reason="the marker interpreter is a shell script")
def test_reading_the_capture_file_never_starts_the_interpreter(marker_repo: Path) -> None:
    write(marker_repo / CAPTURE_FILE, "{}\n")
    test_verify.git(marker_repo, "add", "-A")
    assert run_quietly("dump", "di", "--repo-root", str(marker_repo)) == 2
    assert not started(marker_repo)


@pytest.mark.skipif(os.name == "nt", reason="the marker interpreter is a shell script")
def test_no_mcp_tool_starts_the_interpreter(marker_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = AnalysisRuntime(marker_repo, ConfigFile.locate(marker_repo), [])
    monkeypatch.setattr(tool_answers, "runtime", runtime)
    assert "Route matching summary:" in mcp_server.route_match()
    assert mcp_server.route_match(path="/api/items")
    assert mcp_server.di_deps(path="/api/items")
    assert mcp_server.status(load_counts=True)
    assert not started(marker_repo)


@pytest.mark.parametrize(
    ("args", "code", "reason"),
    [
        ((), 2, "there is no app to capture"),
        (("--check",), 2, "there is no app to capture"),
        (("--if-stale",), 0, "nothing to refresh"),
    ],
)
def test_without_a_backend_table_only_the_refresh_hook_passes(
    tmp_path: Path, args: tuple[str, ...], code: int, reason: str
) -> None:
    write(tmp_path / ".stack-intel" / "config.toml", FRONTEND_ONLY_CONFIG)
    assert run_capture(tmp_path, *args) == (
        code,
        "",
        f"capture: .stack-intel/config.toml has no [backend] table; {reason}\n",
    )


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [
        (("--if-stale",), 0, " has no [backend.capture] table; nothing to refresh"),
        ((), 2, ": needs a [backend.capture] table with python = ..."),
    ],
)
def test_without_a_capture_table_the_config_is_named_as_displayed(
    tmp_path: Path, args: tuple[str, ...], code: int, message: str
) -> None:
    write(tmp_path / ".stack-intel" / "config.toml", BACKEND_ONLY_CONFIG)
    assert run_capture(tmp_path, *args) == (code, "", f"capture: .stack-intel/config.toml{message}\n")


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_check_never_reads_a_capture_file_symlinked_out_of_the_repository(tmp_path: Path) -> None:
    made = library_capture.from_json(
        {"format": 1, "app": "pkg.main:app", "distributions": {}, "includes": [], "dependencies": [], "callables": {}}
    )
    write(tmp_path / "outside.json", library_capture.dumps(made))
    repo = tmp_path / "repo"
    (repo / ".stack-intel").mkdir(parents=True)
    (repo / ".stack-intel" / "library-capture.json").symlink_to(tmp_path / "outside.json")
    with pytest.raises(capture.CaptureError, match="symlink points outside the repository"):
        capture.compare(repo / ".stack-intel" / "library-capture.json", made, repo)
