"""``doc-check`` prints first the findings the repository or its history says something about, and under one
heading those nothing in either names.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli, doc_refs, git_history, tool_answers, ts_bridge
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile

pytestmark = pytest.mark.os_dependent

HEADING = "No sign of these in this repository or its history; they may be another system's names:"
CONFIG = '[backend]\nroot = "backend"\napp = "main:app"\n\n[docs]\nscope = ["docs/**/*.md"]\n'
MAIN = """from fastapi import APIRouter, FastAPI

app = FastAPI()
spare = APIRouter(prefix="/refunds")


class Order:
    pass


@app.get("/orders")
def list_orders():
    return []


@spare.get("/open")
def open_refunds():
    return []
"""
ROUTER = """from fastapi import APIRouter

router = APIRouter(prefix="/{}")


@router.get("/rows")
def rows():
    return []
"""
WITH_ROUTERS = (
    MAIN
    + """
from cold import router as cold_router
from shipments import router as shipments_router

app.include_router(cold_router)
app.include_router(shipments_router)
"""
)
CART = "export class Cart {\n  total() {\n    return 0\n  }\n}\n"
CART_WITH_METHOD = CART.replace("  total()", "  loadRows() {\n    return []\n  }\n\n  total()")
STORE = "package store\n\ntype Store struct{}\n\nfunc (s *Store) LoadLedger() {}\n"
MONEY = """class InvoiceLine:
    pass


def compute_total():
    return 0
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "backend/main.py", WITH_ROUTERS)
    _put(root, "backend/shipments.py", ROUTER.format("shipments"))
    _put(root, "backend/cold.py", ROUTER.format("cold-chain"))
    _put(root, "app/cart.ts", CART_WITH_METHOD)
    _put(root, "app/store.go", STORE)
    removed = "# reconcile_ledger runs nightly\ndef apply_discount():\n    return 1\n\n\ndef fold_ledger_rows():\n    return 2\n"
    _put(root, "app/money.py", MONEY + "\n\n" + removed)
    _put(root, "app/retired_rules.py", "LIMIT = 1\n")
    _put(root, "src/pkg/helpers.py", "STEP = 2\n")
    _put(root, "src/pkg/limits.py", "CAP = 3\n")
    _put(root, "Makefile", "lint:\n\ttrue\n")
    _commit(root)
    _git(root, "rm", "-q", "app/retired_rules.py", "src/pkg/helpers.py", "app/store.go")
    _git(root, "rm", "-q", "backend/shipments.py", "backend/cold.py")
    _put(root, "backend/main.py", MAIN)
    _put(root, "app/cart.ts", CART)
    _put(root, "app/money.py", MONEY)
    _commit(root)
    return root


def _write_doc(repo: Path, *mentions: str) -> None:
    _put(repo, "docs/billing.md", "# Billing\n\n" + "".join(f"See {mention} here.\n\n" for mention in mentions))
    _commit(repo)


