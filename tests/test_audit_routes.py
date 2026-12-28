import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fixture_repo import git_init
from test_route_map import write_tree

from stack_intel import ts_bridge

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit-routes.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_routes", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


audit = _load()

ENTRY = audit.verdicts.CorpusEntry("https://github.com/o/r", "abc", "o-r")
SIDES = [
    audit.verdicts.Side("base", "main", Path(), sha="1"),
    audit.verdicts.Side("head", "topic", Path(), sha="2"),
]

GET = ["a.js", 1, "fetch", "GET", "/a"]
NOT_STATIC = ["a.js", 2, "unresolved_frontend_path", "the URL does not evaluate"]
FAILED_FILE = ["a.js", 0, "analysis_failed", "RangeError"]
WRAPPER = "lib/api.js api (url_arg 0, init_arg 1, default GET)"


def _run(
    rows: tuple[list[int | str], ...] = (GET,),
    diagnostics: tuple[list[int | str], ...] = (NOT_STATIC,),
    wrappers: tuple[str, ...] = (WRAPPER,),
    cpu: tuple[float, ...] = (0.5, 0.5),
) -> dict[str, object]:
    return {
        "rows": [list(row) for row in rows],
        "diagnostics": [list(d) for d in diagnostics],
        "wrappers": list(wrappers),
        "cpu_seconds": list(cpu),
    }


def _method(method: str) -> list[int | str]:
    return [*GET[:3], method, GET[4]]


@pytest.mark.parametrize(
    ("base", "head", "found", "regressed"),
    [
        (_run(), _run(), {}, False),
        (_run(), _run(rows=()), {"lost": ["a.js:1  GET /a  (fetch)"]}, True),
        (_run(rows=()), _run(), {"gained": ["a.js:1  GET /a  (fetch)"]}, False),
        (_run(rows=(GET, GET)), _run(), {"lost": ["a.js:1  GET /a  (fetch)"]}, True),
        (_run(), _run(rows=([*GET[:4], "/b"],)), {"lost": ["a.js:1  GET /a  (fetch)"], "gained": 1}, True),
        (_run(), _run(rows=(_method("UNKNOWN"),)), {"changed": 1, "unknown": 1}, True),
        (_run(), _run(rows=(_method("POST"),)), {"changed": ["a.js:1  /a  (fetch)  GET -> POST"]}, False),
        (_run(rows=(_method("UNKNOWN"),)), _run(), {"changed": 1, "known": 1}, False),
        (_run(diagnostics=()), _run(), {"new": ["unresolved_frontend_path  the URL does not evaluate"]}, True),
        (_run(), _run(diagnostics=(NOT_STATIC, NOT_STATIC)), {"new": 1}, True),
        (_run(), _run(diagnostics=()), {"gone": 1}, False),
        (_run(), _run(diagnostics=([*NOT_STATIC[:3], "it reads a written member"],)), {"reworded": 1}, False),
        (_run(), _run(diagnostics=(["a.js", 3, *NOT_STATIC[2:]],)), {"new": 1, "gone": 1}, True),
        (_run(), _run(wrappers=()), {"unproposed": [WRAPPER]}, False),
        (_run(wrappers=()), _run(), {}, False),
        (_run(diagnostics=()), _run(diagnostics=(FAILED_FILE,)), {"new": 1, "crashed": 1}, True),
        (_run(diagnostics=(FAILED_FILE,)), _run(diagnostics=(FAILED_FILE,)), {}, False),
        (_run(rows=(_method("UNKNOWN"),)), _run(rows=(_method("POST"),)), {"changed": 1, "known": 1}, False),
    ],
    ids=[
        "identical",
        "row-lost",
        "row-gained",
        "one-of-two-alike-lost",
        "url-changed",
        "method-became-unknown",
        "method-changed",
        "method-became-known",
        "diagnostic-new",
        "diagnostic-twice",
        "diagnostic-gone",
        "diagnostic-reworded",
        "diagnostic-moved",
        "wrapper-unproposed",
        "wrapper-proposed",
        "analysis-newly-failed",
        "analysis-failed-on-both",
        "method-became-post",
    ],
)
def test_compare(base: dict[str, object], head: dict[str, object], found: dict[str, object], regressed: bool) -> None:
    comparison = audit.compare(base, head)
    assert comparison.regressed == regressed
    for name in audit.Comparison.__dataclass_fields__:
        expected = found.get(name, [])
        actual = getattr(comparison, name)
        assert (len(actual) if isinstance(expected, int) else actual) == expected, name


