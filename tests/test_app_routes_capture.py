"""The captured route table of an app the static analysis cannot assemble (``[backend] source = "capture"``).

The fixture app is built by a factory that hands the repository's router to an
installed "library" (``fakehost``, a distribution in a ``site`` directory with
``.dist-info`` metadata) whose ``build_app`` builds the FastAPI app and adds
routes of its own. Static analysis reads it as ``unresolved_app``.
"""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest
import test_verify
from fixture_repo import hermetic_git

from stack_intel import app_routes, cli, library_capture, runner
from stack_intel import server as mcp_server
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

CAPTURE_FILE = ".stack-intel/library-capture.json"
FAKEHOST_VERSION = "2.0.0"

FAKEHOST = """\
from fastapi import APIRouter, FastAPI


def list_jobs():
    return []


def get_run(job_id: str, run_id: str):
    return {}


class AppHost:
    def __init__(self, routers):
        self.routers = routers

    def build_app(self):
        app = FastAPI()
        router = APIRouter()
        router.add_api_route("/jobs", list_jobs, methods=["GET"])
        router.add_api_route("/jobs/{job_id}/runs/{run_id}", get_run, methods=["GET"])
        app.include_router(router)
        for extra in self.routers:
            app.include_router(extra)
        return app
"""

API = """\
from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/items")
def list_items():
    return []


@router.delete("/items/{item_id}")
def delete_item(item_id: int):
    return None
"""

SERVER = """\
import fakehost

from pkg.api import router


def create_app():
    return fakehost.AppHost([router]).build_app()
"""

CONFIG = """\
[backend]
root = "backend"
package = "pkg"
app = "pkg.server:create_app()"
lock = "backend/uv.lock"
source = "capture"

[backend.capture]
python = "backend/.venv/bin/python"
env = {{ PYTHONPATH = {site}, APP_OFFLINE = "1" }}

[docs]
scope = ["docs/**/*.md"]
"""

GUIDE = """\
# Guide

- `GET /jobs/{job_id}/runs/{run_id}` returns one run.
- `GET /api/items` lists the items.
- `DELETE /api/items/{item_id}` deletes one.
"""


def interpreter_version() -> str:
    return app_routes.interpreter_version(Path(sys.executable))


def write_site(site: Path) -> None:
    (site / "fakehost").mkdir(parents=True, exist_ok=True)
    (site / "fakehost" / "__init__.py").write_text(FAKEHOST, encoding="utf-8")
    info = site / f"fakehost-{FAKEHOST_VERSION}.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: fakehost\nVersion: {FAKEHOST_VERSION}\n", encoding="utf-8"
    )
    (info / "top_level.txt").write_text("fakehost\n", encoding="utf-8")


def lock_text() -> str:
    import importlib.metadata

    fastapi = importlib.metadata.version("fastapi")
    return f'[[package]]\nname = "fastapi"\nversion = "{fastapi}"\n\n[[package]]\nname = "fakehost"\nversion = "{FAKEHOST_VERSION}"\n'


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pytest.importorskip("fastapi")
    hermetic_git(monkeypatch, tmp_path / "home")
    site = tmp_path / "site"
    write_site(site)
    root = tmp_path / "repo"
    files = {
        ".gitignore": ".venv/\n",
        ".stack-intel/config.toml": CONFIG.format(site=json.dumps(str(site))),
        "backend/pkg/__init__.py": "",
        "backend/pkg/api.py": API,
        "backend/pkg/server.py": SERVER,
        "backend/uv.lock": lock_text(),
        # The configured interpreter's version, as a virtual environment records it; the tests run the
        # capture with --python and this one's version, so the table is fresh for it.
        "backend/.venv/pyvenv.cfg": f"version_info = {interpreter_version()}\n",
        "docs/guide.md": GUIDE,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    test_verify.git(root, "init", "-q")
    test_verify.git(root, "add", "-A")
    return root


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def run_capture(repo: Path, *args: str) -> tuple[int, str, str]:
    return run_cli("capture", "--repo-root", str(repo), "--python", sys.executable, *args)


def captured(repo: Path) -> library_capture.AppRoutes:
    return library_capture.read(repo / CAPTURE_FILE)["app_routes"]


def capture_and_commit(repo: Path) -> None:
    code, _, err = run_capture(repo)
    assert code == 0, err
    test_verify.git(repo, "add", "-A")


def route_verdicts(repo: Path) -> dict[str, tuple[str, str | None]]:
    report = AnalysisRuntime(repo, ConfigFile.locate(repo), []).get_doc_report().report
    return {
        ref.text: (ref.status, ref.detail) for ref in report.docs["docs/guide.md"].references if ref.kind == "route"
    }


def write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text, encoding="utf-8")


