"""``[backend]`` detection: a table is written only when the analyzer resolves exactly one app and every other
non-test ``FastAPI(...)`` call is that app or one it mounts; anything else is left out with its candidates."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fixture_repo import hermetic_git
from init_repos import (
    APP,
    FACTORY,
    FASTAPI_LOCK,
    OTHER_LOCK,
    apps_in_tests,
    factory_backend,
    flat_backend,
    lone_main,
    mounted_subapp,
    namespace_package,
    package_backend,
    readme_only,
    relative_package,
    router_named_app,
    scratch_repo,
    snapshot,
    src_package,
    two_services,
)

from stack_intel import cli, repo_init, repo_shape, shape_backend, ts_bridge
from stack_intel.config import CONFIG_REL, BackendConfig
from stack_intel.repo_files import list_repo_files
from stack_intel.repo_shape import Absent, LeftOut, Proven, Row


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    return tmp_path


def rows(repo: Path) -> dict[str, Row]:
    return {row.label: row for row in repo_shape.detect(repo, list_repo_files(repo))}


def backend(repo: Path) -> Row:
    return rows(repo)[shape_backend.LABEL]


def proven(repo: Path) -> BackendConfig:
    finding = backend(repo).finding
    assert isinstance(finding, Proven), finding
    return finding.value


def left_out(repo: Path) -> tuple[LeftOut, tuple[str, ...]]:
    row = backend(repo)
    assert isinstance(row.finding, LeftOut), row.finding
    return row.finding, row.notes


def config(root: str, app: str, package: str | None = None, lock: str | None = None, pvf: str | None = None):
    return BackendConfig(root=root, package=package, app=app, lock=lock, python_version_file=pvf)


def assert_analyzer_agrees(repo: Path, capsys: pytest.CaptureFixture[str], expected: BackendConfig) -> None:
    """``init --yes`` writes the table, ``config-check`` passes and ``dump di`` resolves the app completely."""
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert f'app = "{expected.app}"' in (repo / CONFIG_REL).read_text(encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    assert cli.main(["dump", "di", "--json", "--repo-root", str(repo)]) == 0
    di = json.loads(capsys.readouterr().out.split("\n", 2)[2])
    assert di["complete"] and di["app"]["id"] == expected.app
    assert not [p for p in di["analysis_limitations"] if p["kind"] == "unresolved_include"]
    assert di["routes"]


PROVEN = {
    "package": (
        package_backend,
        config("backend", "app.main:app", "app", "backend/uv.lock", "backend/.python-version"),
    ),
    "relative-package": (relative_package, config(".", "app.main:app", "app")),
    "src-package": (src_package, config("src", "shop.main:app", "shop", "uv.lock")),
    "namespace-package": (namespace_package, config(".", "svc.main:app", "svc")),
    "factory-bound": (factory_backend, config(".", "app.main:app", "app")),
    "lone-main": (lone_main, config(".", "main:app")),
    "flat": (flat_backend, config(".", "main:app")),
    "mounted-subapp": (mounted_subapp, config(".", "app.main:app", "app")),
}


@pytest.mark.parametrize(("build", "expected"), PROVEN.values(), ids=PROVEN.keys())
def test_one_app_the_analyzer_resolves_is_proven(
    isolated: Path, capsys: pytest.CaptureFixture[str], build, expected: BackendConfig
) -> None:
    repo = build(isolated / "repo")
    assert proven(repo) == expected
    assert_analyzer_agrees(repo, capsys, expected)


def test_a_flat_backend_including_from_a_directory_without_init_is_left_out(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = flat_backend(isolated / "repo", init_file=False)
    finding, _ = left_out(repo)
    assert finding.reason == "add __init__.py to routers/, then run init again"
    assert finding.candidates == (config(".", "main:app"),)
    before = snapshot(repo)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert snapshot(repo) == before
    assert "candidate 1:\n" in capsys.readouterr().out


def test_a_relative_import_at_the_root_is_left_out(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {"main.py": APP.replace("\n\n", "\nfrom .routes import router\n\n", 1)})
    finding, notes = left_out(repo)
    assert finding.candidates == ()
    assert "main.py uses a relative import at the repository root" in notes


def test_a_relative_import_above_the_package_is_left_out(isolated: Path) -> None:
    repo = relative_package(isolated / "repo", **{"app/sub/__init__.py": "", "app/sub/x.py": "from ... import y\n"})
    finding, notes = left_out(repo)
    assert finding.candidates == ()
    assert any("app/sub/x.py:1: a relative import climbs above the package app/" in note for note in notes)


def test_a_factory_nothing_binds_is_left_out_with_the_capture_hint(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", bound=False)
    finding, notes = left_out(repo)
    assert finding.candidates == ()
    assert 'source = "capture"' in finding.reason
    assert "FastAPI( at app/factory.py:5" in notes


def test_a_mock_server_beside_a_factory_is_not_proven(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", bound=False, **{"scripts/mock_server.py": APP})
    finding, notes = left_out(repo)
    assert finding.reason == "a FastAPI( call that is not this app or an app it mounts"
    assert finding.candidates == (config("scripts", "mock_server:app"),)
    assert "FastAPI( outside this app: app/factory.py:5" in notes


def test_a_mock_server_under_tests_beside_a_factory_leaves_it_proven(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", **{"tests/mock_server.py": APP})
    assert proven(repo) == config(".", "app.main:app", "app")


def test_tests_that_build_their_own_app_leave_the_backend_proven(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"tests/test_api.py": APP, "conftest.py": APP})
    assert proven(repo) == config(".", "main:app")


def test_an_examples_directory_with_its_own_app_is_left_out(isolated: Path) -> None:
    repo = package_backend(isolated / "repo", **{"examples/hello.py": APP})
    finding, notes = left_out(repo)
    assert len(finding.candidates) == 2
    assert "2 apps or import roots fit" in finding.reason


def test_two_services_are_left_out_and_a_terminal_user_picks_one(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = two_services(isolated / "repo")
    finding, _ = left_out(repo)
    assert finding.candidates == (config("services/billing", "main:app"), config("services/shop", "main:app"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("2\n\n"))
    assert repo_init.main(["--repo-root", str(repo)]) == 0
    assert (
        (repo / CONFIG_REL)
        .read_text(encoding="utf-8")
        .startswith('[backend]\nroot = "services/shop"\napp = "main:app"\n')
    )
    assert "backend: 2 apps or import roots fit; pick one. Which one?" in capsys.readouterr().out


def test_with_yes_two_services_are_printed_as_candidates(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = two_services(isolated / "repo")
    before = snapshot(repo)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert "candidate 2:\n" in out and 'root = "services/shop"' in out


@pytest.mark.parametrize("build", [readme_only, router_named_app, apps_in_tests], ids=["none", "router", "tests"])
def test_no_app_outside_tests_is_absent(isolated: Path, build) -> None:
    row = backend(build(isolated / "repo"))
    assert isinstance(row.finding, Absent) and not row.notes


def test_a_backend_on_a_newer_python_is_left_out(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {".python-version": "3.99\n"})
    finding, _ = left_out(repo)
    assert finding.reason.endswith("run: uvx -p 3.99 stack-intel@latest init")
    assert finding.reason.startswith(".python-version names Python 3.99, newer than this one")


@pytest.mark.parametrize(
    ("lock", "expected"), [(FASTAPI_LOCK, "uv.lock"), (OTHER_LOCK, None)], ids=["fastapi", "other"]
)
def test_the_lock_is_the_one_that_locks_fastapi(isolated: Path, lock: str, expected: str | None) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"uv.lock": lock})
    assert proven(repo).lock == expected
    notes = backend(repo).notes
    assert bool(notes) == (expected is None)


def test_a_version_file_above_the_root_is_used(isolated: Path) -> None:
    repo = package_backend(
        isolated / "repo", **{"backend/.python-version": "not a version\n", ".python-version": "3.14\n"}
    )
    assert proven(repo).python_version_file == ".python-version"


def test_route_prefixes_come_with_docs_and_a_proven_backend(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = package_backend(isolated / "repo")
    found = rows(repo)
    assert found[shape_backend.PREFIXES_LABEL].finding == Proven(("/api",))
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert '[docs]\nscope = ["README.md"]\nroute_prefixes = ["/api"]\n' in (repo / CONFIG_REL).read_text(
        encoding="utf-8"
    )


def test_no_route_prefixes_without_docs_or_a_shared_prefix(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    assert shape_backend.PREFIXES_LABEL not in rows(repo)
    repo = flat_backend(isolated / "flat")
    scratch_repo(
        repo,
        {
            "README.md": "# Shop\n",
            "main.py": "from fastapi import FastAPI\nfrom routers.items import router\n\napp = FastAPI()\napp.include_router(router)\n",
        },
    )
    assert shape_backend.PREFIXES_LABEL not in rows(repo)


def test_a_second_factory_nothing_calls_leaves_the_backend_out(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", **{"app/other.py": FACTORY.replace("create_app", "make")})
    finding, notes = left_out(repo)
    assert finding.candidates == (config(".", "app.main:app", "app"),)
    assert "FastAPI( outside this app: app/other.py:5" in notes


def test_a_mounted_app_without_routes_is_part_of_the_app(isolated: Path) -> None:
    repo = package_backend(isolated / "repo")
    main = (repo / "backend/app/main.py").read_text(encoding="utf-8")
    scratch_repo(repo, {"backend/app/main.py": main + 'frontend = FastAPI()\napp.mount("/", frontend)\n'})
    assert proven(repo).app == "app.main:app"


def test_an_app_nothing_mounts_beside_the_app_is_left_out(isolated: Path) -> None:
    repo = package_backend(isolated / "repo")
    main = (repo / "backend/app/main.py").read_text(encoding="utf-8")
    scratch_repo(repo, {"backend/app/main.py": main + "admin = FastAPI()\n"})
    finding, _ = left_out(repo)
    assert [c.app for c in finding.candidates] == ["app.main:admin", "app.main:app"]


def test_imports_the_standard_library_or_the_lock_provides_do_not_pick_the_root(isolated: Path) -> None:
    repo = package_backend(
        isolated / "repo",
        **{
            "backend/app/logging.py": "",
            "backend/app/redis.py": "",
            "backend/app/api/cache.py": "import logging\nimport redis\n",
            "backend/uv.lock": FASTAPI_LOCK + '\n[[package]]\nname = "redis"\nversion = "5.0.0"\n',
        },
    )
    assert proven(repo).root == "backend"


def test_a_file_that_calls_fastapi_but_does_not_parse_leaves_the_backend_out(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"templates/app.py": "{% if x %}\napp = FastAPI()\n", "templates/mention.py": "{{ FastAPI }}\n"})
    finding, notes = left_out(repo)
    assert finding.reason == "a file that calls FastAPI( cannot be read as Python"
    assert notes == ("templates/app.py calls FastAPI( but cannot be read as Python",)