def test_report_exit_status_and_listing() -> None:
    same = audit.RepoResult(ENTRY, "abc", runs={"base": _run(), "head": _run()})
    worse = audit.RepoResult(ENTRY, "abc", runs={"base": _run(), "head": _run(rows=(_method("UNKNOWN"),))})
    failed = audit.RepoResult(ENTRY, error="clone failed")

    payload, text, status = audit.report([same], SIDES, 1.0)
    assert status == 0
    assert "rows lost: 0" in text
    assert "o-r@abc  0.5, 0.5 -> 0.5, 0.5" in text
    assert payload["repos"][0]["lost"] == []

    payload, text, status = audit.report([worse, failed], SIDES, 1.0)
    assert status == 1
    assert "methods changed: 1\n  o-r@abc  a.js:1  /a  (fetch)  GET -> UNKNOWN\n" in text
    assert "could not scan:\n  o-r: clone failed" in text
    assert [r["error"] for r in payload["repos"]] == [None, "clone failed"]

    assert audit.report([same, failed], SIDES, 1.0)[2] == 2
    # A corpus that names no repository compared nothing.
    assert audit.report([], SIDES, 1.0)[2] == 2


def _result(base: dict[str, object], head: dict[str, object]) -> object:
    return audit.RepoResult(ENTRY, "abc", runs={"base": base, "head": head})


def _timed(*cpu: float, diagnostics: tuple[list[int | str], ...] = (NOT_STATIC,)) -> dict[str, object]:
    return _run(diagnostics=diagnostics, cpu=cpu)


@pytest.mark.parametrize(
    ("base", "head", "status", "said"),
    [
        (_run(diagnostics=()), _run(diagnostics=(FAILED_FILE,)), 3, "FAIL: analysis newly failed: 1"),
        (_timed(2.0, 2.2), _timed(3.0, 2.9), 4, "FAIL: slower: o-r@abc 2.0, 2.2 -> 3.0, 2.9"),
        (_timed(2.0, 2.3), _timed(2.3, 2.2), 0, "verdict: ok"),
        (_timed(0.1, 0.1), _timed(0.3, 0.3), 0, "verdict: ok"),
        (_timed(20.0, 20.0), _timed(21.0, 21.0), 0, "verdict: ok"),
        # A busy spell over one of base's scans, which hides what head's may have lost.
        (_timed(8.7, 6.0), _timed(8.4, 8.5), 2, "FAIL: CPU time not settled, scan again on an idle machine: o-r@abc"),
        (_timed(2.7, 2.7), _timed(3.8, 2.7), 2, "FAIL: CPU time not settled"),
        (_timed(2.0), _timed(2.0), 2, "FAIL: CPU time not settled"),
        (_timed(2.0, 2.0, diagnostics=()), _timed(3.0, 3.0), 4, "FAIL: 1 lost, UNKNOWN or newly diagnosed"),
        (_timed(2.0, 2.0, diagnostics=()), _timed(3.0, 3.0, diagnostics=(FAILED_FILE,)), 3, "FAIL: slower"),
    ],
    ids=[
        "crash",
        "slower",
        "one-slow-scan-of-each",
        "under-the-floor",
        "under-the-ratio",
        "base-scan-inflated",
        "head-scan-inflated",
        "timed-once",
        "slower-with-new",
        "crash-and-slower",
    ],
)
def test_crashes_and_slowdowns_outrank_other_changes(
    base: dict[str, object], head: dict[str, object], status: int, said: str
) -> None:
    _, text, got = audit.report([_result(base, head)], SIDES, 1.0)
    assert got == status, text
    assert said in text


def _fake_scans(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, times: list[float]) -> list[str]:
    """``audit_repo`` over scans that take ``times`` in turn and fail after the last; the sides in the order run."""
    left = iter(times)
    ran: list[str] = []

    def run_side(side: Any, *_: object) -> dict[str, object]:
        seconds = next(left, None)
        if seconds is None:
            raise audit.verdicts.AuditError("timed out")
        ran.append(side.label)
        return _run() | {"cpu_seconds": seconds, "clients": []}

    monkeypatch.setattr(audit.verdicts, "prepare_clone", lambda entry, repos_dir: (tmp_path, "abc"))
    monkeypatch.setattr(audit, "run_side", run_side)
    return ran


