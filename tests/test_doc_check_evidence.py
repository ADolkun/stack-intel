"""``doc-check`` prints first the findings with a sign of what happened, and under one heading those for which
no rename, removal or similar name was found.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli, git_history, ts_bridge

pytestmark = pytest.mark.os_dependent

HEADING = "No rename, removal or similar name was found for these; they may be another system's names:"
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
    _put(root, "backend/main.py", MAIN)
    _put(root, "app/money.py", MONEY + "\n\ndef apply_discount():\n    return 1\n")
    _put(root, "app/rows.py", "from vendor import rows\n\nrows.HeldLedger\n")
    _put(root, "app/retired_rules.py", "LIMIT = 1\n")
    _put(root, "src/pkg/helpers.py", "STEP = 2\n")
    _put(root, "src/pkg/limits.py", "CAP = 3\n")
    _put(root, "Makefile", "lint:\n\ttrue\n")
    _commit(root)
    _git(root, "rm", "-q", "app/retired_rules.py", "src/pkg/helpers.py")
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
    "a deleted path without its ending": ("`src/pkg/helpers`", True),
    "the name of a tracked file": ("`backend/money.py`", True),
    "a pattern": ("`app/partner_*.py`", True),
    "a call nothing defines": ("`mirror_partner_rows()`", False),
    "a type of an unknown owner": ("`partners.gateway.RemoteLedger`", False),
    "a removed definition": ("`apply_discount()`", True),
    "one letter off": ("`compute_totl()`", True),
    "a name the code spells": ("`partners.gateway.HeldLedger`", True),
    "a member of a class here": ("`Order.settle_partner()`", True),
    "a type of a module here": ("`app.money.CurrencyTable`", True),
    "a class defined under another module": ("`billing.ledger.InvoiceLine`", True),
    "a route under a root nothing serves": ("`GET /partners/rows`", False),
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


def test_a_definition_search_cut_short_leaves_a_symbol_in_its_place(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut_short(*args: Any) -> tuple[dict[str, Any], bool]:
        args[5]._deadline = 0.0
        return {}, False

    _write_doc(repo, "`mirror_partner_rows()`")
    with monkeypatch.context() as patched:
        patched.setattr(git_history, "_scan", cut_short)
        assert [f["evidence"] for f in _findings(repo, capsys)] == [True]
    # The answer kept at this HEAD still says the search did not end.
    assert [f["evidence"] for f in _findings(repo, capsys)] == [True]
