"""``[backend]`` detection: a table is written only when the analyzer resolves exactly one app and every other
non-test ``FastAPI(...)`` call is that app or one it mounts; anything else is left out with its candidates.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import hermetic_git
from init_repos import (
    APP,
    FACTORY,
    FASTAPI_LOCK,
    ITEMS,
    OTHER_LOCK,
    RUN_HERE,
    SERVED_APP,
    apps_in_tests,
    controller_backend,
    factory_backend,
    flat,
    flat_backend,
    lone_main,
    mounted_subapp,
    namespace_package,
    package_backend,
    package_with_worker,
    plugin_events_backend,
    readme_only,
    relative_package,
    router_named_app,
    scratch_repo,
    snapshot,
    src_package,
    starlette_root,
    subclass_app_with_mock,
    two_services,
)

from stack_intel import cli, config_text, repo_init, repo_shape, repo_wiring, shape_backend, ts_bridge
from stack_intel.config import CONFIG_REL, BackendConfig, DocsConfig
from stack_intel.init_text import Item
from stack_intel.repo_files import list_repo_files
from stack_intel.repo_shape import Absent, LeftOut, Proven, Row, empty_config


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    # The wiring pieces write their own files (AGENTS.md, agent cards); tests/test_init_agents.py covers them.
    monkeypatch.setattr(repo_wiring, "PIECES", ())
    return tmp_path


LOCK_AFTER = "Without one, the analysis does not know which FastAPI version decides how routers are included."
IMAGE = "FROM python\nWORKDIR /app\nCOPY . .\n"


def rows(repo: Path) -> dict[str, Row[Any]]:
    return {row.label: row for row in repo_shape.detect(repo, list_repo_files(repo))}


def backend(repo: Path) -> Row[BackendConfig]:
    return rows(repo)[shape_backend.LABEL]


def proven(repo: Path) -> BackendConfig:
    finding = backend(repo).finding
    assert isinstance(finding, Proven), finding
    return finding.value


def left_out(repo: Path) -> tuple[LeftOut[BackendConfig], tuple[str, ...]]:
    row = backend(repo)
    assert isinstance(row.finding, LeftOut), row.finding
    return row.finding, (*row.lines, *(note.text for note in row.notes))


def config(
    root: str, app: str, package: str | None = None, lock: str | None = None, pvf: str | None = None
) -> BackendConfig:
    return BackendConfig(root=root, package=package, app=app, lock=lock, python_version_file=pvf)


def commit(repo: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)


def doc_check(repo: Path, config_file: Path, capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    capsys.readouterr()
    cli.main(["doc-check", "--json", "--repo-root", str(repo), "--config", str(config_file)])
    report = json.loads(capsys.readouterr().out)
    assert report["complete"], report["diagnostics"]
    return sorted(report["findings"], key=lambda f: json.dumps(f, sort_keys=True))


def right_config(repo: Path, backend: BackendConfig | None, prefixes: tuple[str, ...] = ()) -> Path:
    """The config a person who knows the repository writes, outside it."""
    docs = DocsConfig(scope=("README.md",), route_prefixes=prefixes, reachability=None, rules=(), ignore=())
    path = repo.parent / "right.toml"
    path.write_text(config_text.render(replace(empty_config(path), backend=backend, docs=docs)), encoding="utf-8")
    return path


def assert_doc_check_agrees(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    backend: BackendConfig | None,
    prefixes: tuple[str, ...] = (),
    readme: str | None = None,
) -> list[dict[str, object]]:
    """With ``readme`` (when given) committed, ``init --yes`` writes a config under which ``doc-check``
    reports exactly what it reports under the right config, and ``config-check`` passes.
    """
    if readme is not None:
        scratch_repo(repo, {"README.md": readme})
    commit(repo)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    written = (repo / CONFIG_REL).read_text(encoding="utf-8")
    assert written.startswith("[backend]") == (backend is not None)
    if backend is not None:
        capsys.readouterr()
        assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    found = doc_check(repo, repo / CONFIG_REL, capsys)
    assert found == doc_check(repo, right_config(repo, backend, prefixes), capsys)
    return found


PROVEN = {
    "package": (
        package_backend,
        config("backend", "app.main:app", "app", "backend/uv.lock", "backend/.python-version"),
        ("/api",),
        "GET /items",
    ),
    "relative-package": (relative_package, config(".", "app.main:app", "app"), ("/api",), "GET /api/users"),
    "src-package": (src_package, config("src", "shop.main:app", "shop", "uv.lock"), ("/api",), "GET /api/items"),
    "namespace-package": (namespace_package, config(".", "svc.main:app", "svc"), ("/api",), "GET /items"),
    "factory-bound": (factory_backend, config(".", "app.main:app", "app"), (), "GET /health"),
    "lone-main": (lone_main, config(".", "main:app"), (), "GET /"),
    "flat": (flat_backend, config(".", "main:app"), ("/api",), "GET /api/items"),
    "mounted-subapp": (mounted_subapp, config(".", "app.main:app", "app"), (), "GET /v1/items"),
    "package-with-worker": (package_with_worker, config(".", "app.main:app", "app"), ("/api",), "GET /users"),
}


@pytest.mark.parametrize(("build", "expected", "prefixes", "route"), PROVEN.values(), ids=PROVEN.keys())
def test_one_app_the_analyzer_resolves_is_proven(
    isolated: Path,
    capsys: pytest.CaptureFixture[str],
    build: Callable[[Path], Path],
    expected: BackendConfig,
    prefixes: tuple[str, ...],
    route: str,
) -> None:
    repo = build(isolated / "repo")
    assert proven(repo) == expected
    readme = f"# Shop\n\nList them with `{route}`.\n"
    assert assert_doc_check_agrees(repo, capsys, expected, prefixes, readme) == []


def test_docs_that_name_a_route_the_app_does_not_serve_leave_it_out(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n\n`GET /` and `GET /orders`.\n"})
    commit(repo)
    finding, _ = left_out(repo)
    assert finding.reason == "the docs name routes it does not serve: GET /orders (README.md:3)"
    assert finding.candidates == (config(".", "main:app"),)


def test_docs_that_cannot_be_decoded_leave_the_backend_out(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n"})
    (repo / "README.md").write_bytes(b"# Shop\n\xff\n")
    commit(repo)
    finding, _ = left_out(repo)
    assert finding.reason == "the docs check is incomplete with it"
    assert finding.candidates == (config(".", "main:app"),)


def test_a_docs_check_that_cannot_run_leaves_the_backend_out(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel import doc_check as checks

    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n"})
    commit(repo)
    survey = repo_shape.Survey(repo, list_repo_files(repo), tuple(rows(repo).values()))
    monkeypatch.setattr(checks, "evaluate", lambda *args, **kwargs: checks.CannotRun("boom"))
    assert shape_backend._doc_disagreement(survey, config(".", "main:app"), ()) == "the docs check did not run with it"


def test_a_left_out_backend_comes_back_with_another_run_and_no_stale_generated_text(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(),))
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n\n`GET /` and `GET /orders`.\n"})
    commit(repo)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert (
        "Choose the backend: uncomment its candidate in .stack-intel/config.toml, then run: uvx stack-intel@latest init"
    ) in flat(capsys.readouterr().out)
    config = (repo / CONFIG_REL).read_text(encoding="utf-8")
    block = config[config.index("# [backend]\n") :].split("\n\n", 1)[0]
    (repo / CONFIG_REL).write_text(config.replace(block, block.replace("# ", "")), encoding="utf-8")
    args = ["--repo-root", str(repo)]
    assert cli.main(["doc-check", *args]) == 1
    assert "stale generated text" in capsys.readouterr().out
    assert repo_init.main([*args, "--yes"]) == 0
    capsys.readouterr()
    cli.main(["doc-check", *args])
    out = capsys.readouterr().out
    assert "GET /orders" in out
    assert "stale generated text" not in out


def test_docs_whose_routes_resolve_under_no_part_of_the_app_leave_it_out(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n\n`GET /orders`.\n"})
    commit(repo)
    finding, _ = left_out(repo)
    assert finding.reason.startswith("the docs name routes it does not serve: GET /orders")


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
    assert "\n              1. main:app\n" in capsys.readouterr().out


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
    assert finding.reason == "no FastAPI app the analysis can read"
    assert any('source = "capture"' in note for note in notes)
    assert "A FastAPI app is created at app/factory.py:5" in notes


def test_a_mock_server_beside_a_factory_is_not_proven(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", bound=False, **{"scripts/mock_server.py": SERVED_APP})
    finding, notes = left_out(repo)
    assert finding.reason == "another FastAPI app is created outside this app and the apps it mounts"
    assert finding.candidates == (config("scripts", "mock_server:app"),)
    assert "Another FastAPI app is created at app/factory.py:5" in notes


def test_a_mock_server_under_tests_beside_a_factory_leaves_it_proven(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", **{"tests/mock_server.py": APP})
    assert proven(repo) == config(".", "app.main:app", "app")


def test_tests_that_build_their_own_app_leave_the_backend_proven(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"tests/test_api.py": APP, "conftest.py": APP})
    assert proven(repo) == config(".", "main:app")


def test_an_app_in_an_examples_directory_is_no_rival_of_the_one_the_repository_runs(isolated: Path) -> None:
    repo = package_backend(isolated / "repo", **{"examples/hello.py": SERVED_APP})
    row = backend(repo)
    assert isinstance(row.finding, Proven), row.finding
    assert row.finding.value.root == "backend"
    assert any("examples" in line for line in row.comment), row.comment


@pytest.mark.parametrize(
    ("run_by", "picked"),
    [
        ({"README.md": "# S\n\n```sh\ncd services/shop\nuvicorn main:app\n```\n"}, None),
        ({"README.md": "# S\n\nRun `uvicorn api:app --app-dir services/shop`.\n"}, "services/shop"),
        ({"Procfile": "web: uvicorn api:app --app-dir services/shop\n"}, "services/shop"),
        (
            {
                "Procfile": "web: uvicorn api:app --app-dir services/shop\nb: uvicorn main:app --app-dir services/billing\n"
            },
            None,
        ),
    ],
    ids=["module-both-have", "readme", "command", "both-started"],
)
def test_of_two_apps_the_one_a_command_or_a_readme_starts_is_proposed(
    isolated: Path, run_by: dict[str, str], picked: str | None
) -> None:
    files = {"services/billing/main.py": SERVED_APP, "services/shop/api.py": SERVED_APP}
    if picked is None and "README.md" in run_by:
        files["services/shop/main.py"] = files.pop("services/shop/api.py")
        run_by = {"README.md": "# S\n\nRun `uvicorn main:app`.\n"}
    repo = scratch_repo(isolated / "repo", files | run_by)
    row = backend(repo)
    if picked is None:
        assert isinstance(row.finding, LeftOut), row.finding
        return
    assert isinstance(row.finding, Proven), row.finding
    assert row.finding.value == config(picked, "api:app")
    assert any("billing" in line for line in row.comment), row.comment


def test_where_every_app_is_an_example_the_one_the_readme_starts_is_proposed(isolated: Path) -> None:
    files = {
        "examples/kiosk/src/kiosk/__init__.py": "",
        "examples/kiosk/src/kiosk/main.py": SERVED_APP,
        "examples/kiosk/src/kiosk/helpdesk.py": SERVED_APP,
        "README.md": "Run `uvicorn kiosk.main:app --app-dir examples/kiosk/src`.\n",
    }
    assert proven(scratch_repo(isolated / "repo", files)) == config("examples/kiosk/src", "kiosk.main:app", "kiosk")


SHOWN_IN_PYTHON = 'FROM python\nCOPY . .\nCMD ["python", "main.py"]\n'
UVICORN_HERE = 'FROM python\nCOPY . .\nCMD ["uvicorn", "{}"]\n'
# Each names an app init must not take for the repository's backend.
NOT_THE_STARTED_APP = {
    "another-image-beside-uvicorn-run": {
        "backend/main.py": SERVED_APP + RUN_HERE,
        "backend/Dockerfile": SHOWN_IN_PYTHON,
        "ml/serve.py": SERVED_APP,
        "ml/Dockerfile": UVICORN_HERE.format("serve:app"),
    },
    "two-services-of-one-module": {
        "users/app/main.py": SERVED_APP,
        "users/Dockerfile": 'FROM python\nARG SRC\nCOPY $SRC .\nCMD ["uvicorn", "app.main:app"]\n',
        "orders/app/main.py": SERVED_APP,
        "orders/Dockerfile": UVICORN_HERE.format("app.main:app"),
    },
    "an-image-that-copies-only-a-config": {
        "sim/app/main.py": SERVED_APP,
        "proxy/config.yaml": "",
        "proxy/Dockerfile": 'FROM vendor/proxy\nCOPY config.yaml /etc/\nCMD ["uvicorn", "app.main:app"]\n',
    },
    "a-start-script-in-scripts": {
        "backend/main.py": SERVED_APP,
        "scripts/start.sh": "cd backend && uvicorn main:app\n",
        "ml/serve.py": SERVED_APP,
        "ml/Dockerfile": UVICORN_HERE.format("serve:app"),
    },
    "a-workflow-that-starts-the-other": {
        "backend/main.py": SERVED_APP,
        ".github/workflows/ci.yml": "jobs:\n  e2e:\n    steps:\n      - run: cd backend && uvicorn main:app &\n",
        "ml/serve.py": SERVED_APP,
        "ml/Dockerfile": UVICORN_HERE.format("serve:app"),
    },
    "a-backend-run-as-an-object-beside-an-app-py": {
        "backend/main.py": SERVED_APP + RUN_HERE,
        "backend/Dockerfile": SHOWN_IN_PYTHON,
        "ml/app.py": SERVED_APP,
        "ml/Dockerfile": UVICORN_HERE.format("app:app"),
    },
    "a-backend-run-as-an-object-beside-an-example-app-py": {
        "backend/main.py": SERVED_APP + RUN_HERE,
        "backend/Dockerfile": SHOWN_IN_PYTHON,
        "ml/serve.py": SERVED_APP,
        "ml/Dockerfile": UVICORN_HERE.format("serve:app"),
        "examples/app.py": SERVED_APP,
    },
    "a-readme-block-that-starts-the-server-by-its-config": {
        "backend/main.py": SERVED_APP,
        "ml/serve.py": SERVED_APP,
        "ml/Dockerfile": UVICORN_HERE.format("serve:app"),
        "README.md": "```sh\ncd backend\ngunicorn -c gunicorn.conf.py\n```\n",
    },
    "a-readme-that-starts-both": {
        "backend/main.py": SERVED_APP,
        "etl/main.py": "",
        "ml/serve.py": SERVED_APP,
        "README.md": "```sh\ncd backend\nuvicorn main:app\n```\n\n```sh\ncd ml\nuvicorn serve:app\n```\n",
    },
    "a-tutorial-in-a-library-readme": {
        "playground/main.py": SERVED_APP,
        "README.md": "Create `main.py`, then run `uvicorn main:app`.\n",
    },
    "a-mock-beside-an-app-init-cannot-read": {
        "backend/server.py": "import uvicorn\nfrom lib import make_app\n\napp = make_app()\nuvicorn.run(app)\n",
        "mock/stub.py": SERVED_APP,
        "README.md": "Run `uvicorn stub:app`.\n",
    },
    "a-cd-in-an-earlier-readme-block": {
        "main.py": SERVED_APP,
        "backend/main.py": SERVED_APP,
        "README.md": "```sh\ncd backend\n```\n\n```sh\nuvicorn main:app\n```\n",
    },
}


@pytest.mark.parametrize("files", NOT_THE_STARTED_APP.values(), ids=NOT_THE_STARTED_APP.keys())
def test_a_start_that_leaves_the_app_in_doubt_proves_none(isolated: Path, files: dict[str, str]) -> None:
    left_out(scratch_repo(isolated / "repo", files))


def test_a_readme_that_names_the_server_or_the_started_app_leaves_the_choice_made(isolated: Path) -> None:
    files = {
        "backend/main.py": SERVED_APP,
        "backend/Dockerfile": UVICORN_HERE.format("main:app"),
        "ml/serve.py": SERVED_APP,
        "README.md": "Built with `uvicorn`. Run `uvicorn backend.main:app`.\n",
    }
    row = backend(scratch_repo(isolated / "repo", files))
    assert isinstance(row.finding, Proven), row.finding


# The runtime stage copies the venv and the source elsewhere, past an ARG init cannot read.
MOVED_SOURCE = (
    "FROM python:3.14 AS build\nWORKDIR /app\nARG UV_INDEX_URL\nCOPY . .\nRUN uv sync --locked\n\n"
    "FROM python:3.14\nWORKDIR /srv\nCOPY --from=build /app/.venv /app/.venv\nCOPY --from=build /app /srv\n"
    'CMD ["/app/.venv/bin/uvicorn", "shop.main:app"]\n'
)


@pytest.mark.parametrize("rival", [False, True], ids=["only-module", "two-of-the-name"])
def test_an_image_that_names_the_only_module_of_its_name_proves_the_app(isolated: Path, *, rival: bool) -> None:
    files = {"backend/shop/__init__.py": "", "backend/shop/main.py": SERVED_APP, "deploy/Dockerfile": MOVED_SOURCE}
    if rival:
        files |= {"old/shop/__init__.py": "", "old/shop/main.py": "app = object()\n"}
    row = backend(scratch_repo(isolated / "repo", files))
    assert isinstance(row.finding, LeftOut if rival else Proven), row.finding
    if rival:
        assert any("init cannot read (deploy/Dockerfile:3)" in line for line in row.lines), row.lines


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
    out = capsys.readouterr().out
    assert "\nWhich [backend] should the config use? Choose 1-2, or 0 to leave it out: " in out
    assert "\nWith your choice\n  backend   main:app in services/shop/\n" in out


def test_with_yes_two_services_are_printed_as_candidates(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = two_services(isolated / "repo")
    before = snapshot(repo)
    assert repo_init.main(["--repo-root", str(repo), "--yes"]) == 0
    assert snapshot(repo) == before
    out = capsys.readouterr().out
    assert "\n              1. main:app in services/billing/\n              2. main:app in services/shop/\n" in out


@pytest.mark.parametrize("build", [readme_only, router_named_app, apps_in_tests], ids=["none", "router", "tests"])
def test_no_app_outside_tests_is_absent(isolated: Path, build: Callable[[Path], Path]) -> None:
    row = backend(build(isolated / "repo"))
    assert isinstance(row.finding, Absent)
    assert not row.notes
    assert not row.lines


def test_a_backend_on_a_newer_python_is_left_out(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {".python-version": "3.99\n"})
    finding, _ = left_out(repo)
    assert finding.reason.startswith(".python-version names Python 3.99, newer than the Python init runs on (")
    assert backend(repo).notes == (
        Item("To detect the backend, run init with Python 3.99:", block=("uvx -p 3.99 stack-intel@latest init",)),
    )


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
            "main.py": (
                "from fastapi import FastAPI\nfrom routers.items import router\n\napp = FastAPI()\n"
                "app.include_router(router)\n"
            ),
        },
    )
    assert shape_backend.PREFIXES_LABEL not in rows(repo)


def test_a_second_factory_nothing_calls_leaves_the_started_app_proven(isolated: Path) -> None:
    repo = factory_backend(isolated / "repo", **{"app/other.py": FACTORY.replace("create_app", "make")})
    assert proven(repo).app == "app.main:app"


def test_a_mounted_app_without_routes_is_part_of_the_app(isolated: Path) -> None:
    repo = package_backend(isolated / "repo")
    main = (repo / "backend/app/main.py").read_text(encoding="utf-8")
    scratch_repo(repo, {"backend/app/main.py": main + 'frontend = FastAPI()\napp.mount("/", frontend)\n'})
    assert proven(repo).app == "app.main:app"


def test_an_app_nothing_mounts_beside_the_started_app_leaves_it_proven(isolated: Path) -> None:
    repo = package_backend(isolated / "repo")
    main = (repo / "backend/app/main.py").read_text(encoding="utf-8")
    scratch_repo(
        repo,
        {"backend/app/main.py": main + 'admin = FastAPI()\n\n\n@admin.get("/stats")\ndef stats():\n    return {}\n'},
    )
    assert proven(repo).app == "app.main:app"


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
    assert finding.reason == "a file that creates a FastAPI app cannot be read as Python"
    assert notes == ("templates/app.py creates a FastAPI app but cannot be read as Python",)


def test_route_prefixes_never_come_from_route_strings(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(
        repo,
        {
            "main.py": APP + '\n\n@app.get("/api/items")\ndef items():\n    return []\n\n\n'
            '@app.get("/api/items/{item_id}")\ndef item(item_id: int):\n    return {}\n' + RUN_HERE
        },
    )
    scratch_repo(repo, {"README.md": "# Shop\n"})
    assert shape_backend.PREFIXES_LABEL not in rows(repo)
    assert_doc_check_agrees(repo, capsys, config(".", "main:app"), readme="# Shop\n\n`GET /api/items/{item_id}`.\n")


def test_a_prefix_that_makes_a_route_a_catch_all_is_left_out(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = lone_main(isolated / "repo")
    files = (
        'from fastapi import APIRouter, FastAPI\n\nfiles = APIRouter(prefix="/files")\n\n\n'
        '@files.get("")\ndef listing():\n    return []\n\n\n'
        '@files.get("/{path:path}")\ndef one(path: str):\n    return {}\n\n\n'
        "app = FastAPI()\napp.include_router(files)\n" + RUN_HERE
    )
    scratch_repo(repo, {"main.py": files, "README.md": "# Shop\n"})
    row = rows(repo)[shape_backend.PREFIXES_LABEL]
    assert isinstance(row.finding, LeftOut)
    assert row.finding.reason == "/files/{path:path} would match any path a doc names under /files"
    assert row.lines == ('Add route_prefixes = ["/files"] to [docs] by hand if that is right.',)
    assert_doc_check_agrees(repo, capsys, config(".", "main:app"))


def test_a_fastapi_app_mounted_into_a_starlette_app_is_left_out(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = starlette_root(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n"})
    finding, notes = left_out(repo)
    assert finding.reason == "main.py:13 mounts it into another application, which the analysis cannot read"
    assert any('source = "capture"' in note for note in notes)
    assert_doc_check_agrees(repo, capsys, None)


def test_a_mock_server_beside_an_app_the_analysis_cannot_see_is_left_out(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = subclass_app_with_mock(isolated / "repo")
    scratch_repo(repo, {"README.md": "# Shop\n"})
    finding, _ = left_out(repo)
    assert finding.candidates == (config("scripts", "mock_server:app"),)
    assert_doc_check_agrees(repo, capsys, None)


def test_a_mock_server_beside_an_app_built_under_main_is_left_out(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "server.py": 'import uvicorn\nfrom fastapi import FastAPI\n\nif __name__ == "__main__":\n'
            "    app = FastAPI()\n    uvicorn.run(app)\n",
            "scripts/mock_server.py": SERVED_APP,
        },
    )
    finding, _ = left_out(repo)
    assert finding.candidates == (config("scripts", "mock_server:app"),)


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"examples/Procfile": "web: uvicorn main:app\n"},
        {"docs/deploy.sh": "uvicorn main:app\n"},
        {"vendor/run.sh": "uvicorn main:app\n"},
        {"README.md": "Run `uvicorn main:app`.\n"},
        {"tests/run.sh": "uvicorn main:app\n"},
    ],
    ids=["nothing", "examples", "docs", "vendor", "markdown", "tests"],
)
def test_an_app_nothing_runs_by_name_is_left_out(isolated: Path, files: dict[str, str]) -> None:
    repo = scratch_repo(isolated / "repo", {"main.py": SERVED_APP, **files})
    finding, _ = left_out(repo)
    assert finding.reason == "nothing in the repository runs main:app from ./"
    assert finding.candidates == (config(".", "main:app"),)


@pytest.mark.parametrize(
    "files",
    [
        {"Procfile": "web: uvicorn main:app\n"},
        {"Dockerfile": IMAGE + 'CMD ["gunicorn", "-k", "uvicorn.workers.UvicornWorker", "main:app"]\n'},
        {"Dockerfile": IMAGE + 'CMD ["fastapi", "run", "main.py"]\n'},
        {"Dockerfile": IMAGE + 'ENTRYPOINT ["uvicorn"]\nCMD ["main:app"]\n'},
        {"Dockerfile": 'FROM python\nCOPY . /srv\nWORKDIR /srv\nCMD ["uvicorn", "main:app"]\n'},
        {"run.sh": 'cd "$(dirname "$0")"\nexec uvicorn main:app\n'},
        {"run.sh": 'HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\ncd "$HERE" || exit 1\nuvicorn main:app\n'},
        {
            "Dockerfile": IMAGE,
            "compose.yaml": "services:\n  api:\n    build: .\n    command: fastapi dev\n",
            "pyproject.toml": '[tool.fastapi]\nentrypoint = "main:app"\n',
        },
        {"package.json": '{"scripts": {"api": "uvicorn main:app --reload"}}\n'},
        {"serve.py": 'import uvicorn\n\nuvicorn.run("main:app", port=8000)\n'},
        {"justfile": "serve:\n    hypercorn main:app\n"},
        {"pyproject.toml": '[project]\nname = "shop"\n\n[tool.fastapi]\nentrypoint = "main:app"\n'},
    ],
    ids=[
        "procfile",
        "gunicorn",
        "fastapi-run",
        "split-entrypoint",
        "copy-then-workdir",
        "script-cd-dirname",
        "script-dir-variable",
        "compose-fastapi-dev",
        "package-json",
        "uvicorn-run-string",
        "justfile",
        "entrypoint",
    ],
)
def test_a_command_that_runs_the_app_by_name_proves_it(isolated: Path, files: dict[str, str]) -> None:
    repo = scratch_repo(isolated / "repo", {"main.py": SERVED_APP, **files})
    assert proven(repo) == config(".", "main:app")


def test_a_command_for_another_module_of_the_same_name_is_no_evidence(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {"main.py": SERVED_APP, "tools/main.py": "X = 1\n", "tools/Procfile": "web: uvicorn main:app\n"},
    )
    finding, _ = left_out(repo)
    assert finding.reason == "nothing in the repository runs main:app from ./"


def test_the_nearest_lock_is_the_only_one_read(isolated: Path) -> None:
    repo = package_backend(isolated / "repo", **{"backend/uv.lock": OTHER_LOCK, "uv.lock": FASTAPI_LOCK})
    assert proven(repo).lock is None
    assert backend(repo).notes == (
        Item("backend/uv.lock does not lock one fastapi version, so the config sets no lock.", after=LOCK_AFTER),
    )


@pytest.mark.os_dependent
def test_a_symlink_to_a_fifo_is_not_read(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {"main.py": SERVED_APP, "Procfile": "web: uvicorn main:app\n"})
    os.mkfifo(isolated / "pipe")
    for name in ("FastAPI_app.py", "run.sh", "uv.lock"):
        (repo / name).symlink_to(isolated / "pipe")
    assert proven(repo) == config(".", "main:app")


REVIEWER_SHAPES = {
    "own-file-run-in-samples": {"samples/app.py": SERVED_APP + RUN_HERE},
    "own-file-run-in-scripts": {"scripts/serve.py": SERVED_APP + RUN_HERE},
    "own-file-run-only": {"main.py": SERVED_APP + RUN_HERE},
    "comment": {"main.py": "# Run with: uvicorn main:app\n" + SERVED_APP},
    "docstring": {"main.py": '"""Run with `uvicorn main:app`."""\n' + SERVED_APP},
    "dockerfile-comment": {"main.py": SERVED_APP, "Dockerfile": "FROM python\n# CMD uvicorn main:app\n"},
    "procfile-comment": {"main.py": SERVED_APP, "Procfile": "# web: uvicorn main:app\n"},
    "ci-workflow": {
        "main.py": SERVED_APP,
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: uvicorn main:app\n",
    },
    "compose-fake-service": {
        "app/__init__.py": "",
        "app/main.py": "from lib import make_app\n\napp = make_app()\n",
        "fake/__init__.py": "",
        "fake/server.py": SERVED_APP,
        "Dockerfile": 'CMD ["uvicorn", "app.main:app"]\n',
        "compose.yaml": "services:\n  fake:\n    command: uvicorn fake.server:app\n",
    },
    "makefile-mock-target": {
        "app/__init__.py": "",
        "app/main.py": "from lib import make_app\n\napp = make_app()\n",
        "mock/__init__.py": "",
        "mock/server.py": SERVED_APP,
        "Dockerfile": "CMD uvicorn app.main:app\n",
        "Makefile": "mock:\n\tuvicorn mock.server:app\n",
    },
    "examples-by-root-makefile": {"examples/app.py": SERVED_APP, "Makefile": "run:\n\tuvicorn examples.app:app\n"},
    "unique-tail": {"fake/server.py": SERVED_APP, "gateway/Dockerfile": "CMD uvicorn server:app\n"},
    "fastapi-entrypoint-tail": {
        "fake/server.py": SERVED_APP,
        "gateway/pyproject.toml": '[tool.fastapi]\nentrypoint = "server:app"\n',
    },
}


@pytest.mark.parametrize("files", REVIEWER_SHAPES.values(), ids=REVIEWER_SHAPES.keys())
def test_an_app_without_a_sound_run_reference_is_left_out(isolated: Path, files: dict[str, str]) -> None:
    repo = scratch_repo(isolated / "repo", files)
    finding, _ = left_out(repo)
    assert finding.candidates, finding
    assert (
        finding.reason.startswith("nothing in the repository runs ")
        or finding.reason.endswith(NOT_THIS_APP)
        or (" is under " in finding.reason)
    ), finding.reason


NOT_THIS_APP = ", which is not shown to be this app"
STRAY = "a route, include or mount registered on something this app does not serve"
# The real app is built by a library at src/svc/main.py, so the analysis sees only the fake upstream, which its
# own Dockerfile runs; each shape runs the real app in a way that leaves the fake one out.
FAKE_UPSTREAM = {
    "src/svc/__init__.py": "",
    "src/svc/main.py": "from lib import make_app\n\napp = make_app()\n",
    "fake_upstream/main.py": SERVED_APP,
    "fake_upstream/Dockerfile": IMAGE + 'CMD ["uvicorn", "main:app"]\n',
}
RUNS_THE_REAL_APP = {
    "copy-then-workdir": (
        {"Dockerfile": 'FROM python\nCOPY src/ /srv\nWORKDIR /srv\nCMD ["uvicorn", "svc.main:app"]\n'},
        "Dockerfile:4 runs svc.main:app",
    ),
    "gunicorn-config": (
        {"Procfile": "web: gunicorn -c gunicorn.conf.py -k uvicorn.workers.UvicornWorker svc.main:app\n"},
        "Procfile:1 runs svc.main:app",
    ),
    "gunicorn-config-only": ({"Procfile": "web: gunicorn -c gunicorn.conf.py\n"}, "Procfile:1 runs an app"),
    "compose-working-dir": (
        {
            "Dockerfile": "FROM python\nCOPY . /code\n",
            "compose.yaml": (
                "services:\n  api:\n    build: .\n    working_dir: /code/src\n    command: uvicorn svc.main:app\n"
            ),
        },
        "compose.yaml (services.api.command) runs svc.main:app from a directory init cannot tell",
    ),
    "pythonpath": (
        {"Makefile": "run:\n\tPYTHONPATH=src uvicorn svc.main:app\n"},
        "Makefile:2 runs svc.main:app from a directory init cannot tell",
    ),
    "split-entrypoint": (
        {"Dockerfile": 'FROM python\nCOPY src/ /srv\nWORKDIR /srv\nENTRYPOINT ["uvicorn"]\nCMD ["svc.main:app"]\n'},
        "Dockerfile:5 runs svc.main:app",
    ),
    "start-script": (
        {"start.sh": "#!/bin/sh\nexec uvicorn svc.main:app --host 0.0.0.0\n"},
        "start.sh:2 runs svc.main:app from a directory init cannot tell",
    ),
    "uvicorn-run-imported": (
        {"src/svc/__main__.py": "import uvicorn\n\nfrom svc.main import app\n\nuvicorn.run(app)\n"},
        "src/svc/__main__.py:5 runs svc.main:app",
    ),
    "uvicorn-run-object": (
        {"src/svc/__main__.py": "import uvicorn\nfrom lib import make_app\n\napp = make_app()\nuvicorn.run(app)\n"},
        "src/svc/__main__.py:5 runs app of src/svc/__main__.py",
    ),
    "shell-c": (
        {"Procfile": "web: sh -c 'cd src && uvicorn svc.main:app'\n"},
        "Procfile:1 runs svc.main:app",
    ),
}


def test_the_fake_upstream_alone_is_proven(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", FAKE_UPSTREAM)
    assert proven(repo) == config("fake_upstream", "main:app")


@pytest.mark.parametrize(("files", "reason"), RUNS_THE_REAL_APP.values(), ids=RUNS_THE_REAL_APP.keys())
def test_a_server_command_for_another_app_leaves_the_backend_out(
    isolated: Path, files: dict[str, str], reason: str
) -> None:
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, **files})
    finding, _ = left_out(repo)
    assert finding.reason.startswith(reason), finding.reason
    assert finding.reason.endswith(NOT_THIS_APP)
    assert finding.candidates == (config("fake_upstream", "main:app"),)


def test_a_router_with_routes_the_app_does_not_serve_leaves_it_out(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, "src/svc/routes.py": ITEMS})
    finding, notes = left_out(repo)
    assert finding.reason == STRAY
    assert "Routes are registered outside this app at src/svc/routes.py:6, src/svc/routes.py:11" in notes


def test_uvicorn_run_of_its_own_module_by_file_name_is_not_another_app(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"main.py": SERVED_APP + '\n\nif __name__ == "__main__":\n    uvicorn.run("main:app")\n'})
    assert proven(repo) == config(".", "main:app")


def test_a_shell_script_without_cd_is_no_evidence(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {"main.py": SERVED_APP, "run.sh": "uvicorn main:app\n"})
    finding, _ = left_out(repo)
    assert finding.reason == "nothing in the repository runs main:app from ./"


def test_a_run_reference_to_another_app_leaves_the_backend_out(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {"worker/asgi.py": "X = 1\n", "Makefile": "worker:\n\tgunicorn worker.asgi:application\n"})
    finding, _ = left_out(repo)
    assert finding.reason == f"Makefile:2 runs worker.asgi:application{NOT_THIS_APP}"


def test_a_compose_build_context_anchors_its_command(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "api/main.py": SERVED_APP,
            "api/Dockerfile": IMAGE,
            "compose.yaml": "services:\n  api:\n    build: ./api\n    command: uvicorn main:app\n",
        },
    )
    assert proven(repo) == config("api", "main:app")


def test_a_compose_service_without_a_build_is_no_evidence(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "api/main.py": SERVED_APP,
            "compose.yaml": "services:\n  api:\n    image: shop\n    command: uvicorn main:app\n",
        },
    )
    finding, _ = left_out(repo)
    assert finding.reason == "nothing in the repository runs main:app from api/"


def test_docs_naming_the_end_of_a_route_resolve_under_it(isolated: Path) -> None:
    app = APP + '\n\n@app.get("/v1/items")\ndef items():\n    return []\n'
    repo = scratch_repo(isolated / "repo", {"main.py": app, "Procfile": "web: uvicorn main:app\n"})
    scratch_repo(repo, {"README.md": "# Shop\n\nList them with `GET /items`.\n"})
    commit(repo)
    assert proven(repo) == config(".", "main:app")


def test_a_console_script_is_not_another_app(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(
        repo, {"cli.py": "def main():\n    pass\n", "pyproject.toml": '[project.scripts]\nshop = "cli:main"\n'}
    )
    assert proven(repo) == config(".", "main:app")


LIBRARY_APP_WITH_ROUTES = {
    "src/svc/main.py": (
        'from lib import make_app\n\napp = make_app()\n\n\n@app.get("/orders")\ndef orders():\n    return []\n'
    )
}


def test_a_route_on_an_app_the_analysis_cannot_see_leaves_the_other_app_out(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, **LIBRARY_APP_WITH_ROUTES})
    finding, notes = left_out(repo)
    assert finding.reason == STRAY
    assert "Routes are registered outside this app at src/svc/main.py:6" in notes


def test_a_router_an_unresolved_include_reaches_by_a_class_attribute_passes(isolated: Path) -> None:
    repo = plugin_events_backend(isolated / "repo")
    assert proven(repo) == config(".", "shop.main:app", package="shop")


def test_a_router_no_unresolved_include_can_be_shown_to_reach_leaves_it_out(isolated: Path) -> None:
    repo = plugin_events_backend(isolated / "repo", bound=False)
    finding, notes = left_out(repo)
    assert finding.reason == STRAY
    assert "Routes are registered outside this app at shop/slack.py:6, shop/slack.py:11" in notes


def test_registrations_through_a_class_based_view_and_a_mount_function_are_served(isolated: Path) -> None:
    repo = controller_backend(isolated / "repo")
    assert proven(repo) == config(".", "shop.main:app", package="shop")


def test_a_function_of_the_same_name_in_another_file_is_not_the_one_handed_the_router(isolated: Path) -> None:
    fake = SERVED_APP + "\nfrom changer import register\n\nregister(app)\n"
    repo = scratch_repo(
        isolated / "repo",
        {
            **FAKE_UPSTREAM,
            "fake_upstream/main.py": fake,
            "fake_upstream/changer.py": "def register(app):\n    app.routes.clear()\n",
            "src/svc/main.py": (
                "from lib import make_app\n\nfrom svc.plugins import register\n\napp = make_app()\nregister(app)\n"
            ),
            "src/svc/plugins.py": (
                "def orders():\n    return []\n\n\ndef register(app):\n"
                '    app.add_api_route("/orders", orders, methods=["GET"])\n'
            ),
        },
    )
    finding, notes = left_out(repo)
    assert finding.reason == STRAY
    assert "Routes are registered outside this app at src/svc/plugins.py:6" in notes


def test_a_command_from_an_unknown_directory_naming_two_modules_is_not_this_app(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {**FAKE_UPSTREAM, "src/main.py": "from lib import make_app\n\napp = make_app()\n"},
    )
    scratch_repo(repo, {"start.sh": "cd src && uvicorn main:app\n"})
    finding, _ = left_out(repo)
    assert finding.reason == f"start.sh:1 runs main:app from a directory init cannot tell{NOT_THIS_APP}"


@pytest.mark.parametrize(
    ("name", "text"),
    [("run.py", "import uvicorn\n\nuvicorn.run(\n"), ("compose.yaml", "services:\n  api:\n    command: [uvicorn\n")],
    ids=["python", "compose"],
)
def test_a_run_source_that_cannot_be_parsed_leaves_the_backend_out(isolated: Path, name: str, text: str) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {name: text})
    finding, _ = left_out(repo)
    assert finding.reason == f"{name} names a server but cannot be parsed, so what it runs is not shown to be this app"


SCANNED_COMMANDS = {
    "render": ({"render.yaml": "services:\n  - type: web\n    startCommand: uvicorn svc.main:app\n"}, "render.yaml:3"),
    "fly": (
        {"fly.toml": '[processes]\napp = "gunicorn -k uvicorn.workers.UvicornWorker svc.main:app"\n'},
        "fly.toml:2",
    ),
    "k8s": (
        {
            "deploy/api.yaml": (
                "spec:\n  containers:\n    - name: api\n      args:\n        - uvicorn\n        - svc.main:app\n"
            )
        },
        "deploy/api.yaml:5",
    ),
    "systemd": ({"deploy/api.service": "[Service]\nExecStart=/usr/bin/uvicorn svc.main:app\n"}, "deploy/api.service:2"),
    "ci": (
        {".github/workflows/e2e.yml": "jobs:\n  e2e:\n    steps:\n      - run: uvicorn svc.main:app &\n"},
        ".github/workflows/e2e.yml:4",
    ),
    "subprocess": ({"serve.py": 'import subprocess\n\nsubprocess.run(["uvicorn", "svc.main:app"])\n'}, "serve.py:3"),
    "test-uvicorn-run": (
        {"tests/test_live.py": 'import uvicorn\n\nuvicorn.run("svc.main:app")\n'},
        "tests/test_live.py:3",
    ),
    "render-after-install": (
        {
            "render.yaml": (
                "services:\n  - type: web\n    startCommand: pip install -r requirements.txt && uvicorn svc.main:app\n"
            )
        },
        "render.yaml:3",
    ),
    "fly-after-install": (
        {
            "fly.toml": (
                '[processes]\napp = "poetry install && poetry run gunicorn -k uvicorn.workers.UvicornWorker '
                'svc.main:app"\n'
            )
        },
        "fly.toml:2",
    ),
    "k8s-command-args": (
        {
            "deploy/api.yaml": (
                'spec:\n  containers:\n    - name: api\n      command: ["uvicorn"]\n'
                '      args: ["svc.main:app", "--port", "80"]\n'
            )
        },
        "deploy/api.yaml:4",
    ),
    "k8s-command-args-block": (
        {
            "deploy/api.yaml": (
                "spec:\n  containers:\n    - name: api\n      command:\n        - uvicorn\n      args:\n"
                "        - svc.main:app\n"
            )
        },
        "deploy/api.yaml:5",
    ),
    "folded-yaml": (
        {"render.yaml": "services:\n  - type: web\n    startCommand: >\n      uvicorn\n      svc.main:app\n"},
        "render.yaml:4",
    ),
}


@pytest.mark.parametrize(("files", "where"), SCANNED_COMMANDS.values(), ids=SCANNED_COMMANDS.keys())
def test_a_server_command_anywhere_leaves_another_app_out(isolated: Path, files: dict[str, str], where: str) -> None:
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, **files})
    finding, _ = left_out(repo)
    assert finding.reason.startswith(f"{where} runs svc.main:app"), finding.reason
    assert finding.reason.endswith(NOT_THIS_APP)


def test_hypercorn_serve_of_another_app_leaves_it_out(isolated: Path) -> None:
    serve = (
        "import asyncio\n\nfrom hypercorn.asyncio import serve\nfrom hypercorn.config import Config\n"
        "from lib import make_app\n\napp = make_app()\nasyncio.run(serve(app, Config()))\n"
    )
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, "src/svc/__main__.py": serve})
    finding, _ = left_out(repo)
    assert finding.reason == f"src/svc/__main__.py:8 runs app of src/svc/__main__.py{NOT_THIS_APP}"


@pytest.mark.parametrize("copy", ["COPY ./app ./app\n", "COPY . .\n"], ids=["app-dir", "everything"])
def test_a_dockerfile_copying_into_its_workdir_runs_the_app(isolated: Path, copy: str) -> None:
    dockerfile = f'FROM python\nWORKDIR /app\nCOPY requirements.txt .\n{copy}CMD ["uvicorn", "app.main:app"]\n'
    repo = scratch_repo(
        isolated / "repo",
        {"app/__init__.py": "", "app/main.py": SERVED_APP, "requirements.txt": "fastapi\n", "Dockerfile": dockerfile},
    )
    assert proven(repo) == config(".", "app.main:app", package="app")


@pytest.mark.parametrize(
    "files",
    [
        {"serve.py": 'import subprocess\n\nAPP = "svc.main:app"\nsubprocess.run(["uvicorn", APP])\n'},
        {"deploy/api.yaml": 'args: ["uvicorn", "$(APP_MODULE)"]\n'},
    ],
    ids=["python-variable", "yaml-variable"],
)
def test_an_argv_whose_app_is_a_variable_leaves_another_app_out(isolated: Path, files: dict[str, str]) -> None:
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, **files})
    finding, _ = left_out(repo)
    assert finding.reason.endswith(f"runs an app{NOT_THIS_APP}"), finding.reason


def test_a_test_serving_an_object_it_builds_is_not_another_app(isolated: Path) -> None:
    repo = lone_main(isolated / "repo")
    conftest = (
        "import uvicorn\nfrom starlette.applications import Starlette\n\n\n"
        "def live_server():\n    stub = Starlette()\n    uvicorn.run(stub, port=9000)\n"
    )
    scratch_repo(repo, {"tests/conftest.py": conftest})
    assert proven(repo) == config(".", "main:app")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("package.json", '{"name": "shop", "description": "Serve it with uvicorn --reload during development"}\n'),
        ("pyproject.toml", '[project]\nname = "shop"\ndescription = "Run gunicorn -k uvicorn workers in production"\n'),
        ("app.json", '{"summary": "uvicorn svc.main:app is the old entry point"}\n'),
    ],
    ids=["package-json", "pyproject", "json-summary"],
)
def test_words_in_a_description_are_not_a_command(isolated: Path, name: str, text: str) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, {name: text})
    assert proven(repo) == config(".", "main:app")


SLACK_IDS = 'class ActionIds:\n    tags = "tags-multi-select"\n'
ENUM_IDS = 'from enum import StrEnum\n\n\nclass ActionIds(StrEnum):\n    tags = "tags-multi-select"\n'
UPDATE_FIELDS = "def update(obj, data):\n    for key, value in data.items():\n        setattr(obj, key, value)\n"
FORM_TAGS = "class Form:\n    def __init__(self):\n        self.tags = []\n"


def slack_handlers(repo: Path, ids: str, extra: dict[str, str]) -> None:
    scratch_repo(
        repo,
        {
            "slack/__init__.py": "",
            "slack/ids.py": ids,
            "slack/bolt.py": "from slack_bolt import App\n\napp = App()\n",
            "slack/handlers.py": (
                "from slack.bolt import app\nfrom slack.ids import ActionIds\n\n\n"
                "@app.options(ActionIds.tags)\ndef tags():\n    return []\n"
            ),
            **extra,
        },
    )


@pytest.mark.parametrize(
    ("ids", "extra"),
    [
        (SLACK_IDS, {}),
        (SLACK_IDS, {"svc/models.py": UPDATE_FIELDS}),
        (ENUM_IDS, {"svc/forms.py": FORM_TAGS}),
        (ENUM_IDS, {"svc/forms.py": "from slack.ids import ActionIds\n\nsetattr(ActionIds, 'tags', '/x')\n"}),
    ],
    ids=["class-constant", "setattr-on-an-instance", "enum-member-name-written-elsewhere", "enum-member"],
)
def test_a_registration_whose_path_is_not_an_http_path_is_not_a_route(
    isolated: Path, ids: str, extra: dict[str, str]
) -> None:
    repo = lone_main(isolated / "repo")
    slack_handlers(repo, ids, extra)
    assert proven(repo) == config(".", "main:app")


@pytest.mark.parametrize(
    "extra",
    [
        {"svc/forms.py": FORM_TAGS},
        {"svc/admin.py": "from slack.ids import ActionIds\n\n\ndef rename(key):\n    setattr(ActionIds, key, '/x')\n"},
        {"svc/admin.py": "import slack.ids as ids\n\n\ndef rename(key):\n    setattr(ids.ActionIds, key, '/x')\n"},
    ],
    ids=["attribute-written-elsewhere", "setattr-on-the-class", "setattr-through-a-module"],
)
def test_a_class_constant_something_may_rebind_counts_as_a_route(isolated: Path, extra: dict[str, str]) -> None:
    repo = lone_main(isolated / "repo")
    slack_handlers(repo, SLACK_IDS, extra)
    finding, _ = left_out(repo)
    assert finding.reason == STRAY


def test_a_registration_whose_path_constant_is_an_http_path_is_a_route(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            **FAKE_UPSTREAM,
            "src/svc/paths.py": 'ORDERS = "/orders"\n',
            "src/svc/main.py": (
                "from lib import make_app\n\nfrom svc.paths import ORDERS\n\napp = make_app()\n\n\n"
                "@app.get(ORDERS)\ndef orders():\n    return []\n"
            ),
        },
    )
    finding, _ = left_out(repo)
    assert finding.reason == STRAY


SHADOWED_PATHS = {
    "loop-target": 'name = "orders-service"\nfor name in ("/orders",):\n    app.add_api_route(name, orders)\n',
    "rebound": 'ORDERS = "orders"\nORDERS = "/" + ORDERS\napp.add_api_route(ORDERS, orders)\n',
    "parameter": (
        'path = "x"\n\n\ndef register(path):\n    app.add_api_route(path, orders)\n\n\nregister("/orders")\n'
    ),
    "comprehension-target": 'p = "x"\n[app.add_api_route(p, orders) for p in ("/orders",)]\n',
    "nested-comprehension": 'p = "x"\n{q: [app.add_api_route(p, orders) for p in q] for q in (("/orders",),)}\n',
    "star-import-after": 'p = "x"\nfrom svc.paths import *\napp.add_api_route(p, orders)\n',
    "star-import-before": 'from svc.paths import *\np = "x"\napp.add_api_route(p, orders)\n',
    "setattr-on-the-module": (
        'import sys\n\np = "x"\nsetattr(sys.modules[__name__], "p", "/orders")\napp.add_api_route(p, orders)\n'
    ),
    "setattr-of-any-name-on-the-module": (
        'import sys\n\np = "x"\nfor key in ("p",):\n    setattr(sys.modules[__name__], key, "/orders")\n'
        "app.add_api_route(p, orders)\n"
    ),
    "globals": 'p = "x"\nglobals()["p"] = "/orders"\napp.add_api_route(p, orders)\n',
    "class-attribute-setattr": (
        'class Paths:\n    ORDERS = "x"\n\n\nfor key in ("ORDERS",):\n    setattr(Paths, key, "/orders")\n'
        "app.add_api_route(Paths.ORDERS, orders)\n"
    ),
}


@pytest.mark.parametrize("tail", SHADOWED_PATHS.values(), ids=SHADOWED_PATHS.keys())
def test_a_path_name_with_more_than_one_value_counts_as_a_route(isolated: Path, tail: str) -> None:
    real = "from lib import make_app\n\napp = make_app()\n\n\ndef orders():\n    return []\n\n\n" + tail
    paths = {"src/svc/paths.py": 'p = "/orders"\n'}
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, **paths, "src/svc/main.py": real})
    finding, _ = left_out(repo)
    assert finding.reason == STRAY


def test_a_registration_on_an_import_of_another_module_of_the_same_name_is_not_served(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            **FAKE_UPSTREAM,
            "backend/main.py": "from lib import make_app\n\napp = make_app()\n",
            "backend/routes.py": 'from main import app\n\n\n@app.get("/orders")\ndef orders():\n    return []\n',
        },
    )
    finding, notes = left_out(repo)
    assert finding.reason == STRAY
    assert "Routes are registered outside this app at backend/routes.py:4" in notes


LONE_PACKAGES = {
    "conda": {"environment.yml": "name: shop\ndependencies:\n  - python=3.12\n  - uvicorn\n  - gunicorn\n"},
    "dependabot": {
        ".github/dependabot.yml": (
            "version: 2\nupdates:\n  - package-ecosystem: pip\n    groups:\n      web:\n        patterns:\n"
            "          - uvicorn\n          - fastapi\n"
        )
    },
    "ansible": {
        "deploy/site.yml": (
            "- hosts: web\n  tasks:\n    - pip:\n        name:\n          - uvicorn\n          - gunicorn\n"
        )
    },
    "pre-commit": {
        ".pre-commit-config.yaml": (
            'repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        additional_dependencies: ["uvicorn"]\n'
            "        args: [--strict]\n"
        )
    },
}


CONTINUED_INSTALLS = {
    "dockerfile": {"Dockerfile": "FROM python:3.12\nRUN pip install \\\n    uvicorn \\\n    gunicorn\n"},
    "ci-run-block": {
        ".github/workflows/ci.yml": (
            "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          pip install \\\n"
            "            uvicorn \\\n            gunicorn\n          pytest\n"
        )
    },
    "shell-script": {"scripts/setup.sh": "#!/bin/sh\nset -e\npip install \\\n  uvicorn \\\n  gunicorn\n"},
}


@pytest.mark.parametrize("files", CONTINUED_INSTALLS.values(), ids=CONTINUED_INSTALLS.keys())
def test_a_server_on_a_continued_install_line_is_a_package(isolated: Path, files: dict[str, str]) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, files)
    assert proven(repo) == config(".", "main:app")


@pytest.mark.parametrize("files", LONE_PACKAGES.values(), ids=LONE_PACKAGES.keys())
def test_a_server_named_alone_outside_a_command_is_a_package(isolated: Path, files: dict[str, str]) -> None:
    repo = lone_main(isolated / "repo")
    scratch_repo(repo, files)
    assert proven(repo) == config(".", "main:app")


SPLIT_COMMANDS = {
    "systemd-continuation": (
        {
            "deploy/api.service": (
                "[Service]\nExecStart=/usr/bin/gunicorn \\\n    -k uvicorn.workers.UvicornWorker svc.main:app\n"
            )
        },
        "deploy/api.service:2",
    ),
    "yaml-literal-continuation": (
        {
            ".github/workflows/e2e.yml": (
                "jobs:\n  e2e:\n    steps:\n      - run: |\n          gunicorn \\\n            svc.main:app &\n"
            )
        },
        ".github/workflows/e2e.yml:5",
    ),
    "python-m-with-args": (
        {
            "deploy/api.yaml": (
                'containers:\n  - name: api\n    command: ["python", "-m", "uvicorn"]\n    args: ["svc.main:app"]\n'
            )
        },
        "deploy/api.yaml:3",
    ),
    "scalar-command-with-args": (
        {"deploy/api.yaml": 'containers:\n  - name: api\n    command: uvicorn\n    args: ["svc.main:app"]\n'},
        "deploy/api.yaml:3",
    ),
    "pm2": (
        {
            "ecosystem.config.json": (
                '{"apps": [{"name": "api", "script": "uvicorn", "args": "svc.main:app --port 80"}]}\n'
            )
        },
        "ecosystem.config.json:1",
    ),
}


@pytest.mark.parametrize(("files", "where"), SPLIT_COMMANDS.values(), ids=SPLIT_COMMANDS.keys())
def test_a_server_command_split_across_lines_or_keys_leaves_another_app_out(
    isolated: Path, files: dict[str, str], where: str
) -> None:
    repo = scratch_repo(isolated / "repo", {**FAKE_UPSTREAM, **files})
    finding, _ = left_out(repo)
    assert finding.reason.startswith(f"{where} runs svc.main:app"), finding.reason


def task_runner_repo(root: Path, package_dir: str) -> Path:
    """A backend whose only run reference is a poe task in its ``pyproject.toml``, which a root ``package.json``
    script calls.
    """
    return scratch_repo(
        root,
        {
            f"{package_dir}/svc_api/__init__.py": "",
            f"{package_dir}/svc_api/main.py": SERVED_APP,
            "backend/pyproject.toml": (
                '[project]\nname = "svc-api"\nversion = "0.1.0"\n\n[tool.poe.tasks]\n'
                'dev = "uvicorn svc_api.main:app --reload --host 127.0.0.1 --port 8000"\n'
            ),
            "package.json": '{"scripts": {"api": "cd backend && uv run poe dev"}}\n',
        },
    )


def test_a_poe_task_proves_the_backend_it_runs_end_to_end(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = task_runner_repo(isolated / "repo", "backend")
    commit(repo)
    before = snapshot(repo)
    capsys.readouterr()
    assert repo_init.main(["--repo-root", str(repo), "--dry-run", "--verbose"]) == 0
    out = capsys.readouterr().out
    assert "  backend   svc_api.main:app in backend/\n" in out
    assert "backend/svc_api/main.py, package svc_api" in flat(out)
    assert "run by backend/pyproject.toml [tool.poe.tasks] dev" in flat(out)
    assert "left out" not in out
    assert proven(repo) == config("backend", "svc_api.main:app", "svc_api")
    assert snapshot(repo) == before


HATCHLING = '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n\n'


def test_a_task_above_a_src_layout_it_does_not_install_does_not_prove_it(isolated: Path) -> None:
    # Without a build backend the project is not installed, so the command cannot import svc_api from backend/.
    repo = task_runner_repo(isolated / "repo", "backend/src")
    finding, notes = left_out(repo)
    assert finding.reason == "nothing in the repository runs svc_api.main:app from backend/src/", finding.reason
    assert (
        "backend/pyproject.toml [tool.poe.tasks] dev runs it, but not from backend/src/: "
        "backend/pyproject.toml names no build backend known to ship src/ by default"
    ) in notes
    assert finding.candidates == (config("backend/src", "svc_api.main:app", "svc_api"),)


SRC_PROJECT = '[project]\nname = "svc-api"\nversion = "0.1.0"\n'
SRC_TASKS = {
    "poe": f'{SRC_PROJECT}\n[tool.poe.tasks]\ndev = "uvicorn svc_api.main:app --reload"\n',
    "pdm": f'{SRC_PROJECT}\n[tool.pdm.scripts]\ndev = "uvicorn svc_api.main:app --reload"\n',
    "hatch": f'{SRC_PROJECT}\n[tool.hatch.envs.default.scripts]\ndev = "cd {{root}} && uvicorn svc_api.main:app"\n',
}
SRC_TASK_WHERE = {
    "poe": "backend/pyproject.toml [tool.poe.tasks] dev",
    "pdm": "backend/pyproject.toml [tool.pdm.scripts] dev",
    "hatch": "backend/pyproject.toml [tool.hatch.envs.default.scripts] dev",
    "makefile": "Makefile:2",
}


def src_layout_backend(root: Path, pyproject: str, **extra: str) -> Path:
    """``backend/src/svc_api``, a project its tools install, beside a frontend that starts it from the root."""
    return scratch_repo(
        root,
        {
            "backend/src/svc_api/__init__.py": "",
            "backend/src/svc_api/main.py": SERVED_APP,
            "backend/pyproject.toml": HATCHLING + pyproject,
            "package.json": '{"scripts": {"api": "cd backend && uv run poe dev"}}\n',
            **extra,
        },
    )


@pytest.mark.parametrize("runner", [*SRC_TASKS, "makefile"])
def test_a_task_or_runner_from_the_project_directory_proves_a_src_layout(isolated: Path, runner: str) -> None:
    if runner == "makefile":
        repo = src_layout_backend(
            isolated / "repo", SRC_PROJECT, Makefile="api:\n\tcd backend && uv run uvicorn svc_api.main:app\n"
        )
    else:
        repo = src_layout_backend(isolated / "repo", SRC_TASKS[runner])
    assert proven(repo) == config("backend/src", "svc_api.main:app", "svc_api")
    assert backend(repo).detail[0].endswith(f"run by {SRC_TASK_WHERE[runner]}")


SRC_LEFT_OUT = {
    "task-cwd": (
        {
            "backend/pyproject.toml": HATCHLING
            + SRC_PROJECT
            + '[tool.poe.tasks.dev]\ncmd = "uvicorn svc_api.main:app"\ncwd = "."\n'
        },
        "the task sets its directory or environment",
    ),
    "poe-simple-executor": (
        {
            "backend/pyproject.toml": HATCHLING
            + SRC_PROJECT
            + '[tool.poe]\nexecutor = "simple"\n\n[tool.poe.tasks]\ndev = "uvicorn svc_api.main:app"\n'
        },
        "its poe executor (simple) may not be the project's environment",
    ),
    "hatch-skip-install": (
        {
            "backend/pyproject.toml": HATCHLING + SRC_PROJECT + "[tool.hatch.envs.default]\nskip-install = true\n\n"
            '[tool.hatch.envs.default.scripts]\ndev = "cd {root} && uvicorn svc_api.main:app"\n'
        },
        "the hatch environment default may not install the project",
    ),
    "uv-run-package": (
        {"Makefile": "api:\n\tcd backend && uv run --package other uvicorn svc_api.main:app\n"},
        "uv run --package may run another project or environment",
    ),
    "two-packages": (
        {"backend/src/tools/__init__.py": "", "backend/src/tools/cli.py": "X = 1\n"},
        "backend/src/ holds 2 top-level packages, not one",
    ),
    "module-in-src": ({"backend/src/conftest_helpers.py": "X = 1\n"}, "backend/src/ holds a module of its own"),
    "wheel-packages": (
        {
            "backend/pyproject.toml": HATCHLING
            + SRC_PROJECT
            + '[tool.hatch.build.targets.wheel]\npackages = ["src/svc_api", "scripts"]\n\n'
            '[tool.poe.tasks]\ndev = "uvicorn svc_api.main:app"\n'
        },
        "sets packages in [tool.hatch.build.targets.wheel]",
    ),
    "setup-py": ({"backend/setup.py": "from setuptools import setup\n\nsetup()\n"}, "has a setup.py beside it"),
    "uv-package-false": (
        {
            "backend/pyproject.toml": HATCHLING
            + SRC_PROJECT
            + '[tool.uv]\npackage = false\n\n[tool.poe.tasks]\ndev = "uvicorn svc_api.main:app"\n'
        },
        "says its project is not installed",
    ),
    "workspace-root": (
        {
            "backend/pyproject.toml": HATCHLING
            + SRC_PROJECT
            + '[tool.uv.workspace]\nmembers = []\n\n[tool.poe.tasks]\ndev = "uvicorn svc_api.main:app"\n'
        },
        "is a uv workspace root",
    ),
    "locked-from-an-index": (
        {
            "backend/uv.lock": FASTAPI_LOCK
            + '\n[[package]]\nname = "svc-api"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        },
        "svc_api is also the name of a standard-library module or a package the lock installs",
    ),
    "shadowed-at-the-project-root": (
        {"backend/svc_api/__init__.py": ""},
        "backend/svc_api beside backend/src/svc_api is imported first from backend",
    ),
}


@pytest.mark.parametrize(("files", "reason"), SRC_LEFT_OUT.values(), ids=SRC_LEFT_OUT.keys())
def test_a_src_layout_the_environment_may_not_give_the_command_is_left_out(
    isolated: Path, files: dict[str, str], reason: str
) -> None:
    repo = src_layout_backend(isolated / "repo", SRC_TASKS["poe"])
    scratch_repo(repo, files)
    finding, notes = left_out(repo)
    assert reason in " ".join((finding.reason, *notes)), finding.reason
    assert [candidate.app for candidate in finding.candidates] == ["svc_api.main:app"]


ENTRYPOINT = HATCHLING + '[project]\nname = "pkg"\nversion = "0.1.0"\n\n[tool.fastapi]\nentrypoint = "pkg.main:app"\n'


def test_a_fastapi_entrypoint_proves_a_clean_src_layout(isolated: Path) -> None:
    files = {"src/pkg/__init__.py": "", "src/pkg/main.py": SERVED_APP, "pyproject.toml": ENTRYPOINT}
    repo = scratch_repo(isolated / "repo", files)
    assert proven(repo) == config("src", "pkg.main:app", "pkg")


def test_a_fastapi_entrypoint_with_two_packages_under_src_is_left_out(isolated: Path) -> None:
    files = {"src/pkg/__init__.py": "", "src/pkg/main.py": SERVED_APP, "pyproject.toml": ENTRYPOINT}
    repo = scratch_repo(isolated / "repo", {**files, "src/other/__init__.py": ""})
    finding, notes = left_out(repo)
    assert finding.reason == "nothing in the repository runs pkg.main:app from src/"
    assert (
        "pyproject.toml [tool.fastapi] entrypoint runs it, but not from src/: src/ holds 2 top-level packages, not one"
    ) in notes
    assert finding.candidates == (config("src", "pkg.main:app", "pkg"),)


SERVE = "uvicorn main:app"
RUN_SOURCES = {
    "command": ({"Procfile": f"web: {SERVE}\n"}, "run by Procfile:1"),
    "code": (
        {"run.py": 'import uvicorn\n\nuvicorn.run("main:app")\n'},
        "run by run.py:3",
    ),
    "compose": (
        {
            "compose.yaml": f"services:\n  api:\n    build: .\n    command: {SERVE}\n",
            "Dockerfile": "FROM python:3.14\nWORKDIR /app\nCOPY . .\n",
        },
        "run by compose.yaml (services.api.command)",
    ),
    "entrypoint": (
        {"pyproject.toml": '[tool.fastapi]\nentrypoint = "main:app"\n'},
        "run by pyproject.toml [tool.fastapi] entrypoint",
    ),
    "several-the-first-only": (
        {
            "Procfile": f"web: {SERVE}\n",
            "Makefile": f"api:\n\t{SERVE}\n",
            "serve.sh": f'cd "$(dirname "$0")"\n{SERVE}\n',
        },
        "run by Makefile:2",
    ),
    "two-lines-of-a-file": (
        {"Makefile": f"api:\n\t{SERVE}\n" + "\n" * 8 + f"again:\n\t{SERVE}\n"},
        "run by Makefile:2",
    ),
}


@pytest.mark.parametrize(("files", "source"), RUN_SOURCES.values(), ids=RUN_SOURCES.keys())
def test_a_proven_backend_row_names_one_run_source(isolated: Path, files: dict[str, str], source: str) -> None:
    repo = scratch_repo(isolated / "repo", {"main.py": SERVED_APP, **files})
    assert backend(repo).source == source


BUILDER = (
    "FROM python:3.14-slim AS builder\n"
    "COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/\n"
    "WORKDIR /app\n"
    "COPY pyproject.toml uv.lock ./\n"
    "RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-install-project --no-editable\n"
    "COPY . .\n"
    "RUN uv sync --locked --no-editable\n\n"
)
RUNTIME = (
    "FROM python:3.14-slim\n"
    "WORKDIR /app\n"
    "COPY --from=builder /app/.venv /app/.venv\n"
    'ENV PATH="/app/.venv/bin:$PATH"\n'
    'CMD ["uvicorn", "pkg.main:app", "--host", "0.0.0.0", "--port", "8000"]\n'
)


# A second module of the name, so an image proves the app only where init follows it.
LEGACY_PKG = {"legacy/pkg/__init__.py": "", "legacy/pkg/main.py": "app = object()\n"}
LEGACY_APP = {"legacy/app/__init__.py": "", "legacy/app/main.py": "app = object()\n"}


def venv_image(root: Path, dockerfile: str, **extra: str) -> Path:
    """A ``src/pkg`` project whose image installs it into a venv in one stage and copies only that venv into
    the stage that runs it, from a ``WORKDIR`` that holds no source.
    """
    return scratch_repo(
        root,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/main.py": SERVED_APP,
            "pyproject.toml": HATCHLING + '[project]\nname = "pkg"\nversion = "0.1.0"\n',
            "uv.lock": FASTAPI_LOCK,
            "Dockerfile": dockerfile,
            **extra,
        },
    )


VENV_IMAGES: dict[str, tuple[str, dict[str, str]]] = {
    "uv-sync": (BUILDER + RUNTIME, {}),
    "project-environment": (
        BUILDER.replace("WORKDIR /app\n", "WORKDIR /app\nENV UV_PROJECT_ENVIRONMENT=/opt/venv\n")
        + RUNTIME.replace("/app/.venv", "/opt/venv"),
        {},
    ),
    "pip-into-a-venv": (
        "FROM python:3.14-slim AS build\nRUN python -m venv /opt/venv\nWORKDIR /src\nCOPY . .\n"
        "RUN /opt/venv/bin/pip install --no-cache-dir .\n\n"
        + RUNTIME.replace("/app/.venv", "/opt/venv").replace("--from=builder", "--from=build"),
        {},
    ),
    "migrations-beside-the-venv": (
        BUILDER + RUNTIME.replace("ENV PATH", "COPY alembic.ini migrations/ ./\nENV PATH"),
        {"alembic.ini": "[alembic]\n", "migrations/env.py": "X = 1\n"},
    ),
    "compose": (
        BUILDER + RUNTIME.replace('CMD ["uvicorn", "pkg.main:app", "--host", "0.0.0.0", "--port", "8000"]\n', ""),
        {"compose.yaml": "services:\n  api:\n    build: .\n    command: uvicorn pkg.main:app --port 9000\n"},
    ),
    "lock-globs": (
        BUILDER.replace("uv.lock ./", "uv.lock* ./")
        + RUNTIME.replace("ENV PATH", "COPY pyproject.toml uv.lock* ./\nENV PATH"),
        {".dockerignore": ".venv\n**/__pycache__\n"},
    ),
}


@pytest.mark.parametrize(("dockerfile", "extra"), VENV_IMAGES.values(), ids=VENV_IMAGES.keys())
def test_an_image_running_the_venv_it_built_proves_the_src_layout(
    isolated: Path, dockerfile: str, extra: dict[str, str]
) -> None:
    repo = venv_image(isolated / "repo", dockerfile, **extra)
    assert proven(repo) == config("src", "pkg.main:app", "pkg", "uv.lock")
    where = "compose.yaml (services.api.command)" if "compose.yaml" in extra else "Dockerfile:"
    assert f"run by {where}" in backend(repo).detail[0]


VENV_LEFT_OUT = {
    "dependencies-only": (
        BUILDER.replace("RUN uv sync --locked --no-editable\n", "") + RUNTIME,
        "it copies no one venv an earlier stage installs the project into, at the same path",
    ),
    "editable": (
        BUILDER.replace("RUN uv sync --locked --no-editable\n", "RUN uv sync --locked\n") + RUNTIME,
        "/app/.venv holds the project installed editable",
    ),
    "a-package-copied-into-the-workdir": (
        BUILDER + RUNTIME.replace("ENV PATH", "COPY stub/ ./pkg/\nENV PATH"),
        "its working directory may hold pkg",
    ),
    "pythonpath": (
        BUILDER + RUNTIME.replace("ENV PATH", "ENV PYTHONPATH=/app/lib\nENV PATH"),
        "the runtime stage sets PYTHONPATH",
    ),
    "the-whole-workdir": (
        BUILDER + RUNTIME.replace("COPY --from=builder /app/.venv /app/.venv", "COPY --from=builder /app /app"),
        "it copies no one venv an earlier stage installs the project into, at the same path",
    ),
    "venv-moved": (
        BUILDER + RUNTIME.replace("/app/.venv /app/.venv", "/app/.venv /opt/venv"),
        "it copies no one venv an earlier stage installs the project into, at the same path",
    ),
    "venv-not-on-path": (
        BUILDER + RUNTIME.replace('ENV PATH="/app/.venv/bin:$PATH"\n', ""),
        "uvicorn is not the one in /app/.venv/bin",
    ),
    "bind-mounted-source": (
        BUILDER.replace("RUN uv sync --locked --no-editable", "RUN --mount=type=bind,target=/app uv sync --no-editable")
        + RUNTIME,
        "a RUN, ENV or ARG of the image installs or configures in a way init cannot read",
    ),
    "compose-volume": (
        BUILDER + RUNTIME.replace('CMD ["uvicorn", "pkg.main:app", "--host", "0.0.0.0", "--port", "8000"]\n', ""),
        "the compose service api sets its working directory, volumes or import path",
    ),
}


def with_an_unread_step(dockerfile: str) -> str:
    """``dockerfile`` whose builder also has an install init cannot read."""
    return dockerfile.replace(
        "FROM python:3.14-slim\n", "RUN $VENV/bin/pip install ./plugins\n\nFROM python:3.14-slim\n"
    )


def test_an_unread_install_beside_a_read_one_leaves_the_only_module_of_the_name_proven(isolated: Path) -> None:
    dockerfile = with_an_unread_step(BUILDER + RUNTIME)
    assert proven(venv_image(isolated / "repo", dockerfile)) == config("src", "pkg.main:app", "pkg", "uv.lock")
    finding, notes = left_out(venv_image(isolated / "rival", dockerfile, **LEGACY_PKG))
    assert "installs or configures in a way init cannot read" in " ".join((finding.reason, *notes))


@pytest.mark.parametrize("where", ["tests", "examples", "other"])
def test_an_unread_image_elsewhere_proves_nothing(isolated: Path, where: str) -> None:
    dockerfile = BUILDER + RUNTIME.replace('CMD ["uvicorn", "pkg.main:app"', 'CMD ["true"')
    repo = venv_image(isolated / "repo", dockerfile, **LEGACY_PKG)
    (repo / where).mkdir(exist_ok=True)
    (repo / where / "Dockerfile").write_text(with_an_unread_step(BUILDER + RUNTIME), encoding="utf-8")
    commit(repo)
    left_out(repo)


def test_a_build_argument_for_uv_s_own_version_changes_no_install(isolated: Path) -> None:
    dockerfile = (BUILDER + RUNTIME).replace("RUN uv sync", "ARG UV_VERSION=0.9\nRUN uv sync", 1)
    assert proven(venv_image(isolated / "repo", dockerfile)) == config("src", "pkg.main:app", "pkg", "uv.lock")


def test_a_build_argument_that_picks_another_project_is_not_a_readable_install(isolated: Path) -> None:
    dockerfile = (BUILDER + RUNTIME).replace("RUN uv sync", "ARG UV_PROJECT=stub\nRUN uv sync", 1)
    finding, notes = left_out(venv_image(isolated / "repo", dockerfile, **LEGACY_PKG))
    assert "in a way init cannot read" in " ".join((finding.reason, *notes)), finding.reason


@pytest.mark.parametrize("stub", [False, True], ids=["no-stub", "stub"])
def test_an_unread_step_beside_the_install_of_another_project_proves_nothing(isolated: Path, *, stub: bool) -> None:
    copied = "COPY stub/ ./pkg/\n" if stub else ""
    dockerfile = with_an_unread_step(BUILDER + RUNTIME).replace('CMD ["uvicorn"', f'{copied}CMD ["uvicorn"')
    project = HATCHLING + '[project]\nname = "{}"\nversion = "0.1.0"\n'
    repo = scratch_repo(
        isolated / "repo",
        {
            "src/core/__init__.py": "",
            "pyproject.toml": project.format("core"),
            "uv.lock": FASTAPI_LOCK,
            "backend/src/pkg/__init__.py": "",
            "backend/src/pkg/main.py": SERVED_APP,
            "backend/pyproject.toml": project.format("pkg"),
            "backend/uv.lock": FASTAPI_LOCK,
            "stub/__init__.py": "",
            "Dockerfile": dockerfile,
            **LEGACY_PKG,
        },
    )
    left_out(repo)


@pytest.mark.parametrize("unread", [False, True], ids=["read", "unread-step"])
@pytest.mark.parametrize(("dockerfile", "reason"), VENV_LEFT_OUT.values(), ids=VENV_LEFT_OUT.keys())
def test_an_image_whose_venv_may_not_give_the_command_its_package_is_left_out(
    isolated: Path, dockerfile: str, reason: str, *, unread: bool
) -> None:
    # With no readable install to judge, the unread step is the reason.
    unjudged = unread and dockerfile in [VENV_LEFT_OUT[key][0] for key in ("dependencies-only", "the-whole-workdir")]
    dockerfile = with_an_unread_step(dockerfile) if unread else dockerfile
    extra = {"stub/__init__.py": "", **LEGACY_PKG}
    if "compose" in reason:
        extra["compose.yaml"] = (
            "services:\n  api:\n    build: .\n    volumes: ['./:/app']\n    command: uvicorn pkg.main:app\n"
        )
    repo = venv_image(isolated / "repo", dockerfile, **extra)
    finding, notes = left_out(repo)
    said = " ".join((finding.reason, *notes))
    assert ("in a way init cannot read" if unjudged else reason) in said, finding.reason
    assert finding.candidates == (config("src", "pkg.main:app", "pkg", "uv.lock"),)


@pytest.mark.parametrize(
    ("readme", "reason"),
    [
        ("The browser calls `/api/*`.", None),
        ("The browser calls `/api/*`, as in `GET /api/items`.", None),
        ("The browser calls `/api/*`, as in `GET /api/orders`.", "the docs name routes it does not serve: "),
    ],
    ids=["prefix-only", "prefix-and-ok", "prefix-and-failing"],
)
def test_docs_that_name_only_the_start_of_its_routes_do_not_leave_it_out(
    isolated: Path, readme: str, reason: str | None
) -> None:
    repo = flat_backend(isolated / "repo")
    scratch_repo(repo, {"README.md": f"# Shop\n\n{readme}\n"})
    commit(repo)
    if reason is None:
        assert proven(repo) == config(".", "main:app")
    else:
        finding, _ = left_out(repo)
        assert finding.reason.startswith(f"{reason}GET /api/orders"), finding.reason


SRC_DEFAULTS = {
    "setuptools-find": '[tool.setuptools.packages.find]\nwhere = ["src"]\n',
    "setuptools-package-dir": '[tool.setuptools.package-dir]\n"" = "src"\n',
    "hatch-packages": '[tool.hatch.build.targets.wheel]\npackages = ["src/pkg"]\n',
    "poetry-packages": '[tool.poetry]\npackages = [{ include = "pkg", from = "src" }]\n',
}


@pytest.mark.parametrize("setting", SRC_DEFAULTS.values(), ids=SRC_DEFAULTS.keys())
def test_a_discovery_setting_that_spells_out_the_src_default_keeps_it_proven(isolated: Path, setting: str) -> None:
    files = {"src/pkg/__init__.py": "", "src/pkg/main.py": SERVED_APP, "pyproject.toml": f"{ENTRYPOINT}\n{setting}"}
    repo = scratch_repo(isolated / "repo", files)
    assert proven(repo) == config("src", "pkg.main:app", "pkg")


@pytest.mark.parametrize(
    ("setup_cfg", "proves"),
    [("[flake8]\nmax-line-length = 120\n", True), ("[options]\npackages = find:\n", False)],
    ids=["tool-config-only", "packages"],
)
def test_a_setup_cfg_leaves_it_out_only_when_it_says_what_the_build_ships(
    isolated: Path, setup_cfg: str, proves: bool
) -> None:
    files = {"src/pkg/__init__.py": "", "src/pkg/main.py": SERVED_APP, "pyproject.toml": ENTRYPOINT}
    repo = scratch_repo(isolated / "repo", {**files, "setup.cfg": setup_cfg})
    if proves:
        assert proven(repo) == config("src", "pkg.main:app", "pkg")
    else:
        finding, notes = left_out(repo)
        assert "setup.cfg sets what the build ships" in " ".join((finding.reason, *notes)), finding.reason


def test_hatch_run_in_an_environment_that_sets_env_vars_is_left_out(isolated: Path) -> None:
    pyproject = SRC_PROJECT + '\n[tool.hatch.envs.default.env-vars]\nPYTHONPATH = "legacy"\n'
    makefile = "api:\n\tcd backend && hatch run uvicorn svc_api.main:app\n"
    repo = src_layout_backend(isolated / "repo", pyproject, Makefile=makefile)
    finding, notes = left_out(repo)
    assert "the hatch environment default or one inheriting it sets env-vars or overrides" in " ".join(
        (finding.reason, *notes)
    )


NO_CMD = RUNTIME.replace('CMD ["uvicorn", "pkg.main:app", "--host", "0.0.0.0", "--port", "8000"]\n', "")
COMPOSE_API = "services:\n  api:\n    build: .\n    command: uvicorn pkg.main:app\n"
UNREAD = "a RUN, ENV or ARG of the image installs or configures in a way init cannot read"
PIP_BUILDER = "FROM python:3.14-slim AS builder\nRUN python -m venv /app/.venv\nWORKDIR /app\nCOPY . .\n"
PIP_PATH = 'ENV PATH="/app/.venv/bin:$PATH"\n'
MORE_VENV_LEFT_OUT: dict[str, tuple[str, dict[str, str], str]] = {
    "another-directory-in-src": (
        BUILDER.replace("COPY . .\n", "COPY legacy/ ./src/\n") + RUNTIME,
        {},
        "the project installed into /app/.venv is not one init can place",
    ),
    "cd-in-the-command": (
        BUILDER
        + RUNTIME.replace(
            'CMD ["uvicorn", "pkg.main:app", "--host", "0.0.0.0", "--port", "8000"]',
            'CMD ["sh", "-c", "cd legacy && uvicorn pkg.main:app"]',
        ),
        {},
        "it changes directory before the server starts",
    ),
    "compose-extends": (
        BUILDER + NO_CMD,
        {
            "compose.yaml": COMPOSE_API.replace(
                "    build: .\n", "    build: .\n    extends:\n      file: base.yaml\n      service: api\n"
            ),
            "base.yaml": (
                "services:\n  api:\n    volumes: ['./legacy:/app']\n    environment:\n      PYTHONPATH: /app\n"
            ),
        },
        "the compose service api may be merged with settings from another file",
    ),
    "compose-override-beside": (
        BUILDER + NO_CMD,
        {"compose.yaml": COMPOSE_API, "compose.override.yaml": "services:\n  api:\n    volumes: ['./legacy:/app']\n"},
        "the compose service api may be merged with settings from another file",
    ),
    "compose-file-beside": (
        BUILDER + NO_CMD,
        {"compose.yaml": COMPOSE_API, "compose.prod.yaml": "services:\n  api:\n    volumes: ['./legacy:/app']\n"},
        "the compose service api may be merged with settings from another file",
    ),
    "compose-file-in-dotenv": (
        BUILDER + NO_CMD,
        {"compose.yaml": COMPOSE_API, ".env": "COMPOSE_FILE=compose.yaml:deploy/extra.yaml\n"},
        "the compose service api may be merged with settings from another file",
    ),
    "editable-extras-after": (
        PIP_BUILDER + PIP_PATH + "RUN pip install . && pip install -e '.[dev]'\n\n" + RUNTIME,
        {},
        "/app/.venv holds the project installed editable",
    ),
    "editable-sync-with-an-assignment": (
        BUILDER + "RUN UV_LINK_MODE=copy uv sync --locked\n\n" + RUNTIME,
        {},
        "/app/.venv holds the project installed editable",
    ),
    "editable-workdir-path": (
        PIP_BUILDER + PIP_PATH + "RUN pip install . && pip install -e /app\n\n" + RUNTIME,
        {},
        "/app/.venv holds the project installed editable",
    ),
    "pip-through-a-variable": (
        PIP_BUILDER
        + "ENV VENV=/app/.venv\nRUN /app/.venv/bin/pip install . && $VENV/bin/pip install ./legacy\n\n"
        + RUNTIME,
        {},
        UNREAD,
    ),
    "archive-in-the-workdir": (
        BUILDER + RUNTIME.replace("ENV PATH", "ADD legacy.tar.gz ./\nENV PATH"),
        {"legacy.tar.gz": "x"},
        "an ADD may unpack an archive in its WORKDIR",
    ),
    "copy-into-site-packages": (
        BUILDER
        + RUNTIME.replace("ENV PATH", "COPY legacy/pkg/ /app/.venv/lib/python3.14/site-packages/pkg/\nENV PATH"),
        {},
        "a COPY or ADD places files in /app/.venv",
    ),
}


MORE_VENV_LEFT_OUT |= {
    "a-url-with-a-query": (
        BUILDER + RUNTIME.replace("ENV PATH", "ADD https://example.com/pkg.py?v=1 ./\nENV PATH"),
        {},
        "init cannot tell what the runtime stage's WORKDIR holds",
    ),
    "an-add-by-wildcard": (
        BUILDER + RUNTIME.replace("ENV PATH", "ADD dist/* ./\nENV PATH"),
        {"dist/vendor.tar.gz": "x"},
        "init cannot tell what the runtime stage's WORKDIR holds",
    ),
    "a-glob-the-dockerignore-may-exclude": (
        BUILDER + RUNTIME.replace("ENV PATH", "COPY uv.lock* ./\nENV PATH"),
        {".dockerignore": "*.lock\n"},
        "init cannot tell what the runtime stage's WORKDIR holds",
    ),
    "a-glob-matching-the-package": (
        BUILDER + RUNTIME.replace("ENV PATH", "COPY legac*/pkg ./pkg/\nENV PATH"),
        {},
        "its working directory may hold pkg",
    ),
}


@pytest.mark.parametrize("unread", [False, True], ids=["read", "unread-step"])
@pytest.mark.parametrize(("dockerfile", "extra", "reason"), MORE_VENV_LEFT_OUT.values(), ids=MORE_VENV_LEFT_OUT.keys())
def test_an_image_that_may_import_other_code_than_the_project_is_left_out(
    isolated: Path, dockerfile: str, extra: dict[str, str], reason: str, *, unread: bool
) -> None:
    dockerfile = with_an_unread_step(dockerfile) if unread else dockerfile
    repo = venv_image(isolated / "repo", dockerfile, **LEGACY_PKG, **extra)
    finding, notes = left_out(repo)
    assert reason in " ".join((finding.reason, *notes)), finding.reason


def uninitialized_submodule(repo: Path, path: str) -> None:
    """Records a submodule at ``path`` whose files are not checked out."""
    gitlink = f"160000,{'1' * 40},{path}"
    subprocess.run(["git", "update-index", "--add", "--cacheinfo", gitlink], cwd=repo, check=True, capture_output=True)


SUBMODULE_BESIDE_THE_VENV = {
    "inside-the-workdir": ("COPY lib/shared ./lib/shared\n", None),
    "at-the-workdir": ("COPY lib/shared ./\n", "its working directory may hold pkg"),
    "above-the-workdir": ("COPY lib/shared /\n", "its working directory may hold pkg"),
}


@pytest.mark.parametrize(("copy", "reason"), SUBMODULE_BESIDE_THE_VENV.values(), ids=SUBMODULE_BESIDE_THE_VENV.keys())
def test_a_submodule_that_is_not_checked_out_beside_the_venv(isolated: Path, copy: str, reason: str | None) -> None:
    repo = venv_image(isolated / "repo", BUILDER + RUNTIME.replace("ENV PATH", f"{copy}ENV PATH"), **LEGACY_PKG)
    uninitialized_submodule(repo, "lib/shared")
    if reason is None:
        assert proven(repo) == config("src", "pkg.main:app", "pkg", "uv.lock")
    else:
        finding, notes = left_out(repo)
        assert reason in " ".join((finding.reason, *notes)), finding.reason


GLOB_IMAGE = (
    'FROM python\nWORKDIR /app\nCOPY pyproject.toml uv.lock* ./\nCOPY app ./app\nCMD ["uvicorn", "app.main:app"]\n'
)
GLOB_IMAGES: dict[str, tuple[dict[str, str], str | None]] = {
    "lock": ({"uv.lock": FASTAPI_LOCK}, "uv.lock"),
    "no-lock": ({}, None),
    "two-requirements-files": (
        {
            "Dockerfile": GLOB_IMAGE.replace("pyproject.toml uv.lock*", "requirements*.txt"),
            "requirements.txt": "fastapi\n",
        }
        | {"requirements-dev.txt": "pytest\n"},
        None,
    ),
    "submodule-inside-the-workdir": (
        {"Dockerfile": GLOB_IMAGE.replace("COPY app", "COPY lib/shared ./lib/shared\nCOPY app")},
        None,
    ),
}


@pytest.mark.parametrize(("extra", "lock"), GLOB_IMAGES.values(), ids=GLOB_IMAGES.keys())
def test_an_image_copying_by_wildcard_or_a_submodule_places_its_workdir(
    isolated: Path, extra: dict[str, str], lock: str | None
) -> None:
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "pyproject.toml": '[project]\nname = "app"\n'}
    repo = scratch_repo(isolated / "repo", {**files, "Dockerfile": GLOB_IMAGE, **extra})
    uninitialized_submodule(repo, "lib/shared")
    assert proven(repo) == config(".", "app.main:app", package="app", lock=lock)


LEFT_OUT_IMAGES = {
    "dockerignore-drops-the-app": (
        {".dockerignore": "app/main.py\n"},
        "a .dockerignore may leave app/main.py out of the image",
    ),
    "dockerignore-drops-the-package-init": (
        {".dockerignore": "app/__init__.py\n"},
        "a .dockerignore may leave app/__init__.py out of the image",
    ),
    "symbolic-link-source": (
        {"Dockerfile": GLOB_IMAGE.replace("COPY app ./app", "COPY app ./app\nCOPY conf ./")},
        (
            "conf is a symbolic link to a directory or to a path init cannot resolve to a tracked file, and COPY "
            "copies what it points to"
        ),
    ),
}


@pytest.mark.os_dependent
@pytest.mark.parametrize(("extra", "why"), LEFT_OUT_IMAGES.values(), ids=LEFT_OUT_IMAGES.keys())
def test_an_image_that_may_not_hold_what_its_copies_name_is_left_out(
    isolated: Path, extra: dict[str, str], why: str
) -> None:
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "pyproject.toml": '[project]\nname = "app"\n'}
    repo = scratch_repo(
        isolated / "repo",
        {**files, **LEGACY_APP, "deploy/gunicorn.conf": "", "Dockerfile": GLOB_IMAGE, **extra},
    )
    (repo / "conf").symlink_to("deploy")
    _, notes = left_out(repo)
    assert any(note.endswith(f" runs it, but init cannot tell it runs from ./: {why}") for note in notes), notes


def test_a_dockerignore_of_tests_leaves_the_image_proven(isolated: Path) -> None:
    dockerfile = 'FROM python\nWORKDIR /app\nCOPY . .\nCMD ["uvicorn", "app.main:app"]\n'
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "app/main_test.py": "def test_x():\n    pass\n"}
    tests = {"tests/__init__.py": "", "tests/test_main.py": "def test_y():\n    pass\n"}
    ignore = {".dockerignore": "tests/\n**/*_test.py\n"}
    repo = scratch_repo(isolated / "repo", {**files, **tests, **ignore, "Dockerfile": dockerfile})
    assert proven(repo) == config(".", "app.main:app", package="app")


def test_an_add_of_a_file_that_may_be_an_archive_is_left_out(isolated: Path) -> None:
    # A gzip stream: BuildKit unpacks it only if it holds a tar, which init does not decompress to tell.
    dockerfile = BUILDER + RUNTIME.replace("ENV PATH", "ADD vendor.bin ./\nENV PATH")
    repo = venv_image(isolated / "repo", dockerfile, **LEGACY_PKG)
    (repo / "vendor.bin").write_bytes(gzip.compress(b"payload"))
    finding, notes = left_out(repo)
    assert "an ADD may unpack an archive in its WORKDIR" in " ".join((finding.reason, *notes)), finding.reason


COMMAND_FORMS = {
    "path": 'CMD ["fastapi", "run", "app/main.py"]\n',
    "default": 'CMD ["fastapi", "run"]\n',
    "module": 'CMD ["uvicorn", "app.main:app"]\n',
}
FASTAPI_PROJECT = '[project]\nname = "app"\n\n[tool.fastapi]\nentrypoint = "app.main:app"\n'


def form_image(root: Path, cmd: str, ignore: str) -> Path:
    # Only fastapi run without a path reads [tool.fastapi], which proves the app on its own for the others.
    project = FASTAPI_PROJECT if cmd == COMMAND_FORMS["default"] else '[project]\nname = "app"\n'
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "pyproject.toml": project}
    tests = {"tests/__init__.py": "", "tests/test_main.py": "def test_y():\n    pass\n"}
    image = {"Dockerfile": f"FROM python\nWORKDIR /app\nCOPY . .\n{cmd}", ".dockerignore": ignore}
    return scratch_repo(root, {**files, **tests, **image, **LEGACY_APP})


@pytest.mark.parametrize("cmd", COMMAND_FORMS.values(), ids=COMMAND_FORMS.keys())
def test_every_command_form_stays_proven_beside_an_ignore_file_of_tests(isolated: Path, cmd: str) -> None:
    repo = form_image(isolated / "repo", cmd, "tests\n")
    assert proven(repo) == config(".", "app.main:app", package="app")


IGNORED_FOR_A_FORM = {
    "path-module": ("path", "app/main.py\n", "app/main.py"),
    "path-package-init": ("path", "app/__init__.py\n", "app/__init__.py"),
    "default-pyproject": ("default", "pyproject.toml\n", "pyproject.toml"),
    "default-module": ("default", "app/main.py\n", "app/main.py"),
    "module": ("module", "app/main.py\n", "app/main.py"),
}


@pytest.mark.parametrize(("form", "ignore", "dropped"), IGNORED_FOR_A_FORM.values(), ids=IGNORED_FOR_A_FORM.keys())
def test_every_command_form_names_the_file_an_ignore_file_may_drop(
    isolated: Path, form: str, ignore: str, dropped: str
) -> None:
    finding, notes = left_out(form_image(isolated / "repo", COMMAND_FORMS[form], ignore))
    cause = f"a .dockerignore may leave {dropped} out of the image"
    if form == "default":
        # The [tool.fastapi] entry runs the app, so the image's command is one that may run another.
        expected = f"Dockerfile:4 runs an app from a directory init cannot tell ({cause}), which is not shown"
    else:
        expected = f"Dockerfile:4 runs it, but init cannot tell it runs from ./: {cause}"
    assert any(expected in text for text in (finding.reason, *notes)), finding.reason


SYMBOLIC_LINKS = {
    "to-a-tracked-file-elsewhere": ("COPY req.txt /etc/req.txt\n", "conf/base.txt", True),
    "to-a-tracked-file-in-the-workdir": ("COPY req.txt ./\n", "conf/base.txt", True),
    "to-a-directory-elsewhere": ("COPY confdir /etc/conf\n", "conf", True),
    "to-a-directory-in-the-workdir": ("COPY confdir ./conf\n", "conf", False),
    "outside-the-repository": ("COPY req.txt ./\n", "../outside.txt", False),
}


@pytest.mark.os_dependent
@pytest.mark.parametrize(("copy", "target", "holds"), SYMBOLIC_LINKS.values(), ids=SYMBOLIC_LINKS.keys())
def test_a_symbolic_link_source_matters_only_when_it_may_place_a_directory_in_the_workdir(
    isolated: Path, copy: str, target: str, holds: bool
) -> None:
    dockerfile = f'FROM python\nWORKDIR /app\n{copy}COPY . .\nCMD ["uvicorn", "app.main:app"]\n'
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "conf/base.txt": "fastapi\n", "Dockerfile": dockerfile}
    repo = scratch_repo(isolated / "repo", {**files, **LEGACY_APP})
    (repo / ("confdir" if "confdir" in copy else "req.txt")).symlink_to(target)
    if holds:
        assert proven(repo) == config(".", "app.main:app", package="app")
    else:
        finding, notes = left_out(repo)
        assert "is a symbolic link to a directory or to a path init cannot resolve" in " ".join(
            (finding.reason, *notes)
        ), finding.reason


def test_an_add_that_may_unpack_into_the_workdir_leaves_it_unknown(isolated: Path) -> None:
    dockerfile = 'FROM python\nWORKDIR /app\nCOPY app ./app\nADD vendor.tar.gz ./\nCMD ["uvicorn", "app.main:app"]\n'
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "vendor.tar.gz": "x", "Dockerfile": dockerfile}
    _, notes = left_out(scratch_repo(isolated / "repo", {**files, **LEGACY_APP}))
    assert any(
        note.endswith("init cannot tell it runs from ./: an ADD may unpack an archive in its WORKDIR") for note in notes
    )


def test_fastapi_run_with_an_entrypoint_runs_it_ahead_of_the_pyproject_one(isolated: Path) -> None:
    dockerfile = 'FROM python\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run", "--entrypoint", "other.main:app"]\n'
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "pyproject.toml": FASTAPI_PROJECT}
    other = {"other/__init__.py": "", "other/main.py": "app = object()\n"}
    finding, _ = left_out(scratch_repo(isolated / "repo", {**files, **other, "Dockerfile": dockerfile}))
    assert finding.reason == "Dockerfile:4 runs other.main:app, which is not shown to be this app", finding.reason


def test_fastapi_run_serving_another_entrypoint_is_not_said_to_run_the_app(isolated: Path) -> None:
    dockerfile = 'FROM python\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run"]\n'
    project = '[project]\nname = "app"\n\n[tool.fastapi]\nentrypoint = "tools.web:app"\n'
    files = {"app/__init__.py": "", "app/main.py": SERVED_APP, "tools/__init__.py": "", "tools/web.py": "app = 1\n"}
    image = {"pyproject.toml": project, ".dockerignore": "pyproject.toml\n", "Dockerfile": dockerfile}
    finding, notes = left_out(scratch_repo(isolated / "repo", {**files, **image}))
    assert "Dockerfile:4 runs it" not in " ".join((finding.reason, *notes)), finding.reason


def test_fastapi_run_discovering_the_app_says_why_it_is_unproven(isolated: Path) -> None:
    dockerfile = 'FROM python\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run"]\n'
    files = {
        "app/__init__.py": "",
        "app/main.py": SERVED_APP,
        ".dockerignore": "app/main.py\n",
        "Dockerfile": dockerfile,
    }
    _, notes = left_out(scratch_repo(isolated / "repo", files))
    cause = "Dockerfile:4 runs it, but init cannot tell it runs from ./: a .dockerignore may leave app/main.py out"
    assert any(cause in note for note in notes), notes


_TWO_APPS = {
    "src/pkg/__init__.py": "",
    "src/pkg/main.py": APP + "\n\ndef run():\n    pass\n",
    "src/pkg/demo.py": FACTORY.replace("create_app", "create_demo_app")
    + "\n\ndef main():\n    import uvicorn\n\n    uvicorn.run(create_demo_app())\n",
    "pyproject.toml": '[project]\nname = "pkg"\n\n[project.scripts]\npkg-api = "pkg.main:run"\npkg-demo = "pkg.demo:main"\n',
}


def test_each_app_of_a_choice_is_followed_by_where_the_repository_names_it(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            **_TWO_APPS,
            "Dockerfile": "FROM python\nCMD uvicorn pkg.main:app\n",
            "README.md": "# Pkg\n\nRun `python -m pkg.demo`.\n",
            "scripts/serve.sh": "fastapi run src/pkg/main.py\n",
            # Not mentions: a test, a longer module, a lock file and a package of the same name's end.
            "tests/test_demo.py": 'APP = "pkg.demo:main"\n',
            "notes.md": "pkg.demo_old:main, other.pkg.demo:main, pkg.demo.helpers:x\n",
            "uv.lock": 'entry = "pkg.demo:main"\n',
        },
    )

    _, said = left_out(repo)

    assert [line for line in said if " is named at " in line] == [
        "src/pkg/demo.py is named at pyproject.toml:6, README.md:3, src/pkg/demo.py:17",
        "src/pkg/main.py is named at Dockerfile:2, pyproject.toml:5, scripts/serve.sh:1",
    ]


def test_a_module_name_two_files_share_names_neither(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "repo",
        {
            "one/demo.py": FACTORY,
            "two/demo.py": APP,
            "Procfile": "web: uvicorn demo:app\n",
            "one/Procfile": "web: uvicorn one.demo:create_app\n",
        },
    )

    _, said = left_out(repo)

    assert [line for line in said if " is named at " in line] == ["one/demo.py is named at one/Procfile:1"]


def test_many_places_that_name_an_app_are_counted(isolated: Path) -> None:
    repo = scratch_repo(isolated / "repo", {**_TWO_APPS, **{f"run{n}.sh": "uvicorn pkg.main:app\n" for n in range(6)}})

    _, said = left_out(repo)

    (line,) = [line for line in said if line.startswith("src/pkg/main.py is named at ")]
    assert line.endswith("pyproject.toml:5, run0.sh:1, run1.sh:1 and 4 more")