def test_each_side_is_timed_twice_and_every_time_is_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran = _fake_scans(monkeypatch, tmp_path, [1.0, 1.5, 1.6, 1.1])
    result = audit.audit_repo(ENTRY, SIDES, tmp_path)
    assert result.error is None, result.error
    assert ran == ["base", "head", "head", "base"]
    assert [result.runs[side]["cpu_seconds"] for side in ("base", "head")] == [[1.0, 1.1], [1.5, 1.6]]


def test_a_second_timing_that_fails_keeps_the_comparison(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_scans(monkeypatch, tmp_path, [1.0, 2.0])
    result = audit.audit_repo(ENTRY, SIDES, tmp_path)
    assert result.error is None, result.error
    _, text, status = audit.report([result], SIDES, 1.0)
    assert status == 2
    assert "rows lost: 0" in text
    assert "not settled" in text


def test_a_head_that_cannot_scan_what_base_scanned_fails_as_a_crash() -> None:
    broke = audit.RepoResult(ENTRY, "abc", error="helper timed out", runs={"base": _run()})
    _, text, status = audit.report([_result(_run(), _run()), broke], SIDES, 1.0)
    assert status == 3
    assert "FAIL: head could not scan what base scanned: o-r" in text


# Ends as the helper does: it kills the compiler it started and exits at once.
KILLS_ITS_COMPILER = """\
const burn = "while (process.cpuUsage().user < 1e6); console.log(); setInterval(() => {}, 1000);";
const child = require("child_process").spawn(process.execPath, ["-e", burn]);
child.stdout.once("data", () => {
  child.kill("SIGKILL");
  process.exit(0);
});
"""


def test_a_compiler_the_helper_kills_is_in_the_cpu_time(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    (tmp_path / "helper.cjs").write_text(KILLS_ITS_COMPILER, encoding="utf-8")
    (tmp_path / "reap.cjs").write_text(audit.REAP, encoding="utf-8")
    before = os.times()
    argv = [*typescript_toolchain.runtime_argv(), "-r", str(tmp_path / "reap.cjs"), str(tmp_path / "helper.cjs")]
    subprocess.run(argv, check=True, timeout=60)
    after = os.times()
    assert after.children_user + after.children_system - before.children_user - before.children_system > 0.6


def test_report_ends_with_the_gain() -> None:
    base = _run(rows=(_method("UNKNOWN"),))
    head = _run(rows=(_method("POST"), ["b.js", 1, "fetch", "GET", "/b"]))
    _, text, _ = audit.report([_result(base, head), _result(_run(), _run())], SIDES, 1.0)
    assert text.endswith("gain: 1 rows gained, 0 lost, 1 methods became known, in 1 of 2 repositories")


def test_repositories_are_scanned_one_at_a_time_unless_asked(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        audit.main(["--help"])
    assert "scanned at once (default: 1)" in " ".join(capsys.readouterr().out.split())


@pytest.fixture
def two_sides(typescript_toolchain: ts_bridge.Toolchain) -> list[object]:
    """Both sides run this checkout."""
    return [audit.verdicts.Side(label, ".", SCRIPT.parent.parent, sys.executable) for label in ("base", "head")]


def _audit_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sides: list[object], tree: dict[str, str]
) -> dict[str, Any]:
    write_tree(tmp_path, tree)
    clone = git_init(tmp_path / "frontend")
    monkeypatch.setattr(audit.verdicts, "prepare_clone", lambda entry, repos_dir: (clone, "abc"))
    result = audit.audit_repo(ENTRY, sides, tmp_path)
    assert result.error is None, result.error
    comparison = audit.compare(result.runs["base"], result.runs["head"])
    assert comparison == audit.Comparison()
    assert all(min(run["cpu_seconds"]) > 0 for run in result.runs.values())
    return result.runs["base"]


@pytest.mark.usefixtures("module_git")
def test_a_repository_without_a_config_is_scanned_with_the_clients_base_finds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, two_sides: list[object]
) -> None:
    run = _audit_tree(
        monkeypatch,
        tmp_path,
        two_sides,
        {
            "lib/api.js": 'export function apiFetch(path, init) {\n  return fetch("/api" + path, init);\n}\n',
            "lib/http.js": 'import axios from "axios";\nexport const http = axios.create({ baseURL: "/v1" });\n',
            # Its address is read only by ``init``, which may refuse it, so none of its calls is a row.
            "lib/quotes.js": 'import axios from "axios";\n'
            'export const quotes = axios.create({ baseURL: "https://api.example.com" });\n',
            "main.js": 'import { apiFetch } from "./lib/api.js";\nimport { http } from "./lib/http.js";\n'
            'fetch("/api/a");\napiFetch("/b", { method: "POST" });\nhttp.get("/c");\nfetch(globalThis.url);\n'
            'import { quotes } from "./lib/quotes.js";\nquotes.get("/d");\n',
        },
    )
    assert [row for row in run["rows"] if row[0] == "main.js"] == [
        ["main.js", 3, "fetch", "GET", "/api/a"],
        ["main.js", 4, "apiFetch", "POST", "/api/b"],
        ["main.js", 5, "http", "GET", "/v1/c"],
    ]
    assert run["wrappers"] == ["lib/api.js apiFetch (url_arg 0, init_arg 1, default GET, base /api)"]
    assert [d[:3] for d in run["diagnostics"]] == [["main.js", 6, "unresolved_frontend_path"]]


@pytest.mark.usefixtures("module_git")
def test_a_repositorys_own_clients_are_the_ones_scanned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, two_sides: list[object]
) -> None:
    run = _audit_tree(
        monkeypatch,
        tmp_path,
        two_sides,
        {
            ".stack-intel/config.toml": '[frontend]\nroot = "."\n\n[[frontend.clients]]\nkind = "instance"\n'
            'module = "http.js"\nexport = "http"\n',
            "http.js": "export const http = { get: (url) => url };\n",
            "main.js": 'import { http } from "./http.js";\nhttp.get("/a");\nfetch("/b");\n',
        },
    )
    assert run["rows"] == [["main.js", 2, "http", "GET", "/a"]]
    assert [client["export"] for client in run["clients"]] == ["http"]


