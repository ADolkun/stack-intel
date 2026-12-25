"""The generated region kinds end to end: ``doc-sync`` writes a region, ``doc-check``
finds it fresh, a code change makes it ``stale``, ``doc-sync`` fixes it, and a
region whose inputs are incomplete is left alone and never fails the check.
"""

from __future__ import annotations

import dataclasses
import io
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
from fixture_repo import hermetic_git

from stack_intel import doc_check, doc_generate, doc_regions, doc_sync, ts_bridge
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import CONFIG_REL, ConfigFile, parse_config
from stack_intel.doc_report import DocReport
from stack_intel.problems import Problem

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


def sync(root: Path, *docs: str, check: bool = False, strict: bool = False) -> tuple[int, str, str]:
    config = parse_config((root / CONFIG_REL).read_text(), CONFIG_REL)
    out, err = io.StringIO(), io.StringIO()
    code = doc_sync.sync(root, config, list(docs), check=check, out=out, err=err, strict=strict)
    return code, out.getvalue(), err.getvalue()


def check(root: Path, *files: str) -> tuple[int, str, str]:
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(runtime, out, err, files=list(files) or None)
    return code, out.getvalue(), err.getvalue()


def region_text(root: Path, kind: str) -> str:
    return region_text_of(root, REGIONS[kind])


def region_text_of(root: Path, args: str) -> str:
    text = (root / "docs/api.md").read_text()
    return text.split(BEGIN.format(args))[1].split(END.format(args.split(maxsplit=1)[0]))[0]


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
    assert code == 0, err
    assert err.count("not generated") == 0, err
    assert "docs/api.md: updated" in out
    assert region_text(root, kind).strip()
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
    assert routes.startswith("\n\n| Method |")
    assert routes.endswith("|\n\n")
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
    assert b"\r\n" in after
    assert after.replace(b"\r\n", b"").count(b"\n") == 0
    kept = after
    for kind, region in REGIONS.items():
        begin, end = BEGIN.format(region).encode(), END.format(kind).encode()
        kept = kept.replace(kept.split(begin)[1].split(end)[0], b"\r\n")
    assert kept == doc


def test_an_unavailable_region_is_left_as_it_is_and_named_on_stderr_without_failing(tmp_path: Path) -> None:
    main = MAIN + "\nos.getenv(key)\n"
    root = make_repo(tmp_path, {"backend/service_backend/main.py": main})
    before = (root / "docs/api.md").read_bytes()
    code, out, err = sync(root, "docs/api.md")
    after = (root / "docs/api.md").read_bytes()
    assert code == 0
    assert "docs/api.md:" in err
    assert "env region not generated: the table would leave out reads it cannot name" in err
    assert region_text(root, "env") == "\n"
    assert b"LOG_LEVEL" not in after
    assert [k for k in REGIONS if region_text(root, k).strip()] == ["routes", "commands", "settings"]
    assert after != before
    assert "updated" in out
    assert sync(root, "docs/api.md")[0] == 0
    assert sync(root, "docs/api.md", check=True)[0] == 0


def test_strict_exits_3_for_a_region_that_is_not_generated_and_nothing_else_failed(tmp_path: Path) -> None:
    main = MAIN + "\nos.getenv(key)\n"
    root = make_repo(tmp_path, {"backend/service_backend/main.py": main})
    assert sync(root, "docs/api.md", strict=True)[0] == 3
    assert sync(root, "docs/api.md", check=True, strict=True)[0] == 3
    edit(root, "Makefile", "test:\n", "test: ## Run tests\n")
    assert sync(root, "docs/api.md", check=True, strict=True)[0] == 1
    assert sync(root, "docs/api.md", strict=True)[0] == 3