def _run(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = cli.main(["doc-check", "--repo-root", str(repo), *args])
    return code, capsys.readouterr().out


def _findings(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return json.loads(_run(repo, capsys, "--json")[1])["findings"]


def _places(out: str) -> list[str]:
    return [line if line == HEADING else line.split(": ")[0] for line in out.splitlines()]


def test_what_history_knows_is_printed_before_what_nothing_names(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "docs/billing.md", "# Billing\n\n`app/partner_sync.py`\n\n\n\n\n\n`app/retired_rules.py`\n")
    _commit(repo)
    code, out = _run(repo, capsys)
    assert code == 1
    assert _places(out) == ["docs/billing.md:9", HEADING, "docs/billing.md:3"]


EVIDENCE = {
    "a path never there": ("`app/partner_sync.py`", False),
    "with a line": ("`app/partner_sync.py:12`", False),
    "from the doc's folder": ("`./partner_sync.py`", False),
    "a folder never there": ("`app/partners/`", False),
    "a deleted path": ("`app/retired_rules.py`", True),
    "a deleted path in another case": ("`app/Retired_Rules.py`", True),
    "the end of a deleted path": ("`pkg/helpers.py`", True),
    "the name of a tracked file": ("`backend/money.py`", True),
    "a pattern": ("`app/partner_*.py`", True),
    "a call nothing defines": ("`mirror_partner_rows()`", False),
    "a type of an unknown owner": ("`partners.gateway.RemoteLedger`", False),
    "a removed definition": ("`apply_discount()`", True),
    "one letter off": ("`compute_totl()`", True),
    "a member of a class here": ("`Order.settle_partner()`", True),
    "a type of a module here": ("`app.money.CurrencyTable`", True),
    "a class defined under another module": ("`billing.ledger.InvoiceLine`", True),
    "a removed TypeScript class method": ("`loadRows()`", True),
    "a removed Go method with a receiver": ("`LoadLedger()`", True),
    "a name only a removed comment held": ("`reconcile_ledger()`", True),
    "a name history held only inside a longer one": ("`ledger_rows()`", False),
    "a route under a root nothing serves": ("`GET /partners/rows`", False),
    "a route of a removed router": ("`GET /shipments/rows`", True),
    "a route of a removed router, hyphenated": ("`GET /cold-chain/rows`", True),
    "a hyphenated root nothing held": ("`GET /warm-chain/rows`", False),
    "a route with a wildcard": ("`GET /partn*`", True),
    "a route under a served root": ("`GET /orders/partners/rows`", True),
    "a route under an unmounted router's root": ("`GET /refunds/partners`", True),
    "the tail of a route": ("`GET .../partners/rows`", True),
    "a link": ("[the sync](partner_sync.md)", True),
    "a command": ("`make mirror-partners`", True),
}


@pytest.mark.parametrize(("mention", "evidence"), list(EVIDENCE.values()), ids=list(EVIDENCE))
def test_the_evidence_of_a_finding(
    repo: Path, capsys: pytest.CaptureFixture[str], mention: str, evidence: bool
) -> None:
    _write_doc(repo, mention)
    (finding,) = _findings(repo, capsys)
    assert finding["evidence"] is evidence, finding["message"]


def test_json_keeps_the_order_of_the_doc(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_doc(repo, "`mirror_partner_rows()`", "`apply_discount()`", "`GET /partners/rows`")
    assert [(f["line"], f["evidence"]) for f in _findings(repo, capsys)] == [(3, False), (5, True), (7, False)]
    assert _places(_run(repo, capsys)[1]) == ["docs/billing.md:5", HEADING, "docs/billing.md:3", "docs/billing.md:7"]


@pytest.mark.parametrize(
    "mentions",
    [("`app/retired_rules.py`", "`apply_discount()`"), ("`app/partner_sync.py`", "`mirror_partner_rows()`")],
    ids=["all with evidence", "none with evidence"],
)
def test_one_group_alone_has_no_heading(
    repo: Path, capsys: pytest.CaptureFixture[str], mentions: tuple[str, ...]
) -> None:
    _write_doc(repo, *mentions)
    assert _places(_run(repo, capsys)[1]) == ["docs/billing.md:3", "docs/billing.md:5"]


NOTHING_NAMES = ("`app/partner_sync.py`", "`mirror_partner_rows()`", "`GET /partners/rows`")


def test_a_shallow_clone_cannot_say_history_never_had_it(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_doc(repo, "`apply_discount()`", *NOTHING_NAMES)
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), str(shallow))
    assert [f["evidence"] for f in _findings(shallow, capsys)] == [True] * 4
    assert HEADING not in _run(shallow, capsys)[1]


def test_deleted_paths_git_did_not_list_leave_a_path_in_its_place(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_doc(repo, "`app/partner_sync.py`")
    monkeypatch.setattr(
        git_history, "removed_paths", lambda *_args, **_kw: git_history.RemovedPaths(None, "history_timeout")
    )
    assert [f["evidence"] for f in _findings(repo, capsys)] == [True]


def _no_time(monkeypatch: pytest.MonkeyPatch) -> None:
    real = git_history.HistoryReader
    monkeypatch.setattr(doc_refs, "HistoryReader", lambda root, **_kw: real(root, budget=git_history.Budget(0)))


def _git_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    real = subprocess.Popen

    def popen(argv: list[str], **kw: Any) -> subprocess.Popen[Any]:
        if "--no-merges" in argv and "-p" in argv:
            argv = [sys.executable, "-c", "raise SystemExit(128)"]
        return real(argv, **kw)

    monkeypatch.setattr(git_history.subprocess, "Popen", popen)


@pytest.mark.parametrize("cut", [_no_time, _git_fails])
def test_a_history_search_that_did_not_end_leaves_a_finding_in_its_place(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, cut: Any
) -> None:
    _write_doc(repo, *NOTHING_NAMES[1:])
    cut(monkeypatch)
    assert [f["evidence"] for f in _findings(repo, capsys)] == [True, True]


@pytest.mark.parametrize(
    ("mentions", "asked"),
    [(NOTHING_NAMES, "2"), (("`app/partner_sync.py`", "`apply_discount()`", "`Order.settle_partner()`"), None)],
    ids=["two words to ask about", "none"],
)
def test_history_is_read_for_words_once_and_only_when_one_needs_it(
    repo: Path, capsys: pytest.CaptureFixture[str], mentions: tuple[str, ...], asked: str | None
) -> None:
    _write_doc(repo, *mentions)
    cli.main(["doc-check", "--repo-root", str(repo), "--timings"])
    lines = [line.split() for line in capsys.readouterr().err.splitlines()]
    assert [line[-1] for line in lines if line[:2] == ["history", "words"]] == ([] if asked is None else [asked])


def _come_and_gone(repo: Path, word: str) -> None:
    _put(repo, "app/passing.py", f"def {word}():\n    pass\n")
    _commit(repo)
    _git(repo, "rm", "-q", "app/passing.py")
    _commit(repo)


def test_the_words_kept_from_history_are_extended_by_the_commits_since(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_doc(repo, "`mirror_partner_rows()`", "`GET /partners/rows`")
    assert [f["evidence"] for f in _findings(repo, capsys)] == [False, False]
    _come_and_gone(repo, "mirror_partner_rows")
    assert [f["evidence"] for f in _findings(repo, capsys)] == [True, False]


def test_a_history_read_that_ran_out_of_time_waits_for_the_next_commit(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_out(*args: Any) -> None:
        args[-1]._deadline = 0.0

    _write_doc(repo, "`mirror_partner_rows()`")
    with monkeypatch.context() as patched:
        patched.setattr(git_history, "_read_words", run_out)
        assert [f["evidence"] for f in _findings(repo, capsys)] == [True]
    assert [f["evidence"] for f in _findings(repo, capsys)] == [True]
    _come_and_gone(repo, "another_thing")
    assert [f["evidence"] for f in _findings(repo, capsys)] == [False]


def _impact(repo: Path, runtime: AnalysisRuntime) -> None:
    cli.main(["doc-impact", "--repo-root", str(repo), "--base", "HEAD~1"])


def _doc_refs_tool(repo: Path, runtime: AnalysisRuntime) -> None:
    print(tool_answers.doc_refs(doc="docs/billing.md"))


def _init(repo: Path, runtime: AnalysisRuntime) -> None:
    cli.main(["init", "--repo-root", str(repo), "--dry-run"])


@pytest.mark.parametrize(
    ("caller", "reads"),
    [
        (_impact, False),
        (_doc_refs_tool, False),
        (lambda repo, runtime: runtime.get_doc_report(), False),
        (lambda repo, runtime: cli.main(["doc-check", "--repo-root", str(repo)]), True),
        (
            lambda repo, runtime: cli.main(
                ["doc-check", "--repo-root", str(repo), "--files", str(repo / "docs/billing.md")]
            ),
            True,
        ),
        (_init, True),
    ],
    ids=["doc-impact", "doc_refs tool", "report", "doc-check", "doc-check of files", "init"],
)
def test_history_is_read_for_words_only_by_a_run_that_prints_evidence(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    caller: Callable[[Path, AnalysisRuntime], object],
    reads: bool,
) -> None:
    _write_doc(repo, "`settle_partner_totals()`")
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [])
    monkeypatch.setattr(tool_answers, "runtime", runtime)
    caller(repo, runtime)
    kept = git_history.history_cache_dir(repo)
    assert kept is not None
    assert bool(list(kept.glob("words-*.json"))) is reads
    if caller in (_impact, _doc_refs_tool):
        assert "settle_partner_totals" in capsys.readouterr().out


def test_a_report_kept_without_evidence_does_not_answer_a_run_that_prints_it(repo: Path) -> None:
    _write_doc(repo, "`settle_partner_totals()`")
    # A clock past the files just written, which a report is otherwise not kept for.
    runtime = AnalysisRuntime(repo, ConfigFile.locate(repo), [], clock=lambda: time.time_ns() + 10**10)
    kept = runtime.get_doc_report()
    assert runtime.get_doc_report() is kept
    evidenced = runtime.get_doc_report(evidence=True)
    assert [[f.evidence for f in result.report.findings()] for result in (kept, evidenced)] == [[True], [False]]
    assert runtime.get_doc_report() is evidenced
