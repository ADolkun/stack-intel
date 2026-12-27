"""scripts/compare-release.py: what it counts of a command, and when it calls a cost worse."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compare-release.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_release", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


compare = _load()

# Ends at once and leaves a process in a session of its own, as a hook leaves its reader.
LEFT_BEHIND = """\
import subprocess, sys, time
held = "x = bytearray(150_000_000); import time; end = time.process_time() + 0.5\\nwhile time.process_time() < end: pass"
subprocess.Popen([sys.executable, "-c", held], start_new_session=True)
time.sleep(0.3)
"""


@pytest.mark.os_dependent
@pytest.mark.skipif(sys.platform == "win32", reason="os.wait4")
def test_a_process_that_outlives_the_command_is_counted(tmp_path: Path) -> None:
    cost, said = compare.measure([sys.executable, "-c", LEFT_BEHIND], tmp_path, dict(os.environ))

    assert said == ""
    assert cost.memory > 150
    assert cost.cpu > 0.3
    assert cost.wall < cost.cpu + 30


@pytest.mark.parametrize(
    ("after", "said"),
    [
        ({}, []),
        ({"cpu": 14.9}, []),
        ({"cpu": 15.5}, ["CPU 10.0 s -> 15.5 s"]),
        ({"memory": 1240.0}, []),
        ({"memory": 1300.0}, ["peak memory 1000 MB -> 1300 MB"]),
        ({"wall": 100.0}, []),
    ],
)
def test_worse_is_over_both_the_ratio_and_the_difference(after: dict[str, float], said: list[str]) -> None:
    before = {"cpu": 10.0, "wall": 10.0, "memory": 1000.0}

    assert compare.worse(compare.Cost(**before), compare.Cost(**before | after)) == said


def test_a_small_step_that_doubles_is_not_worse() -> None:
    assert compare.worse(compare.Cost(0.4, 0.4, 60.0), compare.Cost(0.9, 0.9, 120.0)) == []


def test_the_report_exits_1_and_names_the_step(capsys: pytest.CaptureFixture[str]) -> None:
    costs = {"doc-impact, cold": {"1.0": compare.Cost(10, 10, 100), "head": compare.Cost(40, 40, 100)}}

    assert compare.report(costs, "1.0") == 1
    assert "WORSE: doc-impact, cold: CPU 10.0 s -> 40.0 s" in capsys.readouterr().out