# ── What is captured ─────────────────────────────────────────────────────


def test_capture_writes_the_route_table_of_an_app_a_factory_builds_through_a_library(repo: Path) -> None:
    code, out, err = run_capture(repo)
    assert code == 0, err
    assert out == f"capture: wrote {CAPTURE_FILE}: 4 routes (2 with a handler outside the repository)\n"
    capture = library_capture.read(repo / CAPTURE_FILE)
    assert capture["distributions"] == {"fakehost": FAKEHOST_VERSION, "fastapi": capture["distributions"]["fastapi"]}
    table = capture["app_routes"]
    assert [(r["method"], r["path"], r["handler"], r["file"], r["line"]) for r in table["routes"]] == [
        ("GET", "/jobs", "fakehost:list_jobs", None, None),
        ("GET", "/jobs/{job_id}/runs/{run_id}", "fakehost:get_run", None, None),
        ("GET", "/api/items", "pkg.api:list_items", "backend/pkg/api.py", 7),
        ("DELETE", "/api/items/{item_id}", "pkg.api:delete_item", "backend/pkg/api.py", 12),
    ]
    assert table["routes"][1]["library"] == {"dist": "fakehost", "file": "fakehost/__init__.py", "line": 8}
    assert table["mounts"] == [] and table["redirect_slashes"] is True


def test_a_second_capture_writes_the_same_bytes_and_check_passes(repo: Path) -> None:
    capture_and_commit(repo)
    before = (repo / CAPTURE_FILE).read_bytes()
    assert run_capture(repo)[0] == 0
    assert (repo / CAPTURE_FILE).read_bytes() == before
    code, out, _ = run_capture(repo, "--check")
    assert code == 0
    assert out == f"capture: {CAPTURE_FILE} is up to date (4 routes (2 with a handler outside the repository))\n"