def test_strict_exits_0_when_every_region_is_generated(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    assert sync(root, strict=True)[0] == 0
    assert sync(root, check=True, strict=True)[0] == 0


def test_a_refused_target_beats_strict(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        {
            "backend/service_backend/main.py": MAIN + "\nos.getenv(key)\n",
            "docs/bad.md": f"{BEGIN.format('env')}\n{BEGIN.format('env')}\n{END.format('env')}\n",
        },
    )
    assert sync(root, strict=True)[0] == 2


def test_an_incomplete_analysis_never_fails_the_check_and_never_looks_fresh(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    edit(
        root,
        "backend/service_backend/main.py",
        "app.include_router(router)",
        "app.include_router(router)\napp.include_router(unknown())",
    )
    code, out, _err = check(root)
    assert code == 0
    assert findings(out) == []
    assert "stale" not in out
    result = sync(root, "docs/api.md", check=True)
    assert result[0] == 0
    assert "routes region not generated: the route analysis cannot see every route under /api/v1" in result[2]
    assert sync(root, "docs/api.md", check=True, strict=True)[0] == 3


def test_a_gap_elsewhere_does_not_block_the_routes_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    assert sync(root)[0] == 0
    assert "`/api/v1/items`" in region_text(root, "routes")


def test_check_exits_1_for_a_stale_region_even_when_another_is_unavailable(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"backend/service_backend/main.py": MAIN + "\nos.getenv(key)\n"})
    assert sync(root, "docs/api.md", check=True)[0] == 1
    assert sync(root, "docs/api.md", check=True, strict=True)[0] == 1
    sync(root, "docs/api.md")
    assert sync(root, "docs/api.md", check=True)[0] == 0
    assert sync(root, "docs/api.md", check=True, strict=True)[0] == 3


def test_a_doc_check_of_one_doc_builds_the_routes_for_its_routes_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    sync(root)
    edit(root, "backend/service_backend/main.py", "def list_items", "def list_things")
    code, out, _ = check(root, "docs/api.md")
    assert code == 1
    assert "routes prefix=/api/v1 region" in out


def test_a_doc_without_a_region_of_these_kinds_runs_no_generator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path, {"docs/api.md": "# API\n\nPlain `Makefile` text.\n"})

    def boom(*args: object) -> None:
        raise AssertionError("a generator ran")

    monkeypatch.setattr(doc_generate, "generate", boom)
    assert check(root)[0] == 0
    assert sync(root)[0] == 0


def test_a_rule_that_lists_other_checks_still_has_its_regions_compared_and_written(tmp_path: Path) -> None:
    rule = '\n[[docs.rules]]\npaths = ["docs/api.md"]\nchecks = ["links"]\nreason = "r"\n'
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG + rule})
    code, out, _ = check(root)
    assert code == 1
    assert "stale generated text" in out
    assert sync(root, "docs/api.md")[0] == 0
    assert all(region_text(root, kind).strip() for kind in REGIONS)
    assert check(root)[:2] == (0, "")


def test_an_agents_region_is_compared_whatever_checks_the_rule_lists(tmp_path: Path) -> None:
    rule = '\n[[docs.rules]]\npaths = ["docs/api.md"]\nchecks = ["links"]\nreason = "r"\n'
    doc = f"{BEGIN.format('agents')}\nstale\n{END.format('agents')}\n"
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG + rule, "docs/api.md": doc})
    code, out, _ = check(root)
    assert code == 1
    assert "agents region" in out
    assert sync(root, "docs/api.md", check=True)[0] == 1


def test_a_routes_region_makes_the_backend_model_be_built_whatever_the_rule_checks(tmp_path: Path) -> None:
    rule = '\n[[docs.rules]]\npaths = ["docs/api.md"]\nchecks = ["links"]\nreason = "r"\n'
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG + rule})
    sync(root)
    edit(root, "backend/service_backend/main.py", "def list_items", "def list_things")
    code, out, _ = check(root, "docs/api.md")
    assert code == 1
    assert "routes prefix=/api/v1 region" in out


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
    kind = marker.split(maxsplit=1)[0]
    root = make_repo(tmp_path, {"docs/api.md": f"{BEGIN.format(marker)}\n{END.format(kind)}\n"})
    code, out, _ = check(root)
    assert code == 1
    assert "invalid generated region" in out
    assert message in out
    assert "Fix:" in out
    code, _, err = sync(root, "docs/api.md")
    assert code == 2
    assert message in err


