"""The shared run of the FastAPI oracle: one run per directory, and one failure for every worker."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import fastapi_fixtures
import pytest


@pytest.mark.os_dependent
def test_the_oracle_runs_once_per_shared_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("fcntl")
    runs: list[Path] = []

    def run(python: str, root: Path, out: Path) -> None:
        runs.append(out)
        out.write_text(json.dumps({"cases": {}}), encoding="utf-8")

    monkeypatch.setattr(fastapi_fixtures, "_run_oracle", run)
    for _ in range(3):
        assert fastapi_fixtures._shared_oracle_results(tmp_path, sys.executable, {}, shared=True) == {"cases": {}}
    assert len(runs) == 1


@pytest.mark.os_dependent
def test_a_failed_oracle_run_fails_every_worker_without_another_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fcntl")
    runs = 0

    def run(python: str, root: Path, out: Path) -> None:
        nonlocal runs
        runs += 1
        raise fastapi_fixtures._OracleFailed("oracle exploded")

    monkeypatch.setattr(fastapi_fixtures, "_run_oracle", run)
    for _ in range(3):
        with pytest.raises(pytest.fail.Exception, match="oracle exploded"):
            fastapi_fixtures._shared_oracle_results(tmp_path, sys.executable, {}, shared=True)
    assert runs == 1


def test_an_oracle_that_does_not_finish_is_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fastapi_fixtures, "ORACLE_TIMEOUT_S", 0.001)
    with pytest.raises(fastapi_fixtures._OracleFailed, match="did not finish within"):
        fastapi_fixtures._run_oracle(sys.executable, tmp_path, tmp_path / "out.json")
    assert not (tmp_path / "out.json").exists()


def test_an_oracle_that_exits_non_zero_is_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    oracles = tmp_path / "oracles"
    oracles.mkdir()
    (oracles / "fastapi_oracle.py").write_text("import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n")
    monkeypatch.setattr(fastapi_fixtures, "ORACLES_DIR", oracles)
    with pytest.raises(fastapi_fixtures._OracleFailed, match="exited with code 3:\nboom"):
        fastapi_fixtures._run_oracle(sys.executable, tmp_path, tmp_path / "out.json")
