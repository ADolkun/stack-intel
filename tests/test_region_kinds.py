"""The generated region kinds end to end: ``doc-sync`` writes a region, ``doc-check``
finds it fresh, a code change makes it ``stale``, ``doc-sync`` fixes it, and a
region whose inputs are incomplete is left alone and never fails the check."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from fixture_repo import hermetic_git

from stack_intel import doc_check, doc_generate, doc_sync
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import CONFIG_REL, ConfigFile, parse_config

CONFIG = """\
[backend]
root = "backend"
package = "service_backend"
app = "service_backend.main:app"

[docs]
scope = ["docs/**/*.md"]
"""

MAIN = """\
import os

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic_settings import BaseSettings, SettingsConfigDict

app = FastAPI()
router = APIRouter(prefix="/api/v1")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_")
    database_url: str = "sqlite:///x.db"
    workers: int = 2


@router.get("/items")
def list_items(): ...


@router.post("/items/{item_id}")
def make_item(item_id: int): ...


app.include_router(router)
app.mount("/assets", StaticFiles(directory="x"))
LEVEL = os.environ.get("LOG_LEVEL", "info")
"""

MAKEFILE = ".PHONY: lint\nlint: ## Run ruff\n\truff check\ntest:\n\tpytest\n"
BEGIN = "<!-- stack-intel:begin {} -->"
END = "<!-- stack-intel:end {} -->"
REGIONS = {
    "routes": "routes prefix=/api/v1",
    "commands": "commands file=Makefile",
    "settings": "settings class=service_backend.main:Settings",
    "env": "env",
}
DOC = (
    "# API\n\nBefore.\n\n"
    + "\n".join(f"{BEGIN.format(a)}\n{END.format(a.split()[0])}\n" for a in REGIONS.values())
    + "\nAfter.\n"
)


@pytest.fixture(autouse=True)
def hermetic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")


def make_repo(tmp_path: Path, files: dict[str, str | bytes] | None = None) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    base: dict[str, str | bytes] = {
        CONFIG_REL: CONFIG,
        "backend/service_backend/__init__.py": "",
        "backend/service_backend/main.py": MAIN,
        "Makefile": MAKEFILE,
        "docs/api.md": DOC,
        **(files or {}),
    }
    for rel, content in base.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    stage(root)
    return root


def stage(root: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)


def edit(root: Path, rel: str, old: str, new: str) -> None:
    path = root / rel
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    stage(root)


def sync(root: Path, *docs: str, check: bool = False) -> tuple[int, str, str]:
    config = parse_config((root / CONFIG_REL).read_text(), CONFIG_REL)
    out, err = io.StringIO(), io.StringIO()
    code = doc_sync.sync(root, config, list(docs), check=check, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def check(root: Path, *files: str) -> tuple[int, str, str]:
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(runtime, out, err, files=list(files) or None)
    return code, out.getvalue(), err.getvalue()


def region_text(root: Path, kind: str) -> str:
    text = (root / "docs/api.md").read_text()
    return text.split(BEGIN.format(REGIONS[kind]))[1].split(END.format(kind))[0]


def findings(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.strip()]


# What each kind shows, and a change to the code that must make it stale.
CHANGES = {
    "routes": ("backend/service_backend/main.py", "def list_items", "def list_things"),
    "commands": ("Makefile", "test:\n", "test: ## Run tests\n"),
    "settings": ("backend/service_backend/main.py", "workers: int = 2", "workers: int = 3"),
    "env": ("backend/service_backend/main.py", '"LOG_LEVEL"', '"LOG_LEVELS"'),
}


@pytest.mark.parametrize("kind", REGIONS)
def test_a_generated_region_is_fresh_then_stale_after_a_code_change_and_doc_sync_fixes_it(
    tmp_path: Path, kind: str
) -> None:
    root = make_repo(tmp_path)
    code, out, err = sync(root)
    assert code == 0 and err.count("not generated") == 0, err
    assert "docs/api.md: updated" in out and region_text(root, kind).strip()
    assert check(root)[:1] == (0,)
    assert sync(root, check=True)[0] == 0

    rel, old, new = CHANGES[kind]
    edit(root, rel, old, new)
    code, out, _ = check(root)
    assert code == 1
    assert [line for line in findings(out) if "stale generated text" in line and f"{kind} " in line], out
    assert "Fix: run stack-intel doc-sync" in out
    assert sync(root, check=True)[0] == 1

    assert sync(root)[0] == 0
    assert check(root)[:1] == (0,)


def test_each_region_holds_its_table_or_list(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    routes = region_text(root, "routes")
    assert routes.startswith("\n\n| Method |") and routes.endswith("|\n\n")
    assert routes.strip().splitlines() == [
        "| Method | Path | Handler |",
        "| --- | --- | --- |",
        "| `GET` | `/api/v1/items` | `service_backend.main:list_items` |",
        "| `POST` | `/api/v1/items/{item_id}` | `service_backend.main:make_item` |",
    ]
    assert region_text(root, "commands").strip().splitlines() == ["- `make lint`: Run ruff", "- `make test`"]
    assert '| `APP_DATABASE_URL` | `str` | `"sqlite:///x.db"` |' in region_text(root, "settings")
    assert "| `LOG_LEVEL` | `backend/service_backend/main.py` |" in region_text(root, "env")


def test_a_second_doc_sync_changes_nothing_and_the_bytes_are_the_same_on_a_fresh_checkout(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    first = (root / "docs/api.md").read_bytes()
    assert sync(root) == (0, "", "")
    assert (root / "docs/api.md").read_bytes() == first
    other = make_repo(tmp_path / "again")
    sync(other)
    assert (other / "docs/api.md").read_bytes() == first


def test_doc_sync_writes_nothing_outside_the_markers_and_keeps_bom_and_crlf(tmp_path: Path) -> None:
    doc = ("﻿" + DOC).replace("\n", "\r\n").encode()
    root = make_repo(tmp_path, {"docs/api.md": doc})
    sync(root)
    after = (root / "docs/api.md").read_bytes()
    assert after.startswith(b"\xef\xbb\xbf# API\r\n\r\nBefore.\r\n\r\n")
    assert after.endswith(b"\r\nAfter.\r\n")
    assert b"\r\n" in after and after.replace(b"\r\n", b"").count(b"\n") == 0
    kept = after
    for kind in REGIONS:
        begin, end = BEGIN.format(REGIONS[kind]).encode(), END.format(kind).encode()
        kept = kept.replace(kept.split(begin)[1].split(end)[0], b"\r\n")
    assert kept == doc


def test_an_unavailable_region_is_left_as_it_is_named_on_stderr_and_exits_3(tmp_path: Path) -> None:
    main = MAIN + "\nos.getenv(key)\n"
    root = make_repo(tmp_path, {"backend/service_backend/main.py": main})
    before = (root / "docs/api.md").read_bytes()
    code, out, err = sync(root, "docs/api.md")
    after = (root / "docs/api.md").read_bytes()
    assert code == 3
    assert "docs/api.md:" in err and "not generated: the table would leave out reads it cannot name" in err
    assert region_text(root, "env") == "\n" and b"LOG_LEVEL" not in after
    assert [k for k in REGIONS if region_text(root, k).strip()] == ["routes", "commands", "settings"]
    assert after != before and "updated" in out
    assert sync(root, "docs/api.md")[0] == 3


def test_an_incomplete_analysis_never_fails_the_check_and_never_looks_fresh(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    edit(
        root,
        "backend/service_backend/main.py",
        "app.include_router(router)",
        "app.include_router(router)\napp.include_router(unknown())",
    )
    code, out, err = check(root)
    assert code == 0 and findings(out) == []
    assert "stale" not in out
    result = sync(root, "docs/api.md", check=True)
    assert result[0] == 3 and "not generated: the route analysis cannot see every route under /api/v1" in result[2]


def test_a_gap_elsewhere_does_not_block_the_routes_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    assert sync(root)[0] == 0
    assert "`/api/v1/items`" in region_text(root, "routes")


def test_check_exits_1_for_a_stale_region_even_when_another_is_unavailable(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"backend/service_backend/main.py": MAIN + "\nos.getenv(key)\n"})
    assert sync(root, "docs/api.md", check=True)[0] == 1
    sync(root, "docs/api.md")
    assert sync(root, "docs/api.md", check=True)[0] == 3


def test_a_doc_check_of_one_doc_builds_the_routes_for_its_routes_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    edit(root, "backend/service_backend/main.py", "def list_items", "def list_things")
    code, out, _ = check(root, "docs/api.md")
    assert code == 1 and "routes prefix=/api/v1 region" in out


def test_a_doc_without_a_region_of_these_kinds_runs_no_generator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path, {"docs/api.md": "# API\n\nPlain `Makefile` text.\n"})

    def boom(*args: object) -> None:
        raise AssertionError("a generator ran")

    monkeypatch.setattr(doc_generate, "generate", boom)
    assert check(root)[0] == 0
    assert sync(root)[0] == 0


def test_a_rule_that_leaves_out_regions_turns_the_check_and_the_writer_off_for_a_doc(tmp_path: Path) -> None:
    rule = '\n[[docs.rules]]\npaths = ["docs/api.md"]\nchecks = ["links"]\nreason = "r"\n'
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG + rule})
    before = (root / "docs/api.md").read_bytes()
    assert check(root)[:2] == (0, "")
    code, out, err = sync(root)
    assert (root / "docs/api.md").read_bytes() == before and "docs/api.md" not in out
    assert sync(root, "docs/api.md")[2].startswith("doc-sync: docs/api.md: its [[docs.rules]] entry turns regions off")


@pytest.mark.parametrize(
    ("marker", "message"),
    [
        ("commands", "region kind 'commands' needs file="),
        ("settings", "region kind 'settings' needs class="),
        ("routes side=both", "invalid argument for region kind 'routes': side= is `backend` or `frontend`"),
        ("routes prefix=api", "prefix= must be a path that starts with /"),
        ("routes prefix=/a prefix=/b", "'prefix' is given twice"),
        ("env under=", "has no value"),
        ("env under=../x", "under= must be a repository-relative directory"),
        ("commands file=/etc/Makefile", "file= must be a repository-relative path"),
        ("settings class=nocolon", "class= must be `module.path:ClassName`"),
        ("env prefix=/x", "unknown argument 'prefix=/x'"),
    ],
)
def test_a_marker_with_a_missing_or_malformed_argument_is_an_invalid_region_with_a_fix(
    tmp_path: Path, marker: str, message: str
) -> None:
    kind = marker.split()[0]
    root = make_repo(tmp_path, {"docs/api.md": f"{BEGIN.format(marker)}\n{END.format(kind)}\n"})
    code, out, _ = check(root)
    assert code == 1 and "invalid generated region" in out and message in out
    assert "Fix:" in out
    code, _, err = sync(root, "docs/api.md")
    assert code == 2 and message in err


def test_a_doc_outside_the_scope_has_no_text_and_is_named_not_written(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"notes/api.md": "x\n" + BEGIN.format("env") + "\n" + END.format("env") + "\n"})
    code, out, err = sync(root, "notes/api.md")
    assert code == 3 and "notes/api.md:2: not generated: doc-check reads no text for this region" in err
    assert (root / "notes/api.md").read_text().count("LOG_LEVEL") == 0


def test_a_symlinked_doc_is_written_once_through_its_target(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    (root / "docs/link.md").symlink_to("api.md")
    stage(root)
    code, out, _ = sync(root, "docs/link.md", "docs/api.md")
    assert code == 0 and out.count("updated") == 1


def test_the_new_kinds_are_known_to_the_marker_core() -> None:
    from stack_intel.doc_regions import KINDS

    assert doc_generate.KINDS == set(REGIONS) and set(REGIONS) <= set(KINDS)


# ── What the report hands the routes generator ───────────────────────────


def report_of(root: Path, *, gaps: tuple[dict, ...] = (), extra: tuple = ()):
    from doc_config import doc_config
    from fake_repo_files import repo_files_on_disk

    from stack_intel.doc_refs import DocIndex
    from stack_intel.doc_rules import NoPages

    row = {"method": "GET", "path": "/api/v1/x", "handler": "h", "handler_id": "m:h", "file": "m.py", "line": 1}
    return DocIndex(root).report(
        repo_files_on_disk(root), [row], [], list(gaps), [], True, doc_config(), list(extra), pages=NoPages()
    )


def routes_doc(root: Path, text: str = "") -> None:
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/api.md").write_text(f"{BEGIN.format('routes prefix=/api/v1')}\n{text}{END.format('routes')}\n")


def test_a_gap_or_a_diagnostic_of_the_route_analysis_makes_the_routes_region_not_checked(tmp_path: Path) -> None:
    from stack_intel.problems import diagnostic

    routes_doc(tmp_path, "stale text\n")
    stale = report_of(tmp_path)
    assert [ref.status for ref in stale.docs["docs/api.md"].references] == ["stale"]
    gap = {"kind": "opaque_router_call", "file": "m.py", "line": 3}
    read_failed = diagnostic("read_failed", stage="load backend sources", step="read file", file="m.py", message="m")
    for report in (report_of(tmp_path, gaps=(gap,)), report_of(tmp_path, extra=(read_failed,))):
        (ref,) = report.docs["docs/api.md"].references
        assert (ref.status, ref.checked, ref.fix) == ("not_checked", False, None)
        assert ref.detail is not None and ref.detail.startswith("not generated: the route analysis cannot see")
        assert [f for f in report.findings() if f.kind == "region"] == []


def test_a_diagnostic_that_cannot_hide_a_route_does_not_block_the_routes_region(tmp_path: Path) -> None:
    from stack_intel.problems import diagnostic

    routes_doc(tmp_path, "stale text\n")
    other = diagnostic(
        "typescript_syntax_error", stage="frontend routes", step="parse file", file="web/a.ts", message="m"
    )
    report = report_of(tmp_path, extra=(other,))
    assert [ref.status for ref in report.docs["docs/api.md"].references] == ["stale"]


def test_two_regions_of_one_kind_with_different_arguments_are_generated_apart(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    body = "\n".join(f"{BEGIN.format(f'routes prefix={p}')}\n{END.format('routes')}" for p in ("/api/v1", "/other"))
    (tmp_path / "docs/api.md").write_text(body + "\n")
    report = report_of(tmp_path)
    statuses = [(ref.text, ref.status) for ref in report.docs["docs/api.md"].references]
    assert statuses == [("routes prefix=/api/v1 region", "stale"), ("routes prefix=/other region", "not_checked")]
    assert len({key[:3] for key in report.region_bodies}) == 2