def test_a_doc_outside_the_scope_has_no_text_and_is_named_not_written(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"notes/api.md": "x\n" + BEGIN.format("env") + "\n" + END.format("env") + "\n"})
    code, _out, err = sync(root, "notes/api.md")
    assert code == 0
    assert "notes/api.md:2: env region not generated: doc-check reads no text for this region" in err
    assert sync(root, "notes/api.md", strict=True)[0] == 3
    assert (root / "notes/api.md").read_text().count("LOG_LEVEL") == 0


@pytest.mark.os_dependent
def test_a_symlinked_doc_is_written_once_through_its_target(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    (root / "docs/link.md").symlink_to("api.md")
    stage(root)
    code, out, _ = sync(root, "docs/link.md", "docs/api.md")
    assert code == 0
    assert out.count("updated") == 1


def test_the_new_kinds_are_known_to_the_marker_core() -> None:
    from stack_intel.doc_regions import KINDS

    assert set(REGIONS) == doc_generate.KINDS
    assert set(REGIONS) <= set(KINDS)


def report_of(
    root: Path,
    *,
    gaps: tuple[Mapping[str, object], ...] = (),
    diagnostics: tuple[dict[str, str | None], ...] = (),
    extra: tuple[Problem, ...] = (),
) -> DocReport:
    from doc_config import doc_config
    from fake_repo_files import repo_files_on_disk

    from stack_intel.doc_refs import DocIndex
    from stack_intel.doc_rules import NoPages

    row = {"method": "GET", "path": "/api/v1/x", "handler": "h", "handler_id": "m:h", "file": "m.py", "line": 1}
    return DocIndex(root).report(
        repo_files_on_disk(root),
        [row],
        [],
        list(gaps),
        [],
        frontend_available=True,
        config=doc_config(),
        extra_problems=list(extra),
        pages=NoPages(),
        route_diagnostics=diagnostics,
    )


def routes_doc(root: Path, text: str = "") -> None:
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/api.md").write_text(f"{BEGIN.format('routes prefix=/api/v1')}\n{text}{END.format('routes')}\n")


def test_a_gap_or_a_diagnostic_of_the_route_analysis_makes_the_routes_region_not_checked(tmp_path: Path) -> None:
    routes_doc(tmp_path, "stale text\n")
    stale = report_of(tmp_path)
    assert [ref.status for ref in stale.docs["docs/api.md"].references] == ["stale"]
    gap = {"kind": "opaque_router_call", "file": "m.py", "line": 3}
    read_failed = {"kind": "read_failed", "file": "m.py", "line": None}
    for report in (report_of(tmp_path, gaps=(gap,)), report_of(tmp_path, diagnostics=(read_failed,))):
        (ref,) = report.docs["docs/api.md"].references
        assert (ref.status, ref.checked, ref.fix) == ("not_checked", False, None)
        assert ref.detail is not None
        assert ref.detail.startswith("not generated: the route analysis cannot see")
        assert [f for f in report.findings() if f.kind == "region"] == []


def test_a_diagnostic_that_cannot_hide_a_route_does_not_block_the_routes_region(tmp_path: Path) -> None:

    routes_doc(tmp_path, "stale text\n")
    other = {"kind": "typescript_syntax_error", "file": "web/a.ts", "line": None}
    report = report_of(tmp_path, diagnostics=(other,))
    assert [ref.status for ref in report.docs["docs/api.md"].references] == ["stale"]


def test_a_parse_failure_of_the_symbol_index_does_not_block_the_routes_region(tmp_path: Path) -> None:
    from stack_intel.problems import diagnostic

    routes_doc(tmp_path, "stale text\n")
    unrelated = diagnostic("parse_failed", stage="symbols", step="parse file", file="tests/broken.py", message="m")
    report = report_of(tmp_path, extra=(unrelated,))
    assert [ref.status for ref in report.docs["docs/api.md"].references] == ["stale"]


def test_two_regions_of_one_kind_with_different_arguments_are_generated_apart(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    body = "\n".join(f"{BEGIN.format(f'routes prefix={p}')}\n{END.format('routes')}" for p in ("/api/v1", "/other"))
    (tmp_path / "docs/api.md").write_text(body + "\n")
    report = report_of(tmp_path)
    statuses = [(ref.text, ref.status) for ref in report.docs["docs/api.md"].references]
    assert statuses == [("routes prefix=/api/v1 region", "stale"), ("routes prefix=/other region", "not_checked")]
    assert len({key[:3] for key in report.region_bodies}) == 2


def test_a_backend_that_cannot_be_analyzed_fails_its_region_only_and_the_rest_is_written(tmp_path: Path) -> None:
    bad = CONFIG.replace('root = "backend"', 'root = "missing"')
    root = make_repo(tmp_path, {CONFIG_REL: bad})
    code, out, err = sync(root, "docs/api.md")
    assert code == 2
    assert "docs/api.md:" in err
    assert "routes region not generated: the route analysis failed" in err
    assert region_text(root, "routes") == "\n"
    assert all(region_text(root, kind).strip() for kind in ("commands", "env"))
    assert "updated" in out
    assert sync(root, "docs/api.md", check=True)[0] == 2


def test_a_backend_that_cannot_be_analyzed_still_writes_the_cards(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG.replace('root = "backend"', 'root = "missing"')})
    code, out, _ = sync(root)
    assert code == 2
    assert ".stack-intel/agent-card.md: updated file" in out
    assert (root / ".stack-intel/agent-card.md").is_file()


def test_a_bad_backend_root_without_a_routes_region_does_not_fail_the_sync(tmp_path: Path) -> None:
    doc = f"{BEGIN.format('commands file=Makefile')}\n{END.format('commands')}\n"
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG.replace('root = "backend"', 'root = "missing"'), "docs/api.md": doc})
    assert sync(root, "docs/api.md")[0] == 0


