"""A real repository whose config has ``[frontend]`` and no ``[[frontend.clients]]``, analyzed by the real
analyzers, for the answers that treat such a frontend as not analyzed.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git
from mcp_fixtures import toolchain, write, write_config

from stack_intel import analysis_runtime, tool_answers
from stack_intel.config import ConfigFile
from stack_intel.ts_bridge import Toolchain

CONFIG = """\
[backend]
root = "backend"
package = "service_backend"
app = "service_backend.main:app"
python_version_file = ".python-version"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"
"""

MAIN_PY = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/items")
def list_items():
    return []
"""

NO_CLIENTS = "[frontend] has no [[frontend.clients]] entry, so no frontend call to the backend can be found"


def no_clients_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write_config(root, CONFIG)
    write(root / ".python-version", "3.14\n")
    write(root / "backend" / "service_backend" / "__init__.py", "")
    write(root / "backend" / "service_backend" / "main.py", MAIN_PY)
    write(root / "frontend" / "tsconfig.json", "{}\n")
    write(root / "frontend" / "lib" / "api.ts", 'export const items = () => fetch("/items");\n')
    return root


def no_clients_runtime(root: Path, real: Toolchain | None = None) -> analysis_runtime.AnalysisRuntime:
    """With ``real``, the real toolchain; else a fake one reported usable. Either way only the missing
    clients keep the frontend out of route matching.
    """
    probe = (lambda r, **_: toolchain(r)) if real is None else (lambda r, **_: dataclasses.replace(real, repo_root=r))
    return analysis_runtime.AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=lambda: 10**19, find_toolchain=probe
    )


def no_clients_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real: Toolchain | None = None
) -> analysis_runtime.AnalysisRuntime:
    rt = no_clients_runtime(no_clients_repo(tmp_path, monkeypatch), real)
    monkeypatch.setattr(tool_answers, "runtime", rt)
    return rt
