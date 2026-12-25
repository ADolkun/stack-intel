"""scripts/check_shards.py, which the gates of ci.yml's sharded jobs run, over records written by hand and by pytest
itself through tests/shards.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import shards

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_shards.py"

COLLECTED = {"collected": {"a": None, "b": None, "c": "slow", "d": "budget"}}


def part(index: int, total: int, *ran: str) -> dict[str, Any]:
    return {"shard": [index, total], "ran": dict.fromkeys(ran, 0.1)}


def check(directory: Path, records: Sequence[object], *args: str) -> tuple[int, str]:
    for number, record in enumerate(records):
        (directory / f"{number}.json").write_text(json.dumps(record), encoding="utf-8")
    command = [sys.executable, str(SCRIPT), str(directory), *args]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    return done.returncode, done.stdout + done.stderr


@pytest.mark.parametrize(
    ("records", "args"),
    [
        pytest.param([COLLECTED, part(1, 2, "a", "c"), part(2, 2, "b")], (), id="all-ran"),
        pytest.param([COLLECTED, part(1, 2, "a"), part(2, 2, "b")], ("--without", "slow"), id="no-slow-step"),
        pytest.param(
            [COLLECTED, part(1, 2, "a"), part(2, 2), part(1, 2), part(2, 2, "b", "c")], (), id="a-step-with-no-test"
        ),
    ],
)
def test_shards_that_ran_every_test_between_them_pass(
    records: list[object], args: tuple[str, ...], tmp_path: Path
) -> None:
    code, out = check(tmp_path, records, *args)

    assert code == 0, out


@pytest.mark.parametrize(
    ("records", "said"),
    [
        pytest.param([COLLECTED, part(1, 2, "a", "c"), part(2, 2)], "No shard ran 1 tests: b", id="a-test-lost"),
        pytest.param([COLLECTED, part(1, 2, "a"), part(2, 2, "b")], "No shard ran 1 tests: c", id="no-slow-step"),
        pytest.param([COLLECTED, part(1, 2, "a", "b", "c")], "No record from shard [2] of 2", id="a-shard-lost"),
        pytest.param([COLLECTED, part(1, 1, "a", "b"), part(2, 2, "c")], "split [1, 2] ways", id="two-splits"),
        pytest.param([part(1, 1, "a", "b", "c")], "No record of what an unsplit run collects", id="no-collection"),
        pytest.param([COLLECTED], "No record from any shard", id="no-shard"),
        pytest.param([], "No record of what an unsplit run collects", id="nothing"),
        pytest.param(
            [COLLECTED, {"shard": None, "ran": {"a": 0.1, "b": 0.1, "c": 0.1}}], "not split", id="an-unsplit-step"
        ),
        pytest.param(
            [COLLECTED, part(1, 1, "a", "b", "c", "z")], "Not in an unsplit run 1 tests: z", id="a-narrowed-collection"
        ),
    ],
)
def test_shards_that_may_have_lost_a_test_fail(records: list[object], said: str, tmp_path: Path) -> None:
    code, out = check(tmp_path, records)

    assert code == 1, out
    assert said in out


SUITE = """
import pytest

@pytest.mark.parametrize("n", range(6))
def test_plain(n): pass

@pytest.mark.scaling
def test_timing(): pass

@pytest.mark.slow
def test_matrix(): pass

def test_skipped(): pytest.skip("no such tool here")
"""


def test_the_records_pytest_writes_show_a_step_that_was_left_out(tmp_path: Path) -> None:
    project, records = tmp_path / "project", tmp_path / "records"
    project.mkdir()
    (project / "test_x.py").write_text(SUITE, encoding="utf-8")
    (project / "pytest.ini").write_text("[pytest]\nmarkers =\n  scaling: t\n  slow: t\n  budget: t\n", encoding="utf-8")
    (project / "conftest.py").write_text(
        """
import pytest
import shards

def pytest_addoption(parser):
    shards.add_options(parser)

def pytest_configure(config):
    shards.start_record(config)

def pytest_collection_modifyitems(config, items):
    shards.select(config, items)
    for item in items:
        if item.get_closest_marker("slow") and "slow" not in config.getoption("markexpr"):
            item.add_marker(pytest.mark.skip(reason=shards.OPT_IN["slow"]))
""",
        encoding="utf-8",
    )
    env = {name: value for name, value in os.environ.items() if name != "PYTEST_ADDOPTS"}
    env["PYTHONPATH"] = str(ROOT / "tests")

    def pytest_run(*args: str) -> None:
        command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args]
        done = subprocess.run(command, cwd=project, env=env, capture_output=True, text=True, check=False)
        assert done.returncode in {0, pytest.ExitCode.NO_TESTS_COLLECTED}, done.stdout + done.stderr

    pytest_run("--collect-only", "--record-tests", str(records / "unsplit.json"))
    for step, args in (("parallel", ("-m", "not scaling", "-n", "2")), ("scaling", ("-m", "scaling"))):
        for shard in (1, 2):
            pytest_run(*args, "--shard", f"{shard}/2", "--record-tests", str(records / f"{step}-{shard}.json"))

    # The slow test was only skipped by the parallel step, so until its own step runs, no shard ran it.
    code, out = check(records, [])
    assert code == 1
    assert "No shard ran 1 tests: test_x.py::test_matrix" in out
    code, out = check(records, [], "--without", "slow")
    assert code == 0, out
    assert "8 tests ran" in out
    for shard in (1, 2):
        pytest_run("-m", "slow", "--shard", f"{shard}/2", "--record-tests", str(records / f"slow-{shard}.json"))
    code, out = check(records, [])
    assert code == 0, out
    assert "9 tests ran" in out


def test_timed_tests_go_to_the_lightest_shard_longest_first() -> None:
    times = {"a": 9.0, "b": 5.0, "c": 4.0, "d": 1.0}

    assert shards.assign(["d", "c", "b", "a"], 2, times) == {"a": 0, "b": 1, "c": 1, "d": 0}


def test_an_untimed_tests_shard_does_not_depend_on_the_others() -> None:
    ids = [f"t{number}" for number in range(200)]

    every = shards.assign(ids, 3, {"gone": 5.0})
    fewer = shards.assign(ids[::2], 3, {})

    assert set(every.values()) == {0, 1, 2}
    assert fewer == {node: every[node] for node in ids[::2]}