def test_a_makefile_that_is_not_utf8_is_not_generated_and_nothing_crashes(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"Makefile": b"lint: ## Caf\xe9\n\truff check\n"})
    code, _out, err = sync(root, "docs/api.md")
    assert code == 0
    assert "commands region not generated: Makefile is not UTF-8" in err
    assert region_text(root, "commands") == "\n"
    assert check(root)[0] == 0
    assert sync(root, "docs/api.md", strict=True)[0] == 3


UNRELATED = {"tests/broken_fixture.py": "def (:\n"}


def bodies(root: Path, *docs: str) -> dict[tuple[str, str, tuple[str, ...], int], str]:
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    found = runtime.get_doc_report(list(docs) or None).report.region_bodies
    return cast("dict[tuple[str, str, tuple[str, ...], int], str]", dict(found))


@pytest.mark.parametrize("kind", REGIONS)
def test_the_full_check_the_one_doc_check_and_doc_sync_agree_on_every_kind(tmp_path: Path, kind: str) -> None:
    doc = f"{BEGIN.format(REGIONS[kind])}\n{END.format(kind)}\n"
    root = make_repo(tmp_path, {**UNRELATED, "docs/api.md": doc})
    full, one = bodies(root), bodies(root, "docs/api.md")
    assert full == one
    assert len(full) == 1
    assert isinstance(next(iter(full.values())), str)
    assert sync(root, "docs/api.md", check=True)[0] == 1
    assert sync(root, "docs/api.md")[0] == 0
    written = region_text(root, kind)
    assert written.strip() == next(iter(full.values())).strip()
    for files in ((), ("docs/api.md",)):
        assert "stale generated" not in check(root, *files)[1], files
    assert sync(root, "docs/api.md", check=True)[0] == 0
    edit(root, *CHANGES[kind])
    full_check, one_check = check(root), check(root, "docs/api.md")
    assert full_check[1] == one_check[1]
    assert f"{kind} " in full_check[1]
    assert sync(root, "docs/api.md", check=True)[0] == 1


