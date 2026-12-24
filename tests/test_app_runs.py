"""Run references: where a shell command line runs its app, and the task runners a ``pyproject.toml``
declares.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from stack_intel.app_runs import RunRef, command_refs, run_refs
from stack_intel.docker_stages import Image, dockerfile_stages
from stack_intel.installed_project import Checkout

pytestmark = pytest.mark.os_dependent

APP = "svc.main:app"


def anchors(command: str, anchor: str | None = "") -> list[str | None]:
    return [ref.anchor for ref in command_refs(command, anchor, "Makefile:2", "Makefile")]


@pytest.mark.parametrize(
    ("command", "anchor"),
    [
        (f"cd api && uvicorn {APP}", "api"),
        (f"cd api; uvicorn {APP}", "api"),
        (f"(cd web && make) ; uvicorn {APP}", ""),
        (f"(cd web && make) && cd api && uvicorn {APP}", "api"),
        (f"(cd api && uvicorn {APP})", "api"),
        (f"(cd web; (cd docs && make); uvicorn {APP})", "web"),
        (f"echo $(cd web && pwd); uvicorn {APP}", ""),
        (f"cd api || exit 1; uvicorn {APP}", "api"),
        (f"cd api || {{ echo no api; exit 1; }}; uvicorn {APP}", "api"),
        (f"cd api || return; uvicorn {APP}", "api"),
        (f"false || cd api ; uvicorn {APP}", None),
        (f"false || cd api && uvicorn {APP}", None),
        (f"make && cd api || echo no api; uvicorn {APP}", None),
        (f"cd api || cd web; uvicorn {APP}", None),
        (f"cd api && uvicorn {APP} || echo failed", "api"),
        (f'test -n "$CI" && cd backend; uvicorn {APP}', None),
        (f'test -n "$CI" && cd backend && uvicorn {APP}', "backend"),
        (f"cd web && cd api; uvicorn {APP}", "web/api"),
        (f"cd frontend && npm run dev & uvicorn {APP}", ""),
        (f"cd frontend && npm run dev & cd api && uvicorn {APP}", "api"),
        (f"cd api | cat; uvicorn {APP}", ""),
        (f"cat log | cd api; uvicorn {APP}", ""),
        (f"if true; then cd api; fi; uvicorn {APP}", None),
        (f"{{ cd api; }}; uvicorn {APP}", None),
        (f"! cd api; uvicorn {APP}", None),
        (f"pushd api; uvicorn {APP}", None),
        (f"builtin cd api; uvicorn {APP}", None),
        (f"cd; uvicorn {APP}", None),
        (f"cd -P api; uvicorn {APP}", None),
        (f"if true; then uvicorn {APP}; fi", ""),
        (f'eval "cd backend"; uvicorn {APP}', None),
        (f"source env.sh; uvicorn {APP}", None),
        (f". ./env.sh; uvicorn {APP}", None),
        (f"source .venv/bin/activate; uvicorn {APP}", ""),
        (f"cd api && . .venv/bin/activate && uvicorn {APP}", "api"),
    ],
    ids=[
        "cd-and",
        "cd-semicolon",
        "subshell-cd-ends-with-it",
        "subshell-then-cd",
        "inside-the-subshell",
        "nested-subshells",
        "command-substitution",
        "or-exit",
        "or-braced-exit",
        "or-return",
        "after-or",
        "after-or-and",
        "before-or",
        "either-of-two",
        "or-after-the-server",
        "after-a-test-then-semicolon",
        "after-a-test-chained",
        "cd-after-cd",
        "background-list",
        "after-a-background-list",
        "pipeline-stage",
        "last-pipeline-stage",
        "if-body",
        "brace-group",
        "behind-a-keyword",
        "pushd",
        "builtin-cd",
        "bare-cd",
        "cd-option",
        "server-in-if-body",
        "eval",
        "source",
        "dot",
        "source-activate",
        "dot-activate",
    ],
)
def test_a_cd_anchors_what_runs_after_it_only_where_it_surely_ran(command: str, anchor: str | None) -> None:
    assert anchors(command) == [anchor]


def test_a_subshell_opened_on_one_script_line_closes_on_a_later_one(tmp_path: Path) -> None:
    script = f'cd "$(dirname "$0")"\n(\ncd web\nmake\n)\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"run.sh": script})] == [""]


@pytest.mark.parametrize(
    ("command", "anchor"),
    [
        (f"uv run uvicorn {APP}", "api"),
        (f"uv run --frozen --with httpx uvicorn {APP}", "api"),
        (f"uv run --frozen python -m uvicorn {APP}", "api"),
        (f"poetry run gunicorn -k uvicorn.workers.UvicornWorker {APP}", "api"),
        (f"pdm run uvicorn {APP}", "api"),
        (f"pipenv run uvicorn {APP}", "api"),
        (f"env PORT=8000 uvicorn {APP}", "api"),
        (f"nohup uvicorn {APP}", "api"),
        (f"exec uvicorn {APP}", "api"),
        (f"time uvicorn {APP}", "api"),
        (f"python3 -m uvicorn {APP}", "api"),
        (f".venv/bin/python -m uvicorn {APP}", "api"),
        ("exec uv run python -m fastapi run --app app src/main.py", "api/src/main.py"),
        (f"gunicorn --chdir src {APP}", "api/src"),
        (f"env -C backend uvicorn {APP}", None),
        (f"env --chdir=backend uvicorn {APP}", None),
        (f"env PYTHONPATH=src uvicorn {APP}", None),
        (f"uv run --directory backend uvicorn {APP}", None),
        (f"uv run --project=backend uvicorn {APP}", None),
        (f"uv run --env-file .env uvicorn {APP}", None),
        (f"uv --directory backend run uvicorn {APP}", None),
        (f"docker run shop uvicorn {APP}", None),
        (f"docker compose run api uvicorn {APP}", None),
        (f"docker compose exec api uvicorn {APP}", None),
        (f"poetry -C backend run uvicorn {APP}", None),
        (f"poetry run -P backend uvicorn {APP}", None),
        (f"pdm run -p backend uvicorn {APP}", None),
        (f"hatch --project backend run uvicorn {APP}", None),
        (f"sudo uvicorn {APP}", None),
        (f"uv run --frozen env -C backend uvicorn {APP}", None),
        (f"python -u -m uvicorn {APP}", None),
        (f"uv run --frozen uvicorn {APP}", "api"),
        (f"uv run --with=httpx -p 3.14 --no-sync uvicorn {APP}", "api"),
        (f"uv run -m uvicorn {APP}", "api"),
        (f"pdm run --venv in-project uvicorn {APP}", "api"),
        (f"poetry run -q uvicorn {APP}", "api"),
        (f"uv run --frozen ./bin/in-backend uvicorn {APP}", None),
        (f"uv run --no-sync chroot-wrap uvicorn {APP}", None),
        (f"poetry run -q systemd-run --working-directory=/srv uvicorn {APP}", None),
        (f"uv run --frozen=yes uvicorn {APP}", None),
        (f"uv run --config-file uv.toml uvicorn {APP}", None),
        (f"pdm run --env PYTHONPATH=src uvicorn {APP}", None),
        (f"pipenv run -v uvicorn {APP}", None),
        (f"uv run -- uvicorn {APP}", "api"),
        (f"uv run --frozen -- python -m uvicorn {APP}", "api"),
        (f"uv run -- ./bin/wrap uvicorn {APP}", None),
        (f"poetry run -- uvicorn {APP}", None),
    ],
)
def test_a_wrapper_keeps_the_directory_only_when_it_is_known_to(command: str, anchor: str | None) -> None:
    (ref,) = command_refs(command, "api", "Makefile:2", "Makefile")
    assert (ref.spec if ref.path else ref.anchor) == anchor


FUNCTIONS = {
    "defined-then-called-after-cd": f"serve() {{ uvicorn {APP}; }}\ncd backend\nserve\n",
    "function-keyword-body-on-lines": f"function serve {{\ncd backend\nuvicorn {APP}\n}}\n",
    "body-on-lines": f"serve() {{\n  uvicorn {APP}\n}}\n",
}


@pytest.mark.parametrize("script", FUNCTIONS.values(), ids=FUNCTIONS.keys())
def test_a_command_in_a_function_body_has_no_directory(tmp_path: Path, script: str) -> None:
    script = f'cd "$(dirname "$0")"\n{script}'
    assert [ref.anchor for ref in refs_of(tmp_path, {"run.sh": script})] == [None]


def test_a_cd_in_a_function_body_is_not_a_top_level_cd_but_its_call_is_unknown(tmp_path: Path) -> None:
    script = f'cd "$(dirname "$0")"\nfunction go {{\ncd backend\n}}\nuvicorn {APP}\ngo\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"run.sh": script})] == ["", None]


def test_an_empty_array_assignment_is_not_a_function_definition(tmp_path: Path) -> None:
    script = f'cd "$(dirname "$0")"\nARGS=()\ncd backend\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"run.sh": script})] == ["backend"]


def test_a_script_directory_variable_keeps_the_path_after_it(tmp_path: Path) -> None:
    script = f'ROOT="$(cd "$(dirname "$0")/.." && pwd)"\ncd "$ROOT/backend"\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"scripts/run.sh": script})] == ["backend"]


def test_a_script_directory_quoted_before_the_path_after_it(tmp_path: Path) -> None:
    script = f'ROOT="$(cd "$(dirname "$0")"/.. && pwd)"\ncd "$ROOT"\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"scripts/run.sh": script})] == [""]


def test_a_case_arm_does_not_close_a_subshell(tmp_path: Path) -> None:
    script = f'cd "$(dirname "$0")"\n(\ncase "$1" in\n  dev) make ;;\nesac\ncd web\n)\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"run.sh": script})] == [""]


def test_a_heredoc_body_is_not_run(tmp_path: Path) -> None:
    script = f'cd "$(dirname "$0")"\ncat > run2.sh <<EOF && uvicorn {APP}\ncd web\nuvicorn other.main:app\nEOF\n'
    assert [(ref.anchor, ref.spec) for ref in refs_of(tmp_path, {"run.sh": script})] == [("", "svc.main")]


def refs_of(root: Path, files: dict[str, str], uninitialized: frozenset[str] = frozenset()) -> list[RunRef]:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return [ref for ref in run_refs(root, frozenset(files), uninitialized, uninitialized, frozenset()) if ref.evidence]


UVICORN = f"uvicorn {APP} --reload --port 8000"
TASKS = {
    "poe-string": f'[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    "poe-cmd": f'[tool.poe.tasks.dev]\ncmd = "{UVICORN}"\nhelp = "Serve"\n',
    "poe-inline-cmd": f'[tool.poe.tasks]\ndev = {{ cmd = "{UVICORN}" }}\n',
    "poe-shell": f'[tool.poe.tasks]\ndev.shell = "make assets && {UVICORN}"\n',
    "poe-shell-bash": f'[tool.poe.tasks.dev]\nshell = "{UVICORN}"\ninterpreter = "bash"\n',
    "poe-default-shell": f'[tool.poe]\ndefault_task_type = "shell"\n\n[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    "poe-executor": f'[tool.poe]\nexecutor = "uv"\n\n[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    "pdm-string": f'[tool.pdm.scripts]\ndev = "{UVICORN}"\n',
    "pdm-cmd": f'[tool.pdm.scripts]\ndev = {{ cmd = "{UVICORN}" }}\n',
    "pdm-cmd-argv": f'[tool.pdm.scripts.dev]\ncmd = [\n  "uvicorn",\n  "{APP}",\n  "--reload",\n]\n',
    "pdm-shell": f'[tool.pdm.scripts]\ndev = {{ shell = "{UVICORN} 2>&1 | tee log" }}\n',
}


@pytest.mark.parametrize("pyproject", TASKS.values(), ids=TASKS.keys())
def test_a_task_runs_its_command_from_the_pyproject_directory(tmp_path: Path, pyproject: str) -> None:
    (ref,) = refs_of(tmp_path, {"backend/pyproject.toml": pyproject})
    assert (ref.anchor, ref.spec, ref.attribute, ref.kind) == ("backend", "svc.main", "app", "command")
    assert ref.where.startswith("backend/pyproject.toml [tool.")
    line = next(n for n, text in enumerate(pyproject.splitlines(), 1) if "uvicorn" in text)
    assert line in ref.lines


MOVED = {
    "poe-cwd": f'[tool.poe.tasks.dev]\ncmd = "{UVICORN}"\ncwd = "src"\n',
    "poe-env": f'[tool.poe.tasks.dev]\ncmd = "{UVICORN}"\nenv = {{ PYTHONPATH = "src" }}\n',
    "poe-envfile": f'[tool.poe.tasks.dev]\nshell = "{UVICORN}"\nenvfile = ".env"\n',
    "poe-global-env": f'[tool.poe.env]\nPYTHONPATH = "src"\n\n[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    "poe-global-envfile": f'[tool.poe]\nenvfile = ".env"\n\n[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    "pdm-working-dir": f'[tool.pdm.scripts.dev]\ncmd = "{UVICORN}"\nworking_dir = "src"\n',
    "pdm-env": f'[tool.pdm.scripts.dev]\ncmd = "{UVICORN}"\nenv = {{ PYTHONPATH = "src" }}\n',
    "pdm-env-file": f'[tool.pdm.scripts.dev]\nshell = "{UVICORN}"\nenv_file = ".env"\n',
    "pdm-shared": f'[tool.pdm.scripts]\n_.env_file = ".env"\ndev = "{UVICORN}"\n',
    "poe-ref-with-cwd": f'[tool.poe.tasks]\ndev = "{UVICORN}"\napi = {{ ref = "dev", cwd = "backend" }}\n',
    "poe-sequence-with-env": (
        f'[tool.poe.tasks]\ndev = "{UVICORN}"\nall = {{ sequence = ["dev"], env = {{ PYTHONPATH = "src" }} }}\n'
    ),
    "poe-through-a-ref": (
        f'[tool.poe.tasks]\ndev = "{UVICORN}"\n_serve = {{ ref = "dev --reload" }}\n'
        'api = { ref = "_serve", cwd = "backend" }\n'
    ),
    "pdm-pre-hook-of-a-script-with-env": (
        f'[tool.pdm.scripts]\npre_start = "{UVICORN}"\nstart = {{ cmd = "echo up", env = {{ PYTHONPATH = "src" }} }}\n'
    ),
    "pdm-composite-with-working-dir": (
        f'[tool.pdm.scripts]\ndev = "{UVICORN}"\nall = {{ composite = ["dev --reload"], working_dir = "src" }}\n'
    ),
}


@pytest.mark.parametrize("pyproject", MOVED.values(), ids=MOVED.keys())
def test_a_task_that_sets_its_directory_or_environment_runs_from_where_init_cannot_tell(
    tmp_path: Path, pyproject: str
) -> None:
    (ref,) = refs_of(tmp_path, {"backend/pyproject.toml": pyproject})
    assert (ref.anchor, ref.spec) == (None, "svc.main")


def test_a_task_another_poe_config_includes_runs_from_where_init_cannot_tell(tmp_path: Path) -> None:
    files = {
        "pyproject.toml": '[tool.poe]\ninclude = "backend/pyproject.toml"\n',
        "backend/pyproject.toml": f'[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    }
    assert [ref.anchor for ref in refs_of(tmp_path, files)] == [None]


def test_a_poe_include_whose_cwd_is_the_tasks_own_directory_keeps_it(tmp_path: Path) -> None:
    files = {
        "pyproject.toml": '[tool.poe]\ninclude = [{ path = "backend/pyproject.toml", cwd = "backend" }]\n',
        "backend/pyproject.toml": f'[tool.poe.tasks]\ndev = "{UVICORN}"\n',
    }
    assert [ref.anchor for ref in refs_of(tmp_path, files)] == ["backend"]


HATCH = {
    "string": (f'[tool.hatch.envs.default.scripts]\ndev = "{UVICORN}"\n', None),
    "list": (f'[tool.hatch.envs.dev.scripts]\nserve = [\n  "make assets",\n  "{UVICORN}",\n]\n', None),
    "cd-root": (f'[tool.hatch.envs.default.scripts]\ndev = "cd {{root}} && {UVICORN}"\n', "backend"),
    "cd-under-root": (f"[tool.hatch.envs.dev.scripts]\nserve = [\"cd '{{root}}/api' && {UVICORN}\"]\n", "backend/api"),
    "ignored-exit": (f'[tool.hatch.envs.dev.extra-scripts]\nserve = ["- cd {{root}} && {UVICORN}"]\n', "backend"),
    "cd-absolute": (f'[tool.hatch.envs.default.scripts]\ndev = "cd /srv && {UVICORN}"\n', None),
    "env-vars": (
        (
            f'[tool.hatch.envs.dev.env-vars]\nPYTHONPATH = "src"\n\n[tool.hatch.envs.dev.scripts]\n'
            f'serve = "cd {{root}} && {UVICORN}"\n'
        ),
        None,
    ),
    "env-vars-of-the-template": (
        (
            f'[tool.hatch.envs.default.env-vars]\nPYTHONPATH = "src"\n\n[tool.hatch.envs.dev.scripts]\n'
            f'serve = "cd {{root}} && {UVICORN}"\n'
        ),
        None,
    ),
    "env-vars-of-an-env-inheriting-it": (
        (
            f'[tool.hatch.envs.default.scripts]\nserve = "cd {{root}} && {UVICORN}"\n\n'
            '[tool.hatch.envs.prod]\nenv-vars = { PYTHONPATH = "src" }\n'
        ),
        None,
    ),
    "overrides": (
        (
            f'[tool.hatch.envs.dev]\noverrides = {{ env.CI.env-vars = "PYTHONPATH=src" }}\n\n'
            f'[tool.hatch.envs.dev.scripts]\nserve = "cd {{root}} && {UVICORN}"\n'
        ),
        None,
    ),
    "detached-from-the-default-env-vars": (
        (
            f'[tool.hatch.envs.default.env-vars]\nPYTHONPATH = "src"\n\n[tool.hatch.envs.dev]\ndetached = true\n\n'
            f'[tool.hatch.envs.dev.scripts]\nserve = "cd {{root}} && {UVICORN}"\n'
        ),
        "backend",
    ),
}


@pytest.mark.parametrize(("pyproject", "anchor"), HATCH.values(), ids=HATCH.keys())
def test_a_hatch_script_runs_from_where_hatch_is_called_unless_it_moves_to_the_root(
    tmp_path: Path, pyproject: str, anchor: str | None
) -> None:
    (ref,) = refs_of(tmp_path, {"backend/pyproject.toml": pyproject})
    assert (ref.anchor, ref.spec) == (anchor, "svc.main")


def test_a_hatch_toml_beside_the_pyproject_may_set_the_environment(tmp_path: Path) -> None:
    files = {
        "backend/pyproject.toml": f'[tool.hatch.envs.default.scripts]\ndev = "cd {{root}} && {UVICORN}"\n',
        "backend/hatch.toml": "[envs.default]\n",
    }
    assert [ref.anchor for ref in refs_of(tmp_path, files)] == [None]


SKIPPED = {
    "poe-script": '[tool.poe.tasks]\ndev.script = "svc.main:serve"\n',
    "poe-sequence": f'[tool.poe.tasks]\ndev = ["build", "serve"]\nserve.sequence = [{{ cmd = "{UVICORN}" }}]\n',
    "poe-ref": f'[tool.poe.tasks]\ndev.ref = "serve --port 9000"\n_x = {{ expr = "\'{UVICORN}\'" }}\n',
    "poe-python-shell": (
        f'[tool.poe.tasks.dev]\nshell = "import os; os.system(\'{UVICORN}\')"\ninterpreter = "python"\n'
    ),
    "poe-default-script": f'[tool.poe]\ndefault_task_type = "script"\n\n[tool.poe.tasks]\ndev = "{APP}"\n',
    "pdm-call": '[tool.pdm.scripts]\ndev = { call = "svc.main:serve" }\n',
    "pdm-composite": f'[tool.pdm.scripts]\ndev = {{ composite = ["{UVICORN}"] }}\n',
    "poe-cmd-with-and": f'[tool.poe.tasks]\ndev = "make assets && {UVICORN}"\n',
    "poe-cmd-with-semicolon": f'[tool.poe.tasks.dev]\ncmd = "cd src; {UVICORN}"\n',
    "pdm-string-with-cd": f'[tool.pdm.scripts]\ndev = "cd src && {UVICORN}"\n',
    "pdm-cmd-with-pipe": f'[tool.pdm.scripts]\ndev = {{ cmd = "{UVICORN} | tee log" }}\n',
}


@pytest.mark.parametrize("pyproject", SKIPPED.values(), ids=SKIPPED.keys())
def test_a_task_that_runs_no_command_line_is_no_evidence(tmp_path: Path, pyproject: str) -> None:
    assert refs_of(tmp_path, {"backend/pyproject.toml": pyproject}) == []


PROJECT = (
    '[build-system]\nrequires = ["uv_build"]\nbuild-backend = "uv_build"\n\n[project]\nname = "svc"\n'
    'version = "0.1.0"\n'
)
SRC_PROJECT = {"backend/pyproject.toml": PROJECT, "backend/src/svc/__init__.py": "", "backend/src/svc/main.py": ""}


@pytest.mark.parametrize(
    ("command", "installed", "anchor", "why"),
    [
        (f"cd backend && uv run uvicorn {APP}", "backend/src", "backend", None),
        (f"cd backend && uv run --frozen --extra api python -m uvicorn {APP}", "backend/src", "backend", None),
        (f"cd backend && pdm run uvicorn {APP}", "backend/src", "backend", None),
        (f"cd backend && hatch run uvicorn {APP}", "backend/src", None, None),
        (f"cd backend && uv run uvicorn --app-dir src {APP}", None, "backend/src", "--app-dir sets its import path"),
        (f"cd backend && uv run gunicorn --pythonpath lib {APP}", None, "backend", "--pythonpath sets its import"),
        (f"cd backend && PYTHONPATH=lib uv run uvicorn {APP}", None, None, "it sets PYTHONPATH"),
        (f"cd backend && uv run --no-project uvicorn {APP}", None, "backend", "uv run --no-project may run another"),
        (f"cd backend && uv run /usr/bin/uvicorn {APP}", None, "backend", None),
        (f"cd backend && poetry run uvicorn {APP}", None, "backend", None),
        (f"cd backend && uvicorn {APP}", None, "backend", None),
        (f"uv run uvicorn {APP}", None, "", "has no pyproject.toml"),
    ],
    ids=[
        "uv-run",
        "uv-run-allowed-options",
        "pdm-run",
        "hatch-run",
        "app-dir",
        "gunicorn-pythonpath",
        "pythonpath",
        "uv-run-no-project",
        "server-by-path",
        "poetry-run",
        "no-runner",
        "not-a-project",
    ],
)
def test_a_runner_from_a_project_directory_gives_its_installed_root(
    tmp_path: Path, command: str, installed: str | None, anchor: str | None, why: str | None
) -> None:
    (ref,) = refs_of(tmp_path, {**SRC_PROJECT, "Makefile": f"api:\n\t{command}\n"})
    assert (ref.installed, ref.anchor) == (installed, anchor)
    assert (ref.not_installed is None) == (why is None)
    assert why is None or why in (ref.not_installed or "")


@pytest.mark.parametrize(
    ("run", "installed"),
    [
        ("RUN uv sync --locked --no-editable", "backend/src"),
        ("ENV UV_NO_EDITABLE=1\nRUN uv sync --locked", "backend/src"),
        ("RUN uv sync --locked --no-editable && rm -rf /root/.cache", "backend/src"),
        ("RUN cd /app && uv sync --locked --no-editable", None),
        ("RUN uv sync --locked --no-editable --no-install-package svc", None),
        ("ENV UV_NO_INSTALL_PROJECT=1\nRUN uv sync --locked --no-editable", None),
        ("ARG UV_PROJECT_ENVIRONMENT\nRUN uv sync --locked --no-editable", None),
        ("RUN uv sync --locked --no-editable\nRUN uv sync --locked", None),
        ("RUN uv sync --locked --no-editable\nRUN poetry install", None),
    ],
    ids=[
        "uv-sync",
        "no-editable-by-env",
        "and-cleanup",
        "cd",
        "unknown-option",
        "unknown-uv-setting",
        "build-argument",
        "editable-last",
        "poetry-install",
    ],
)
def test_a_venv_image_reads_what_its_builder_installs(tmp_path: Path, run: str, installed: str | None) -> None:
    dockerfile = (
        f"FROM python AS builder\nWORKDIR /app\nCOPY backend/ .\n{run}\n\n"
        "FROM python\nWORKDIR /app\nCOPY --from=0 /app/.venv /app/.venv\nENV PATH=/app/.venv/bin:$PATH\n"
        f'CMD ["uvicorn", "{APP}"]\n'
    )
    (ref,) = refs_of(tmp_path, {**SRC_PROJECT, "Dockerfile": dockerfile})
    assert (ref.anchor, ref.installed) == (None, installed)
    assert (ref.not_installed is None) == (installed is not None)


IMAGE_FILES = {"svc/__init__.py": "", "svc/main.py": "", "pyproject.toml": "", "uv.lock": ""}
SERVE = f'CMD ["uvicorn", "{APP}"]\n'
# The image's WORKDIR is /app unless the case sets another; the repository's lib/shared is a submodule that is not
# checked out.
WORKDIR_HOLDS: dict[str, tuple[str, dict[str, str | None], str | None]] = {
    "lock-glob": ("COPY pyproject.toml uv.lock* ./\nCOPY svc/ svc/\n", {}, ""),
    "lock-glob-no-lock": ("COPY pyproject.toml uv.lock* ./\nCOPY svc/ svc/\n", {"uv.lock": None}, ""),
    "glob-with-no-match": ("COPY missing* ./\nCOPY svc/ svc/\n", {}, ""),
    "two-matches": (
        "COPY requirements*.txt ./\nCOPY svc/ svc/\n",
        {"requirements.txt": "", "requirements-dev.txt": ""},
        "",
    ),
    "glob-matching-a-directory": ("COPY back* /app\n", {"backend/svc/main.py": ""}, "backend"),
    "star-star-is-one-segment": ("COPY **/pyproject.toml ./\n", {"backend/pyproject.toml": ""}, "backend"),
    "matches-that-disagree": (
        "COPY */pyproject.toml ./\n",
        {"api/pyproject.toml": "", "worker/pyproject.toml": ""},
        None,
    ),
    "class": ("COPY [p]yproject.toml ./\nCOPY svc/ svc/\n", {}, None),
    "escape": ('COPY "uv.lock\\*" ./\nCOPY svc/ svc/\n', {}, None),
    "variable": ("ARG LOCK=uv.lock\nCOPY ${LOCK}* ./\nCOPY svc/ svc/\n", {}, None),
    "build-argument-source": ("ARG LOCK=uv.lock\nCOPY ${LOCK} ./\nCOPY svc/ svc/\n", {}, None),
    "parents": ("COPY --parents svc/ ./\n", {}, None),
    "exclude": ("COPY --exclude=*.pyc svc/ svc/\n", {}, None),
    "dockerignore-excludes-a-match": ("COPY uv.lock* ./\nCOPY svc/ svc/\n", {".dockerignore": "uv.lock\n"}, None),
    "dockerignore-double-star": ("COPY uv.lock* ./\nCOPY svc/ svc/\n", {".dockerignore": "**/*.lock\n"}, None),
    "dockerignore-class": ("COPY uv.lock* ./\nCOPY svc/ svc/\n", {".dockerignore": "[a-z]v.cache\n"}, None),
    "dockerfile-dockerignore": (
        "COPY uv.lock* ./\nCOPY svc/ svc/\n",
        {"Dockerfile.dockerignore": "# local only\nuv.*\n"},
        None,
    ),
    "dockerignore-elsewhere": (
        "COPY uv.lock* ./\nCOPY svc/ svc/\n",
        {".dockerignore": "# caches\n.venv\n**/__pycache__\n!uv.lock\n"},
        "",
    ),
    # BuildKit fails a COPY of a plain source its .dockerignore excludes, so the command never runs.
    "dockerignore-and-a-plain-source": ("COPY uv.lock ./\nCOPY svc/ svc/\n", {".dockerignore": "uv.lock\n"}, ""),
    "two-copies-that-disagree": (
        "COPY pyproject.toml ./\nCOPY backend/pyproject.toml ./\n",
        {"backend/pyproject.toml": ""},
        None,
    ),
    "dockerignore-drops-a-module-a-directory-copies": (
        "COPY svc/ svc/\n",
        {".dockerignore": "svc/main.py\n"},
        None,
    ),
    "dockerignore-drops-a-package-the-workdir-holds": ("COPY . .\n", {".dockerignore": "sv?\n"}, None),
    "dockerignore-drops-every-file-of-the-workdir": (
        "COPY . /app\nWORKDIR /app/deploy\n",
        {"deploy/run.sh": "", ".dockerignore": "deploy\n"},
        None,
    ),
    "dockerignore-drops-no-module": (
        "COPY . .\n",
        {".dockerignore": ".git\n*.md\ndocs/\n", "README.md": "", "docs/index.md": ""},
        "",
    ),
    "dockerignore-drops-a-module-elsewhere": (
        "COPY tools/ /opt/tools/\nCOPY svc/ svc/\n",
        {"tools/gen.py": "", ".dockerignore": "tools/gen.py\n"},
        "",
    ),
    "url-with-a-query": ("COPY svc/ svc/\nADD https://example.com/main.py?v=2 ./\n", {}, None),
    "url-with-a-star": ("COPY svc/ svc/\nADD https://example.com/*.py ./\n", {}, None),
    "git-source": ("COPY svc/ svc/\nADD git@example.com:org/repo.git ./\n", {}, None),
    "add-by-wildcard": ("COPY svc/ svc/\nADD dist/* ./dist/\n", {"dist/vendor.tar.gz": ""}, None),
    "add-of-a-text-file": ("COPY svc/ svc/\nADD notes.txt ./\n", {"notes.txt": "plain\n"}, ""),
    "glob-with-a-trailing-slash": ("COPY uv.lock*/ ./\nCOPY svc/ svc/\n", {}, None),
    "glob-with-a-dot-segment": ("COPY ./svc/./ma* ./svc/\nCOPY svc/ svc/\n", {}, None),
    "glob-with-a-double-slash": ("COPY svc//ma* ./svc/\nCOPY svc/ svc/\n", {}, None),
    "glob-after-a-leading-dot-slash": ("COPY ./uv.lock* ./\nCOPY svc/ svc/\n", {}, ""),
    "question-mark": ("COPY uv.loc? ./\nCOPY svc/ svc/\n", {}, ""),
    "star-matches-a-hidden-directory": (
        "COPY */pyproject.toml ./\n",
        {"api/pyproject.toml": "", ".cache/pyproject.toml": ""},
        None,
    ),
    "dockerignore-caret": ("COPY back* /app\n", {"backend/svc/main.py": "", ".dockerignore": "^back*\n"}, None),
    "dockerignore-parent-directory": (
        "COPY cf*/app.toml ./\nCOPY svc/ svc/\n",
        {"cfg/app.toml": "", ".dockerignore": "cfg\n"},
        None,
    ),
    "dockerignore-leading-slash": ("COPY uv.lock* ./\nCOPY svc/ svc/\n", {".dockerignore": "/uv.lock\n"}, None),
    "dockerignore-trailing-slash": (
        "COPY cf*/app.toml ./\nCOPY svc/ svc/\n",
        {"cfg/app.toml": "", ".dockerignore": "cfg/\n"},
        None,
    ),
    "another-dockerfiles-dockerignore": (
        "COPY uv.lock* ./\nCOPY svc/ svc/\n",
        {"Other.Dockerfile.dockerignore": "uv.lock\n"},
        "",
    ),
    "submodule-inside": ("COPY lib/shared /app/lib/shared\nCOPY svc/ svc/\n", {}, ""),
    "submodule-alone-inside": ("COPY lib/shared ./lib/shared\n", {}, ""),
    "submodule-at": ("COPY lib/shared .\n", {}, None),
    "submodule-above": ("WORKDIR /app/src\nCOPY lib/shared /app\n", {}, None),
    "workdir-in-a-submodule": ("WORKDIR /app/shared\nCOPY lib /app\n", {"lib/README": ""}, None),
    "submodule-elsewhere": ("COPY lib/shared /opt/shared\nCOPY svc/ svc/\n", {}, ""),
    "inside-a-submodule": ("COPY lib/shared/svc /app/svc\n", {}, None),
    "glob-matching-a-submodule-at": ("COPY lib/sh* .\n", {}, None),
    "glob-matching-a-submodule-inside": ("COPY lib/sh* ./lib/shared/\nCOPY svc/ svc/\n", {}, ""),
    "glob-that-may-match-inside-a-submodule": ("COPY lib/*/pyproject.toml ./\nCOPY svc/ svc/\n", {}, None),
}


@pytest.mark.parametrize(("copies", "files", "holds"), WORKDIR_HOLDS.values(), ids=WORKDIR_HOLDS.keys())
def test_an_image_workdir_holds_what_its_copies_place(
    tmp_path: Path, copies: str, files: dict[str, str | None], holds: str | None
) -> None:
    tree = {rel: text for rel, text in {**IMAGE_FILES, **files}.items() if text is not None}
    dockerfile = f"FROM python\nWORKDIR /app\n{copies}{SERVE}"
    (ref,) = refs_of(tmp_path, {**tree, "Dockerfile": dockerfile}, frozenset({"lib/shared"}))
    assert ref.anchor == holds


def test_a_glob_through_a_symbolic_link_is_unknown(tmp_path: Path) -> None:
    (tmp_path / "lib").symlink_to("svc")
    files = {**IMAGE_FILES, "Dockerfile": f"FROM python\nWORKDIR /app\nCOPY lib/*.py ./svc/\nCOPY svc/ svc/\n{SERVE}"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    (ref,) = run_refs(tmp_path, frozenset({*files, "lib"}), frozenset(), frozenset(), frozenset())
    assert ref.anchor is None


LINK = (
    "is a symbolic link to a directory or to a path init cannot resolve to a tracked file, and COPY copies what "
    "it points to"
)


def symlinked_image(root: Path, copy: str, *, on_disk: bool) -> list[RunRef]:
    """An image that copies ``conf``, a symbolic link to the ``svc`` directory, in the work tree or only in
    git (a checkout that writes links as plain files).
    """
    files = {**IMAGE_FILES, "Dockerfile": f"FROM python\nWORKDIR /app\n{copy}{SERVE}"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    if on_disk:
        (root / "conf").symlink_to("svc")
    else:
        (root / "conf").write_text("svc", encoding="utf-8")
    links = frozenset() if on_disk else frozenset({"conf"})
    return run_refs(root, frozenset({*files, "conf"}), frozenset(), frozenset(), links)


@pytest.mark.parametrize("copy", ["COPY conf ./svc\n", "COPY con* ./svc/\n"], ids=["plain", "glob"])
@pytest.mark.parametrize("on_disk", [True, False], ids=["work-tree", "git-only"])
def test_a_symbolic_link_copied_as_a_source_leaves_the_workdir_unknown(
    tmp_path: Path, copy: str, on_disk: bool
) -> None:
    (ref,) = symlinked_image(tmp_path, copy, on_disk=on_disk)
    assert (ref.anchor, ref.unplaced) == (
        None,
        (
            "conf is a symbolic link to a directory or to a path init cannot resolve to a tracked file, and COPY "
            "copies what it points to"
        ),
    )


def test_a_dockerignore_that_may_drop_a_module_says_so(tmp_path: Path) -> None:
    dockerfile = f"FROM python\nWORKDIR /app\nCOPY svc/ svc/\n{SERVE}"
    (ref,) = refs_of(tmp_path, {**IMAGE_FILES, ".dockerignore": "svc/main.py\n", "Dockerfile": dockerfile})
    assert (ref.anchor, ref.unplaced) == (None, "a .dockerignore may leave svc/main.py out of the image")


NESTED = {"svc/__init__.py": "", "svc/api/__init__.py": "", "svc/api/main.py": "", "tools/gen.py": ""}
IGNORED_MODULES = {
    "the-module": ("uvicorn svc.api.main:app", "svc/api/main.py\n", None),
    "the-top-package-init": ("uvicorn svc.api.main:app", "svc/__init__.py\n", None),
    "the-middle-package-init": ("uvicorn svc.api.main:app", "svc/api/__init__.py\n", None),
    "another-module": ("uvicorn svc.api.main:app", "tools/gen.py\n**/*_test.py\n", ""),
    "an-app-dir": ("uvicorn --app-dir svc api.main:app", "tools/gen.py\n", "svc"),
    "an-app-dir-ignoring-its-module": ("uvicorn --app-dir svc api.main:app", "svc/api/main.py\n", None),
    "an-app-dir-ignoring-no-module": ("uvicorn --app-dir svc api.main:app", "*.md\n", "svc"),
}


@pytest.mark.parametrize(("command", "ignore", "anchor"), IGNORED_MODULES.values(), ids=IGNORED_MODULES.keys())
def test_a_dockerignore_counts_only_for_the_files_the_command_imports(
    tmp_path: Path, command: str, ignore: str, anchor: str | None
) -> None:
    dockerfile = f"FROM python\nWORKDIR /app\nCOPY . .\nCMD {json.dumps(command.split())}\n"
    (ref,) = refs_of(tmp_path, {**NESTED, ".dockerignore": ignore, "Dockerfile": dockerfile})
    assert ref.anchor == anchor
    if anchor is None:
        assert (ref.unplaced or "").startswith("a .dockerignore may leave "), ref.unplaced


def test_a_glob_matching_a_symbolic_link_does_not_read_it_as_a_file(tmp_path: Path) -> None:
    dockerfile = f"FROM python\nWORKDIR /app\nCOPY lin* ./\n{SERVE}"
    files = {"svc/__init__.py": "", "svc/main.py": "", "backend/svc/__init__.py": "", "backend/svc/main.py": ""}
    write(tmp_path, {**files, "Dockerfile": dockerfile})
    (tmp_path / "link").symlink_to("backend")
    (ref,) = run_refs(tmp_path, frozenset({*files, "Dockerfile", "link"}), frozenset(), frozenset(), frozenset())
    assert (ref.anchor, ref.unplaced) == (
        None,
        (
            "link is a symbolic link to a directory or to a path init cannot resolve to a tracked file, and COPY "
            "copies what it points to"
        ),
    )


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")


def test_a_dockerignore_git_ignores_still_counts(tmp_path: Path) -> None:
    files = {**IMAGE_FILES, "Dockerfile": f"FROM python\nWORKDIR /app\nCOPY uv.lock* ./\nCOPY svc/ svc/\n{SERVE}"}
    write(tmp_path, {**files, ".dockerignore": "uv.lock\n"})
    (ref,) = run_refs(tmp_path, frozenset(files), frozenset(), frozenset(), frozenset())
    assert ref.anchor is None


@pytest.mark.parametrize(
    ("head", "archive"),
    [
        (b"\x1f\x8b\x08\x00", True),
        (b"BZh91AY", True),
        (b"\xfd7zXZ\x00", True),
        (b"(\xb5/\xfd", True),
        (b"P*M\x18", True),
        (b"plain text\n", False),
        (b"version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 9\n", True),
        (b"a" * 21 + b"'" + b"\x00" * 126 + b"4434\x007  " + b"\x00" * 356, True),
    ],
    ids=["gzip", "bzip2", "xz", "zstd", "zstd-skippable-frame", "text", "lfs-pointer", "tar-checksum-ended-by-a-nul"],
)
def test_an_add_may_unpack_a_file_whose_content_is_an_archive_whatever_its_name(
    tmp_path: Path, head: bytes, archive: bool
) -> None:
    (tmp_path / "vendor.bin").write_bytes(head)
    image = _stage(tmp_path, {"vendor.bin"}, "FROM python\nWORKDIR /app\nADD vendor.bin ./\n")
    assert image.archives == (["/app"] if archive else [])


def test_a_tar_without_a_compressed_stream_is_read_by_its_header(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("pkg/__init__.py"), io.BytesIO(b""))
    (tmp_path / "vendor.bin").write_bytes(buffer.getvalue())
    image = _stage(tmp_path, {"vendor.bin"}, "FROM python\nWORKDIR /app\nADD vendor.bin ./\n")
    assert image.archives == ["/app"]


def _stage(root: Path, files: set[str], dockerfile: str) -> Image:
    *_, (_, _, image) = dockerfile_stages(dockerfile, ("",), Checkout(root, frozenset(files)), "Dockerfile")
    return image


def test_a_compose_context_reads_its_own_dockerignore(tmp_path: Path) -> None:
    compose = "services:\n  api:\n    build: ./backend\n    command: uvicorn svc.main:app\n"
    dockerfile = "FROM python\nWORKDIR /app\nCOPY uv.lock* ./\nCOPY svc/ svc/\n"
    backend = {"backend/svc/__init__.py": "", "backend/svc/main.py": "", "backend/uv.lock": ""}
    files = {**backend, "backend/Dockerfile": dockerfile, "compose.yaml": compose}
    assert [ref.anchor for ref in refs_of(tmp_path / "kept", files)] == ["backend"]
    ignored = {**files, "backend/.dockerignore": "uv.lock\n"}
    assert [ref.anchor for ref in refs_of(tmp_path / "ignored", ignored)] == [None]


def test_a_compose_service_says_why_its_image_workdir_is_unknown(tmp_path: Path) -> None:
    compose = "services:\n  api:\n    build: .\n    command: uvicorn svc.main:app\n"
    dockerfile = "FROM python\nWORKDIR /app\nCOPY svc/ svc/\nADD https://example.com/x.py ./\n"
    (ref,) = refs_of(tmp_path, {**IMAGE_FILES, "Dockerfile": dockerfile, "compose.yaml": compose})
    assert (ref.anchor, ref.unplaced) == (
        None,
        "https://example.com/x.py is a remote source, whose files init does not read",
    )


def test_a_dockerignore_that_is_an_lfs_pointer_may_exclude_anything(tmp_path: Path) -> None:
    dockerfile = f"FROM python\nWORKDIR /app\nCOPY uv.lock* ./\nCOPY svc/ svc/\n{SERVE}"
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 9\n"
    (ref,) = refs_of(tmp_path, {**IMAGE_FILES, ".dockerignore": pointer, "Dockerfile": dockerfile})
    assert ref.anchor is None


FASTAPI_COMMANDS = {
    "entrypoint": ("fastapi run --entrypoint svc.main:app", ("", "svc.main", "app", "command")),
    "entrypoint-equals": ("fastapi run --entrypoint=svc.main:api", ("", "svc.main", "api", "command")),
    "short": ("fastapi run -e svc.main:app --port 80", ("", "svc.main", "app", "command")),
    "short-joined": ("fastapi dev -esvc.main:app", ("", "svc.main", "app", "command")),
    "entrypoint-and-path": ("fastapi run --entrypoint svc.main:app main.py", (None, "", "", "command")),
    "app-without-a-path": ("fastapi run --app api", (None, "", "", "command")),
    "unknown-option": ("fastapi run --unknown x", (None, "", "", "command")),
    "two-paths": ("fastapi run main.py other.py", (None, "", "", "command")),
    "path-and-app": ("fastapi run svc/main.py --app api", ("", "svc/main.py", "api", "command")),
    "root-path-value": ("fastapi run --root-path /api", ("", "", "app", "fastapi-default")),
    "default": ("fastapi run --host 0.0.0.0 --proxy-headers", ("", "", "app", "fastapi-default")),
    "run-takes-workers": ("fastapi run --workers 2 svc/main.py", ("", "svc/main.py", "app", "command")),
    "dev-takes-reload-dir": ("fastapi dev --reload-dir svc svc/main.py", ("", "svc/main.py", "app", "command")),
    "run-has-no-reload-dir": ("fastapi run --reload-dir app app/main.py", (None, "", "", "command")),
    "dev-has-no-workers": ("fastapi dev --workers 2 app/main.py", (None, "", "", "command")),
    "help": ("fastapi run --help app/main.py", (None, "", "", "command")),
    "short-help": ("fastapi dev -h", (None, "", "", "command")),
}


@pytest.mark.parametrize(("command", "read"), FASTAPI_COMMANDS.values(), ids=FASTAPI_COMMANDS.keys())
def test_fastapi_run_serves_what_fastapi_cli_picks_first(command: str, read: tuple[str | None, str, str, str]) -> None:
    (ref,) = command_refs(command, "", "Makefile:2", "Makefile")
    assert (ref.anchor, ref.spec, ref.attribute, ref.kind) == read


FASTAPI_DISCOVERY: dict[str, tuple[dict[str, str], str, str | None]] = {
    "tests-ignored": ({}, "tests\n", None),
    "module-ignored": ({}, "app/main.py\n", "app/main.py"),
    "package-init-ignored": ({}, "app/__init__.py\n", "app/__init__.py"),
    "an-earlier-candidate-is-served": ({"main.py": ""}, "app/main.py\n", None),
    "the-earlier-candidate-ignored": ({"main.py": ""}, "main.py\n", "main.py"),
}


@pytest.mark.parametrize(("extra", "ignore", "dropped"), FASTAPI_DISCOVERY.values(), ids=FASTAPI_DISCOVERY.keys())
def test_fastapi_run_alone_counts_the_file_fastapi_cli_discovers(
    tmp_path: Path, extra: dict[str, str], ignore: str, dropped: str | None
) -> None:
    files = {"app/__init__.py": "", "app/main.py": "", "tests/test_x.py": "", **extra}
    dockerfile = 'FROM python\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run"]\n'
    (ref,) = refs_of(tmp_path, {**files, ".dockerignore": ignore, "Dockerfile": dockerfile})
    reason = None if dropped is None else f"a .dockerignore may leave {dropped} out of the image"
    assert (ref.anchor, ref.unplaced) == (None if dropped else "", reason)


def test_a_link_resolves_inside_the_build_context(tmp_path: Path) -> None:
    dockerfile = f"FROM python\nWORKDIR /app\nCOPY cfg.txt ./\nCOPY svc/ svc/\n{SERVE}"
    files = {
        "backend/svc/__init__.py": "",
        "backend/svc/main.py": "",
        "shared/cfg.txt": "",
        "backend/Dockerfile": dockerfile,
    }
    write(tmp_path, files)
    (tmp_path / "backend/cfg.txt").symlink_to("../shared/cfg.txt")
    (ref,) = run_refs(tmp_path, frozenset({*files, "backend/cfg.txt"}), frozenset(), frozenset(), frozenset())
    assert (ref.anchor, ref.unplaced) == (None, f"backend/cfg.txt {LINK}")


@pytest.mark.parametrize(
    ("ignore", "link", "reason"),
    [
        ("tests\n", "../src/app/main.py", None),
        (
            "src/app/__init__.py\n",
            "../src/app/main.py",
            "a .dockerignore may leave src/app/__init__.py out of the image",
        ),
        ("tests\n", "../src/app", "app/main.py is a symbolic link init cannot resolve to a tracked file"),
    ],
    ids=["target-kept", "target-package-init-ignored", "unresolved"],
)
def test_fastapi_run_of_a_linked_path_climbs_from_its_target(
    tmp_path: Path, ignore: str, link: str, reason: str | None
) -> None:
    files = {"src/app/__init__.py": "", "src/app/main.py": "", "tests/test_x.py": "", ".dockerignore": ignore}
    files["Dockerfile"] = 'FROM python\nWORKDIR /app\nCOPY . .\nCMD ["fastapi", "run", "app/main.py"]\n'
    write(tmp_path, files)
    (tmp_path / "app").mkdir()
    (tmp_path / "app/main.py").symlink_to(link)
    (ref,) = run_refs(tmp_path, frozenset({*files, "app/main.py"}), frozenset(), frozenset(), frozenset())
    assert (ref.anchor, ref.unplaced) == (None if reason else "", reason)