def test_check_detects_a_route_change(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/pkg/api.py", API.replace('"/items/{item_id}"', '"/things/{item_id}"'))
    code, out, err = run_capture(repo, "--check")
    assert code == 1, err
    assert "route DELETE /api/items/{item_id}: removed" in out
    assert "route DELETE /api/things/{item_id}: added" in out
    assert library_capture.read(repo / CAPTURE_FILE)["app_routes"]["routes"][3]["path"] == "/api/items/{item_id}"


def test_if_stale_does_not_start_the_app_while_the_inputs_are_unchanged(repo: Path) -> None:
    capture_and_commit(repo)
    code, out, _ = run_capture(repo, "--if-stale")
    assert (code, out) == (0, f"capture: {CAPTURE_FILE} is up to date (its inputs are unchanged)\n")
    write(repo, "backend/pkg/api.py", API + "\n# edited\n")
    code, out, err = run_capture(repo, "--if-stale")
    assert code == 0 and "route capture is stale" in err and out.startswith("capture: wrote")


def test_a_handler_in_a_file_git_ignores_is_not_located_in_the_repository(repo: Path) -> None:
    write(repo, ".gitignore", ".venv/\ngenerated.py\n")
    write(repo, "backend/pkg/generated.py", "def health():\n    return 'ok'\n")
    write(
        repo,
        "backend/pkg/api.py",
        API + "\nfrom pkg.generated import health\n\nrouter.add_api_route('/health', health)\n",
    )
    capture_and_commit(repo)
    (health,) = (route for route in captured(repo)["routes"] if route["path"] == "/api/health")
    assert (health["handler"], health["file"], health["line"]) == ("pkg.generated:health", None, None)


def test_an_edit_while_the_app_is_imported_writes_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = runner.run_oracle

    def editing(python: Path, arguments: Sequence[str], env: Mapping[str, str]) -> dict:
        write(repo, "backend/pkg/api.py", API + "\n")
        return real(python, arguments, env)

    monkeypatch.setattr(runner, "run_oracle", editing)
    code, _, err = run_capture(repo)
    assert code == 2
    assert "changed while the app was imported" in err
    assert not (repo / CAPTURE_FILE).exists()


def test_what_the_app_writes_to_the_temp_directory_is_removed_after_the_capture(repo: Path) -> None:
    record = repo / "backend" / "temp-record.txt"
    write(
        repo,
        "backend/pkg/server.py",
        "import pathlib, tempfile\n"
        "made = tempfile.mkdtemp(prefix='app-build-')\n"
        "pathlib.Path(made, 'state.db').write_text('x')\n"
        f"pathlib.Path({str(record)!r}).write_text(made)\n" + SERVER,
    )
    code, _, err = run_capture(repo)
    assert code == 0, err
    made = Path(record.read_text(encoding="utf-8"))
    assert made.name.startswith("app-build-")
    assert not made.exists()


def test_a_capture_interpreter_without_pyvenv_cfg_is_refused(repo: Path, tmp_path: Path) -> None:
    bare = tmp_path / "bare" / "python"
    bare.parent.mkdir()
    bare.symlink_to(sys.executable)
    code, _, err = run_cli("capture", "--repo-root", str(repo), "--python", str(bare))
    assert code == 2
    assert "has no pyvenv.cfg" in err
    assert not (repo / CAPTURE_FILE).exists()


# ── Route references against a fresh table ───────────────────────────────


def test_route_mentions_resolve_against_the_captured_table(repo: Path) -> None:
    capture_and_commit(repo)
    verdicts = route_verdicts(repo)
    assert {text: status for text, (status, _) in verdicts.items()} == {
        "GET /jobs/{job_id}/runs/{run_id}": "ok",
        "GET /api/items": "ok",
        "DELETE /api/items/{item_id}": "ok",
    }


def test_a_route_removed_from_the_app_is_missing_once_captured_again(repo: Path) -> None:
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    capture_and_commit(repo)
    status, _ = route_verdicts(repo)["DELETE /api/items/{item_id}"]
    assert status == "missing"


def test_without_capture_the_route_mentions_are_not_checked(repo: Path) -> None:
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}
    assert all("there is no route capture" in (detail or "") for _, detail in verdicts.values())


# ── Staleness: no route finding from a stale table ──────────────────────


def assert_stale(repo: Path) -> None:
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}, verdicts
    assert all("route capture is stale" in (detail or "") for _, detail in verdicts.values())
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    report = runtime.get_doc_report().report
    assert [lim["kind"] for lim in report.route_limitations] == ["routes_capture_stale"]


def test_an_unstaged_edit_to_a_tracked_file_makes_the_table_stale(repo: Path) -> None:
    write(repo, "backend/pkg/api.py", API.replace('"/items/{item_id}"', '"/gone"'))
    capture_and_commit(repo)
    # The index still holds the captured text; the work tree does not.
    write(repo, "backend/pkg/api.py", API)
    assert_stale(repo)


def test_a_new_untracked_python_file_under_the_root_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/sitecustomize.py", "")
    assert_stale(repo)


def test_an_ignored_python_file_does_not_make_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    (repo / "backend" / ".venv" / "lib").mkdir()
    write(repo, "backend/.venv/lib/site.py", "")
    assert {status for status, _ in route_verdicts(repo).values()} == {"ok"}


def test_an_edit_to_the_capture_env_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace('"1"', '"0"'), encoding="utf-8")
    assert_stale(repo)


def test_another_interpreter_version_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/.venv/pyvenv.cfg", "version_info = 3.99\n")
    assert_stale(repo)


def test_an_edit_to_the_lock_makes_the_table_stale(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "backend/uv.lock", lock_text() + "\n")
    assert_stale(repo)