def test_a_parse_failure_in_a_file_the_backend_reads_blocks_all_three_the_same_way(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"backend/service_backend/broken.py": "def (:\n"})
    edit(
        root,
        "backend/service_backend/main.py",
        "app.include_router(router)",
        "app.include_router(router)\nfrom . import broken",
    )
    full, one = bodies(root), bodies(root, "docs/api.md")
    key = next(k for k in full if k[1] == "routes")
    assert full[key] == one[key]
    assert not isinstance(full[key], str)
    assert "routes region not generated" in sync(root, "docs/api.md", check=True)[2]


def test_a_static_files_mount_at_the_root_does_not_block_a_routes_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    edit(
        root,
        "backend/service_backend/main.py",
        'app.mount("/assets", StaticFiles(directory="x"))',
        'app.mount("/", StaticFiles(directory="x", html=True))',
    )
    code, _, err = sync(root, "docs/api.md")
    assert code == 0
    assert "routes region not generated" not in err
    assert "`/api/v1/items`" in region_text(root, "routes")
    assert sync(root, "docs/api.md") == (0, "", "")
    assert check(root)[:2] == (0, "")


def test_a_mount_that_is_not_static_files_still_blocks_the_routes_region(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    edit(
        root,
        "backend/service_backend/main.py",
        'app.mount("/assets", StaticFiles(directory="x"))',
        'app.mount("/", other_app())',
    )
    code, _, err = sync(root, "docs/api.md")
    assert code == 0
    assert "routes region not generated: the route analysis cannot see every route" in err
    assert sync(root, "docs/api.md", strict=True)[0] == 3


FRONTEND = """
[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"
lockfile = "frontend/package-lock.json"

[frontend.pages]
{pages}
"""
PAGES_DOC = f"{BEGIN.format('routes side=frontend')}\n{END.format('routes')}\n"


def test_the_frontend_pages_of_a_next_app_are_a_table_that_doc_sync_writes_and_the_check_keeps(tmp_path: Path) -> None:
    config = CONFIG + FRONTEND.format(pages='kind = "next-app"')
    files: dict[str, str | bytes] = {
        CONFIG_REL: config,
        "docs/api.md": PAGES_DOC,
        "frontend/app/page.tsx": "export default function P() { return null }\n",
        "frontend/app/items/page.tsx": "export default function P() { return null }\n",
    }
    root = make_repo(tmp_path, files)
    assert sync(root, "docs/api.md")[0] == 0
    text = (root / "docs/api.md").read_text()
    assert "| `/items` | `frontend/app/items/page.tsx` |" in text
    assert "| Path | File |" in text
    assert check(root)[:2] == (0, "")


def test_the_pages_under_src_app_are_listed_and_app_wins_when_both_exist(tmp_path: Path) -> None:
    config = CONFIG + FRONTEND.format(pages='kind = "next-app"')
    page = "export default function P() { return null }\n"
    files: dict[str, str | bytes] = {
        CONFIG_REL: config,
        "docs/api.md": PAGES_DOC + "\nOpen `/dashboard`.\n",
        "frontend/src/app/(app)/dashboard/page.tsx": page,
    }
    root = make_repo(tmp_path, files)
    assert sync(root, "docs/api.md")[0] == 0
    assert "| `/dashboard` | `frontend/src/app/(app)/dashboard/page.tsx` |" in region_text_of(
        root, "routes side=frontend"
    )
    assert check(root)[:2] == (0, "")

    both = make_repo(tmp_path / "both", {**files, "frontend/app/items/page.tsx": page})
    assert sync(both, "docs/api.md")[0] == 0
    text = region_text_of(both, "routes side=frontend")
    assert "frontend/app/items/page.tsx" in text
    assert "src/app" not in text


def test_a_page_root_under_src_app_gates_a_bare_path_into_the_check(tmp_path: Path) -> None:
    config = CONFIG + FRONTEND.format(pages='kind = "next-app"')
    files: dict[str, str | bytes] = {
        CONFIG_REL: config,
        "docs/api.md": "Open `/dashboard/profile`.\n",
        "frontend/src/app/dashboard/page.tsx": "export default function P() { return null }\n",
    }
    code, out, _ = check(make_repo(tmp_path, files))
    assert code == 1
    assert "route not found: /dashboard/profile" in out


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=root, check=True, capture_output=True)