# A revision in which a client with no `base_path` holds "", which says "set to nothing" in this one.
WITHOUT_UNSET = """\
import dataclasses
from stack_intel import config
config.ClientSpec.__dataclass_fields__["base_path"].default = ""
read = config.load_config
def load_config(repo):
    found = read(repo)
    clients = tuple(dataclasses.replace(c, base_path=c.base_path or "") for c in found.frontend.clients)
    return dataclasses.replace(found, frontend=dataclasses.replace(found.frontend, clients=clients))
config.load_config = load_config
"""


@pytest.mark.usefixtures("module_git")
def test_a_base_path_no_config_sets_is_unset_on_both_sides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, two_sides: list[object]
) -> None:
    write_tree(
        tmp_path,
        {
            ".stack-intel/config.toml": '[frontend]\nroot = "."\n\n[[frontend.clients]]\nkind = "call"\n'
            'module = "api.js"\nexport = "api"\nurl_arg = 0\n',
            "api.js": 'export const api = (url) => fetch("/v1" + url);\n',
            "main.js": 'import { api } from "./api.js";\napi("/a");\n',
        },
    )
    clone = git_init(tmp_path / "frontend")
    monkeypatch.setattr(audit.verdicts, "prepare_clone", lambda entry, repos_dir: (clone, "abc"))
    older = tmp_path / "python"
    (tmp_path / "older.py").write_text(WITHOUT_UNSET, encoding="utf-8")
    older.write_text(
        f'#!/bin/sh\nold=$(cat "{tmp_path / "older.py"}")\nexec "{sys.executable}" "$1" "$2" "$old\n$3" "$4" "$5"\n',
        encoding="utf-8",
    )
    older.chmod(0o755)
    base = audit.verdicts.Side("base", ".", SCRIPT.parent.parent, str(older))
    result = audit.audit_repo(ENTRY, [base, two_sides[1]], tmp_path)
    assert result.error is None, result.error
    assert [run["clients"][0]["base_path"] for run in result.runs.values()] == [None, None]
    (new,) = audit.compare(result.runs["base"], result.runs["head"]).new
    assert "base_path_missing" in new