@pytest.mark.parametrize(
    ("old", "new"),
    [('app = "pkg.server:create_app()"', 'app = "pkg.api:router"'), ('package = "pkg"', 'package = "pkg.sub"')],
)
def test_another_app_or_package_makes_the_table_stale(repo: Path, old: str, new: str) -> None:
    capture_and_commit(repo)
    (repo / "backend" / "pkg" / "sub").mkdir()
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    assert_stale(repo)


def test_a_new_schema_version_makes_the_table_stale(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture_and_commit(repo)
    monkeypatch.setattr(app_routes, "SCHEMA", app_routes.SCHEMA + 1)
    assert_stale(repo)


def test_a_capture_file_git_does_not_track_is_no_table_for_the_docs_check(repo: Path) -> None:
    assert run_capture(repo)[0] == 0
    verdicts = route_verdicts(repo)
    assert {status for status, _ in verdicts.values()} == {"not_checked"}
    assert all("not tracked by git" in (detail or "") for _, detail in verdicts.values())


def test_doc_check_exits_0_with_a_stale_table(repo: Path) -> None:
    capture_and_commit(repo)
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/nothing` is not served.\n")
    assert run_cli("doc-check", "--repo-root", str(repo))[0] == 1
    write(repo, "backend/pkg/api.py", API + "\n")
    code, out, err = run_cli("doc-check", "--repo-root", str(repo))
    assert code == 0, out + err


# ── Route tools ──────────────────────────────────────────────────────────


def doc_impact_notes(repo: Path) -> dict[str, str]:
    code, out, err = run_cli("doc-impact", "--repo-root", str(repo), "--json")
    assert code == 0, err
    # A change that touches nothing prints nothing.
    return {note["kind"]: note["message"] for note in json.loads(out)["limitations"]} if out else {}


def committed_capture(repo: Path) -> None:
    capture_and_commit(repo)
    test_verify.git(repo, "commit", "-q", "-m", "base")


def test_doc_impact_says_route_mentions_were_not_checked_when_the_change_makes_the_table_stale(repo: Path) -> None:
    committed_capture(repo)
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/items/{item_id}` reads one.\n")
    notes = doc_impact_notes(repo)
    assert notes["routes_captured"].startswith("route mentions were not checked: the route capture is stale")


def test_doc_impact_says_a_route_impact_may_be_missing_when_the_change_edits_what_was_captured(repo: Path) -> None:
    committed_capture(repo)
    write(repo, "backend/pkg/api.py", API.replace('@router.delete("/items/{item_id}")', '@router.delete("/gone")'))
    capture_and_commit(repo)
    notes = doc_impact_notes(repo)
    assert "this change edits what it was captured from" in notes["routes_captured"]
    assert "the routes come from a captured table" in notes.get("base_routes_unavailable", ""), notes


def test_doc_impact_has_no_captured_routes_note_for_a_change_outside_the_inputs(repo: Path) -> None:
    committed_capture(repo)
    write(repo, "docs/guide.md", GUIDE + "- `GET /api/items` again.\n")
    assert "routes_captured" not in doc_impact_notes(repo)


def test_verify_names_the_checks_a_captured_app_skips_and_why(repo: Path) -> None:
    committed_capture(repo)
    checks = ("backend-content", "handler-locations", "docs-routes-are-live", "docs-lookups")
    code, out, err = run_cli("verify", "--repo-root", str(repo), *checks)
    assert code == 0, out + err
    assert out.splitlines()[-2] == (
        "verify: skipped backend-content, handler-locations, docs-routes-are-live: they check the static backend "
        "analysis, which a captured app does not build (library-capture checks the captured route table)"
    )


@pytest.fixture
def frontend_repo(repo: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain) -> Path:
    from stack_intel import ts_bridge

    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    config = repo / ".stack-intel" / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + '\n[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n\n'
        + '[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = 0\ninit_arg = 1\n',
        encoding="utf-8",
    )
    (repo / "frontend").mkdir()
    write(repo, "frontend/tsconfig.json", "{}\n")
    write(
        repo,
        "frontend/api.ts",
        'export function runs() {\n  return fetch("/jobs/a1/runs/r1");\n}\n'
        'export function items() {\n  return fetch("/api/items");\n}\n',
    )
    capture_and_commit(repo)
    return repo


