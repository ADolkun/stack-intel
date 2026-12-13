"""Run references: where a shell command line runs its app, and the task runners a ``pyproject.toml``
declares."""

from __future__ import annotations

from pathlib import Path

import pytest

from stack_intel.app_runs import RunRef, command_refs, run_refs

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
    ],
)
def test_a_cd_anchors_what_runs_after_it_only_where_it_surely_ran(command: str, anchor: str | None) -> None:
    assert anchors(command) == [anchor]


def test_a_subshell_opened_on_one_script_line_closes_on_a_later_one(tmp_path: Path) -> None:
    script = f'cd "$(dirname "$0")"\n(\ncd web\nmake\n)\nuvicorn {APP}\n'
    assert [ref.anchor for ref in refs_of(tmp_path, {"run.sh": script})] == [""]


def refs_of(root: Path, files: dict[str, str]) -> list[RunRef]:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return [ref for ref in run_refs(root, frozenset(files), frozenset()) if ref.evidence]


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
    "hatch-string": f'[tool.hatch.envs.default.scripts]\ndev = "{UVICORN}"\n',
    "hatch-list": f'[tool.hatch.envs.dev.scripts]\nserve = [\n  "make assets",\n  "{UVICORN}",\n]\n',
    "hatch-ignored-exit": f'[tool.hatch.envs.dev.scripts]\nserve = ["- {UVICORN}"]\n',
    "hatch-extra-scripts": f'[tool.hatch.envs.dev.extra-scripts]\nserve = "{UVICORN}"\n',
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
    "hatch-env-vars": (
        f'[tool.hatch.envs.dev.env-vars]\nPYTHONPATH = "src"\n\n[tool.hatch.envs.dev.scripts]\nserve = "{UVICORN}"\n'
    ),
}


@pytest.mark.parametrize("pyproject", MOVED.values(), ids=MOVED.keys())
def test_a_task_that_sets_its_directory_or_environment_runs_from_where_init_cannot_tell(
    tmp_path: Path, pyproject: str
) -> None:
    (ref,) = refs_of(tmp_path, {"backend/pyproject.toml": pyproject})
    assert (ref.anchor, ref.spec) == (None, "svc.main")


SKIPPED = {
    "poe-script": '[tool.poe.tasks]\ndev.script = "svc.main:serve"\n',
    "poe-sequence": f'[tool.poe.tasks]\ndev = ["build", "serve"]\nserve.sequence = [{{ cmd = "{UVICORN}" }}]\n',
    "poe-ref": f'[tool.poe.tasks]\ndev.ref = "serve --port 9000"\n_x = {{ expr = "\'{UVICORN}\'" }}\n',
    "poe-python-shell": f'[tool.poe.tasks.dev]\nshell = "import os; os.system(\'{UVICORN}\')"\ninterpreter = "python"\n',
    "poe-default-script": f'[tool.poe]\ndefault_task_type = "script"\n\n[tool.poe.tasks]\ndev = "{APP}"\n',
    "pdm-call": '[tool.pdm.scripts]\ndev = { call = "svc.main:serve" }\n',
    "pdm-composite": f'[tool.pdm.scripts]\ndev = {{ composite = ["{UVICORN}"] }}\n',
}


@pytest.mark.parametrize("pyproject", SKIPPED.values(), ids=SKIPPED.keys())
def test_a_task_that_runs_no_command_line_is_no_evidence(tmp_path: Path, pyproject: str) -> None:
    assert refs_of(tmp_path, {"backend/pyproject.toml": pyproject}) == []