@pytest.mark.parametrize("initialized", [True, False])
def test_an_app_submodule_leaves_the_pages_unread_whether_or_not_it_is_checked_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain, initialized: bool
) -> None:
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    pages = tmp_path / "pages"
    (pages / "dashboard").mkdir(parents=True)
    (pages / "dashboard/page.tsx").write_text("export default function P() { return null }\n")
    git(pages, "init", "-q")
    git(pages, "add", "-A")
    git(pages, "commit", "-qm", "pages")
    files: dict[str, str | bytes] = {
        CONFIG_REL: CONFIG + FRONTEND.format(pages='kind = "next-app"'),
        "docs/api.md": PAGES_DOC,
        "frontend/tsconfig.json": "{}\n",
        "frontend/src/app/items/page.tsx": "export default function P() { return null }\n",
    }
    root = make_repo(tmp_path, files)
    git(root, "submodule", "add", "-q", str(pages), "frontend/app")
    if not initialized:
        git(root, "submodule", "deinit", "-q", "-f", "frontend/app")
    git(root, "commit", "-qm", "all")

    code, _, err = sync(root, "docs/api.md")
    assert code == 0
    assert "the Next.js app directory frontend/app is a symlink or a submodule, so its pages are not read" in err
    assert "prefix=" not in err
    # A clock past the racy window of the files just written, so the report may be kept.
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [], clock=lambda: time.time_ns() + 10**10)
    report = runtime.get_doc_report()
    assert [(p.kind, p.file) for p in report.report.problems if p.kind == "next_app_unread"] == [
        ("next_app_unread", "frontend/app")
    ]
    assert runtime.get_doc_report() is report, "a layout that lasts keeps the report warm"


def test_a_react_router_module_that_is_not_tracked_means_the_pages_are_not_generated(tmp_path: Path) -> None:
    config = CONFIG + FRONTEND.format(pages='kind = "react-router"\nmodules = ["frontend/src/App.tsx"]')
    root = make_repo(tmp_path, {CONFIG_REL: config, "docs/api.md": PAGES_DOC})
    code, _, err = sync(root, "docs/api.md")
    assert code == 0
    assert "routes region not generated: the frontend's pages cannot all be listed (read_failed at" in err
    assert sync(root, "docs/api.md", strict=True)[0] == 3


def test_doc_check_still_fails_on_a_backend_that_cannot_be_analyzed(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {CONFIG_REL: CONFIG.replace('root = "backend"', 'root = "missing"')})
    code, out, err = check(root)
    assert code == 2
    assert out == ""
    assert "failed" in err


def test_a_python_older_than_the_backends_fails_the_routes_region_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path)
    monkeypatch.setattr(AnalysisRuntime, "runtime_compatible", lambda self: False)
    monkeypatch.setattr(AnalysisRuntime, "runtime_versions", lambda self: ("3.12", "3.14"))
    code, out, err = sync(root, "docs/api.md")
    assert code == 2
    assert "the route analysis failed: Python 3.12 is older than the backend's 3.14" in err
    assert region_text(root, "routes") == "\n"
    assert region_text(root, "commands").strip()
    assert "updated" in out