def test_route_match_answers_with_the_captured_handlers(frontend_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), [])
    monkeypatch.setattr(mcp_server, "runtime", runtime)
    payload = json.loads(mcp_server.route_match(path="/jobs/{job_id}/runs/{run_id}", output_format="json"))
    assert [m["backend"]["handler"] for m in payload["matches"]] == ["get_run"]
    payload = json.loads(mcp_server.route_match(path="/api/items", output_format="json"))
    assert [(m["backend"]["handler"], m["backend"]["file"]) for m in payload["matches"]] == [
        ("list_items", "backend/pkg/api.py")
    ]


def test_a_library_route_is_never_backend_only(frontend_repo: Path) -> None:
    routes = AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), []).get_routes()
    orphans = [*routes["backend_only"], *routes["backend_only_string_referenced"]]
    assert [(r["method"], r["path"]) for r in orphans] == [("DELETE", "/api/items/{item_id}")]
    sites = {site["file"] for r in routes["backend_only_string_referenced"] for site in r["strings"]}
    assert sites == {"docs/guide.md", "frontend/api.ts"}, "the capture file names every route and uses none"
    assert [r["path"] for r in routes["library_routes"]] == ["/jobs", "/jobs/{job_id}/runs/{run_id}"]
    assert routes["summary"]["matched_library_routes"] == 1


def test_a_stale_table_lists_no_route_and_confirms_no_unmatched_call(
    frontend_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(frontend_repo, "backend/pkg/api.py", API + "\n")
    runtime = AnalysisRuntime(frontend_repo, ConfigFile.locate(frontend_repo), [])
    routes = runtime.get_routes()
    assert routes["backend_routes"] == [] and routes["library_routes"] == []
    assert [lim["kind"] for lim in routes["analysis_limitations"]] == ["routes_capture_stale"]
    monkeypatch.setattr(mcp_server, "runtime", runtime)
    text = mcp_server.route_unmatched(side="frontend")
    assert "routes_capture_stale" in text
    payload = json.loads(mcp_server.route_unmatched(side="frontend", output_format="json"))
    assert payload["frontend_only_count"] == 2 and payload["frontend_only_confirmed"] is False


def test_the_dependency_tools_say_dependencies_are_not_analysed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture_and_commit(repo)
    monkeypatch.setattr(mcp_server, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    payload = json.loads(mcp_server.di_deps(path="/api/items", output_format="json"))
    assert payload["error"] == "not_analysed"
    assert "route tools use the captured table" in payload["message"]


# ── The file format ──────────────────────────────────────────────────────


def capture_with(route: dict[str, Any]) -> dict[str, Any]:
    table = {"inputs": "x", "redirect_slashes": True, "mounts": [], "routes": [route]}
    return {**library_capture.empty("pkg.server:create_app()"), "app_routes": table}


LIBRARY_ROUTE: dict[str, Any] = {
    "method": "GET",
    "path": "/jobs",
    "name": "list_jobs",
    "handler": "fakehost:list_jobs",
    "file": None,
    "line": None,
    "library": {"dist": "fakehost", "file": "fakehost/__init__.py", "line": 4},
}


def test_a_library_route_needs_its_distribution_version() -> None:
    with pytest.raises(library_capture.CaptureFormatError, match="no version for 'fakehost'"):
        library_capture.from_json(capture_with(LIBRARY_ROUTE))
    with pytest.raises(library_capture.CaptureFormatError, match="both 'file' and 'line'"):
        library_capture.from_json(capture_with({**LIBRARY_ROUTE, "line": 3}))


def test_source_capture_needs_the_capture_table(tmp_path: Path) -> None:
    from stack_intel.config import ConfigError, load_config

    path = tmp_path / ".stack-intel" / "config.toml"
    path.parent.mkdir()
    path.write_text('[backend]\nroot = "."\npackage = "pkg"\napp = "pkg:app"\nsource = "capture"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=r'source = "capture" in \[backend\] needs \[backend.capture\]'):
        load_config(tmp_path)
