"""CI's split of the suite into shards, and the records from which scripts/check_shards.py tells that no test fell
between them."""

from __future__ import annotations

import argparse
import json
import zlib
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

# Markers whose tests are skipped unless `-m` names them.
OPT_IN = {"budget": "wall-clock budgets run under `-m budget`", "slow": "long equality matrices run under `-m slow`"}
# Each runs in a pytest step of its own, so each is balanced by itself.
OWN_STEP = ("scaling", "slow")


def _shard(value: str) -> tuple[int, int]:
    index, _, total = value.partition("/")
    if not (index.isdigit() and total.isdigit() and 1 <= int(index) <= int(total)):
        raise argparse.ArgumentTypeError(f"expected <i>/<n> with 1 <= i <= n, got {value!r}")
    return int(index), int(total)


def assign(ids: Iterable[str], total: int, times: Mapping[str, float]) -> dict[str, int]:
    """The shard of each id, from 0. The timed ones go to the lightest shard, longest first; the rest by the id's
    checksum, which spreads them evenly and moves none when another test is added.
    """
    loads = [0.0] * total
    shards: dict[str, int] = {}
    ids = list(ids)
    for node in sorted((node for node in ids if node in times), key=lambda node: (-times[node], node)):
        shards[node] = loads.index(min(loads))
        loads[shards[node]] += times[node]
    for node in ids:
        shards.setdefault(node, zlib.crc32(node.encode()) % total)
    return shards


def add_options(parser: pytest.Parser) -> None:
    parser.addoption("--shard", type=_shard, metavar="I/N", help="run part I of N: CI splits a job's tests")
    parser.addoption("--shard-times", type=Path, metavar="FILE", help="seconds by test id, to balance --shard by")
    parser.addoption(
        "--record-tests", type=Path, metavar="FILE", help="write the tests run, or with --collect-only those collected"
    )


def select(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Deselect the other shards' tests."""
    if not config.getoption("shard"):
        return
    index, total = config.getoption("shard")
    path = config.getoption("shard_times")
    times: dict[str, float] = json.loads(path.read_text(encoding="utf-8")) if path else {}
    shards: dict[str, int] = {}
    for step in (*OWN_STEP, None):
        group = [
            item.nodeid
            for item in items
            if next((marker for marker in OWN_STEP if item.get_closest_marker(marker)), None) == step
        ]
        shards |= assign(group, total, times)
    mine = [item for item in items if shards[item.nodeid] == index - 1]
    config.hook.pytest_deselected(items=[item for item in items if shards[item.nodeid] != index - 1])
    items[:] = mine


class Record:
    def __init__(self, config: pytest.Config, path: Path) -> None:
        self.config = config
        self.path = path
        self.ran: dict[str, float] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        # A test this step leaves to another one is reported as skipped, and did not run.
        longrepr = report.longrepr
        if isinstance(longrepr, tuple) and longrepr[2] in {f"Skipped: {reason}" for reason in OPT_IN.values()}:
            return
        # Its teardown is reported too, and passes.
        if report.when == "teardown" and report.nodeid not in self.ran:
            return
        self.ran[report.nodeid] = self.ran.get(report.nodeid, 0.0) + report.duration

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        record: dict[str, object]
        if self.config.getoption("collectonly"):
            record = {
                "collected": {
                    item.nodeid: next((marker for marker in OPT_IN if item.get_closest_marker(marker)), None)
                    for item in session.items
                }
            }
        else:
            record = {"shard": self.config.getoption("shard"), "ran": self.ran}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(record), encoding="utf-8")


def start_record(config: pytest.Config) -> None:
    path = config.getoption("record_tests")
    # An xdist worker's reports reach the controller, which writes the one record.
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(Record(config, path))