ROUTER_APP = """\
import { Route, Routes } from "react-router-dom";
import { P } from "./paths";

export function App() {
  return (
    <Routes>
      <Route path="/home" element={<Home />} />
      <Route path={P.admin} element={<Admin />} />
    </Routes>
  );
}
"""


def router_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toolchain: ts_bridge.Toolchain) -> Path:
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(toolchain.typescript_dir))
    config = CONFIG + FRONTEND.format(pages='kind = "react-router"\nmodules = ["frontend/src/App.tsx"]')
    return make_repo(
        tmp_path,
        {
            CONFIG_REL: config,
            "docs/api.md": PAGES_DOC,
            "frontend/src/App.tsx": ROUTER_APP,
            "frontend/tsconfig.json": "{}\n",
            "frontend/package-lock.json": "{}\n",
        },
    )


def test_a_react_router_route_with_a_computed_path_means_the_pages_are_not_generated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    root = router_repo(tmp_path, monkeypatch, typescript_toolchain)
    code, out, err = sync(root, "docs/api.md")
    assert code == 0, err
    assert "docs/api.md" in err, err
    assert "routes region not generated" in err, err
    assert "App.tsx" in err, err
    assert region_text_of(root, "routes side=frontend") == "\n"
    assert "updated" not in out
    assert sync(root, "docs/api.md", strict=True)[0] == 3
    code, out, _ = check(root)
    assert code == 0
    assert "stale" not in out


def sources_of(root: Path, monkeypatch: pytest.MonkeyPatch) -> doc_generate.Sources:
    seen: list[doc_generate.Sources] = []
    real = doc_generate.generate

    def spy(region: doc_regions.Region, sources: doc_generate.Sources) -> str | doc_regions.Unavailable:
        seen.append(sources)
        return real(region, sources)

    monkeypatch.setattr(doc_generate, "generate", spy)
    AnalysisRuntime(root, ConfigFile.locate(root), []).get_doc_report(["docs/api.md"], keep_going=True)
    assert seen
    return seen[0]


def test_every_field_of_the_sources_is_filled_from_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    both = f"{BEGIN.format('routes prefix=/api/v1')}\n{END.format('routes')}\n{PAGES_DOC}"
    full = router_repo(tmp_path / "full", monkeypatch, typescript_toolchain)
    (full / "docs/api.md").write_text(both)
    (full / "backend/service_backend/broken.py").write_text("def (:\n")
    stage(full)
    runs = [sources_of(full, monkeypatch)]
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(tmp_path / "no-typescript"))
    no_backend = make_repo(
        tmp_path / "bare",
        {
            CONFIG_REL: (
                '[docs]\nscope = ["docs/**/*.md"]\n[frontend]\nroot = "frontend"\n'
                'tsconfig = "frontend/tsconfig.json"\n'
                'lockfile = "frontend/package-lock.json"\n[frontend.pages]\nkind = "react-router"\n'
                'modules = ["frontend/src/App.tsx"]\n'
            ),
            "docs/api.md": PAGES_DOC,
            "frontend/src/App.tsx": ROUTER_APP,
        },
    )
    runs.append(sources_of(no_backend, monkeypatch))
    unreadable = make_repo(
        tmp_path / "bad", {CONFIG_REL: CONFIG.replace('root = "backend"', 'root = "missing"'), "docs/api.md": both}
    )
    runs.append(sources_of(unreadable, monkeypatch))
    for field in dataclasses.fields(doc_generate.Sources):
        default = None if field.default is dataclasses.MISSING else field.default
        assert any(getattr(run, field.name) != default for run in runs), (
            f"Sources.{field.name} keeps its default in every report"
        )
